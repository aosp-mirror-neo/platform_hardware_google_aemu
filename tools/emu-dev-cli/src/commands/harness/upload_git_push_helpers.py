# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Helper checks for `upload_range_resolver`: physical paths & argv rules."""

from __future__ import annotations

from pathlib import Path

from commands.harness.constants import (
    ERR_UPLOAD_INVALID_GIT_DIR,
    ERR_UPLOAD_INVALID_REFSPEC,
    ERR_UPLOAD_PROHIBITED_PLUMBING,
    ERR_UPLOAD_PROHIBITED_PUSH_MODE,
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_UNKNOWN_REPO_FLAG,
    ERR_UPLOAD_UNSAFE_CONFIG,
    ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
)
from commands.harness.git_global_scan import (
    scan_git_global_tokens,
    token_has_unquoted_attached_tilde,
)
from commands.harness.upload_range_common import (
    UploadRangeResolutionError,
    resolve_path_from_base,
)
from commands.harness.upload_segment_checks import (
    PRE_UPLOAD_GATE_PREFIX,
    check_common_segment_security,
    has_wrapper_chdir,
    is_only_implicit_zero_refspec,
)
from commands.harness.upload_sibling_policy import (
    is_absolute_path_literal,
    normalize_exe_base,
    token_has_word_expansion,
)
from core.git_argv import ParsedGitInvocation, normalize_git_config_key
from core.process import ProcessRunner
from core.shell_segments import ScannedShellSegment
from core.shell_wrappers import unwrap_command_prefix
from lib.git_ref_snapshot import (
    GitRefSnapshot,
    GitRefSnapshotError,
    UrlRewriteRule,
    load_git_ref_snapshot,
    read_gitdir_file,
    resolve_gitdir_backref,
)

_ATTACHED_TILDE_PREFIXES: tuple[str, ...] = (
    "-C",
    "-D",
    "--chdir=",
    "--git-dir=",
    "--work-tree=",
    "--submanifest-path=",
    "--repo=",
    "--repo-dir=",
)


def _safe_stat_is_dir(
    path: Path,
    *,
    error_code: str,
    remediation: str,
) -> bool:
    try:
        return path.is_dir()
    except OSError as exc:
        raise UploadRangeResolutionError(
            f"Unable to inspect directory '{path}': {exc}",
            error_code=error_code,
            remediation=remediation,
            cause=exc,
        ) from exc


def _safe_stat_is_file(
    path: Path,
    *,
    error_code: str,
    remediation: str,
) -> bool:
    try:
        return path.is_file()
    except OSError as exc:
        raise UploadRangeResolutionError(
            f"Unable to inspect path '{path}': {exc}",
            error_code=error_code,
            remediation=remediation,
            cause=exc,
        ) from exc


def extract_extra_instead_of_rules(
    parsed: ParsedGitInvocation,) -> tuple[UrlRewriteRule, ...]:
    """Extracts `url.<base>.insteadOf` overrides from `parsed.config_entries`."""
    rules: list[UrlRewriteRule] = []
    for raw_key, raw_val in parsed.config_entries:
        parts = normalize_git_config_key(raw_key) if raw_val else None
        if (parts is not None and parts[0] == "url" and parts[1] and
                parts[2] == "insteadof"):
            rules.append(UrlRewriteRule(parts[1], raw_val or ""))
    return tuple(rules)


def resolve_wrapper_physical_cwd(
    seg: ScannedShellSegment,
    base_dir: Path,
    *,
    ignore_command_cwd: bool = False,
) -> Path:
    """Resolves `seg.command_cwd` physically, failing closed on relative chdir.

    `SegmentWalker` collapses wrapper `env -C` / `sudo -D` lexically against
    the pre-wrapper cwd, which diverges from physical `chdir()` across
    symlinks. Relative wrapper chdirs fail closed; absolute wrapper chdirs are
    replayed physically via `Path.resolve`.
    """
    if ignore_command_cwd:
        return base_dir
    if not has_wrapper_chdir(seg):
        return resolve_path_from_base(seg.command_cwd, base_dir)
    ops = unwrap_command_prefix(seg.tokens).chdir_ops if seg.tokens else ()
    if not ops or any(op.is_dynamic or not op.path or
                      not is_absolute_path_literal(op.path) for op in ops):
        raise UploadRangeResolutionError(
            "Relative or unresolved wrapper chdir ('env -C'/'sudo -D') "
            f"in {seg.raw_text.strip()!r} cannot be resolved safely against "
            "symlinked working directories.",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation=(
                "Pass an explicit absolute path to 'env -C' or 'git -C'."),
        )
    cur = base_dir
    for op in ops:
        assert op.path is not None
        cur = resolve_path_from_base(op.path, cur)
        if not _safe_stat_is_dir(
                cur,
                error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                remediation="Verify the directory path passed to 'env -C'.",
        ):
            raise UploadRangeResolutionError(
                f"Wrapper chdir target '{cur}' does not exist.",
                error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                remediation="Verify the directory path passed to 'env -C'.",
            )
    return cur


def resolve_physical_git_paths(
    seg: ScannedShellSegment,
    base_dir: Path,
    *,
    ignore_command_cwd: bool = False,
) -> tuple[Path, Path | None]:
    """Resolves `-C` sequentially via physical `Path.resolve` then `--git-dir`.

    Matches `git.c` physical `chdir()` order so a symlink `-C` followed by `..`
    traverses from the symlink target instead of collapsing lexically.
    """
    cur = resolve_wrapper_physical_cwd(
        seg, base_dir, ignore_command_cwd=ignore_command_cwd)
    is_dashed = normalize_exe_base(seg.executable).startswith("git-")
    scan = scan_git_global_tokens(seg.arg_tokens, is_dashed=is_dashed)
    for c_arg in scan.dash_c_values:
        if not c_arg:
            continue
        cur = resolve_path_from_base(c_arg, cur)
        if not _safe_stat_is_dir(
                cur,
                error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                remediation="Verify the repository path passed via '-C'/cwd.",
        ):
            raise UploadRangeResolutionError(
                f"Target Git directory '{cur}' does not exist.",
                error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                remediation="Verify the repository path passed via '-C'/cwd.",
            )
    # Trust only exact uppercase `GIT_DIR` (POSIX `git(1)` is case-sensitive).
    raw_gd = (scan.cli_git_dir if scan.cli_git_dir is not None else
              seg.env_overrides.get("GIT_DIR"))
    phys_gd = resolve_path_from_base(raw_gd, cur) if raw_gd else None
    return cur, phys_gd


def load_git_push_snapshot(
    parsed: ParsedGitInvocation,
    base_dir: Path,
    proc: ProcessRunner,
    timeout_sec: float,
) -> tuple[GitRefSnapshot, Path | None]:
    """Resolves `--git-dir` / `-C` targets (incl. gitfiles) and loads snap."""
    override_gd = (resolve_path_from_base(parsed.git_dir_override, base_dir)
                   if parsed.git_dir_override is not None else None)
    if override_gd is not None:
        if _safe_stat_is_file(
                override_gd,
                error_code=ERR_UPLOAD_INVALID_GIT_DIR,
                remediation="Pass an existing Git directory to '--git-dir'.",
        ):
            raw_file = override_gd
            try:
                override_gd = read_gitdir_file(raw_file)
            except (GitRefSnapshotError, OSError) as exc:
                raise UploadRangeResolutionError(
                    f"Configured '--git-dir' file '{raw_file}' is not a valid "
                    f"gitdir pointer file: {exc}",
                    error_code=ERR_UPLOAD_INVALID_GIT_DIR,
                    remediation=(
                        "Pass an existing Git directory or 'gitdir:' pointer "
                        "file to '--git-dir'."),
                    cause=exc,
                ) from exc
        elif not _safe_stat_is_dir(
                override_gd,
                error_code=ERR_UPLOAD_INVALID_GIT_DIR,
                remediation="Pass an existing Git directory to '--git-dir'.",
        ):
            raise UploadRangeResolutionError(
                f"Configured '--git-dir' path '{override_gd}' does not exist.",
                error_code=ERR_UPLOAD_INVALID_GIT_DIR,
                remediation="Pass an existing Git directory to '--git-dir'.",
            )
        try:
            linked_root = resolve_gitdir_backref(override_gd)
        except OSError as exc:
            raise UploadRangeResolutionError(
                f"Unable to inspect '--git-dir' path '{override_gd}': {exc}",
                error_code=ERR_UPLOAD_INVALID_GIT_DIR,
                remediation="Pass an accessible Git directory to '--git-dir'.",
                cause=exc,
            ) from exc
        load_target = linked_root if linked_root is not None else override_gd
    else:
        load_target = resolve_path_from_base(parsed.effective_cwd, base_dir)
        if not _safe_stat_is_dir(
                load_target,
                error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                remediation="Verify the repository path passed via '-C'/cwd.",
        ):
            raise UploadRangeResolutionError(
                f"Target Git directory '{load_target}' does not exist.",
                error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                remediation="Verify the repository path passed via '-C'/cwd.",
            )
    try:
        snap = load_git_ref_snapshot(load_target,
                                     runner=proc,
                                     timeout_sec=timeout_sec)
    except GitRefSnapshotError as exc:
        code = (ERR_UPLOAD_INVALID_GIT_DIR if override_gd is not None else
                ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
        raise UploadRangeResolutionError(
            f"Unable to inspect Git repository at '{load_target}': {exc}",
            error_code=code,
            remediation=exc.remediation,
            cause=exc,
        ) from exc
    if (override_gd is not None and snap.layout.gitdir.resolve(strict=False)
            != override_gd.resolve(strict=False)):
        raise UploadRangeResolutionError(
            f"Rejected '--git-dir' override '{override_gd}': resolved gitdir "
            f"'{snap.layout.gitdir}' does not match requested directory.",
            error_code=ERR_UPLOAD_INVALID_GIT_DIR,
            remediation="Pass the repository's actual '.git' directory path.",
        )
    return snap, override_gd


def check_git_push_preconditions(parsed: ParsedGitInvocation) -> bool:
    """Validates `git push` argv; returns `False` for standalone help queries."""
    if parsed.is_prohibited_remote_plumbing:
        raise UploadRangeResolutionError(
            f"Prohibited git remote plumbing subcommand {parsed.subcommand!r}.",
            error_code=ERR_UPLOAD_PROHIBITED_PLUMBING,
            remediation="Use 'git push <remote> <src>:refs/for/<branch>'.",
        )
    if parsed.has_unsafe_config_override:
        reason = (parsed.unsafe_config_reasons[0]
                  if parsed.unsafe_config_reasons else
                  "Unsafe git configuration or command override.")
        raise UploadRangeResolutionError(
            reason,
            error_code=ERR_UPLOAD_UNSAFE_CONFIG,
            remediation="Remove disallowed '-c', '--exec', or env overrides.",
        )
    if parsed.subcommand.lower() != "push":
        raise UploadRangeResolutionError(
            f"Expected 'git push' invocation, got {parsed.subcommand!r}.",
            error_code=ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
        )
    if parsed.is_help_or_query:
        return False
    if parsed.has_prohibited_push_mode and not is_only_implicit_zero_refspec(
            parsed):
        reason = (parsed.prohibited_push_reasons[0]
                  if parsed.prohibited_push_reasons else
                  "Prohibited 'git push' mode or refspec.")
        raise UploadRangeResolutionError(
            reason,
            error_code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
            remediation="Pass explicit '<src>:refs/for/<branch>' refspecs.",
        )
    for spec in parsed.refspecs:
        if spec.is_prohibited:
            raise UploadRangeResolutionError(
                f"Prohibited 'git push' refspec {spec.raw!r}; pass explicit "
                "'<src>:refs/for/<branch>' refspecs.",
                error_code=ERR_UPLOAD_INVALID_REFSPEC,
            )
    return True


def check_segment_security_for_range_resolution(
    seg: ScannedShellSegment,) -> None:
    """Fails closed on tainted env, max depth, indirect exec, or sudo."""
    _, err = check_common_segment_security(seg, PRE_UPLOAD_GATE_PREFIX)
    if err is None:
        return
    if seg.env_is_tainted:
        code = ERR_UPLOAD_UNSAFE_CONFIG
    elif seg.parsed_repo is not None:
        code = ERR_UPLOAD_UNKNOWN_REPO_FLAG
    else:
        code = ERR_UPLOAD_PROHIBITED_PUSH_MODE
    raise UploadRangeResolutionError(
        err,
        error_code=code,
        remediation=(
            "Remove dynamic security env vars, 'sudo', or indirect wrappers "
            "before uploading."),
    )


def check_segment_expansions(
    seg: ScannedShellSegment,
    *,
    is_help: bool,
    is_static_help: bool,
    label: str,
    code: str,
) -> None:
    """Rejects unquoted glob/brace/tilde/dynamic expansions & non-upper env."""
    scan_tokens = seg.tokens or seg.arg_tokens
    if is_help and (not is_static_help or
                    any(token_has_word_expansion(t) for t in scan_tokens)):
        raise UploadRangeResolutionError(
            f"Unquoted expansion before help flag in {label} command "
            f"{seg.raw_text.strip()!r} is prohibited.",
            error_code=code,
        )
    if is_help:
        return
    for tok in scan_tokens:
        attached_tilde = token_has_unquoted_attached_tilde(
            tok, _ATTACHED_TILDE_PREFIXES)
        if (token_has_word_expansion(tok) or tok.has_tilde_prefix or
                attached_tilde):
            raise UploadRangeResolutionError(
                f"Unquoted shell expansion {tok.raw_text!r} in {label} is "
                "prohibited.",
                error_code=code,
            )
    for var_name, val in seg.env_overrides.items():
        up = var_name.upper()
        if up in ("GIT_DIR", "GIT_WORK_TREE"):
            if var_name != up:
                raise UploadRangeResolutionError(
                    f"Non-uppercase Git environment variable {var_name!r} in "
                    f"{label} is prohibited; use canonical uppercase {up!r}.",
                    error_code=code,
                )
            if val and val.startswith("~"):
                raise UploadRangeResolutionError(
                    f"Tilde-prefixed environment variable "
                    f"{var_name}={val!r} in {label} is prohibited.",
                    error_code=code,
                )


__all__ = [
    "check_git_push_preconditions",
    "check_segment_expansions",
    "check_segment_security_for_range_resolution",
    "extract_extra_instead_of_rules",
    "load_git_push_snapshot",
    "resolve_physical_git_paths",
    "resolve_wrapper_physical_cwd",
]
