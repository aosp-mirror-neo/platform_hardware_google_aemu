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
"""Wrapper chdir, explicit abs repo, and Windows `cd /d` path helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from commands.harness.git_global_scan import scan_git_global_tokens
from commands.harness.upload_sibling_policy import (
    extract_windows_cd_slash_d_target,
    is_absolute_path_literal,
    is_static_cd_builtin,
    normalize_exe_base,
)
from core.git_argv import ParsedRepoInvocation, resolve_pure_path
from core.shell_segments import ScannedShellSegment

_COND_PREFIX_KWS: Final[frozenset[str]] = frozenset(
    "case do elif else for if select then until while".split())
_IN_PROCESS_WRAPPERS: Final[frozenset[str]] = frozenset(
    {"builtin", "command", "time"})


def has_wrapper_chdir(seg: ScannedShellSegment) -> bool:
    """True when `seg` wraps execution with `env -C/--chdir` or `sudo -D`."""
    for w in seg.wrappers:
        if w.wrapper == "env" and any(
                f.startswith(("-C", "--chdir")) for f in w.flags):
            return True
        if w.wrapper == "sudo" and any(
                f.startswith(("-D", "--chdir")) for f in w.flags):
            return True
    return False


def has_non_canonical_git_env(env: Mapping[str, str]) -> bool:
    """True when `env` sets a non-uppercase `GIT_DIR` or `GIT_WORK_TREE`."""
    for key in env:
        up = key.upper()
        if up in ("GIT_DIR", "GIT_WORK_TREE") and key != up:
            return True
    return False


def git_segment_abs_repo_flags(seg: ScannedShellSegment) -> tuple[bool, bool]:
    """Returns `(has_abs_repo, has_abs_dash_c)` matching `git.c` ordering."""
    if seg.parsed_git is None:
        return (False, False)
    if has_non_canonical_git_env(seg.env_overrides):
        return (False, False)
    is_dashed = normalize_exe_base(seg.executable).startswith("git-")
    scan = scan_git_global_tokens(seg.arg_tokens, is_dashed=is_dashed)
    if scan.dynamic_error is not None:
        return (False, False)
    # Trust only exact uppercase `GIT_DIR` (POSIX `git(1)` is case-sensitive),
    # and reject tilde prefixes that expand against `$HOME` before `git` runs.
    env_gd = seg.env_overrides.get("GIT_DIR")
    if scan.cli_git_dir_token is not None:
        if scan.cli_git_dir_token.has_tilde_prefix:
            return (False, False)
    elif scan.cli_git_dir is not None:
        if scan.cli_git_dir.startswith("~"):
            return (False, False)
    elif env_gd and env_gd.startswith("~"):
        return (False, False)
    if scan.has_abs_dash_c:
        return (True, True)
    eff_gd = scan.cli_git_dir if scan.cli_git_dir is not None else env_gd
    return (bool(eff_gd and is_absolute_path_literal(eff_gd)), False)


def git_segment_has_explicit_abs_repo(seg: ScannedShellSegment) -> bool:
    """Returns True if `git` sets an explicit absolute `-C`/`--git-dir`."""
    return git_segment_abs_repo_flags(seg)[0]


def repo_invocation_has_explicit_abs_projects(pr: ParsedRepoInvocation) -> bool:
    """True when `repo upload` names explicit abs projects w/o submanifest."""
    return (pr.submanifest_path is None and bool(pr.projects) and
            all(is_absolute_path_literal(p) for p in pr.projects))


def track_windows_cd_shadow(
    segs: Sequence[ScannedShellSegment],
    base_cwd: str,
    conditional_indices: frozenset[int] | None = None,
    *,
    allow_amp_separator: bool = True,
) -> list[tuple[str, bool]]:
    """Computes `(effective_cwd, is_cwd_tainted)` handling `cmd.exe` `cd /d`."""
    win_cwd: str | None = None
    seen_real_taint = False
    saw_ctrl_kw = False
    out: list[tuple[str, bool]] = []
    for seg in segs:
        wrap_cd = has_wrapper_chdir(seg)
        if seg.cwd_is_tainted:
            if win_cwd is not None and not seen_real_taint and not wrap_cd:
                out.append((win_cwd, False))
            else:
                if not wrap_cd:
                    seen_real_taint = True
                out.append((seg.command_cwd, True))
        else:
            if not wrap_cd:
                seen_real_taint = False
                win_cwd = None
            out.append((seg.command_cwd, False))
        has_cond_kw = (seg.is_compound_header or any(
            kw in _COND_PREFIX_KWS for kw in seg.prefix_keywords))
        if has_cond_kw:
            saw_ctrl_kw = True
        if seg.depth == 0 and seg.subshell_depth == 0 and not seg.in_case_arm:
            win_target = extract_windows_cd_slash_d_target(seg)
            if win_target is not None:
                is_cond = (
                    seg.separator_before in ("||", "&&") or
                    seg.separator_after == "||" or
                    (not allow_amp_separator and seg.separator_after == "&") or
                    seg.brace_depth > 0 or seg.pipes_to_next or
                    seg.piped_from_previous or
                    seg.enclosing_function is not None or has_cond_kw or any(
                        w.wrapper not in _IN_PROCESS_WRAPPERS
                        for w in seg.wrappers) or
                    (conditional_indices is None and saw_ctrl_kw) or
                    (conditional_indices is not None and
                     seg.source_span is not None and
                     seg.source_span.index in conditional_indices))
                if is_cond:
                    win_cwd = None
                    seen_real_taint = True
                elif not seen_real_taint:
                    cur_base = win_cwd if win_cwd is not None else seg.command_cwd
                    win_cwd = resolve_pure_path(cur_base or base_cwd,
                                                win_target)
            elif normalize_exe_base(seg.executable) in ("cd", "pushd", "popd"):
                ok, _ = is_static_cd_builtin(seg)
                if not ok or seg.cwd_is_tainted:
                    win_cwd = None
                    seen_real_taint = True
    return out


__all__ = [
    "git_segment_abs_repo_flags",
    "git_segment_has_explicit_abs_repo",
    "has_non_canonical_git_env",
    "has_wrapper_chdir",
    "repo_invocation_has_explicit_abs_projects",
    "track_windows_cd_shadow",
]
