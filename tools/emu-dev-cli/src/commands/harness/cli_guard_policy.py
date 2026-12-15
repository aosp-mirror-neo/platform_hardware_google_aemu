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
"""Shared pure zero-I/O policy helpers for CLI mutation guardrails."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final, Literal, NamedTuple

from commands.harness.gerrit_cli_tables import (
    CURL_GUARD_PREFIX,
    GERRIT_ENFORCE_BLOCKED_SUBCMDS,
)
from commands.harness.shell_token_policy import (
    HELP_FLAGS,
    is_pure_help_args,
    is_short_bool_cluster,
    raw_token_has_expansion,
    token_suffix_may_be_empty,
)
from core.actor_policy import ActorPolicy, StateGateMode
from core.shell_lexer import ShellToken
from core.shell_wrappers import short_chars_from_flags

__PURE_ZERO_IO__: Final[bool] = True

ToolKind = Literal["gerrit", "critique", "chat"]


def is_dynamic_cli_token(
    tok: str,
    is_dyn: bool,
    *,
    trust_lexer: bool = False,
) -> bool:
    """True if a CLI token carries unverified expansion, glob, brace, or quotes.

    When `trust_lexer=True`, the caller has already classified tokens via the
    shell lexer (`token_has_word_expansion`), so static unquoted literals such
    as `"o'brien@google.com"` are accepted without raw-character sniffing.
    """
    if is_dyn:
        return True
    if trust_lexer:
        return False
    return raw_token_has_expansion(tok)


def shift_indices(indices: Collection[int], offset: int) -> frozenset[int]:
    """Shifts `indices >= offset` left by `offset` (`0`-based slice frame)."""
    return frozenset(i - offset for i in indices if i >= offset)


def find_unquoted_in_prefix(
    args: Sequence[str],
    count: int,
    unq_set: Collection[int],
    *,
    offset: int = 0,
    check_raw_tokens: bool = False,
) -> str | None:
    """Returns the first token in `args[:count]` flagged as dynamic/unquoted."""
    for i in range(count):
        tok = args[i]
        if (offset + i) in unq_set:
            return tok
        if check_raw_tokens:
            # Direct Python callers lacking lexer metadata: check option values.
            val = tok.split("=", 1)[1] if "=" in tok else tok
            if raw_token_has_expansion(val):
                return tok
    return None


def _strip_leading_flags(
    args: Sequence[str],
    bool_flags: Collection[str],
    value_flags: Collection[str],
    *,
    tool_label: str,
) -> tuple[tuple[str, ...], str | None]:
    """Strips allowlisted leading global flags before a subcommand; fails closed.

    Accepts `pflag`/Cobra `--bool=true`/`=false` assignments on `bool_flags`,
    clustered single-dash boolean flags (e.g. `-vv`, `-vq`), and
    `--flag=val` / `--flag val` forms on `value_flags`. Stops before `--`
    so callers decide how to advance across the option terminator.
    """
    idx = 0
    n = len(args)
    short_bool_chars = short_chars_from_flags(bool_flags)
    while idx < n:
        tok = args[idx]
        if tok == "--" or not tok.startswith("-"):
            break
        if tok in HELP_FLAGS:
            return (tuple(args[idx:]), None)
        if "=" in tok:
            flag_name = tok.split("=", 1)[0]
            if flag_name in value_flags or flag_name in bool_flags:
                idx += 1
                continue
            return ((), f"Unrecognized leading {tool_label} flag "
                    f"{flag_name!r}.")
        if tok in bool_flags or (
                short_bool_chars and is_short_bool_cluster(
                    tok, short_bool_chars)):
            idx += 1
            continue
        if tok in value_flags:
            if idx + 1 >= n:
                return ((), f"Missing operand for leading {tool_label} flag "
                        f"{tok!r}.")
            idx += 2
            continue
        return ((), f"Unrecognized leading {tool_label} flag {tok!r}.")
    return (tuple(args[idx:]), None)


class ResolvedSubcommand(NamedTuple):
    """Resolved CLI subcommand token, unshifted index, slice, and `--` flag."""

    sub_raw: str
    sub_idx: int
    rem: tuple[str, ...]
    saw_separator: bool


def resolve_cli_subcommand(
    args: Sequence[str],
    bool_flags: Collection[str],
    value_flags: Collection[str],
    dyn_set: frozenset[int],
    unq_set: frozenset[int],
    *,
    offset: int = 0,
    trust_lexer: bool,
    tool_label: str,
    strip_options: bool = True,
) -> tuple[ResolvedSubcommand | None, tuple[bool, str] | None]:
    """Resolves the next CLI subcommand, optionally stripping leading options.

    When `strip_options=True` (default, before a parent `--`), strips
    allowlisted leading global flags, honors `is_pure_help_args` shortcuts,
    and advances past a literal `--` terminator. When `strip_options=False`
    (already past a parent `--` inside a nested namespace such as
    `critique -- readonly send --help`), skips all flag stripping, `--`
    handling, and help shortcuts, treating `args[0]` directly as the child
    subcommand with `saw_separator=True`.
    """
    if strip_options:
        rem, flag_err = _strip_leading_flags(
            args, bool_flags, value_flags, tool_label=tool_label)
        if flag_err is not None:
            return (None, (False, f"{CURL_GUARD_PREFIX}: {flag_err}"))
        consumed = len(args) - len(rem)
        bad_tok = find_unquoted_in_prefix(
            args, consumed, unq_set, offset=offset,
            check_raw_tokens=(not trust_lexer))
        if bad_tok is not None:
            return (
                None,
                (
                    False,
                    f"{CURL_GUARD_PREFIX}: Unquoted dynamic {tool_label} "
                    f"leading flag operand {bad_tok!r} is prohibited.",
                ),
            )
        if not rem or is_pure_help_args(rem):
            return (None, None)
        sub_idx = offset + consumed
        saw_sep = rem[0] == "--"
        if saw_sep:
            rem = rem[1:]
            sub_idx += 1
            if not rem:
                return (None, None)
    else:
        rem = tuple(args)
        if not rem:
            return (None, None)
        sub_idx = offset
        saw_sep = True
    sub_raw = rem[0]
    if sub_raw.startswith("-"):
        return (
            None,
            (
                False,
                f"{CURL_GUARD_PREFIX}: Unrecognized leading {tool_label} flag "
                f"{sub_raw!r}.",
            ),
        )
    if is_dynamic_cli_token(sub_raw, sub_idx in dyn_set,
                            trust_lexer=trust_lexer):
        return (
            None,
            (
                False,
                f"{CURL_GUARD_PREFIX}: Dynamic {tool_label} subcommand "
                f"{sub_raw!r} is prohibited.",
            ),
        )
    return (ResolvedSubcommand(sub_raw, sub_idx, rem, saw_sep), None)


def _denial_detail(
    actor_policy: ActorPolicy,
    *,
    tool_kind: ToolKind = "gerrit",
) -> str:
    """Returns a tool-appropriate reason string for blocked CLI actions."""
    if actor_policy.remote_mutation_disabled:
        if tool_kind == "gerrit":
            return ("disabled via AEMU_DISABLE_REMOTE_MUTATION; unset it on a "
                    "verified account to re-enable review commands")
        if tool_kind == "chat":
            return ("disabled via AEMU_DISABLE_REMOTE_MUTATION; use readonly "
                    "subcommands or the Google Chat UI")
        return "disabled via AEMU_DISABLE_REMOTE_MUTATION"
    if actor_policy.can_review_gerrit:
        if tool_kind == "gerrit":
            return ("not in the interactive review allowlist; use Gerrit UI or "
                    "'reply'/'comment'/'resolve'/"
                    "'comments publish --notify=OWNER'")
        if tool_kind == "chat":
            return ("restricted to verified autonomous role-agent sessions; "
                    "use readonly subcommands or the Google Chat UI")
        return ("restricted to verified autonomous role-agent sessions; "
                "use the web UI or readonly subcommands")
    if tool_kind == "chat":
        return ("unverified/ambiguous actor; use readonly subcommands, the "
                "Google Chat UI, or a verified autonomous role-agent session")
    return ("unverified/ambiguous actor; requires a verified human or "
            "role-agent session")


def format_actor_denial(
    label: str,
    actor_policy: ActorPolicy,
    *,
    tool_kind: ToolKind = "gerrit",
) -> str:
    """Formats the standard guardrail denial message for a CLI action."""
    detail = _denial_detail(actor_policy, tool_kind=tool_kind)
    return (f"{CURL_GUARD_PREFIX}: '{label}' is blocked for actor "
            f"{actor_policy.actor_kind.value!r} ({detail}).")


def block_or_allow_mutation(
    label: str,
    actor_policy: ActorPolicy,
    *,
    enforce_check_sub: str = "",
    allow_interactive_review: bool = False,
    tool_kind: ToolKind = "gerrit",
) -> tuple[bool, str]:
    """Applies `ActorPolicy` check to a mutating `gerrit` / `critique` CLI."""
    if actor_policy.can_mutate_remote:
        if (actor_policy.state_gate_mode == StateGateMode.ENFORCE and
                enforce_check_sub in GERRIT_ENFORCE_BLOCKED_SUBCMDS):
            return (
                False,
                f"{CURL_GUARD_PREFIX}: '{label}' is blocked under "
                "ENFORCE state-gate mode.",
            )
        return (True, f"Allowed autonomous '{label}'.")
    if (allow_interactive_review and actor_policy.can_review_gerrit and
            enforce_check_sub not in GERRIT_ENFORCE_BLOCKED_SUBCMDS):
        return (True, f"Allowed interactive review '{label}'.")
    return (False, format_actor_denial(label, actor_policy,
                                       tool_kind=tool_kind))


@dataclass(frozen=True, slots=True)
class ScannedFlagSlice:
    """Result of one single-pass scan over CLI arguments around `--`."""

    flags: tuple[str, ...]
    flag_operands: tuple[tuple[str, str | None], ...]
    pos_before_sep: tuple[tuple[int, str], ...]
    pos_after_sep: tuple[tuple[int, str], ...]
    error: str | None = None

    @property
    def first_positional(self) -> tuple[int, str] | None:
        if self.pos_before_sep:
            return self.pos_before_sep[0]
        if self.pos_after_sep:
            return self.pos_after_sep[0]
        return None


def _scan_error(msg: str) -> ScannedFlagSlice:
    """Builds a fail-closed `ScannedFlagSlice` holding only an error reason."""
    return ScannedFlagSlice((), (), (), (), error=f"{CURL_GUARD_PREFIX}: {msg}")


def _is_unsafe_operand(
    idx: int,
    val: str,
    unq_set: frozenset[int],
    trust_lexer: bool,
) -> bool:
    """True when operand token `val` at `idx` carries unquoted expansion."""
    return idx in unq_set or (not trust_lexer and raw_token_has_expansion(val))


class _ShortValueCluster(NamedTuple):
    """Parsed single-dash short-option cluster containing a value flag."""

    flag: str
    inline_val: str | None
    clean_prefix: bool
    prefix_len: int


def _split_short_value_cluster(
    tok: str,
    value_flags: Collection[str],
) -> _ShortValueCluster | None:
    """Splits a single-dash POSIX/`pflag` cluster hitting a short value flag.

    Returns `_ShortValueCluster(flag, inline_val, clean_prefix, prefix_len)` if
    `tok` is `-...` (not `--...`) and contains a character `c` where `f"-{c}"`
    is in `value_flags`. `clean_prefix` is True iff every character in
    `tok[1:i+1]` is ASCII alphanumeric (rejecting `-{q,q}m`, `-{1..2}m`, `-*m`).
    """
    if tok.startswith("--") or not tok.startswith("-") or len(tok) < 2:
        return None
    for i in range(1, len(tok)):
        short_flag = f"-{tok[i]}"
        if short_flag in value_flags:
            prefix = tok[1:i + 1]
            rest = tok[i + 1:]
            return _ShortValueCluster(
                flag=short_flag,
                inline_val=rest if rest else None,
                clean_prefix=prefix.isascii() and prefix.isalnum(),
                prefix_len=i + 1,
            )
    return None


def _has_dynamic_flag_name(
    tok: str,
    is_dyn: bool,
    cluster: _ShortValueCluster | None,
    *,
    trust_lexer: bool = False,
) -> bool:
    """Returns True if a `-...` flag token has dynamic expansion in its name."""
    if not tok.startswith("-") or tok == "--":
        return False
    if cluster is not None:
        return not cluster.clean_prefix
    if "=" in tok:
        # Always sniff the flag-name prefix (`--$FLAG=...`) regardless of
        # `trust_lexer`: lexer marks the whole token dynamic for `--cl="$CL"`.
        name = tok.split("=", 1)[0]
        return raw_token_has_expansion(name)
    return is_dynamic_cli_token(tok, is_dyn, trust_lexer=trust_lexer)


def _resolve_option_token(
    tok: str,
    idx: int,
    value_flags: Collection[str],
    dyn_set: frozenset[int],
    unq_set: frozenset[int],
    trust_lexer: bool,
    cmd_label: str,
    shell_tokens: Sequence[ShellToken] | None,
) -> tuple[str, str | None, bool, str | None]:
    """Resolves option `tok` to `(opt_name, inline_val, takes_next, error)`."""
    cluster = _split_short_value_cluster(tok, value_flags)
    if _has_dynamic_flag_name(tok, idx in dyn_set, cluster,
                              trust_lexer=trust_lexer):
        return ("", None, False,
                f"Dynamic flag {tok!r} in '{cmd_label}' is prohibited.")
    if cluster is not None:
        val = cluster.inline_val
        if val is None and (idx in dyn_set or idx in unq_set):
            return ("", None, False,
                    f"Dynamic flag {tok!r} in '{cmd_label}' is prohibited.")
        has_tok = shell_tokens is not None and idx < len(shell_tokens)
        if val is not None and idx in dyn_set and (
                not has_tok or token_suffix_may_be_empty(
                    shell_tokens[idx], cluster.prefix_len)):  # type: ignore[index]
            return ("", None, False,
                    f"Ambiguous empty-capable dynamic short-flag operand "
                    f"{tok!r} in '{cmd_label}' is prohibited.")
        return (cluster.flag, val, val is None, None)
    if "=" in tok:
        opt_name, val = tok.split("=", 1)
        return (opt_name, val, False, None)
    return (tok, None, tok in value_flags, None)


def scan_flag_slice(
    args: Sequence[str],
    value_flags: Collection[str],
    *,
    start: int = 0,
    stop_at_first_pos: bool = False,
    dyn_set: frozenset[int] = frozenset(),
    unq_set: frozenset[int] = frozenset(),
    trust_lexer: bool = False,
    cmd_label: str = "gerrit",
    shell_tokens: Sequence[ShellToken] | None = None,
) -> ScannedFlagSlice:
    """Scans option and positional tokens in `args[start:]` around `--`.

    Precondition: `dyn_set`, `unq_set`, and `shell_tokens` share `args`'s
    **unshifted** 0-based coordinate frame (NOT shifted relative to `start`).
    """
    flags: list[str] = []
    operands: list[tuple[str, str | None]] = []
    pos_before: list[tuple[int, str]] = []
    idx, n = start, len(args)
    while idx < n:
        tok = args[idx]
        if tok == "--":
            pos_after = tuple((i, args[i]) for i in range(idx + 1, n))
            return ScannedFlagSlice(
                tuple(flags), tuple(operands), tuple(pos_before), pos_after)
        if not tok.startswith("-"):
            pos_before.append((idx, tok))
            if stop_at_first_pos:
                return ScannedFlagSlice(
                    tuple(flags), tuple(operands), tuple(pos_before), ())
            idx += 1
            continue
        opt_name, inline_val, takes_next, err = _resolve_option_token(
            tok, idx, value_flags, dyn_set, unq_set, trust_lexer, cmd_label,
            shell_tokens)
        if err is not None:
            return _scan_error(err)
        if inline_val is not None:
            if _is_unsafe_operand(idx, inline_val, unq_set, trust_lexer):
                return _scan_error(
                    f"Unquoted dynamic flag operand {tok!r} in '{cmd_label}' "
                    "is prohibited.")
            flags.append(tok)
            operands.append((opt_name, inline_val))
            idx += 1
            continue
        flags.append(tok)
        if takes_next and idx + 1 < n:
            val = args[idx + 1]
            if _is_unsafe_operand(idx + 1, val, unq_set, trust_lexer):
                return _scan_error(
                    f"Unquoted dynamic operand {val!r} for flag {tok!r} "
                    f"in '{cmd_label}' is prohibited.")
            operands.append((opt_name, val))
            idx += 2
            continue
        operands.append((opt_name, None))
        idx += 1
    return ScannedFlagSlice(
        tuple(flags), tuple(operands), tuple(pos_before), ())


__all__ = (
    "ResolvedSubcommand ScannedFlagSlice ToolKind block_or_allow_mutation "
    "find_unquoted_in_prefix format_actor_denial is_dynamic_cli_token "
    "resolve_cli_subcommand scan_flag_slice shift_indices").split()
