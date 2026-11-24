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
"""Pure zero-I/O single-word scanner handling quotes, escapes, and expansions.

Internal helper module; callers should import via `core.shell_lexer`.
Decomposes backslash escapes, `$`-expansions, and quote framing into small
helpers with a typed `_WordFlags` dataclass and shared `WORD_STOP_CHARS`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.shell_lexer_quotes import (
    scan_ansi_c_quote,
    scan_backtick,
    scan_single_quote,
)
from core.shell_lexer_types import (
    GLOB_META_CHARS,
    IssueSeverity,
    QuoteKind,
    ShellToken,
    SubstitutionKind,
    SubstitutionSpan,
    TokenKind,
    WORD_STOP_CHARS,
    WordPart,
)
from core.shell_lexer_util import (
    ScanDispatcher,
    line_continuation_len,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(slots=True)
class _WordFlags:
    """Typed quote/escape flags replacing the stringly-typed boolean dict."""

    single: bool = False
    double: bool = False
    ansi_c: bool = False
    locale: bool = False
    backslash: bool = False
    dynamic: bool = False
    glob: bool = False
    nul: bool = False
    unterminated: bool = False

    @property
    def has_quotes(self) -> bool:
        """Returns True iff any quote (`'`, `"`, `$'`, `$"`) modified word."""
        return self.single or self.double or self.ansi_c or self.locale


def _flush_unquoted(
    source: str,
    unq_start: int | None,
    end_pos: int,
    unq_buf: list[str],
    parts: list[WordPart],
) -> None:
    if unq_start is None:
        return
    parts.append(
        WordPart(
            QuoteKind.UNQUOTED,
            source[unq_start:end_pos],
            "".join(unq_buf),
            unq_start,
            end_pos,
        ))
    unq_buf.clear()


def _append_sub_part(
    span: SubstitutionSpan,
    start: int,
    end: int,
    subs: list[SubstitutionSpan],
    parts: list[WordPart],
    flags: _WordFlags,
) -> None:
    subs.append(span)
    parts.append(
        WordPart(QuoteKind.SUBSTITUTION, span.raw_text, None, start, end, span))
    flags.dynamic = True
    if span.unterminated:
        flags.unterminated = True


def _scan_escape_in_word(
    source: str,
    pos: int,
    ctx: ScanDispatcher,
    parts: list[WordPart],
    lit_buf: list[str],
    flags: _WordFlags,
) -> int:
    """Handles a single unquoted backslash escape (never line continuation)."""
    length = len(source)
    if (not ctx.allow_crlf and pos + 2 < length and source[pos + 1] == "\r" and
            source[pos + 2] == "\n"):
        # On LF-only POSIX shells `\<CR><LF>` escapes `\r`, leaving `\n` as a
        # command terminator; flag ambiguity so callers can fail closed.
        ctx.collector.add(
            "crlf_ambiguity",
            "Backslash before CRLF (`\\r\\n`) in shell word escapes '\\r' "
            "and leaves '\\n' as a separator; normalize line endings to LF.",
            pos,
            pos + 3,
            severity=IssueSeverity.ERROR,
        )
    flags.backslash = True
    if pos + 1 < length:
        esc_ch = source[pos + 1]
        if esc_ch == "\x00":
            flags.nul = True
        parts.append(
            WordPart(QuoteKind.BACKSLASH, source[pos:pos + 2], esc_ch, pos,
                     pos + 2))
        lit_buf.append(esc_ch)
        return pos + 2
    flags.unterminated = True
    ctx.collector.add(
        "trailing_backslash",
        "Trailing unescaped backslash at end of command.",
        pos,
        length,
    )
    parts.append(WordPart(QuoteKind.BACKSLASH, "\\", "\\", pos, length))
    lit_buf.append("\\")
    return pos + 1


def _scan_dollar_in_word(
    source: str,
    pos: int,
    ctx: ScanDispatcher,
    subs: list[SubstitutionSpan],
    parts: list[WordPart],
    lit_buf: list[str],
    flags: _WordFlags,
    unq_start: int | None,
    unq_buf: list[str],
) -> int | None:
    """Handles `$'...'`, `$"..."`, and `$` expansion across `\\<newline>`."""
    length = len(source)
    # POSIX 2.2.1 removes `\<newline>` before token/quoting lookahead so
    # `$\<nl>'git'` and `$\<nl>(cmd)` resolve identically to `$'git'`/`$(cmd)`.
    nxt_p = skip_line_continuations(source,
                                    pos + 1,
                                    True,
                                    allow_crlf=ctx.allow_crlf)
    if nxt_p >= length:
        return None
    nxt = source[nxt_p]
    if nxt == "'":
        _flush_unquoted(source, unq_start, pos, unq_buf, parts)
        flags.ansi_c = True
        end_p, lit, q_unterm, saw_nul = scan_ansi_c_quote(source,
                                                          pos,
                                                          ctx.collector,
                                                          body_start=nxt_p + 1)
        if saw_nul or "\x00" in lit:
            flags.nul = True
        parts.append(
            WordPart(QuoteKind.ANSI_C, source[pos:end_p], lit, pos, end_p))
        lit_buf.append(lit)
        flags.unterminated |= q_unterm
        return end_p
    if nxt == '"':
        _flush_unquoted(source, unq_start, pos, unq_buf, parts)
        flags.locale = True
        flags.dynamic = True
        dq = ctx.scan_dquote(source,
                             pos,
                             1,
                             is_locale=True,
                             quote_off=nxt_p + 1)
        flags.backslash |= dq.has_backslash
        if "\x00" in source[pos:dq.next_pos]:
            flags.nul = True
        subs.extend(dq.substitutions)
        span = dq.substitutions[0] if dq.substitutions else None
        parts.append(
            WordPart(QuoteKind.LOCALE, source[pos:dq.next_pos], None, pos,
                     dq.next_pos, span))
        flags.unterminated |= dq.unterminated
        return dq.next_pos
    res = ctx.scan_dollar(source, pos, 1)
    if res is None:
        return None
    _flush_unquoted(source, unq_start, pos, unq_buf, parts)
    end_p, sub_span = res
    if "\x00" in source[pos:end_p]:
        flags.nul = True
    _append_sub_part(sub_span, pos, end_p, subs, parts, flags)
    return end_p


def scan_word_token(
    source: str,
    start: int,
    *,
    ctx: ScanDispatcher,
) -> tuple[int, ShellToken]:
    """Scans one complete word handling mixed quotes, escapes, and subs."""
    length = len(source)
    pos = start
    parts: list[WordPart] = []
    subs: list[SubstitutionSpan] = []
    lit_buf: list[str] = []
    unq_buf: list[str] = []
    unq_start: int | None = None
    flags = _WordFlags()
    has_tilde = source[start] == "~"

    while pos < length:
        ch = source[pos]
        if (ctx.allow_crlf and ch == "\r" and pos + 1 < length and
                source[pos + 1] == "\n"):
            break
        if ctx.posix and ch in ("<", ">"):
            p_open = skip_line_continuations(source,
                                             pos + 1,
                                             True,
                                             allow_crlf=ctx.allow_crlf)
            if p_open < length and source[p_open] == "(":
                _flush_unquoted(source, unq_start, pos, unq_buf, parts)
                unq_start = None
                p_kind = (SubstitutionKind.PROCESS_IN
                          if ch == "<" else SubstitutionKind.PROCESS_OUT)
                s_start = pos
                pos, p_span = ctx.scan_cmdsub(source,
                                              s_start,
                                              1,
                                              kind=p_kind,
                                              body_start=p_open + 1)
                if "\x00" in p_span.raw_text:
                    flags.nul = True
                _append_sub_part(p_span, s_start, pos, subs, parts, flags)
                continue
        if ch in WORD_STOP_CHARS:
            break
        if ctx.posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         True,
                                         allow_crlf=ctx.allow_crlf)
            if cont:
                # Latch `unq_start` across line continuations so
                # `FOO=\<nl>bar` remains one contiguous UNQUOTED prefix part.
                if unq_start is None:
                    unq_start = pos
                pos += cont
                continue
            _flush_unquoted(source, unq_start, pos, unq_buf, parts)
            unq_start = None
            pos = _scan_escape_in_word(source, pos, ctx, parts, lit_buf, flags)
            continue
        if ch == "'":
            _flush_unquoted(source, unq_start, pos, unq_buf, parts)
            unq_start = None
            flags.single = True
            q_start = pos
            pos, lit, q_unterm = scan_single_quote(source, pos, ctx.collector)
            if "\x00" in lit:
                flags.nul = True
            parts.append(
                WordPart(QuoteKind.SINGLE, source[q_start:pos], lit, q_start,
                         pos))
            lit_buf.append(lit)
            flags.unterminated |= q_unterm
            continue
        if ch == '"':
            _flush_unquoted(source, unq_start, pos, unq_buf, parts)
            unq_start = None
            flags.double = True
            q_start = pos
            dq = ctx.scan_dquote(source, pos, 1)
            flags.backslash |= dq.has_backslash
            if "\x00" in source[q_start:dq.next_pos]:
                flags.nul = True
            if dq.substitutions:
                subs.extend(dq.substitutions)
                flags.dynamic = True
            else:
                lit_buf.append(dq.literal or "")
            parts.append(
                WordPart(QuoteKind.DOUBLE, source[q_start:dq.next_pos],
                         dq.literal, q_start, dq.next_pos))
            flags.unterminated |= dq.unterminated
            pos = dq.next_pos
            continue
        if ctx.posix and ch == "`":
            _flush_unquoted(source, unq_start, pos, unq_buf, parts)
            unq_start = None
            s_start = pos
            pos, bt_span = scan_backtick(source,
                                         pos,
                                         posix=True,
                                         allow_crlf=ctx.allow_crlf,
                                         in_double_quotes=False,
                                         in_heredoc=False,
                                         depth=1,
                                         collector=ctx.collector)
            if "\x00" in bt_span.raw_text:
                flags.nul = True
            _append_sub_part(bt_span, s_start, pos, subs, parts, flags)
            continue
        if ctx.posix and ch == "$":
            adv = _scan_dollar_in_word(source, pos, ctx, subs, parts, lit_buf,
                                       flags, unq_start, unq_buf)
            if adv is not None:
                unq_start = None
                pos = adv
                continue
        if ch == "\x00":
            flags.nul = True
        if unq_start is None:
            unq_start = pos
        if ch in GLOB_META_CHARS:
            flags.glob = True
        unq_buf.append(ch)
        lit_buf.append(ch)
        pos += 1

    _flush_unquoted(source, unq_start, pos, unq_buf, parts)
    line, col = ctx.collector.line_index.line_col(start)
    # Fail closed on NUL bytes: Bash strips raw NUL / truncates decoded NUL at
    # execve(2), so never expose an unquoted literal for a NUL-tainted token.
    unq_lit = (None if (flags.dynamic or flags.nul) else "".join(lit_buf))
    tok = ShellToken(
        kind=TokenKind.WORD,
        raw_text=source[start:pos],
        start=start,
        end=pos,
        unquoted_literal_value=unq_lit,
        line=line,
        column=col,
        has_quotes=flags.has_quotes,
        has_single_quote=flags.single,
        has_double_quote=flags.double,
        has_ansi_c_quote=flags.ansi_c,
        has_locale_quote=flags.locale,
        has_backslash_escape=flags.backslash,
        has_dynamic_expansion=flags.dynamic,
        has_unquoted_glob=flags.glob,
        has_tilde_prefix=has_tilde,
        has_nul_byte=flags.nul,
        unterminated=flags.unterminated,
        substitutions=tuple(subs),
        parts=tuple(parts),
    )
    return (pos, tok)
