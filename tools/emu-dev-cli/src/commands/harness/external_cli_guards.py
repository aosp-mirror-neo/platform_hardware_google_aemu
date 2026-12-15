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
"""Pure zero-I/O guardrails for `critique`, `gerrilla`, and Chat CLIs."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Final, NamedTuple

from commands.harness.cli_guard_policy import (
    block_or_allow_mutation,
    format_actor_denial,
    is_dynamic_cli_token,
    resolve_cli_subcommand,
)
from commands.harness.external_cli_tables import (
    CHAT_BLOCKED_PERSISTENT_FLAGS,
    CHAT_BOOL_GLOBAL_FLAGS,
    CHAT_GENERIC_VALUE_FLAG_ALIASES,
    CHAT_READONLY_SUBCMDS,
    CHAT_VALUE_GLOBAL_FLAGS,
    CRITIQUE_BOOL_GLOBAL_FLAGS,
    CRITIQUE_READONLY_NS_ONLY_SUBCMDS,
    CRITIQUE_READONLY_SUBCMDS,
    CRITIQUE_VALUE_GLOBAL_FLAGS,
    GCHAT_BIN_EXES,
    GCHAT_SUBCMD_SHORT_VALUE_FLAGS,
    GCHAT_VERIFIED_BOOL_FLAGS,
    GCHAT_VERIFIED_VALUE_FLAGS,
)
from commands.harness.gerrit_cli_tables import CURL_GUARD_PREFIX
from commands.harness.shell_token_policy import (
    HELP_FLAGS,
    is_pure_help_args,
    raw_token_has_expansion,
)
from core.actor_policy import ActorPolicy

__PURE_ZERO_IO__: Final[bool] = True


def _unpack_dynamic_sets(
    dynamic_indices: Collection[int] | None,
    unquoted_dynamic_indices: Collection[int],
) -> tuple[bool, frozenset[int], frozenset[int]]:
    """Returns `(trust_lexer, dyn_set, unq_set)` for CLI guard evaluation."""
    if dynamic_indices is None:
        return (False, frozenset(), frozenset(unquoted_dynamic_indices))
    return (True, frozenset(dynamic_indices), frozenset(unquoted_dynamic_indices))


class _NamespacedCliAction(NamedTuple):
    """Result of resolving a top-level or `readonly <child>` CLI command."""

    action_label: str | None = None
    error: tuple[bool, str] | None = None
    leaf_subcmd: str | None = None


def _resolve_namespaced_cli_action(
    tail: Sequence[str],
    bool_flags: Collection[str],
    value_flags: Collection[str],
    readonly_subcmds: Collection[str],
    *,
    readonly_ns_only_subcmds: Collection[str] = (),
    trust_lexer: bool,
    dyn_set: frozenset[int],
    unq_set: frozenset[int],
    tool_label: str,
) -> _NamespacedCliAction:
    """Resolves a top-level or `readonly <child>` CLI subcommand action.

    Only `readonly` unwraps its child subcommand into `leaf_subcmd`; for other
    namespaces such as `mutate <child>`, `leaf_subcmd` is the namespace token
    (`"mutate"`). Returns `action_label=None` for allowlisted/help/empty calls.
    """
    if not tail or is_pure_help_args(tail):
        return _NamespacedCliAction()
    resolved, err = resolve_cli_subcommand(
        tail,
        bool_flags,
        value_flags,
        dyn_set,
        unq_set,
        offset=0,
        trust_lexer=trust_lexer,
        tool_label=tool_label,
    )
    if err is not None:
        return _NamespacedCliAction(error=err)
    if resolved is None:
        return _NamespacedCliAction()
    sub = resolved.sub_raw.lower()
    if sub == "readonly":
        child, child_err = resolve_cli_subcommand(
            resolved.rem[1:],
            bool_flags,
            value_flags,
            dyn_set,
            unq_set,
            offset=resolved.sub_idx + 1,
            trust_lexer=trust_lexer,
            tool_label=f"{tool_label} readonly",
            strip_options=not resolved.saw_separator,
        )
        if child_err is not None:
            return _NamespacedCliAction(error=child_err)
        if child is None:
            return _NamespacedCliAction()
        c_sub = child.sub_raw.lower()
        if c_sub in readonly_subcmds or c_sub in readonly_ns_only_subcmds:
            return _NamespacedCliAction(leaf_subcmd=c_sub)
        return _NamespacedCliAction(
            action_label=f"readonly {c_sub}", leaf_subcmd=c_sub)
    if sub in readonly_subcmds:
        return _NamespacedCliAction(leaf_subcmd=sub)
    return _NamespacedCliAction(action_label=sub, leaf_subcmd=sub)


def evaluate_critique_command(
    tail: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    dynamic_indices: Collection[int] | None = None,
    unquoted_dynamic_indices: Collection[int] = (),
) -> tuple[bool, str] | None:
    """Allowlists read-only `critique` commands; guards mutations/legacy ops."""
    trust_lexer, dyn_set, unq_set = _unpack_dynamic_sets(
        dynamic_indices, unquoted_dynamic_indices)
    resolved = _resolve_namespaced_cli_action(
        tail,
        CRITIQUE_BOOL_GLOBAL_FLAGS,
        CRITIQUE_VALUE_GLOBAL_FLAGS,
        CRITIQUE_READONLY_SUBCMDS,
        readonly_ns_only_subcmds=CRITIQUE_READONLY_NS_ONLY_SUBCMDS,
        trust_lexer=trust_lexer,
        dyn_set=dyn_set,
        unq_set=unq_set,
        tool_label="critique",
    )
    if resolved.error is not None:
        return resolved.error
    if resolved.action_label is None:
        return None
    return block_or_allow_mutation(
        f"critique {resolved.action_label}", actor_policy, tool_kind="critique")


def evaluate_gerrilla_command(
    tail: Sequence[str],
    actor_policy: ActorPolicy,
) -> tuple[bool, str] | None:
    """Blocks `gerrilla` under non-mutating actor policies."""
    if is_pure_help_args(tail):
        return None
    if not actor_policy.can_mutate_remote:
        return (
            False,
            f"{CURL_GUARD_PREFIX}: 'gerrilla' is blocked for actor "
            f"{actor_policy.actor_kind.value!r} "
            "(remote Gerrit mutations via gerrilla are disabled).",
        )
    return (True, "Allowed autonomous 'gerrilla' invocation.")


def _chat_blocked_flag_msg(exe: str, flag: str) -> str:
    """Formats the denial message for a blocked impersonation flag."""
    return (f"{CURL_GUARD_PREFIX}: '{exe}' flag {flag!r} is "
            "prohibited (user impersonation).")


def _chat_dynamic_arg_msg(exe: str, tok: str, *, unquoted: bool = False) -> str:
    """Formats the denial message for a dynamic/unquoted `gchat` argument."""
    kind = "Unquoted dynamic argument" if unquoted else "Dynamic argument"
    return (f"{CURL_GUARD_PREFIX}: {kind} {tok!r} in '{exe}' is prohibited "
            "(may pass '--target_user').")


def _blocked_persistent_flag_error(exe: str, tok: str) -> str | None:
    """Returns a denial message if `tok`'s flag name is a blocked persistent flag.

    Quote-stripping and lowercasing are widened strictly here for the
    fail-closed blocklist; exact allowlist lookups stay unstripped and
    case-sensitive so quoted lookalikes (`'"--query"'`, `--TEXT`) never skip.
    """
    norm_name = tok.split("=", 1)[0].strip("\"'").lower()
    if norm_name in CHAT_BLOCKED_PERSISTENT_FLAGS:
        return _chat_blocked_flag_msg(exe, norm_name)
    return None


def _chat_flag_sets(
    exe: str,
    leaf_subcmd: str | None,
) -> tuple[bool, frozenset[str], frozenset[str]]:
    """Returns `(is_gchat_bin, known_bool_flags, safe_value_flags)` for `exe`."""
    if exe in GCHAT_BIN_EXES:
        short_flags = (
            GCHAT_SUBCMD_SHORT_VALUE_FLAGS.get(leaf_subcmd, frozenset())
            if leaf_subcmd else frozenset())
        safe_vals = (
            GCHAT_VERIFIED_VALUE_FLAGS | short_flags
            if short_flags else GCHAT_VERIFIED_VALUE_FLAGS)
        return (True, GCHAT_VERIFIED_BOOL_FLAGS, safe_vals)
    return (
        False,
        CHAT_BOOL_GLOBAL_FLAGS,
        CHAT_VALUE_GLOBAL_FLAGS | CHAT_GENERIC_VALUE_FLAG_ALIASES,
    )


def _looks_like_option_token(tok: str) -> bool:
    """True for option-like tokens (`--`, `-x`, `--flag`, dynamic `--$F=v`).

    Excludes bare stdin marker `"-"`, static `key=val` forms without expansion
    in their left-hand side (which never shift arity across two argv words),
    and ASCII negative numeric/relative-time literals (`-1`, `-24h`). Strips
    surrounding quotes first so `'"--flag"'` and Unicode digits (`-²`) cannot
    masquerade as benign non-option operands.
    """
    stripped = tok.strip("\"'")
    if not stripped.startswith("-") or stripped == "-":
        return False
    if "=" in stripped:
        lhs = stripped.split("=", 1)[0]
        return raw_token_has_expansion(lhs)
    ch = stripped[1:2]
    return not (ch.isascii() and ch.isdigit())


def _screen_chat_value_operand(
    exe: str,
    nxt: str,
    nxt_idx: int,
    unq_set: Collection[int],
    *,
    trust_lexer: bool,
    is_gchat_bin: bool,
) -> tuple[str | None, bool, bool]:
    """Screens value-flag operand `nxt`; returns `(err, saw_unverified, degrade)`."""
    if nxt_idx in unq_set:
        return (_chat_dynamic_arg_msg(exe, nxt, unquoted=True), False, False)
    if not trust_lexer and raw_token_has_expansion(nxt):
        return (_chat_dynamic_arg_msg(exe, nxt), False, False)
    if is_gchat_bin:
        return (None, False, False)
    # Non-`gchat` binaries have unverified flag arity: screen every skipped
    # operand, disable `--` early exit, and degrade parity if option-like.
    nxt_err = _blocked_persistent_flag_error(exe, nxt)
    if nxt_err is not None:
        return (nxt_err, True, False)
    return (None, True, _looks_like_option_token(nxt))


def _find_blocked_chat_flag(
    exe: str,
    tail: Sequence[str],
    dyn_set: Collection[int],
    unq_set: Collection[int],
    *,
    trust_lexer: bool,
    leaf_subcmd: str | None = None,
) -> str | None:
    """Rejects post-subcommand `--target_user` and dynamic flag smuggling.

    Cobra `PersistentFlags()` apply anywhere before `--`, so inspecting every
    token fails closed on literal `--target_user` / `--target-user`, unquoted
    word-splitting variables (`$FLAG`), bare double-quoted dynamic tokens
    (`"$FLAG"`), and unlexed raw dynamic tokens (`trust_lexer=False`). When
    lexed (`trust_lexer=True`), separated double-quoted operands of exact,
    case-sensitive verified Go `gchat` value flags (and subcommand-scoped
    `VarP` short flags for `GCHAT_BIN_EXES`) plus scalar double-quoted
    `--<non-blocked>=<val>` / `-<x>=<val>` forms remain permitted. For
    unverified non-`gchat` binaries, any global bool or value flag sets
    `saw_unverified_flag` so later `--` stops terminating the scan (and once
    crossed, flips `saw_unknown_flag = True`), every skipped value-flag operand
    is screened against blocked flags, and option-like operands degrade parity
    to untrusted (`saw_unknown_flag = True`). After any unrecognized non-`=`
    flag (`saw_unknown_flag`), `--` stops terminating the scan and `tail[i + 1]`
    is never skipped.
    """
    is_gchat_bin, known_bool_flags, safe_value_flags = _chat_flag_sets(
        exe, leaf_subcmd)
    saw_unknown_flag = False
    saw_unverified_flag = False
    n = len(tail)
    i = 0
    while i < n:
        tok = tail[i]
        if i in unq_set:
            return _chat_dynamic_arg_msg(exe, tok, unquoted=True)
        if tok == "--" and i not in dyn_set:
            if not saw_unknown_flag and not saw_unverified_flag:
                break
            saw_unknown_flag = True
            i += 1
            continue
        err = _blocked_persistent_flag_error(exe, tok)
        if err is not None:
            return err
        if "=" in tok:
            name = tok.split("=", 1)[0]
            bad_raw = not trust_lexer and raw_token_has_expansion(tok)
            bad_lhs = i in dyn_set and (not name.startswith("-") or
                                        raw_token_has_expansion(name))
            if bad_raw or bad_lhs:
                return _chat_dynamic_arg_msg(exe, tok)
            i += 1
            continue
        if is_dynamic_cli_token(tok, i in dyn_set, trust_lexer=trust_lexer):
            return _chat_dynamic_arg_msg(exe, tok)
        if not saw_unknown_flag and tok in safe_value_flags and i + 1 < n:
            op_err, unv, degrade = _screen_chat_value_operand(
                exe, tail[i + 1], i + 1, unq_set,
                trust_lexer=trust_lexer, is_gchat_bin=is_gchat_bin)
            if op_err is not None:
                return op_err
            saw_unverified_flag = saw_unverified_flag or unv
            saw_unknown_flag = saw_unknown_flag or degrade
            i += 1 if degrade else 2
            continue
        if tok in known_bool_flags and not is_gchat_bin:
            saw_unverified_flag = True
        elif (tok.startswith("-") and tok != "-" and
              tok not in known_bool_flags and tok not in HELP_FLAGS):
            saw_unknown_flag = True
        i += 1
    return None


def evaluate_chat_cli_command(
    exe: str,
    tail: Sequence[str],
    actor_policy: ActorPolicy,
    *,
    dynamic_indices: Collection[int] | None = None,
    unquoted_dynamic_indices: Collection[int] = (),
) -> tuple[bool, str] | None:
    """Allowlists read-only Chat CLI commands; guards mutations and `--target_user`.

    Precondition: `exe` is pre-normalized via `normalize_exe_base` (e.g.
    `"gchat"`, `"gemini-agents-gchat"`, `"chat-cli"`). Blocks user impersonation
    (`--target_user` / `--target-user`) and dynamic flag smuggling across BOTH
    read-only and autonomous mutating invocations.
    """
    trust_lexer, dyn_set, unq_set = _unpack_dynamic_sets(
        dynamic_indices, unquoted_dynamic_indices)
    resolved = _resolve_namespaced_cli_action(
        tail,
        CHAT_BOOL_GLOBAL_FLAGS,
        CHAT_VALUE_GLOBAL_FLAGS,
        CHAT_READONLY_SUBCMDS,
        trust_lexer=trust_lexer,
        dyn_set=dyn_set,
        unq_set=unq_set,
        tool_label=exe,
    )
    if resolved.error is not None:
        return resolved.error
    # Reject `--target_user` / `--target-user` impersonation across BOTH
    # read-only AND autonomous mutating `gchat` invocations.
    flag_denial = _find_blocked_chat_flag(
        exe,
        tail,
        dyn_set,
        unq_set,
        trust_lexer=trust_lexer,
        leaf_subcmd=resolved.leaf_subcmd,
    )
    if flag_denial is not None:
        return (False, flag_denial)
    if resolved.action_label is None:
        return None
    if not actor_policy.can_mutate_remote:
        return (
            False,
            format_actor_denial(
                f"{exe} {resolved.action_label}",
                actor_policy,
                tool_kind="chat",
            ),
        )
    return (True, f"Allowed autonomous Chat CLI '{exe}'.")


__all__ = [
    "evaluate_chat_cli_command",
    "evaluate_critique_command",
    "evaluate_gerrilla_command",
]
