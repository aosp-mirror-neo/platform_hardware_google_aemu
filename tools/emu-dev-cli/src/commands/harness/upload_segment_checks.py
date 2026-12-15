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

from commands.harness.gerrit_cli_tables import (
    EMU_CLI_EXES,
    GERRIT_CLI_EXES,
)
from commands.harness.git_global_scan import (
    scan_git_global_tokens,
    token_has_unquoted_attached_tilde,
)
from commands.harness.upload_command_paths import (
    extract_emu_push_options,
    extract_emu_repo_arg as extract_emu_repo_arg,
)
from commands.harness.upload_segment_paths import (
    git_segment_abs_repo_flags as git_segment_abs_repo_flags,
    git_segment_has_explicit_abs_repo as git_segment_has_explicit_abs_repo,
    has_non_canonical_git_env as has_non_canonical_git_env,
    has_wrapper_chdir as has_wrapper_chdir,
    repo_invocation_has_explicit_abs_projects as repo_invocation_has_explicit_abs_projects,
    track_windows_cd_shadow as track_windows_cd_shadow,
)
from commands.harness.upload_sibling_policy import (
    UploadSegmentKind,
    contains_actor_policy_flag,
    is_absolute_path_literal,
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
    IMPLICIT_ZERO_REFSPEC_REASON_PREFIX,
    ParsedGitInvocation,
    REPO_EARLY_EXIT_GLOBALS,
    REPO_VALUE_GLOBALS,
)
from core.shell_segments import (
    ScannedShellSegment,
    scan_normalized_shell_segments,
)

PRE_UPLOAD_GATE_PREFIX: Final[str] = (
    "Blocked by AEMU Harness Pre-Upload Review-Swarm Gate")
_EMU_ATTACHED_TILDE_PREFIXES: Final[tuple[str, ...]] = (
    "-C",
    "-D",
    "--chdir=",
    "--repo=",
    "--repo-dir=",
)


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
    exe_base = normalize_exe_base(seg.executable)
    actor_tokens = (
        seg.arg_tokens if exe_base in (EMU_CLI_EXES | GERRIT_CLI_EXES) else None
    )
    if contains_actor_policy_flag(seg.argv[1:], actor_tokens):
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


def is_only_implicit_zero_refspec(pg: ParsedGitInvocation) -> bool:
    """True when `pg`'s sole prohibited reason is a 0-refspec push."""
    return (pg.subcommand.lower() == "push" and len(pg.positional_args) < 2 and
            not pg.refspecs and not pg.is_prohibited_remote_plumbing and
            not pg.has_unsafe_config_override and
            bool(pg.prohibited_push_reasons) and all(
                r.startswith(IMPLICIT_ZERO_REFSPEC_REASON_PREFIX)
                for r in pg.prohibited_push_reasons))


def validate_upload_segment(
    seg: ScannedShellSegment,
    kind: UploadSegmentKind,
    cwd_tainted: bool,
    actor_policy: ActorPolicy,
    *,
    allow_implicit_zero_refspec: bool = False,
) -> Optional[str]:
    """Validates one upload segment's flags, refspecs, push options, & taint."""
    for tok in seg.arg_tokens:
        if token_is_dynamic(tok):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Dynamic argument "
                    f"{tok.raw_text!r} in {kind.value!r} upload is prohibited.")

    if kind == UploadSegmentKind.GIT_PUSH:
        assert seg.parsed_git is not None
        pg = seg.parsed_git
        defer_zero = (allow_implicit_zero_refspec and
                      is_only_implicit_zero_refspec(pg))
        if pg.has_prohibited_push_mode and not defer_zero:
            msg = (pg.prohibited_push_reasons[0] if pg.prohibited_push_reasons
                   else "Prohibited 'git push' mode or refspec.")
            return f"{PRE_UPLOAD_GATE_PREFIX}: {msg}"
        for spec in pg.refspecs:
            if spec.is_prohibited:
                return (f"{PRE_UPLOAD_GATE_PREFIX}: Prohibited push refspec "
                        f"{spec.raw!r}.")
        pol_eval = DEFAULT_PUSH_OPTION_POLICY
        dec = (pol_eval.evaluate(
            pg.push_options, can_mutate_remote=actor_policy.can_mutate_remote)
               if defer_zero else pol_eval.evaluate_invocation(
                   pg, actor_policy))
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
        if cwd_tainted and not repo_invocation_has_explicit_abs_projects(pr):
            return (f"{PRE_UPLOAD_GATE_PREFIX}: Cannot verify relative or "
                    "implicit 'repo upload' target after a tainted directory "
                    "change.")
        return None

    rem, _ = strip_emu_cli_globals(seg.argv[1:])
    if kind in (UploadSegmentKind.EMU_GERRIT_UPLOAD,
                UploadSegmentKind.EMU_FLAKINESS_UPLOAD,
                UploadSegmentKind.EMU_TIDY_UPLOAD):
        for tok in (seg.tokens or seg.arg_tokens):
            if (token_has_word_expansion(tok) or tok.has_tilde_prefix or
                    token_has_unquoted_attached_tilde(
                        tok, _EMU_ATTACHED_TILDE_PREFIXES)):
                return (f"{PRE_UPLOAD_GATE_PREFIX}: Unquoted shell expansion "
                        f"{tok.raw_text!r} in {kind.value!r} upload is "
                        "prohibited.")
        extra_opts = extract_emu_push_options(rem)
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
