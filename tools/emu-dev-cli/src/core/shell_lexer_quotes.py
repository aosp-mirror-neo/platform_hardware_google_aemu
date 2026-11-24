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
"""Pure zero-I/O leaf scanners for `'...'`, `$'...'`, backticks, and `$var`.

Internal helper module; callers should import via `core.shell_lexer`.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from core.shell_lexer_types import (
    BACKTICK_BARE_ESCAPABLES,
    BACKTICK_DQUOTE_ESCAPABLES,
    IssueSeverity,
    SPECIAL_VAR_CHARS,
    SubstitutionKind,
    SubstitutionSpan,
)
from core.shell_lexer_util import (
    IssueCollector,
    is_ascii_ident_char,
    is_ascii_ident_start,
    line_continuation_len,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True

# Immutable table of single-character ANSI-C `$'...'` escape replacements.
_ANSI_SIMPLE_ESCAPES: Final[Mapping[str, str]] = MappingProxyType({
    '"': '"',
    "'": "'",
    "?": "?",
    "E": "\x1b",
    "\\": "\\",
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
})

_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")
_OCT_DIGITS: Final[frozenset[str]] = frozenset("01234567")


def scan_single_quote(
    source: str,
    start: int,
    collector: IssueCollector,
) -> tuple[int, str, bool]:
    """Scans a literal `'...'` string beginning at the opening `'`."""
    close = source.find("'", start + 1)
    if close == -1:
        collector.has_unterminated_quote = True
        collector.add("unterminated_single_quote",
                      "Unterminated single-quoted string.", start, len(source))
        return (len(source), source[start + 1:], True)
    return (close + 1, source[start + 1:close], False)


def _decode_unicode_escape(
    inner: str,
    pos: int,
    max_digits: int,
    esc_char: str,
    base_off: int,
    collector: IssueCollector,
) -> tuple[int, str]:
    """Decodes `\\uHHHH` or `\\UHHHHHHHH` without raising `ValueError`."""
    end = pos
    limit = min(len(inner), pos + max_digits)
    while end < limit and inner[end] in _HEX_DIGITS:
        end += 1
    if end == pos:
        return (pos, "\\" + esc_char)
    codepoint = int(inner[pos:end], 16)
    # Reject lone UTF-16 surrogates and values above Unicode max (0x10FFFF).
    if codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
        collector.add(
            "invalid_unicode_escape",
            f"Invalid Unicode escape \\{esc_char}{inner[pos:end]} in "
            "ANSI-C quote.",
            base_off + pos - 2,
            base_off + end,
            severity=IssueSeverity.WARNING,
        )
        return (end, "\ufffd")
    return (end, chr(codepoint))


def _frame_ansi_c_inner(source: str, body_start: int) -> tuple[int, str, bool]:
    """Frames `$'...'` to the first unescaped `'`, matching Bash lexing.

    Separating quote framing from escape decoding prevents `$'\\c'` from
    swallowing the closing `'` into a control escape (matches Bash `parse.y`).
    """
    pos = body_start
    length = len(source)
    while pos < length:
        ch = source[pos]
        if ch == "'":
            return (pos + 1, source[body_start:pos], False)
        if ch == "\\":
            # Every `\\.` pair consumes two raw chars during framing; a lone
            # trailing backslash stops at EOF and triggers unterminated quote.
            pos += 2 if pos + 1 < length else 1
            continue
        pos += 1
    return (length, source[body_start:length], True)


def _decode_ansi_c_body(
    inner: str,
    quote_start: int,
    body_start: int,
    collector: IssueCollector,
) -> tuple[str, bool]:
    """Decodes Bash ANSI-C escapes over a pre-framed inner slice."""
    pos = 0
    length = len(inner)
    out: list[str] = []
    saw_nul = False
    while pos < length:
        ch = inner[pos]
        if ch != "\\":
            if ch == "\x00":
                saw_nul = True
            out.append(ch)
            pos += 1
            continue
        if pos + 1 >= length:
            out.append("\\")
            pos += 1
            break
        esc = inner[pos + 1]
        pos += 2
        if esc in _ANSI_SIMPLE_ESCAPES:
            out.append(_ANSI_SIMPLE_ESCAPES[esc])
        elif esc in _OCT_DIGITS:
            oct_end = pos
            limit = min(length, pos + 2)
            while oct_end < limit and inner[oct_end] in _OCT_DIGITS:
                oct_end += 1
            # Bash truncates 3-digit octal literals (e.g. `\401`) to one byte.
            out.append(chr(int(esc + inner[pos:oct_end], 8) & 0xFF))
            pos = oct_end
        elif esc == "x":
            hex_end = pos
            limit = min(length, pos + 2)
            while hex_end < limit and inner[hex_end] in _HEX_DIGITS:
                hex_end += 1
            if hex_end == pos:
                out.append("\\x")
            else:
                out.append(chr(int(inner[pos:hex_end], 16)))
                pos = hex_end
        elif esc == "u":
            pos, decoded = _decode_unicode_escape(inner, pos, 4, "u",
                                                  body_start, collector)
            out.append(decoded)
        elif esc == "U":
            pos, decoded = _decode_unicode_escape(inner, pos, 8, "U",
                                                  body_start, collector)
            out.append(decoded)
        elif esc == "c":
            if pos >= length:
                out.append("\\c")
                break
            ctrl = inner[pos]
            pos += 1
            if ctrl == "\\":
                # Bash `ansicstr`: `\c\\` collapses to `\x1c` while `\c\'`
                # yields `\x1c'` (so skip a second `\` only, never `'`).
                if pos < length and inner[pos] == "\\":
                    pos += 1
                out.append("\x1c")
            elif ctrl == "?":
                out.append("\x7f")
            elif "a" <= ctrl <= "z":
                # ASCII-only fold: avoids `ord('ß'.upper())` -> `TypeError`.
                out.append(chr((ord(ctrl) - 32) ^ 0x40))
            elif ord(ctrl) < 0x80:
                # POSIX/Bash TOCTRL flips bit 6 (e.g. `\c@` -> `\x00`).
                out.append(chr(ord(ctrl) ^ 0x40))
            else:
                out.append("\\c" + ctrl)
        else:
            out.append("\\" + esc)
        if out and out[-1] == "\x00":
            saw_nul = True
            collector.add(
                "ansi_c_nul_byte",
                "Decoded NUL byte inside ANSI-C $'...' quote; "
                "remove NUL escape so command head cannot truncate.",
                quote_start,
                body_start + pos,
                severity=IssueSeverity.ERROR,
            )
    return ("".join(out), saw_nul)


def scan_ansi_c_quote(
    source: str,
    start: int,
    collector: IssueCollector,
    *,
    body_start: int | None = None,
) -> tuple[int, str, bool, bool]:
    """Scans Bash/Zsh ANSI-C `$'...'` starting at `$`.

    `body_start` allows `$\\<nl>'...'` where line continuations sit between
    `$` and `'`. Returns `(next_pos, literal, unterminated, saw_nul)`.
    """
    inner_start = start + 2 if body_start is None else body_start
    next_pos, inner, unterm = _frame_ansi_c_inner(source, inner_start)
    decoded, saw_nul = _decode_ansi_c_body(inner, start, inner_start, collector)
    if unterm:
        collector.has_unterminated_quote = True
        collector.add("unterminated_ansi_c_quote",
                      "Unterminated ANSI-C $'...' quote.", start, len(source))
    return (next_pos, decoded, unterm, saw_nul)


def scan_backtick(
    source: str,
    start: int,
    *,
    posix: bool,
    allow_crlf: bool = False,
    in_double_quotes: bool,
    in_heredoc: bool,
    depth: int,
    collector: IssueCollector,
) -> tuple[int, SubstitutionSpan]:
    """Scans a `` `...` `` command substitution with POSIX escape handling."""
    pos = start + 1
    length = len(source)
    inner: list[str] = []
    escapables = (BACKTICK_DQUOTE_ESCAPABLES
                  if in_double_quotes else BACKTICK_BARE_ESCAPABLES)
    while pos < length:
        ch = source[pos]
        if posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         posix,
                                         allow_crlf=allow_crlf)
            if cont:
                pos += cont
                continue
            if pos + 1 < length:
                nxt = source[pos + 1]
                inner.append(nxt if nxt in escapables else "\\" + nxt)
                pos += 2
                continue
            inner.append("\\")
            pos += 1
            continue
        if ch == "`":
            end = pos + 1
            return (
                end,
                SubstitutionSpan(
                    kind=SubstitutionKind.BACKTICK,
                    raw_text=source[start:end],
                    inner_text="".join(inner),
                    start=start,
                    end=end,
                    in_double_quotes=in_double_quotes,
                    in_heredoc=in_heredoc,
                    depth=depth,
                ),
            )
        inner.append(ch)
        pos += 1
    collector.has_unterminated_substitution = True
    collector.add("unterminated_backtick",
                  "Unterminated backtick command substitution.", start, length)
    return (
        length,
        SubstitutionSpan(
            kind=SubstitutionKind.BACKTICK,
            raw_text=source[start:length],
            inner_text="".join(inner),
            start=start,
            end=length,
            in_double_quotes=in_double_quotes,
            in_heredoc=in_heredoc,
            unterminated=True,
            depth=depth,
        ),
    )


def scan_simple_var(
    source: str,
    start: int,
    *,
    posix: bool = True,
    allow_crlf: bool = False,
    in_double_quotes: bool,
    in_heredoc: bool,
    depth: int,
) -> tuple[int, SubstitutionSpan] | None:
    """Scans `$NAME` or special param `$@`/`$?`/`$1` across `\\<nl>`."""
    length = len(source)
    nxt_pos = skip_line_continuations(source,
                                      start + 1,
                                      posix,
                                      allow_crlf=allow_crlf)
    if nxt_pos >= length:
        return None
    nxt = source[nxt_pos]
    if is_ascii_ident_start(nxt):
        name_parts = [nxt]
        pos = nxt_pos + 1
        while pos < length:
            step = skip_line_continuations(source,
                                           pos,
                                           posix,
                                           allow_crlf=allow_crlf)
            if step >= length or not is_ascii_ident_char(source[step]):
                break
            name_parts.append(source[step])
            pos = step + 1
        end = pos
        name = "".join(name_parts)
    elif nxt in SPECIAL_VAR_CHARS:
        end = nxt_pos + 1
        name = nxt
    else:
        return None
    return (
        end,
        SubstitutionSpan(
            kind=SubstitutionKind.VARIABLE,
            raw_text=source[start:end],
            inner_text=name,
            start=start,
            end=end,
            in_double_quotes=in_double_quotes,
            in_heredoc=in_heredoc,
            depth=depth,
            var_name=name,
        ),
    )
