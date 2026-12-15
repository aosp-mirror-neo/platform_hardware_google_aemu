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
"""Fail-closed commit-range enumeration for `git push` and `repo upload`."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from commands.harness.constants import (
    ERR_UPLOAD_INVALID_REFSPEC,
    ERR_UPLOAD_PROHIBITED_PUSH_MODE,
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_UNKNOWN_REPO_FLAG,
    ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
)
from commands.harness.upload_git_push_helpers import (
    check_git_push_preconditions,
    check_segment_expansions,
    check_segment_security_for_range_resolution,
    extract_extra_instead_of_rules,
    load_git_push_snapshot,
    resolve_physical_git_paths,
    resolve_wrapper_physical_cwd,
)
from commands.harness.upload_range_common import (
    RepoProjectTarget,
    ResolvedUploadRange,
    UploadRangeKind,
    UploadRangeResolutionError,
    count_ahead_commits,
    map_snapshot_error,
    normalize_base_cwd,
    validate_git_push_config,
    validate_push_options,
    validate_remote_mirror_config,
)
from commands.harness.upload_repo_ranges import resolve_repo_upload_ranges
from commands.harness.upload_segment_checks import (
    git_segment_has_explicit_abs_repo,
    is_only_implicit_zero_refspec,
    repo_invocation_has_explicit_abs_projects,
)
from commands.harness.upload_sibling_policy import (
    is_static_git_help,
    is_static_repo_help,
)
from core.actor_policy import ActorPolicy
from core.git_argv import (
    ParsedGitInvocation,
    ParsedPushRefspec,
    ParsedRepoInvocation,
    parse_push_refspec,
)
from core.process import ProcessRunner, SubprocessRunner
from core.shell_segments import ScannedShellSegment
from lib.git_ref_snapshot import (
    DEFAULT_GIT_TIMEOUT_SEC,
    GitRefSnapshot,
    GitRefSnapshotError,
    RepoManifestError,
    RepoManifestSnapshot,
    UrlRewriteRule,
    expand_push_refspecs,
    recover_worktree_root,
    resolve_remote_target_merge_base,
)


def _expand_zero_refspecs(
    parsed: ParsedGitInvocation,
    snap: GitRefSnapshot,
    extra_instead_of: tuple[UrlRewriteRule, ...],
    actor_policy: ActorPolicy | None,
) -> tuple[str, list[tuple[ParsedPushRefspec, str]]]:
    """Expands omitted `git push` refspecs via `.git/config` and validates."""
    remote_spec = parsed.target_remote
    try:
        remote, expanded = expand_push_refspecs(
            snap.config,
            head_branch=snap.head_branch,
            remote_spec=remote_spec,
            raw_refspecs=(),
            worktree_root=snap.layout.worktree_root,
            gitdir=snap.layout.gitdir,
            commondir=snap.layout.commondir,
            extra_instead_of=extra_instead_of,
        )
    except GitRefSnapshotError as exc:
        label = remote_spec or "<default>"
        raise map_snapshot_error(
            exc,
            f"Implicit 0-refspec 'git push' targeting {label!r} failed",
        ) from exc
    validate_remote_mirror_config(snap.config, remote.name)
    if not expanded:
        raise UploadRangeResolutionError(
            f"0-refspec 'git push' targeting {remote.raw_spec!r} expanded to "
            "no refspecs.",
            error_code=ERR_UPLOAD_INVALID_REFSPEC,
            remediation="Pass explicit '<src>:refs/for/<branch>' refspecs.",
        )
    pairs: list[tuple[ParsedPushRefspec, str]] = []
    for exp in expanded:
        src_kind = exp.expansion_source
        if exp.is_matching:
            raise UploadRangeResolutionError(
                f"Expanded 0-refspec 'git push' matching refspec ':' "
                f"(from {src_kind!r}) targeting remote {remote.raw_spec!r} is "
                "prohibited.",
                error_code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
            )
        if (not exp.is_gerrit_for or exp.is_negative or exp.is_delete or
                exp.is_colonless):
            raise UploadRangeResolutionError(
                f"Expanded 0-refspec 'git push' refspec {exp.raw!r} "
                f"(dst={exp.dst_ref!r}, via {src_kind!r}) targeting remote "
                f"{remote.raw_spec!r} must target 'refs/for/<branch>'; direct "
                "branch, delete, or negative pushes are prohibited.",
                error_code=ERR_UPLOAD_INVALID_REFSPEC,
                remediation=(
                    "Configure 'remote.<name>.push = HEAD:refs/for/<branch>' "
                    "or pass explicit refspecs."),
            )
        # Re-parse expanded refspec via Layer-1 `parse_push_refspec` to enforce
        # branch-name syntax validation and extract `%opt` tokens before the
        # `PushOptionPolicy` check.
        spec, errs = parse_push_refspec(exp.raw)
        if errs or spec.is_prohibited:
            msg = errs[0] if errs else f"Invalid push refspec {exp.raw!r}."
            raise UploadRangeResolutionError(
                f"Configured 0-refspec 'git push' target {exp.raw!r} for "
                f"remote {remote.raw_spec!r} rejected: {msg}",
                error_code=ERR_UPLOAD_INVALID_REFSPEC,
            )
        if spec.refspec_options:
            validate_push_options(
                spec.refspec_options,
                actor_policy,
                context=f"Configured push refspec {exp.raw!r}",
            )
        pairs.append((spec, src_kind))
    return remote.raw_spec, pairs


def _resolve_refspec_range(
    parsed: ParsedGitInvocation,
    snap: GitRefSnapshot,
    repo_root: Path,
    remote_spec: str,
    spec: ParsedPushRefspec,
    exp_src: str,
    cfg_push_opts: tuple[str, ...],
    extra_instead: tuple[UrlRewriteRule, ...],
    manifest_snapshot: RepoManifestSnapshot | None,
    proc: ProcessRunner,
    timeout_sec: float,
) -> ResolvedUploadRange:
    """Resolves one validated push refspec into a `ResolvedUploadRange`."""
    raw_src = spec.src_rev
    # `parse_push_refspec` already stripped at most one leading `+`; reject
    # residual `+`/`-`/`^`/whitespace so `parse_src_rev` cannot strip twice.
    if raw_src != raw_src.strip() or raw_src.startswith(("+", "-", "^")):
        raise UploadRangeResolutionError(
            f"Ambiguous or malformed push source rev {raw_src!r} in "
            f"refspec {spec.raw!r}; pass an explicit full ref such as "
            "'refs/heads/...' without double leading '+' or whitespace.",
            error_code=ERR_UPLOAD_INVALID_REFSPEC,
            remediation=("Qualify branches starting with '+' as "
                         "'refs/heads/+<name>'."),
        )
    try:
        res = resolve_remote_target_merge_base(
            snap,
            remote_spec,
            spec.dst_ref,
            spec.src_rev,
            manifest_snapshot=manifest_snapshot,
            runner=proc,
            timeout_sec=timeout_sec,
            extra_instead_of=extra_instead,
        )
    except GitRefSnapshotError as exc:
        raise map_snapshot_error(
            exc,
            f"Cannot resolve push refspec {spec.raw or spec.dst_ref!r} "
            f"to remote {remote_spec!r}",
        ) from exc
    except RepoManifestError as exc:
        raise UploadRangeResolutionError(
            f"Manifest error resolving refspec {spec.raw!r} to "
            f"{remote_spec!r}: {exc}",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation=exc.remediation,
            cause=exc,
        ) from exc
    validate_remote_mirror_config(snap.config, res.remote_name)
    ahead = count_ahead_commits(
        snap.layout.gitdir,
        res.merge_base_oid,
        res.src_oid,
        proc,
        timeout_sec,
        label=f"refspec {spec.raw or spec.src_rev!r}",
    )
    return ResolvedUploadRange(
        repo_root=repo_root,
        base_sha=res.merge_base_oid,
        tip_sha=res.src_oid,
        remote_name=res.remote_name or remote_spec,
        target_ref=spec.dst_ref,
        source_ref=res.src_rev,
        kind="git_push",
        target_branch=res.target_branch,
        remote_target_ref=res.target_ref_name,
        resolution_tier=res.resolution_tier,
        push_options=(
            *cfg_push_opts,
            *parsed.push_options,
            *spec.refspec_options,
        ),
        is_forced=spec.is_forced or res.is_forced_src,
        is_dry_run=parsed.is_dry_run,
        bypasses_hooks=parsed.no_verify,
        expansion_source=exp_src,
        ahead_count=ahead,
        resolution=res,
    )


def resolve_git_push_ranges(
    parsed: ParsedGitInvocation,
    base_cwd: Path | str = ".",
    *,
    actor_policy: ActorPolicy | None = None,
    runner: ProcessRunner | None = None,
    timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
    manifest_snapshot: RepoManifestSnapshot | None = None,
) -> tuple[ResolvedUploadRange, ...]:
    """Resolves verified two-tier commit ranges for a `git push` invocation.

    Push options (CLI, `%opt`, and `.git/config` `push.pushOption`) are always
    validated against `PushOptionPolicy`; passing `actor_policy=None` enforces
    fail-closed restricted mode.
    """
    if not check_git_push_preconditions(parsed):
        return ()
    validate_push_options(
        parsed.all_push_options,
        actor_policy,
        context="Blocked disallowed 'git push' option",
    )
    proc = runner or SubprocessRunner()
    base_dir = normalize_base_cwd(base_cwd)
    snap, override_gd = load_git_push_snapshot(parsed, base_dir, proc,
                                               timeout_sec)
    cfg_push_opts = validate_git_push_config(snap.config, actor_policy)
    extra_instead = extract_extra_instead_of_rules(parsed)
    if len(parsed.positional_args) >= 2:
        if not parsed.refspecs:
            raise UploadRangeResolutionError(
                "Missing parsed push refspecs for 'git push'.",
                error_code=ERR_UPLOAD_INVALID_REFSPEC,
            )
        remote_spec = parsed.positional_args[0]
        spec_pairs = [(spec, "explicit") for spec in parsed.refspecs]
    else:
        remote_spec, spec_pairs = _expand_zero_refspecs(parsed, snap,
                                                        extra_instead,
                                                        actor_policy)
    validate_remote_mirror_config(snap.config, remote_spec)
    repo_root = recover_worktree_root(snap.layout, override_gd)
    return tuple(
        _resolve_refspec_range(
            parsed,
            snap,
            repo_root,
            remote_spec,
            spec,
            exp_src,
            cfg_push_opts,
            extra_instead,
            manifest_snapshot,
            proc,
            timeout_sec,
        ) for spec, exp_src in spec_pairs)


def resolve_upload_commit_ranges(
    target: ParsedGitInvocation | ParsedRepoInvocation | ScannedShellSegment,
    base_cwd: Path | str = ".",
    *,
    actor_policy: ActorPolicy | None = None,
    runner: ProcessRunner | None = None,
    timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
    manifest_snapshot: RepoManifestSnapshot | None = None,
    require_repo_manifest: bool = False,
    allow_resolved_cwd_taint: bool = False,
) -> tuple[ResolvedUploadRange, ...]:
    """Unified fail-closed range resolver for `git push` & `repo upload`.

    Tainted `ScannedShellSegment` objects fail closed unless they pass explicit
    absolute target paths (`-C`/`--git-dir` for `git push`, absolute projects
    without `--submanifest-path` for `repo upload`) or the caller opts in with
    `allow_resolved_cwd_taint=True` after resolving the true cwd out of band.
    """
    eff_base_cwd: Path | str = base_cwd
    if isinstance(target, ScannedShellSegment):
        check_segment_security_for_range_resolution(target)
        if target.parsed_git is not None:
            pg = target.parsed_git
            check_segment_expansions(
                target,
                is_help=pg.is_help_or_query,
                is_static_help=is_static_git_help(target),
                label="'git push'",
                code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
            )
            if (target.cwd_is_tainted and not pg.is_help_or_query and
                    not git_segment_has_explicit_abs_repo(target) and
                    not allow_resolved_cwd_taint):
                raise UploadRangeResolutionError(
                    "Cannot resolve relative or implicit 'git push' "
                    "target after a tainted directory change.",
                    error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                    remediation=("Pass an explicit absolute '-C' or "
                                 "'--git-dir' path, or run without prior "
                                 "tainted 'cd'."),
                )
            if (not pg.is_help_or_query and
                    not pg.has_unsafe_config_override and
                    not pg.is_prohibited_remote_plumbing and
                    pg.subcommand.lower() == "push"):
                phys_cwd, phys_gd = resolve_physical_git_paths(
                    target,
                    normalize_base_cwd(base_cwd),
                    ignore_command_cwd=target.cwd_is_tainted,
                )
                pg = replace(
                    pg,
                    effective_cwd=str(phys_cwd),
                    git_dir_override=(str(phys_gd)
                                      if phys_gd is not None else None),
                )
            target = pg
        elif target.parsed_repo is not None:
            pr = target.parsed_repo
            check_segment_expansions(
                target,
                is_help=pr.is_help_or_query,
                is_static_help=is_static_repo_help(target),
                label="'repo upload'",
                code=ERR_UPLOAD_UNKNOWN_REPO_FLAG,
            )
            if (target.cwd_is_tainted and not pr.is_help_or_query and
                    not repo_invocation_has_explicit_abs_projects(pr) and
                    not allow_resolved_cwd_taint):
                raise UploadRangeResolutionError(
                    "Cannot resolve relative or implicit 'repo upload' "
                    "target after a tainted directory change.",
                    error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                    remediation=(
                        "Pass explicit absolute project paths without "
                        "'--submanifest-path', or run without tainted 'cd'."),
                )
            if not pr.is_help_or_query and not pr.has_unknown_flag_or_alias:
                eff_base_cwd = resolve_wrapper_physical_cwd(
                    target,
                    normalize_base_cwd(base_cwd),
                    ignore_command_cwd=target.cwd_is_tainted,
                )
            target = pr
        else:
            raise UploadRangeResolutionError(
                f"Segment {target.raw_text.strip()!r} is neither a 'git push' "
                "nor a 'repo upload' invocation.",
                error_code=ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
            )
    if isinstance(target, ParsedGitInvocation):
        return resolve_git_push_ranges(
            target,
            base_cwd,
            actor_policy=actor_policy,
            runner=runner,
            timeout_sec=timeout_sec,
            manifest_snapshot=manifest_snapshot,
        )
    if isinstance(target, ParsedRepoInvocation):
        return resolve_repo_upload_ranges(
            target,
            eff_base_cwd,
            actor_policy=actor_policy,
            runner=runner,
            timeout_sec=timeout_sec,
            manifest_snapshot=manifest_snapshot,
            require_repo_manifest=require_repo_manifest,
        )
    raise TypeError("Expected ParsedGitInvocation, ParsedRepoInvocation, or "
                    f"ScannedShellSegment, got {type(target).__name__!r}.")


__all__ = [
    "RepoProjectTarget",
    "ResolvedUploadRange",
    "UploadRangeKind",
    "UploadRangeResolutionError",
    "extract_extra_instead_of_rules",
    "is_only_implicit_zero_refspec",
    "resolve_git_push_ranges",
    "resolve_repo_upload_ranges",
    "resolve_upload_commit_ranges",
]
