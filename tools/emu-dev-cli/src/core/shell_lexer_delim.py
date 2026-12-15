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
"""Pure zero-I/O heredoc delimiter word and body-slice scanners.

Internal helper module; callers should import via `core.shell_lexer`.
Handles only `<<` / `<<-` delimiter parsing and closing-line scanning.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.shell_lexer_quotes import scan_ansi_c_quote, scan_single_quote
from core.shell_lexer_types import (
    DQUOTE_ESCAPABLES,
    IssueSeverity,
    POSIX_BLANK_CHARS,
    WORD_STOP_CHARS,
)
from core.shell_lexer_util import (
    IssueCollector,
    line_continuation_len,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True, slots=True)
class HeredocDelimResult:
    """Parsed delimiter word following `<<` or `<<-`."""

    word_start: int
    next_pos: int
    delimiter: str
    raw_delimiter: str
    has_quotes: bool
    has_backslash_escape: bool
    missing: bool

    @property
    def is_quoted(self) -> bool:
        """Returns True iff any quote or backslash escape appeared."""
        return self.has_quotes or self.has_backslash_escape


def _consume_delim_dquote(
    source: str,
    pos: int,
    posix: bool,
    allow_crlf: bool,
    buf: list[str],
    collector: IssueCollector,
    quote_start: int,
) -> int:
    """Consumes literal content inside a double-quoted heredoc delimiter."""
    length = len(source)
    while pos < length:
        ch = source[pos]
        if ch == '"':
            return pos + 1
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
                buf.append(nxt if nxt in DQUOTE_ESCAPABLES else "\\" + nxt)
                pos += 2
                continue
        buf.append(ch)
        pos += 1
    collector.has_unterminated_quote = True
    collector.add(
        "unterminated_double_quote",
        "Unterminated double-quoted heredoc delimiter.",
        quote_start,
        length,
    )
    return length


def parse_heredoc_delimiter(
    source: str,
    start: int,
    posix: bool,
    collector: IssueCollector,
    *,
    allow_crlf: bool = False,
) -> HeredocDelimResult:
    """Reads a heredoc delimiter word after `<<` / `<<-`.

    Per POSIX 2.7.4, `\\<newline>` line continuations are removed before quote
    detection, so `<<E\\<nl>OF` stays unquoted (`is_quoted == False`). Tracks
    `has_quotes` and `has_backslash_escape` separately so `<<\\EOF` populates
    accurate token metadata without conflating quotes with escapes.
    """
    length = len(source)
    pos = start
    while pos < length:
        if source[pos] in POSIX_BLANK_CHARS:
            pos += 1
            continue
        cont = line_continuation_len(source, pos, posix, allow_crlf=allow_crlf)
        if cont:
            pos += cont
            continue
        break
    word_start = pos
    if (pos >= length or source[pos] in WORD_STOP_CHARS or source[pos] == "#" or
        (allow_crlf and source[pos] == "\r" and pos + 1 < length and
         source[pos + 1] == "\n")):
        return HeredocDelimResult(pos, pos, "", "", False, False, True)
    buf: list[str] = []
    has_quotes = False
    has_backslash = False
    while pos < length:
        ch = source[pos]
        if ch in WORD_STOP_CHARS:
            break
        if (allow_crlf and ch == "\r" and pos + 1 < length and
                source[pos + 1] == "\n"):
            break
        if posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         posix,
                                         allow_crlf=allow_crlf)
            if cont:
                pos += cont
                continue
            if (not allow_crlf and pos + 2 < length and
                    source[pos + 1] == "\r" and source[pos + 2] == "\n"):
                collector.add(
                    "crlf_ambiguity",
                    "Backslash before CRLF (`\\r\\n`) in heredoc delimiter; "
                    "normalize line endings to LF.",
                    pos,
                    pos + 3,
                    severity=IssueSeverity.ERROR,
                )
            has_backslash = True
            if pos + 1 < length:
                buf.append(source[pos + 1])
                pos += 2
            else:
                collector.add(
                    "trailing_backslash",
                    "Trailing backslash in heredoc delimiter.",
                    pos,
                    length,
                )
                pos += 1
            continue
        if ch == "'":
            has_quotes = True
            pos, lit, _ = scan_single_quote(source, pos, collector)
            buf.append(lit)
            continue
        if ch == '"':
            has_quotes = True
            pos = _consume_delim_dquote(source, pos + 1, posix, allow_crlf, buf,
                                        collector, pos)
            continue
        if posix and ch == "$":
            nxt_p = skip_line_continuations(source,
                                            pos + 1,
                                            True,
                                            allow_crlf=allow_crlf)
            if nxt_p < length and source[nxt_p] == "'":
                has_quotes = True
                pos, lit, _, _ = scan_ansi_c_quote(source,
                                                   pos,
                                                   collector,
                                                   body_start=nxt_p + 1)
                buf.append(lit)
                continue
            if nxt_p < length and source[nxt_p] == '"':
                has_quotes = True
                pos = _consume_delim_dquote(source, nxt_p + 1, posix,
                                            allow_crlf, buf, collector, pos)
                continue
        buf.append(ch)
        pos += 1
    return HeredocDelimResult(
        word_start=word_start,
        next_pos=pos,
        delimiter="".join(buf),
        raw_delimiter=source[word_start:pos],
        has_quotes=has_quotes,
        has_backslash_escape=has_backslash,
        missing=False,
    )


def consume_heredoc_body_slice(
    source: str,
    body_start: int,
    delimiter: str,
    strip_tabs: bool,
    *,
    allow_crlf: bool = False,
    collector: IssueCollector | None = None,
) -> tuple[int, int, int, int, str, bool]:
    """Scans heredoc lines from `body_start` until exact closing `delimiter`.

    Returns `(body_end, close_start, close_end, next_pos, body_text,
    unterminated)`. For `strip_tabs=True` (`<<-`), ONLY leading `\\t` tabs
    are stripped when matching the closing line and normalizing `body_text`.
    Under default LF-only POSIX mode (`allow_crlf=False`), trailing `\\r` is
    NOT stripped (preventing `EOF\\r\\n` desync with `bash`/`dash`); when a
    line differs from `delimiter` solely by trailing `\\r`, records a
    fail-closed `crlf_heredoc_delimiter` error.
    """
    length = len(source)
    pos = body_start
    norm_lines: list[str] = []
    while pos < length:
        lf = source.find("\n", pos)
        line_end = length if lf == -1 else lf
        line_next = length if lf == -1 else lf + 1
        line_body = source[pos:line_end]
        if allow_crlf and line_body.endswith("\r"):
            line_cmp = line_body[:-1]
        else:
            line_cmp = line_body
            if (collector is not None and line_body.endswith("\r")):
                cr_cand = (line_body[:-1].lstrip("\t")
                           if strip_tabs else line_body[:-1])
                if cr_cand == delimiter:
                    collector.add(
                        "crlf_heredoc_delimiter",
                        f"Heredoc line {line_body!r} carries a trailing '\\r' "
                        f"matching delimiter {delimiter!r}; convert CRLF to LF "
                        "or pass allow_crlf=True explicitly.",
                        pos,
                        line_end,
                        severity=IssueSeverity.ERROR,
                    )
        candidate = line_cmp.lstrip("\t") if strip_tabs else line_cmp
        if candidate == delimiter:
            body_text = ("".join(norm_lines)
                         if strip_tabs else source[body_start:pos])
            return (pos, pos, line_next, line_next, body_text, False)
        if strip_tabs:
            norm_lines.append(source[pos:line_next].lstrip("\t"))
        pos = line_next
    body_text = "".join(norm_lines) if strip_tabs else source[body_start:length]
    return (length, length, length, length, body_text, True)


def build_tab_stripped_body_with_map(
    source: str,
    body_start: int,
    body_end: int,
) -> tuple[str, tuple[int, ...]]:
    """Strips leading `\\t` per line while mapping offsets back to `source`.

    `offset_map[i]` gives the original `source` index for character `i` of the
    stripped string, with a sentinel entry `body_end` at `offset_map[len]`.
    """
    out_chars: list[str] = []
    omap: list[int] = []
    pos = body_start
    while pos < body_end:
        lf = source.find("\n", pos, body_end)
        line_next = body_end if lf == -1 else lf + 1
        cur = pos
        while cur < line_next and source[cur] == "\t":
            cur += 1
        if cur < line_next:
            out_chars.append(source[cur:line_next])
            omap.extend(range(cur, line_next))
        pos = line_next
    omap.append(body_end)
    return ("".join(out_chars), tuple(omap))
