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
"""Pure zero-I/O prefix, read-only, and upload classifiers for `emu-dev-cli`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from commands.harness.gerrit_cli_tables import COMMENTS_MUTATING_ACTIONS
from commands.harness.shell_token_policy import (
    is_short_bool_cluster,
    matches_long_flag_prefix,
    normalize_flag_args,
    normalized_flag_arg,
    token_has_word_expansion,
    token_may_match_flag,
)
from core.shell_lexer import ShellToken
from core.shell_wrappers import short_chars_from_flags

__PURE_ZERO_IO__: Final[bool] = True

# Live global flags registered by `src/__main__.py::register_global_flags()`.
EMU_GLOBAL_BOOL_FLAGS: Final[frozenset[str]] = frozenset(
    {"--enforce-formal-state-gate", "--json", "--verbose", "--version", "-v"})
EMU_GLOBAL_VALUE_FLAGS: Final[frozenset[str]] = frozenset({"--log-file"})
# Legacy wrapper aliases kept accepted when stripping pre-subcommand globals.
_LEGACY_EMU_BOOL_FLAGS: Final[frozenset[str]] = frozenset(
    {"--no-color", "--quiet", "-q"})
_LEGACY_EMU_VALUE_FLAGS: Final[frozenset[str]] = frozenset({"--config"})
_ALL_EMU_BOOL_FLAGS: Final[frozenset[str]] = (
    EMU_GLOBAL_BOOL_FLAGS | _LEGACY_EMU_BOOL_FLAGS)
_ALL_EMU_VALUE_FLAGS: Final[frozenset[str]] = (
    EMU_GLOBAL_VALUE_FLAGS | _LEGACY_EMU_VALUE_FLAGS)
_ALL_EMU_SHORT_BOOL_CHARS: Final[frozenset[str]] = short_chars_from_flags(
    _ALL_EMU_BOOL_FLAGS)

_EMU_TOP_QUERY_CMDS: Final[frozenset[str]] = frozenset({"status", "version"})
_EMU_GERRIT_READONLY_CMDS: Final[frozenset[str]] = frozenset(
    {"comments", "diff", "info", "list", "show", "status"})
_EMU_WORKFLOW_READONLY_CMDS: Final[frozenset[str]] = frozenset(
    {"list", "show", "status"})
_EMU_HARNESS_READONLY_CMDS: Final[frozenset[str]] = frozenset(
    {"presets", "status"})


@dataclass(frozen=True, slots=True)
class EmuCliPrefix:
    """Canonical result of stripping `emu-dev-cli` global flags and `--`."""

    rem: tuple[str, ...]
    consumed_globals: int
    subcmd_offset: int
    saw_actor_policy: bool
    saw_separator: bool


def contains_actor_policy_flag(
    args: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None = None,
) -> bool:
    """Returns True if any argv token passes `--actor-policy[=...]`."""
    for tok in normalize_flag_args(args, arg_tokens):
        name = tok.split("=", 1)[0].strip("\"'")
        if name == "--actor-policy":
            return True
    if arg_tokens is not None:
        return any(
            token_may_match_flag(st, "--actor-policy") for st in arg_tokens)
    return False


def strip_emu_cli_globals(
    args: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None = None,
) -> tuple[tuple[str, ...], bool]:
    """Strips `emu-dev-cli` pre-subcommand globals; flags `--actor-policy`."""
    idx = 0
    n = len(args)
    saw_actor_policy = contains_actor_policy_flag(args, arg_tokens)
    while idx < n:
        tok = args[idx]
        if tok == "--":
            break
        if tok in _ALL_EMU_BOOL_FLAGS or is_short_bool_cluster(
                tok, _ALL_EMU_SHORT_BOOL_CHARS):
            idx += 1
            continue
        if "=" in tok and tok.split("=", 1)[0] in _ALL_EMU_VALUE_FLAGS:
            idx += 1
            continue
        if tok in _ALL_EMU_VALUE_FLAGS:
            idx += 2 if idx + 1 < n else 1
            continue
        break
    return (tuple(args[idx:]), saw_actor_policy)


def unwrap_emu_cli_prefix(
    args: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None = None,
) -> EmuCliPrefix:
    """Strips `emu-dev-cli` global flags and optional literal `--` once."""
    norm = normalize_flag_args(args, arg_tokens)
    rem, saw_ap = strip_emu_cli_globals(norm, arg_tokens)
    consumed_globals = len(norm) - len(rem)
    saw_sep = bool(rem and rem[0] == "--")
    if saw_sep:
        return EmuCliPrefix(
            rem=rem[1:],
            consumed_globals=consumed_globals,
            subcmd_offset=consumed_globals + 1,
            saw_actor_policy=saw_ap,
            saw_separator=True,
        )
    return EmuCliPrefix(
        rem=rem,
        consumed_globals=consumed_globals,
        subcmd_offset=consumed_globals,
        saw_actor_policy=saw_ap,
        saw_separator=False,
    )


def _skip_emu_gerrit_host_flags(
    rem: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None = None,
    offset: int = 0,
) -> int:
    """Returns index after leading `--host` / `--` flags in `gerrit|cr ...`."""
    idx, n = 1, len(rem)
    while idx < n:
        raw = rem[idx]
        if raw == "--":
            return idx + 1
        tok = (
            normalized_flag_arg(arg_tokens[offset + idx], raw)
            if arg_tokens is not None and offset + idx < len(arg_tokens)
            else raw)
        if matches_long_flag_prefix(tok, "--host", "--ho"):
            idx += 1 if ("=" in tok or idx + 1 >= n) else 2
            continue
        break
    return idx


def _is_readonly_gerrit_comments_args(args: Sequence[str]) -> bool:
    """Returns True if `emu-dev-cli gerrit comments <args>` has no write ops."""
    for tok in args:
        if matches_long_flag_prefix(tok, "--output", "--o"):
            return False
        if not tok.startswith("-") and tok.lower() in COMMENTS_MUTATING_ACTIONS:
            return False
    return True


def is_readonly_emu_cli_rem(rem: Sequence[str]) -> bool:
    """Returns True strictly for static allowlisted `emu-dev-cli` queries.

    Precondition: callers have already verified `rem` contains no shell
    expansions, unquoted globs, or brace expansions (`token_has_word_expansion`).
    """
    if not rem:
        return False
    cmd, n = rem[0], len(rem)
    if cmd in _EMU_TOP_QUERY_CMDS:
        return True
    if cmd in ("gerrit", "cr") and n >= 2:
        g_idx = _skip_emu_gerrit_host_flags(rem)
        if g_idx >= n:
            return False
        sub, rest = rem[g_idx], rem[g_idx + 1:]
        if sub in _EMU_GERRIT_READONLY_CMDS:
            if sub == "comments":
                return _is_readonly_gerrit_comments_args(rest)
            return True
        if sub == "stack" and rest:
            s_rest = rest[1:] if rest[0] == "--" else rest
            return bool(s_rest) and s_rest[0] in ("status", "list")
        return False
    if cmd == "workflow" and n >= 2:
        return rem[1] in _EMU_WORKFLOW_READONLY_CMDS
    if cmd == "harness" and n >= 2:
        return rem[1] in _EMU_HARNESS_READONLY_CMDS
    if cmd == "docs" and n >= 2 and rem[1] == "lint":
        return not any(
            matches_long_flag_prefix(t, "--fix", "--f") for t in rem[2:])
    if cmd == "tidy" and n >= 2 and rem[1] == "check":
        return True
    return (cmd == "source-directory" and n >= 2 and
            rem[1] in ("list", "show", "get"))


def _fix_subcmd_index(rem: Sequence[str]) -> int | None:
    """Returns index of `fix` in `flakiness|tidy [--] fix ...`, or `None`."""
    if len(rem) < 2 or rem[0] not in ("flakiness", "tidy"):
        return None
    f_idx = 2 if rem[1] == "--" else 1
    if f_idx >= len(rem) or rem[f_idx] != "fix":
        return None
    return f_idx


def has_dynamic_fix_flag(
    rem: Sequence[str],
    arg_tokens: Sequence[ShellToken],
    offset: int,
) -> bool:
    """True if `flakiness|tidy [--] fix ...` contains dynamic pre-`--` tokens."""
    f_idx = _fix_subcmd_index(rem)
    if f_idx is None:
        return False
    for tok in arg_tokens[offset + f_idx + 1:]:
        if not tok.has_dynamic_expansion and tok.unquoted_literal_value == "--":
            break
        if token_has_word_expansion(tok):
            return True
    return False


def classify_emu_cli_upload_rem(
    rem: Sequence[str],
    *,
    has_dynamic_arg: bool = False,
    arg_tokens: Sequence[ShellToken] | None = None,
    offset: int = 0,
) -> str | None:
    """Returns upload kind tag (`gerrit`/`flakiness`/`tidy`) for `emu-dev-cli`."""
    if not rem:
        return None
    cmd = rem[0]
    if cmd in ("gerrit", "cr"):
        g_idx = _skip_emu_gerrit_host_flags(
            rem, arg_tokens=arg_tokens, offset=offset)
        if g_idx < len(rem) and rem[g_idx] == "upload":
            return "gerrit"
    f_idx = _fix_subcmd_index(rem)
    if f_idx is not None:
        rest = rem[f_idx + 1:]
        if "--" in rest:
            rest = rest[:rest.index("--")]
        if has_dynamic_arg or any(
                matches_long_flag_prefix(t, "--upload", "--up")
                for t in rest):
            return cmd
    return None


__all__ = [
    "EMU_GLOBAL_BOOL_FLAGS",
    "EMU_GLOBAL_VALUE_FLAGS",
    "EmuCliPrefix",
    "classify_emu_cli_upload_rem",
    "contains_actor_policy_flag",
    "has_dynamic_fix_flag",
    "is_readonly_emu_cli_rem",
    "strip_emu_cli_globals",
    "unwrap_emu_cli_prefix",
]
