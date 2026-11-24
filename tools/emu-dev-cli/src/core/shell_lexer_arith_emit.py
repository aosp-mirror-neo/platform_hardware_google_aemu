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
"""Pure zero-I/O Phase-1 token emitter for balanced `(( ... ))` commands.

Internal helper module; callers should import via `core.shell_lexer`.
"""

from __future__ import annotations

from typing import Final

from core.shell_lexer_quotes import scan_backtick
from core.shell_lexer_types import (
    IssueSeverity,
    MULTI_CHAR_OPERATORS,
    POSIX_BLANK_CHARS,
    ParenRole,
    REDIRECT_OPERATORS,
    ShellToken,
    SubstitutionSpan,
    TokenKind,
)
from core.shell_lexer_util import (
    LineIndex,
    ScanDispatcher,
    line_continuation_len,
    match_prefix_cont,
    newline_len,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True

# Delimiters ending a raw word piece inside balanced `(( ... ))`.
_ARITH_STOP_CHARS: Final[frozenset[str]] = frozenset({
    " ",
    "\t",
    "\n",
    ";",
    "&",
    "|",
    "(",
    ")",
    "<",
    ">",
    "'",
    '"',
    "`",
    "$",
    "\\",
})


def _tok(
    li: LineIndex,
    kind: TokenKind,
    raw: str,
    start: int,
    end: int,
    *,
    operator: str | None = None,
    lit: str | None = None,
    role: ParenRole = ParenRole.NONE,
    subs: tuple[SubstitutionSpan, ...] = (),
    has_dyn: bool = False,
    has_dq: bool = False,
    has_loc: bool = False,
    has_nul: bool = False,
    unterm: bool = False,
) -> ShellToken:
    line, col = li.line_col(start)
    return ShellToken(kind=kind,
                      raw_text=raw,
                      start=start,
                      end=end,
                      unquoted_literal_value=lit,
                      operator=operator,
                      line=line,
                      column=col,
                      has_quotes=has_dq or has_loc,
                      has_double_quote=has_dq,
                      has_locale_quote=has_loc,
                      has_dynamic_expansion=has_dyn,
                      has_nul_byte=has_nul,
                      paren_role=role,
                      unterminated=unterm,
                      substitutions=subs)


def _append_arith_dyn_tok(
    li: LineIndex,
    tokens: list[ShellToken],
    source: str,
    start: int,
    end: int,
    *,
    subs: tuple[SubstitutionSpan, ...],
    has_loc: bool = False,
    unterm: bool = False,
) -> int:
    """Appends one dynamic substitution/locale-quote token with NUL check."""
    raw = source[start:end]
    tokens.append(
        _tok(li,
             TokenKind.WORD,
             raw,
             start,
             end,
             subs=subs,
             has_dyn=True,
             has_loc=has_loc,
             has_nul="\x00" in raw,
             unterm=unterm))
    return end


def _emit_arith_dquote(
    source: str,
    pos: int,
    close_end: int,
    ctx: ScanDispatcher,
    li: LineIndex,
    tokens: list[ShellToken],
) -> int:
    """Emits one double-quoted `WORD` token inside `(( ... ))`."""
    dq = ctx.scan_dquote(source, pos, 1)
    raw_dq = source[pos:dq.next_pos]
    has_nul = "\x00" in raw_dq
    tokens.append(
        _tok(li,
             TokenKind.WORD,
             raw_dq,
             pos,
             dq.next_pos,
             lit=None if has_nul else dq.literal,
             subs=dq.substitutions,
             has_dyn=bool(dq.substitutions),
             has_dq=True,
             has_nul=has_nul,
             unterm=dq.unterminated))
    return min(dq.next_pos, close_end)


def _emit_arith_dollar(
    source: str,
    pos: int,
    close_end: int,
    ctx: ScanDispatcher,
    li: LineIndex,
    tokens: list[ShellToken],
) -> int:
    """Emits `$"..."`, `$` substitution, or literal `$` inside `(( ... ))`."""
    nxt_p = skip_line_continuations(source,
                                    pos + 1,
                                    True,
                                    allow_crlf=ctx.allow_crlf)
    if nxt_p < close_end and source[nxt_p] == '"':
        dq = ctx.scan_dquote(source,
                             pos,
                             1,
                             is_locale=True,
                             quote_off=nxt_p + 1)
        return _append_arith_dyn_tok(li,
                                     tokens,
                                     source,
                                     pos,
                                     dq.next_pos,
                                     subs=dq.substitutions,
                                     has_loc=True,
                                     unterm=dq.unterminated)
    res = ctx.scan_dollar(source, pos, 1)
    if res is not None:
        nxt_p, span = res
        return _append_arith_dyn_tok(li,
                                     tokens,
                                     source,
                                     pos,
                                     nxt_p,
                                     subs=(span,),
                                     unterm=span.unterminated)
    tokens.append(_tok(li, TokenKind.WORD, "$", pos, pos + 1, lit="$"))
    return pos + 1


def emit_arith_cmd_tokens(
    source: str,
    start: int,
    close_end: int,
    *,
    ctx: ScanDispatcher,
    tokens: list[ShellToken],
) -> int:
    """Tokenizes balanced `(( ... ))` in Phase 1 without queuing heredocs.

    `<<` / `<<-` / `<<<` / `<` / `>` inside arithmetic commands emit as plain
    `WORD` tokens rather than `REDIRECT` tokens so bitwise shifts like
    `for ((i=0; i < (1 << true); i++))` never swallow subsequent loop bodies.
    """
    li = ctx.collector.line_index
    open2 = skip_line_continuations(source,
                                    start + 1,
                                    ctx.posix,
                                    allow_crlf=ctx.allow_crlf)
    tokens.append(
        _tok(li,
             TokenKind.OPERATOR,
             "(",
             start,
             start + 1,
             operator="(",
             role=ParenRole.ARITH_OPEN))
    tokens.append(
        _tok(li,
             TokenKind.OPERATOR,
             "(",
             open2,
             open2 + 1,
             operator="(",
             role=ParenRole.ARITH_OPEN))
    pos = open2 + 1
    paren_depth = 0
    saw_single_quote = False
    while pos < close_end:
        ch = source[pos]
        if ch in POSIX_BLANK_CHARS:
            pos += 1
            continue
        nl = newline_len(source, pos, allow_crlf=ctx.allow_crlf)
        if nl:
            tokens.append(
                _tok(li,
                     TokenKind.OPERATOR,
                     source[pos:pos + nl],
                     pos,
                     pos + nl,
                     operator="\n"))
            pos += nl
            continue
        if ctx.posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         True,
                                         allow_crlf=ctx.allow_crlf)
            if cont:
                pos += cont
                continue
            end_p = min(pos + 2, close_end)
            esc = source[pos + 1] if pos + 1 < close_end else "\\"
            raw_slice = source[pos:end_p]
            has_nul = "\x00" in raw_slice
            tokens.append(
                _tok(li,
                     TokenKind.WORD,
                     raw_slice,
                     pos,
                     end_p,
                     lit=None if has_nul else esc,
                     has_nul=has_nul))
            pos = end_p
            continue
        if ch == "(":
            paren_depth += 1
            tokens.append(
                _tok(li, TokenKind.OPERATOR, "(", pos, pos + 1, operator="("))
            pos += 1
            continue
        if ch == ")":
            if paren_depth == 0:
                close2 = close_end - 1
                tokens.append(
                    _tok(li,
                         TokenKind.OPERATOR,
                         ")",
                         pos,
                         pos + 1,
                         operator=")",
                         role=ParenRole.ARITH_CLOSE))
                tokens.append(
                    _tok(li,
                         TokenKind.OPERATOR,
                         ")",
                         close2,
                         close_end,
                         operator=")",
                         role=ParenRole.ARITH_CLOSE))
                if saw_single_quote:
                    ctx.collector.add(
                        "ambiguous_arith_quote",
                        "Single quote inside ((...)) arithmetic command; use "
                        "'( ( ... ) )' with spaces for nested subshells.",
                        start,
                        close_end,
                        severity=IssueSeverity.ERROR)
                return close_end
            paren_depth -= 1
            tokens.append(
                _tok(li, TokenKind.OPERATOR, ")", pos, pos + 1, operator=")"))
            pos += 1
            continue
        if ch == "'":
            saw_single_quote = True
            tokens.append(_tok(li, TokenKind.WORD, "'", pos, pos + 1, lit="'"))
            pos += 1
            continue
        if ch == '"':
            pos = _emit_arith_dquote(source, pos, close_end, ctx, li, tokens)
            continue
        if ctx.posix and ch == "`":
            nxt_p, bt = scan_backtick(source,
                                      pos,
                                      posix=True,
                                      allow_crlf=ctx.allow_crlf,
                                      in_double_quotes=False,
                                      in_heredoc=False,
                                      depth=1,
                                      collector=ctx.collector)
            pos = _append_arith_dyn_tok(li,
                                        tokens,
                                        source,
                                        pos,
                                        nxt_p,
                                        subs=(bt,),
                                        unterm=bt.unterminated)
            continue
        if ctx.posix and ch == "$":
            pos = _emit_arith_dollar(source, pos, close_end, ctx, li, tokens)
            continue
        if ch in ("<", ">"):
            matched = match_prefix_cont(source,
                                        pos,
                                        REDIRECT_OPERATORS,
                                        ctx.posix,
                                        allow_crlf=ctx.allow_crlf)
            op, op_end = matched if matched is not None else (ch, pos + 1)
            op_end = min(op_end, close_end)
            tokens.append(
                _tok(li,
                     TokenKind.WORD,
                     source[pos:op_end],
                     pos,
                     op_end,
                     lit=op))
            pos = op_end
            continue
        if ch in (";", "&", "|"):
            multi = match_prefix_cont(source,
                                      pos,
                                      MULTI_CHAR_OPERATORS,
                                      ctx.posix,
                                      allow_crlf=ctx.allow_crlf)
            op, op_end = (multi if multi is not None and multi[1] <= close_end
                          else (ch, pos + 1))
            tokens.append(
                _tok(li,
                     TokenKind.OPERATOR,
                     source[pos:op_end],
                     pos,
                     op_end,
                     operator=op))
            pos = op_end
            continue
        w_start = pos
        while pos < close_end and source[pos] not in _ARITH_STOP_CHARS:
            if (ctx.allow_crlf and source[pos] == "\r" and
                    pos + 1 < close_end and source[pos + 1] == "\n"):
                break
            pos += 1
        raw_w = source[w_start:pos]
        has_nul = "\x00" in raw_w
        tokens.append(
            _tok(li,
                 TokenKind.WORD,
                 raw_w,
                 w_start,
                 pos,
                 lit=None if has_nul else raw_w,
                 has_nul=has_nul))
    return close_end
