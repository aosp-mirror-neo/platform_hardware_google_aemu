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
"""Pure zero-I/O upload classifier for `mise` task-runner invocations."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from commands.harness.shell_token_policy import (
    is_short_bool_cluster,
    normalized_flag_arg,
    raw_token_has_expansion,
    token_can_word_split,
    token_has_word_expansion,
    token_suffix_may_be_empty,
)
from core.shell_lexer import ShellToken
from core.shell_wrappers import short_chars_from_flags

__PURE_ZERO_IO__: Final[bool] = True

_MISE_BOOL_FLAGS: Final[frozenset[str]] = frozenset({
    "--continue-on-error",
    "--dry-run",
    "--force",
    "--no-timings",
    "--quiet",
    "--raw",
    "--silent",
    "--skip-deps",
    "--trace",
    "--verbose",
    "--yes",
    "-f",
    "-n",
    "-q",
    "-r",
    "-v",
    "-y",
})
# Note: in `mise run`, `-s` is `--shell <SHELL>` (value flag, NOT `--silent`),
# and `-p` is intentionally omitted (ambiguous between global/run flags) so it
# fails closed rather than mis-eating a following task token.
_MISE_VALUE_FLAGS: Final[frozenset[str]] = frozenset({
    "--cd",
    "--env",
    "--jobs",
    "--output",
    "--shell",
    "--tool",
    "-C",
    "-E",
    "-j",
    "-o",
    "-s",
    "-t",
})
_MISE_SHORT_BOOL_CHARS: Final[frozenset[str]] = short_chars_from_flags(
    _MISE_BOOL_FLAGS)
_MISE_HELP_FLAGS: Final[frozenset[str]] = frozenset(
    {"-h", "--help", "-V", "--version"})
_MISE_UPLOAD_TASKS: Final[frozenset[str]] = frozenset({"presubmit", "submit"})


def _tok_expands(
    tail: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None,
    idx: int,
) -> bool:
    """True when token `idx` expands dynamically (or via raw chars if no lexer)."""
    if arg_tokens is not None and idx < len(arg_tokens):
        return token_has_word_expansion(arg_tokens[idx])
    return idx < len(tail) and raw_token_has_expansion(tail[idx])


def _tok_can_word_split(
    tail: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None,
    idx: int,
) -> bool:
    """True when token `idx` can word-split (or via raw chars if no lexer)."""
    if arg_tokens is not None and idx < len(arg_tokens):
        return token_can_word_split(arg_tokens[idx])
    return idx < len(tail) and raw_token_has_expansion(tail[idx])


def _skip_mise_flags(
    tail: Sequence[str],
    idx: int,
    arg_tokens: Sequence[ShellToken] | None = None,
) -> tuple[int, bool]:
    """Advances past `mise` flags; returns `(next_idx, saw_ambiguous)`."""
    n = len(tail)
    while idx < n:
        raw = tail[idx]
        has_tok = arg_tokens is not None and idx < len(arg_tokens)
        if _tok_can_word_split(tail, arg_tokens, idx):
            return (idx, True)
        tok = normalized_flag_arg(arg_tokens[idx], raw) if has_tok else raw
        if tok == "--":
            return (idx + 1, False)
        if tok in _MISE_HELP_FLAGS:
            return (idx, False)
        if not tok.startswith("-") or tok == "-":
            return (idx, False)
        is_inline_short_val = (
            not tok.startswith("--") and len(tok) > 2 and
            f"-{tok[1]}" in _MISE_VALUE_FLAGS)
        # Check inline short value flags (`-C/tmp/a=b`) BEFORE `=` so an `=`
        # inside a path/env operand is not split as a flag name. Fail closed
        # when a dynamic suffix could expand to empty (e.g. `-C"$EMPTY"`).
        if is_inline_short_val:
            if (has_tok and token_has_word_expansion(arg_tokens[idx]) and
                    token_suffix_may_be_empty(arg_tokens[idx], 2)):
                return (idx, True)
            idx += 1
            continue
        if "=" in tok:
            flag_name = tok.split("=", 1)[0]
            if flag_name in _MISE_VALUE_FLAGS or flag_name in _MISE_BOOL_FLAGS:
                idx += 1
                continue
            return (idx, True)
        if has_tok and token_has_word_expansion(arg_tokens[idx]):
            return (idx, True)
        if tok in _MISE_BOOL_FLAGS or is_short_bool_cluster(
                tok, _MISE_SHORT_BOOL_CHARS):
            idx += 1
            continue
        if tok in _MISE_VALUE_FLAGS:
            if idx + 1 >= n:
                return (idx, True)
            if _tok_can_word_split(tail, arg_tokens, idx + 1):
                return (idx, True)
            idx += 2
            continue
        return (idx, True)
    return (idx, False)


def _scan_mise_tasks(
    tail: Sequence[str],
    start: int,
    arg_tokens: Sequence[ShellToken] | None,
    *,
    at_task_head: bool,
) -> bool:
    """Scans `mise` task arguments handling consecutive `:::` separators."""
    n = len(tail)
    j = start
    while j < n:
        if tail[j] == ":::":
            at_task_head = True
            j += 1
            continue
        if at_task_head:
            nxt, amb = _skip_mise_flags(tail, j, arg_tokens)
            if amb:
                return True
            if nxt >= n:
                return False
            if tail[nxt] == ":::":
                j = nxt + 1
                continue
            if _tok_expands(tail, arg_tokens, nxt):
                return True
            if tail[nxt] in _MISE_UPLOAD_TASKS:
                return True
            at_task_head = False
            j = nxt + 1
            continue
        if arg_tokens is not None and j < len(arg_tokens):
            tok = arg_tokens[j]
            # Unquoted expansion can word-split into `::: presubmit`.
            if token_can_word_split(tok):
                return True
            # Double-quoted scalar (`"$SEP"`) followed by an upload task or a
            # dynamic task token could expand to literal `:::`.
            if token_has_word_expansion(tok) and any(
                    tail[k] in _MISE_UPLOAD_TASKS or
                    _tok_expands(tail, arg_tokens, k)
                    for k in range(j + 1, n)):
                return True
        elif raw_token_has_expansion(tail[j]):
            return True
        j += 1
    return False


def is_mise_upload_tail(
    tail: Sequence[str],
    arg_tokens: Sequence[ShellToken] | None = None,
) -> bool:
    """True if `mise` runs `presubmit`/`submit` (including `r`, flags, `:::`).

    Fails closed on ambiguous/unknown leading flags, dynamic short-value flags
    whose operand could evaluate to empty (`-C"$EMPTY"`), dynamic task tokens,
    and chained `:::` separators (`mise ::: presubmit`, `mise run lint :::
    presubmit`, `mise run lint ::: ::: submit`). Allows leading-flag help and
    version invocations (`mise -q --help`, `mise run -q --help`, `mise -V`).
    """
    idx, ambiguous = _skip_mise_flags(tail, 0, arg_tokens)
    if ambiguous:
        return True
    if idx >= len(tail):
        return False
    verb = tail[idx]
    if verb == ":::":
        return _scan_mise_tasks(tail, idx + 1, arg_tokens, at_task_head=True)
    if _tok_expands(tail, arg_tokens, idx):
        return True
    if verb in ("run", "r"):
        return _scan_mise_tasks(tail, idx + 1, arg_tokens, at_task_head=True)
    if verb in _MISE_UPLOAD_TASKS:
        return True
    return _scan_mise_tasks(tail, idx + 1, arg_tokens, at_task_head=False)


__all__ = ["is_mise_upload_tail"]
