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
"""Segment validators for `upload_guardrails.py` and `commit_guardrails.py`."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Optional

from commands.harness.git_global_scan import scan_git_global_tokens
from commands.harness.upload_sibling_policy import (
    UploadSegmentKind,
    contains_actor_policy_flag,
    extract_windows_cd_slash_d_target,
    is_absolute_path_literal,
    is_static_cd_builtin,
    is_static_git_help,
    is_sudo_protected_executable,
    normalize_exe_base,
    strip_emu_cli_globals,
    token_has_word_expansion,
    token_is_dynamic,
)
from core.actor_policy import (
    ActorPolicy,
    is_role_agent_principal,
    resolve_actor_policy,
)
from core.git_argv import (
    DEFAULT_PUSH_OPTION_POLICY,
    REPO_EARLY_EXIT_GLOBALS,
    REPO_VALUE_GLOBALS,
    resolve_pure_path,
)
from core.shell_segments import (
    ScannedShellSegment,
    scan_normalized_shell_segments,
)

PRE_UPLOAD_GATE_PREFIX: Final[str] = (
    "Blocked by AEMU Harness Pre-Upload Review-Swarm Gate")
_COND_PREFIX_KWS: Final[frozenset[str]] = frozenset(
    "case do elif else for if select then until while".split())
_IN_PROCESS_WRAPPERS: Final[frozenset[str]] = frozenset(
    {"builtin", "command", "time"})


def check_git_global_dynamic_tokens(seg: ScannedShellSegment) -> str | None:
    """Rejects dynamic expansions in `git` global option or subcommand slots."""
    if seg.parsed_git is None:
        return None
    if normalize_exe_base(seg.executable).startswith("git-"):
        return None
    return scan_git_global_tokens(seg.arg_tokens).dynamic_error


def check_repo_global_dynamic_tokens(seg: ScannedShellSegment) -> str | None:
    """Rejects dynamic expansions in `repo` global option or subcommand slots."""
    if seg.parsed_repo is None:
        return None
    arg_tokens = seg.arg_tokens
    idx = 0
    count = len(arg_tokens)
    while idx < count:
        tok = arg_tokens[idx]
        if token_has_word_expansion(tok):
            kind = ("Dynamic" if token_is_dynamic(tok) else
                    "Unquoted glob or brace")
            return (f"{kind} expansion in repo global option or subcommand "
                    f"{tok.raw_text!r} is prohibited.")
        lit = tok.unquoted_literal_value or ""
        if not lit.startswith("-") or lit in ("-", "--"):
            return None
        if lit in REPO_EARLY_EXIT_GLOBALS:
            return None
        if (len(lit) > 2 and not lit.startswith("--") and
                all(ch in ("h", "p") for ch in lit[1:]) and "h" in lit[1:]):
            return None
        if lit in REPO_VALUE_GLOBALS:
            if idx + 1 >= count:
                return None
            nxt = arg_tokens[idx + 1]
            if token_has_word_expansion(nxt):
                kind = ("Dynamic" if token_is_dynamic(nxt) else
                        "Unquoted glob or brace")
                return (f"{kind} expansion in operand for repo global option "
                        f"{lit!r} ({nxt.raw_text!r}) is prohibited.")
            idx += 2
            continue
        idx += 1
    return None


def check_git_role_email_override(
    seg: ScannedShellSegment,
    actor_policy: ActorPolicy,
) -> str | None:
    """Blocks spoofing a role-agent `user.email` under human/ambiguous mode."""
    if actor_policy.can_mutate_remote or seg.parsed_git is None:
        return None
    email = seg.parsed_git.user_email_override
    if email and is_role_agent_principal(email):
        return (f"Disallowed role-agent 'user.email' override {email!r} under "
                f"actor {actor_policy.actor_kind.value!r}.")
    return None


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


def git_segment_abs_repo_flags(seg: ScannedShellSegment) -> tuple[bool, bool]:
    """Returns `(has_abs_repo, has_abs_dash_c)` matching `git.c` ordering."""
    if seg.parsed_git is None:
        return (False, False)
    is_dashed = normalize_exe_base(seg.executable).startswith("git-")
    scan = scan_git_global_tokens(seg.arg_tokens, is_dashed=is_dashed)
    if scan.dynamic_error is not None:
        return (False, False)
    # A tilde-prefixed `--git-dir` or `GIT_DIR` expands against `$PWD`/`$HOME`
    # before `git` runs and overrides `-C`, so fail closed even with abs `-C`.
    if scan.cli_git_dir_token is not None:
        if scan.cli_git_dir_token.has_tilde_prefix:
            return (False, False)
    elif scan.cli_git_dir is None:
        env_gd = seg.env_overrides.get("GIT_DIR") or ""
        if env_gd.startswith("~"):
            return (False, False)
    if scan.has_abs_dash_c:
        return (True, True)
    eff_gd = (scan.cli_git_dir if scan.cli_git_dir is not None else
              seg.env_overrides.get("GIT_DIR"))
    return (bool(eff_gd and is_absolute_path_literal(eff_gd)), False)


def git_segment_has_explicit_abs_repo(seg: ScannedShellSegment) -> bool:
    """Returns True if `git` sets an explicit absolute `-C`/`--git-dir`."""
    return git_segment_abs_repo_flags(seg)[0]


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


def check_common_segment_security(
    seg: ScannedShellSegment,
    prefix: str,
) -> tuple[bool, Optional[str]]:
    """Runs shared fail-closed segment checks; returns `(should_eval, err)`."""
    if seg.exceeded_max_depth:
        return (False,
                f"{prefix}: Shell nesting/substitution depth exceeded maximum "
                "limit; failing closed.")
    if seg.is_lookup_query:
        return (False, None)
    if seg.is_assignment_only:
        if seg.env_is_tainted:
            return (False,
                    f"{prefix}: Tainted or incomplete security environment "
                    f"assignment in {seg.raw_text.strip()!r}.")
        return (False, None)
    if seg.is_compound_header:
        return (False, None)
    if seg.command_head is not None and (
            seg.command_head.has_dynamic_expansion or
            seg.command_head.literal_value is None):
        return (False, f"{prefix}: Dynamic command-head expansion "
                f"{seg.command_head.raw_text!r} is prohibited.")
    if seg.wrapped_by_sudo and is_sudo_protected_executable(seg.executable):
        return (False, f"{prefix}: Wrapping {seg.executable!r} with 'sudo' is "
                "prohibited.")
    if seg.is_indirect_exec:
        detail = (seg.indirect_exec_reasons[0] if seg.indirect_exec_reasons else
                  f"Indirect execution in {seg.raw_text.strip()!r}.")
        return (False, f"{prefix}: {detail}")
    if seg.env_is_tainted:
        return (False,
                f"{prefix}: Tainted or incomplete security environment state "
                f"in {seg.raw_text.strip()!r}.")
    if contains_actor_policy_flag(seg.argv[1:]):
        return (False, f"{prefix}: Passing '--actor-policy' override flag is "
                "prohibited; actor policy is derived strictly from kernel UID "
                "and active credentials.")
    return (True, None)


def check_global_segment_security(
    seg: ScannedShellSegment,
    actor_policy: ActorPolicy,
) -> Optional[str]:
    """Fail-closed checks evaluated on EVERY segment even without an upload."""
    should_eval, err = check_common_segment_security(seg,
                                                     PRE_UPLOAD_GATE_PREFIX)
    if err is not None:
        return err
    if not should_eval:
        return None
    if seg.parsed_git is not None:
        pg = seg.parsed_git
        if pg.is_prohibited_remote_plumbing:
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Prohibited git remote "
                    f"plumbing subcommand {pg.subcommand!r}.")
        dyn_err = check_git_global_dynamic_tokens(seg)
        if dyn_err is not None:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {dyn_err}"
        if pg.has_unsafe_config_override:
            msg = (pg.unsafe_config_reasons[0] if pg.unsafe_config_reasons else
                   "Unsafe git configuration override.")
            return f"{PRE_UPLOAD_GATE_PREFIX}: {msg}"
        role_err = check_git_role_email_override(seg, actor_policy)
        if role_err is not None:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {role_err}"
    if seg.parsed_repo is not None:
        pr = seg.parsed_repo
        if pr.has_unknown_flag_or_alias:
            msg = (pr.unknown_reasons[0] if pr.unknown_reasons else
                   "Unrecognized 'repo' flag or alias.")
            return f"{PRE_UPLOAD_GATE_PREFIX}: {msg}"
        dyn_repo_err = check_repo_global_dynamic_tokens(seg)
        if dyn_repo_err is not None:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {dyn_repo_err}"
    return None


def extract_emu_repo_arg(args: Sequence[str]) -> Optional[str]:
    """Extracts `--repo` / `--repo-dir` value from `emu-dev-cli` argv."""
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("--repo", "--repo-dir") and idx + 1 < len(args):
            return args[idx + 1]
        if tok.startswith(("--repo=", "--repo-dir=")):
            return tok.split("=", 1)[1]
        idx += 1
    return None


def _extract_emu_push_options(args: Sequence[str]) -> list[str]:
    """Collects `-o`/`--push-option`/`--label`/`-l` on `emu-dev-cli upload`."""
    opts: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in ("-o", "--push-option") and idx + 1 < len(args):
            opts.append(args[idx + 1])
            idx += 2
        elif tok.startswith("--push-option="):
            opts.append(tok.split("=", 1)[1])
            idx += 1
        elif tok.startswith("-o") and len(tok) > 2:
            opts.append(tok[2:])
            idx += 1
        elif tok in ("-l", "--label") and idx + 1 < len(args):
            opts.append(f"label={args[idx + 1]}")
            idx += 2
        elif tok.startswith("--label="):
            opts.append(f"label={tok.split('=', 1)[1]}")
            idx += 1
        elif tok.startswith("-l") and len(tok) > 2:
            opts.append(f"label={tok[2:]}")
            idx += 1
        else:
            idx += 1
    return opts


def validate_upload_segment(
    seg: ScannedShellSegment,
    kind: UploadSegmentKind,
    cwd_tainted: bool,
    actor_policy: ActorPolicy,
) -> Optional[str]:
    """Validates one upload segment's flags, refspecs, push options, & taint."""
    for tok in seg.arg_tokens:
        if token_is_dynamic(tok):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Dynamic argument "
                    f"{tok.raw_text!r} in {kind.value!r} upload is prohibited.")

    if kind == UploadSegmentKind.GIT_PUSH:
        assert seg.parsed_git is not None
        pg = seg.parsed_git
        if pg.has_prohibited_push_mode:
            msg = (pg.prohibited_push_reasons[0] if pg.prohibited_push_reasons
                   else "Prohibited 'git push' mode or refspec.")
            return f"{PRE_UPLOAD_GATE_PREFIX}: {msg}"
        for spec in pg.refspecs:
            if spec.is_prohibited:
                return (f"{PRE_UPLOAD_GATE_PREFIX}: Prohibited push refspec "
                        f"{spec.raw!r}.")
        dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(pg, actor_policy)
        if not dec.allowed:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {dec.reasons[0]}"
        if cwd_tainted and not git_segment_has_explicit_abs_repo(seg):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify relative or "
                    "implicit 'git push' target after a tainted directory "
                    "change.")
        return None

    if kind == UploadSegmentKind.REPO_UPLOAD:
        assert seg.parsed_repo is not None
        pr = seg.parsed_repo
        dec = DEFAULT_PUSH_OPTION_POLICY.evaluate_invocation(pr, actor_policy)
        if not dec.allowed:
            return f"{PRE_UPLOAD_GATE_PREFIX}: {dec.reasons[0]}"
        has_abs_proj = bool(pr.projects) and all(
            is_absolute_path_literal(p) for p in pr.projects)
        if cwd_tainted and not has_abs_proj:
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify relative or "
                    "implicit 'repo upload' target after a tainted directory "
                    "change.")
        return None

    rem, _ = strip_emu_cli_globals(seg.argv[1:])
    if kind in (UploadSegmentKind.EMU_GERRIT_UPLOAD,
                UploadSegmentKind.EMU_FLAKINESS_UPLOAD,
                UploadSegmentKind.EMU_TIDY_UPLOAD):
        extra_opts = _extract_emu_push_options(rem)
        if extra_opts:
            dec = DEFAULT_PUSH_OPTION_POLICY.evaluate(
                extra_opts, can_mutate_remote=actor_policy.can_mutate_remote)
            if not dec.allowed:
                return f"{PRE_UPLOAD_GATE_PREFIX}: {dec.reasons[0]}"
        repo_arg = extract_emu_repo_arg(rem)
        if cwd_tainted and not (repo_arg and
                                is_absolute_path_literal(repo_arg)):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify implicit "
                    "upload target after a tainted directory change.")
        return None

    if cwd_tainted:
        return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify 'mise' upload "
                "target after a tainted directory change.")
    return None


def check_commit_segment_security(
    command: str,
    *,
    block_prefix: str,
    initial_cwd: str,
    actor_policy: Optional[ActorPolicy] = None,
    segments: Optional[Sequence[ScannedShellSegment]] = None,
    cwd_states: Optional[Sequence[tuple[str, bool]]] = None,
) -> Optional[tuple[bool, str]]:
    """Checks taint, unsafe config, dynamic flags, and role-email spoofing."""
    if segments is not None:
        segs = tuple(segments)
        cond_indices: frozenset[int] | None = None
    else:
        scan = scan_normalized_shell_segments(command, initial_cwd=initial_cwd)
        segs = scan.segments
        cond_indices = (scan.scope_map.conditional_cmd_indices
                        if scan.scope_map is not None else None)
    policy = actor_policy if actor_policy is not None else resolve_actor_policy(
    )
    states = (cwd_states if cwd_states is not None else track_windows_cd_shadow(
        segs, initial_cwd, cond_indices, allow_amp_separator=False))
    for idx, seg in enumerate(segs):
        if seg.parsed_git is None:
            continue
        pg = seg.parsed_git
        dyn_err = check_git_global_dynamic_tokens(seg)
        if dyn_err is not None:
            return (False, f"{block_prefix}: {dyn_err}")
        if pg.subcommand.lower() != "commit" or is_static_git_help(seg):
            continue
        if seg.env_is_tainted:
            return (False,
                    f"{block_prefix}: Tainted security environment variable "
                    "state on 'git commit'.")
        if pg.has_unsafe_config_override:
            msg = (pg.unsafe_config_reasons[0] if pg.unsafe_config_reasons else
                   "Unsafe git config override on 'git commit'.")
            return (False, f"{block_prefix}: {msg}")
        role_err = check_git_role_email_override(seg, policy)
        if role_err is not None:
            return (False, f"{block_prefix}: {role_err}")
        _, is_tainted = states[idx]
        if is_tainted and not git_segment_has_explicit_abs_repo(seg):
            return (False,
                    f"{block_prefix}: Cannot verify relative or implicit "
                    "'git commit' repo path after a tainted directory change.")
    return None
