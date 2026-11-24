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
"""Pure zero-I/O balanced `(( ... ))` arithmetic-command matcher and scanner.

Internal helper module; callers should import via `core.shell_lexer`.
Keeps `find_paired_arith_close` strictly linear amortized `O(N)` using
`arith_pair_memo`, preventing bitshift `<<` inside `(( ... ))` and
`for (( ... ))` from queuing fake here-documents in `$(...)` or Phase 1.
"""

from __future__ import annotations

from typing import Final

from core.shell_lexer_expand import scan_nested_quote_or_dollar
from core.shell_lexer_quotes import scan_backtick
from core.shell_lexer_types import IssueSeverity, SubstitutionSpan
from core.shell_lexer_util import (
    ScanDispatcher,
    line_continuation_len,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True


def find_paired_arith_close(
    source: str,
    start: int,
    *,
    ctx: ScanDispatcher,
) -> int | None:
    """Returns end offset past paired `))` for adjacent `((` at `start`.

    Memoizes EVERY adjacent `((` pair closed during a sweep inside
    `ctx.collector.arith_pair_memo` so repeated probes on pathological
    `"("*N` and nested `"(" * N + ") " * N` inputs stay strictly `O(N)`.
    Returns `None` when the closing `)` is unpaired (nested subshells).
    """
    memo = ctx.collector.arith_pair_memo
    key = (ctx.buf_tag, start)
    if key in memo:
        return memo[key]
    length = len(source)
    open2 = skip_line_continuations(source,
                                    start + 1,
                                    ctx.posix,
                                    allow_crlf=ctx.allow_crlf)
    if open2 >= length or source[open2] != "(":
        memo[key] = None
        return None
    pos = open2 + 1
    stack: list[int] = [start, open2]
    while pos < length:
        ch = source[pos]
        if ctx.posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         True,
                                         allow_crlf=ctx.allow_crlf)
            pos += cont if cont else (2 if pos + 1 < length else 1)
            continue
        if ch == "'":
            # In arithmetic `(( ... ))`, single quotes do not quote parens.
            pos += 1
            continue
        if ch == '"':
            snap_i = len(ctx.collector.issues)
            snap_f = ctx.collector.snapshot_flags()
            dq = ctx.scan_dquote(source, pos, 1)
            ctx.collector.restore_to(snap_i, snap_f)
            pos = dq.next_pos
            continue
        if ctx.posix and ch == "`":
            snap_i = len(ctx.collector.issues)
            snap_f = ctx.collector.snapshot_flags()
            pos, _ = scan_backtick(source,
                                   pos,
                                   posix=True,
                                   allow_crlf=ctx.allow_crlf,
                                   in_double_quotes=False,
                                   in_heredoc=False,
                                   depth=1,
                                   collector=ctx.collector)
            ctx.collector.restore_to(snap_i, snap_f)
            continue
        if ctx.posix and ch == "$":
            snap_i = len(ctx.collector.issues)
            snap_f = ctx.collector.snapshot_flags()
            res = ctx.scan_dollar(source, pos, 1)
            ctx.collector.restore_to(snap_i, snap_f)
            if res is not None:
                pos = res[0]
                continue
            pos += 1
            continue
        if ch == "(":
            stack.append(pos)
            pos += 1
            continue
        if ch == ")":
            matched = stack.pop()
            after = skip_line_continuations(source,
                                            pos + 1,
                                            ctx.posix,
                                            allow_crlf=ctx.allow_crlf)
            prev = stack[-1]
            # Cache adjacent `((` openers in linear time along every pop.
            prev_adj = skip_line_continuations(source,
                                               prev + 1,
                                               ctx.posix,
                                               allow_crlf=ctx.allow_crlf)
            if prev_adj == matched:
                if after < length and source[after] == ")":
                    memo[(ctx.buf_tag, prev)] = after + 1
                else:
                    memo[(ctx.buf_tag, prev)] = None
            if len(stack) == 1:
                return memo[key]
            pos += 1
            continue
        pos += 1
    # Unclosed EOF: none of the stacked `(` openers can close inside `source`.
    for open_idx in stack:
        memo[(ctx.buf_tag, open_idx)] = None
    return None


def scan_arith_inside_cmdsub(
    source: str,
    start: int,
    pos: int,
    close_end: int,
    ctx: ScanDispatcher,
    depth: int,
    children: list[SubstitutionSpan],
) -> int:
    """Scans balanced `(( ... ))` inside `$(...)`, capturing subs not `<<`."""
    saw_single_quote = False
    while pos < close_end:
        ch = source[pos]
        if ctx.posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         True,
                                         allow_crlf=ctx.allow_crlf)
            pos += cont if cont else (2 if pos + 1 < close_end else 1)
            continue
        if ch == "'":
            saw_single_quote = True
            pos += 1
            continue
        if ch == '"':
            dq = ctx.scan_dquote(source, pos, depth + 1)
            children.extend(dq.substitutions)
            pos = min(dq.next_pos, close_end)
            continue
        if ctx.posix and ch == "`":
            pos, bt = scan_backtick(source,
                                    pos,
                                    posix=True,
                                    allow_crlf=ctx.allow_crlf,
                                    in_double_quotes=False,
                                    in_heredoc=False,
                                    depth=depth + 1,
                                    collector=ctx.collector)
            children.append(bt)
            continue
        if ctx.posix and ch == "$":
            adv = scan_nested_quote_or_dollar(
                source,
                pos,
                ctx=ctx,
                depth=depth + 1,
                allow_ansi_c=False,
                in_double_quotes=False,
                in_heredoc=False,
                children=children,
            )
            if adv is not None:
                pos = min(adv, close_end)
                continue
        pos += 1
    if saw_single_quote:
        ctx.collector.add(
            "ambiguous_arith_quote",
            "Single quote inside ((...)) arithmetic command; use "
            "'( ( ... ) )' with spaces for nested subshells.",
            start,
            close_end,
            severity=IssueSeverity.ERROR,
        )
    return close_end
