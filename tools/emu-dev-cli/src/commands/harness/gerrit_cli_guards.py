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
"""Pure zero-I/O CLI subcommand guardrails for `gerrit` invocations."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Final

from commands.harness.cli_guard_policy import (
    block_or_allow_mutation,
    format_actor_denial,
    is_dynamic_cli_token,
    resolve_cli_subcommand,
    scan_flag_slice,
    shift_indices,
)
from commands.harness.gerrit_cli_tables import (
    COMMENTS_MUTATING_ACTIONS,
    CURL_GUARD_PREFIX,
    FLAG_GATED_GROUP_SUBCMDS,
    GERRIT_BOOL_GLOBAL_FLAGS,
    GERRIT_INTERACTIVE_REVIEW_SUBCMDS,
    GERRIT_READONLY_SUBCMDS,
    GERRIT_VALUE_GLOBAL_FLAGS,
    GROUPED_GERRIT_SUBCMDS,
    SIMPLE_GROUP_READONLY_ACTIONS,
    get_group_value_flags,
)
from commands.harness.publish_rewrite_offset import (
    find_gerrit_publish_insert_offset,
)
from commands.harness.shell_token_policy import (
    is_pure_help_args,
    matches_long_flag_prefix,
)
from core.actor_policy import ActorPolicy
from core.shell_lexer import ShellToken
from core.shell_segments import ScannedShellSegment

__PURE_ZERO_IO__: Final[bool] = True

_UNSAFE_NOTIFY_MSG: Final[str] = (
    f"{CURL_GUARD_PREFIX}: 'gerrit vote' and 'gerrit messages post' "
    "do not support '--notify=OWNER' and trigger GMR Result: 6 "
    "email rejections (b/567559614). Use 'emu-dev-cli gerrit "
    "reply' or 'gob-curl' with '\"notify\": \"OWNER\"' instead."
)


def _scan_attention_flags(flags: Sequence[str]) -> tuple[bool, bool]:
    """Computes `(has_list, has_mut)` with last-flag-wins on `--list`."""
    has_list = False
    has_mut = False
    for tok in flags:
        name, sep, val = tok.partition("=")
        if name in ("--add", "--remove"):
            has_mut = True
        elif name == "--list":
            has_list = not sep or val.lower() in ("true", "t", "1")
    return (has_list, has_mut)


def _is_ping_flag(tok_name: str) -> bool:
    """Matches `--ping` and any `--ping-*` prefix (`--ping-r` abbrev)."""
    return tok_name == "--ping" or tok_name.startswith("--ping-")


def _is_presubmit_flag(tok_name: str) -> bool:
    """Matches `--presubmit` and unambiguous `argparse` prefixes (`--pr*`)."""
    return matches_long_flag_prefix(tok_name, "--presubmit", "--pr")


def _evaluate_gerrit_comments(
    command: str,
    seg: ScannedShellSegment,
    action: str,
    flag_operands: Sequence[tuple[str, str | None]],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    is_emu_cli: bool,
    saw_parent_separator: bool = False,
) -> tuple[bool, str] | None:
    """Evaluates `gerrit comments` / `emu-dev-cli gerrit comments [cl]`."""
    if action == "publish":
        if not actor_policy.can_review_gerrit:
            return (
                False,
                format_actor_denial("gerrit comments publish", actor_policy),
            )
        if saw_parent_separator:
            return (
                False,
                f"{CURL_GUARD_PREFIX}: 'gerrit comments publish' cannot "
                "verify '--notify=OWNER' past a leading '--' separator "
                "(b/567559614).",
            )
        notify_vals = [
            val if val is not None else ""
            for name, val in flag_operands
            if name == "--notify"
        ]
        if notify_vals:
            if all(v.upper() == "OWNER" for v in notify_vals):
                return (
                    True,
                    "Verified '--notify=OWNER' on gerrit comments publish",
                )
            return (
                False,
                f"{CURL_GUARD_PREFIX}: 'gerrit comments publish' must use "
                f"'--notify=OWNER', got {notify_vals!r} (b/567559614).",
            )
        if (allow_missing_notify_rewrite and
                find_gerrit_publish_insert_offset(command, seg) is not None):
            return (
                True,
                "Deferred '--notify=OWNER' injection for gerrit comments "
                "publish.",
            )
        return (
            False,
            f"{CURL_GUARD_PREFIX}: 'gerrit comments publish' must include "
            "'--notify=OWNER' so bot service accounts do not cause GMR email "
            "rejections (b/567559614).",
        )
    if action in ("", "list", "get"):
        return None
    if action in COMMENTS_MUTATING_ACTIONS:
        return block_or_allow_mutation(
            f"gerrit comments {action}",
            actor_policy,
            allow_interactive_review=True,
        )
    # `emu-dev-cli gerrit comments [cl]` only fetches comment threads;
    # `pos[0]` is a CL ref unless it matches a known Go `gerrit` action.
    if is_emu_cli:
        return None
    return block_or_allow_mutation(f"gerrit comments {action}", actor_policy)


def _evaluate_gerrit_attention(
    action: str,
    flags: Sequence[str],
    actor_policy: ActorPolicy,
) -> tuple[bool, str] | None:
    """Evaluates `gerrit attention` with flag-aware `--list` / `--add` / `--remove`."""
    has_list, has_mut = _scan_attention_flags(flags)
    if not has_mut and (action == "list" or (action == "" and has_list)):
        return None
    label = f"gerrit attention {action}" if action else "gerrit attention"
    is_known = action in ("", "add", "remove") or (
        action == "list" and has_mut)
    return block_or_allow_mutation(
        label, actor_policy, allow_interactive_review=is_known)


def _evaluate_gerrit_reviewers(
    action: str,
    flags: Sequence[str],
    actor_policy: ActorPolicy,
) -> tuple[bool, str] | None:
    """Evaluates `gerrit reviewers` (`list`/`suggest` readonly unless `--ready`)."""
    has_ready = any(tok.split("=", 1)[0] == "--ready" for tok in flags)
    if action in ("", "list", "suggest") and not has_ready:
        return None
    label = (
        f"gerrit reviewers {action}" if action else "gerrit reviewers --ready")
    is_known = action in ("", "add", "list", "remove", "suggest")
    return block_or_allow_mutation(
        label, actor_policy, allow_interactive_review=is_known)


def _evaluate_gerrit_stack(
    action: str,
    flags: Sequence[str],
    actor_policy: ActorPolicy,
) -> tuple[bool, str] | None:
    """Evaluates `emu-dev-cli gerrit stack <action>` subcommands."""
    if action == "watch":
        names = [tok.split("=", 1)[0] for tok in flags]
        if any(_is_ping_flag(n) for n in names):
            return block_or_allow_mutation(
                "gerrit stack watch --ping / --ping-reviewers", actor_policy)
        has_presubmit = any(_is_presubmit_flag(n) for n in names)
        has_no_rebase = any(tok == "--no-rebase" for tok in flags)
        if has_no_rebase and not has_presubmit:
            return None
        return block_or_allow_mutation(
            "gerrit stack watch", actor_policy, allow_interactive_review=True)
    if action in ("", "list", "pre-upload", "status"):
        return None
    return block_or_allow_mutation(
        f"gerrit stack {action}",
        actor_policy,
        allow_interactive_review=(action == "sync"),
    )


def _scan_grouped_subcmd_args(
    sub: str,
    tail: Sequence[str],
    dyn_set: frozenset[int],
    unq_set: frozenset[int],
    *,
    trust_lexer: bool,
    shell_tokens: Sequence[ShellToken] | None,
) -> tuple[str, tuple[str, ...], tuple[tuple[str, str | None], ...], bool,
           str | None]:
    """Two-phase flag scanner returning `(action, flags, ops, saw_sep, err)`."""
    phase1 = scan_flag_slice(
        tail, get_group_value_flags(sub), stop_at_first_pos=True,
        dyn_set=dyn_set, unq_set=unq_set, trust_lexer=trust_lexer,
        cmd_label=f"gerrit {sub}", shell_tokens=shell_tokens)
    if phase1.error is not None:
        return ("", (), (), False, phase1.error)
    first_pos = phase1.first_positional
    if first_pos is None:
        return ("", phase1.flags, phase1.flag_operands,
                bool(phase1.pos_after_sep), None)
    action_idx, action_raw = first_pos
    if is_dynamic_cli_token(action_raw, action_idx in dyn_set,
                            trust_lexer=trust_lexer):
        return ("", (), (), False,
                f"{CURL_GUARD_PREFIX}: Dynamic action {action_raw!r} in "
                f"'gerrit {sub}' is prohibited.")
    action = action_raw.lower()
    # Always run phase 2 even if `--` preceded `action_idx`: in Python
    # `argparse`, `--` ends options only on the parent parser.
    phase2 = scan_flag_slice(
        tail, get_group_value_flags(sub, action=action),
        start=action_idx + 1, dyn_set=dyn_set, unq_set=unq_set,
        trust_lexer=trust_lexer,
        cmd_label=f"gerrit {sub} {action}" if action else f"gerrit {sub}",
        shell_tokens=shell_tokens)
    if phase2.error is not None:
        return ("", (), (), False, phase2.error)
    if sub in FLAG_GATED_GROUP_SUBCMDS:
        bad = next((raw for i, raw in phase2.pos_before_sep
                    if is_dynamic_cli_token(raw, i in dyn_set,
                                            trust_lexer=trust_lexer)), None)
        if bad is not None:
            return ("", (), (), False,
                    f"{CURL_GUARD_PREFIX}: Dynamic argument {bad!r} in "
                    f"'gerrit {sub}' is prohibited.")
    return (action, phase1.flags + phase2.flags,
            phase1.flag_operands + phase2.flag_operands,
            bool(phase1.pos_after_sep), None)


def _evaluate_gerrit_grouped_subcmd(
    command: str,
    seg: ScannedShellSegment,
    sub: str,
    tail: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    dyn_set: frozenset[int] = frozenset(),
    unq_set: frozenset[int] = frozenset(),
    trust_lexer: bool = False,
    is_emu_cli: bool = False,
    shell_tokens: Sequence[ShellToken] | None = None,
    saw_parent_separator: bool = False,
) -> tuple[bool, str] | None:
    """Two-phase parser/evaluator for grouped `gerrit` subcommands."""
    action, all_flags, all_operands, phase1_sep, err = (
        _scan_grouped_subcmd_args(
            sub, tail, dyn_set, unq_set, trust_lexer=trust_lexer,
            shell_tokens=shell_tokens))
    if err is not None:
        return (False, err)
    if sub == "messages":
        if action in ("", "list"):
            return None
        if action == "post":
            return (False, _UNSAFE_NOTIFY_MSG)
        return block_or_allow_mutation(f"gerrit messages {action}", actor_policy)
    if sub == "comments":
        return _evaluate_gerrit_comments(
            command, seg, action, all_operands, actor_policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
            is_emu_cli=is_emu_cli,
            saw_parent_separator=(saw_parent_separator or phase1_sep))
    if sub == "attention":
        return _evaluate_gerrit_attention(action, all_flags, actor_policy)
    if sub in SIMPLE_GROUP_READONLY_ACTIONS:
        if action in SIMPLE_GROUP_READONLY_ACTIONS[sub]:
            return None
        label = f"gerrit {sub} {action}" if action else f"gerrit {sub}"
        return block_or_allow_mutation(label, actor_policy)
    if sub == "reviewers":
        return _evaluate_gerrit_reviewers(action, all_flags, actor_policy)
    if sub == "stack":
        return _evaluate_gerrit_stack(action, all_flags, actor_policy)
    label = f"gerrit {sub} {action}" if action else f"gerrit {sub}"
    return block_or_allow_mutation(label, actor_policy)


def evaluate_gerrit_subcommand(
    command: str,
    seg: ScannedShellSegment,
    sub_args: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    allow_missing_notify_rewrite: bool,
    dynamic_indices: Collection[int] | None = None,
    unquoted_dynamic_indices: Collection[int] = (),
    is_emu_cli: bool = False,
    arg_tokens: Sequence[ShellToken] | None = None,
    saw_parent_separator: bool = False,
) -> tuple[bool, str] | None:
    """Evaluates normalized `gerrit <subcmd> ...` CLI arguments.

    Args:
        command: Full raw shell command line (used for offset rewrite checks).
        seg: Parsed `ScannedShellSegment` covering the `gerrit` invocation.
        sub_args: Argument vector immediately following `gerrit` / `cr`.
        actor_policy: Resolved `ActorPolicy` controlling allowed mutation tier.
        allow_missing_notify_rewrite: When True, `comments publish` without
            `--notify=OWNER` may pass if `command_rewrite` can safely inject it.
        dynamic_indices: 0-based indices into `sub_args` containing shell
            expansions, unquoted globs, or brace expansions. When provided (not
            `None`), static tokens are trusted by the lexer and literal quotes/
            apostrophes (e.g. `"o'brien@google.com"`) are not rejected.
        unquoted_dynamic_indices: 0-based indices into `sub_args` whose
            expansion can trigger IFS word-splitting, globbing, or multi-word
            array expansion (`"$@"`, `"${arr[@]}"`, `"${!ref}"`).
        is_emu_cli: True strictly for `emu-dev-cli gerrit|cr ...` invocations.
            Allows non-mutating positional CL references on `comments [cl]`,
            while standalone Go `gerrit comments <unknown>` remains fail-closed.
        arg_tokens: Unshifted `ShellToken` sequence aligned 1:1 with `sub_args`
            when available. When provided, `scan_flag_slice` inspects dynamic
            short-value clusters (`-m"$EMPTY"`) for empty-capable suffixes;
            when `None` alongside `dynamic_indices`, dynamic short-value
            clusters fail closed automatically.
        saw_parent_separator: True if a parent parser (`emu-dev-cli -- gerrit`)
            already consumed a literal `--` option terminator. When True,
            `comments publish` fails closed instead of accepting `--notify=OWNER`
            past the separator.

    Returns:
        `None` for verified read-only invocations, `(True, reason)` for allowed
        guarded mutations, or `(False, reason)` when blocked fail-closed.
    """
    if not sub_args or is_pure_help_args(sub_args):
        return None
    trust_lexer = dynamic_indices is not None
    dyn_set = (frozenset(dynamic_indices)
               if dynamic_indices is not None else frozenset())
    unq_set = frozenset(unquoted_dynamic_indices)
    resolved, err = resolve_cli_subcommand(
        sub_args,
        GERRIT_BOOL_GLOBAL_FLAGS,
        GERRIT_VALUE_GLOBAL_FLAGS,
        dyn_set,
        unq_set,
        offset=0,
        trust_lexer=trust_lexer,
        tool_label="gerrit",
    )
    if err is not None:
        return err
    if resolved is None:
        return None
    sub_raw, sub_idx, rem = resolved.sub_raw, resolved.sub_idx, resolved.rem
    sub = sub_raw.lower()
    if sub == "vote":
        return (False, _UNSAFE_NOTIFY_MSG)
    if sub in GROUPED_GERRIT_SUBCMDS:
        group_tokens = (
            arg_tokens[sub_idx + 1:] if arg_tokens is not None else None)
        return _evaluate_gerrit_grouped_subcmd(
            command,
            seg,
            sub,
            rem[1:],
            actor_policy,
            allow_missing_notify_rewrite=allow_missing_notify_rewrite,
            dyn_set=shift_indices(dyn_set, sub_idx + 1),
            unq_set=shift_indices(unq_set, sub_idx + 1),
            trust_lexer=trust_lexer,
            is_emu_cli=is_emu_cli,
            shell_tokens=group_tokens,
            saw_parent_separator=(
                saw_parent_separator or resolved.saw_separator),
        )
    if sub in GERRIT_READONLY_SUBCMDS:
        return None
    return block_or_allow_mutation(
        f"gerrit {sub}",
        actor_policy,
        enforce_check_sub=sub,
        allow_interactive_review=(sub in GERRIT_INTERACTIVE_REVIEW_SUBCMDS),
    )


__all__ = ["evaluate_gerrit_subcommand"]
