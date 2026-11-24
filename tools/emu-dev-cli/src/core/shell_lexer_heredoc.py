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
"""Pure zero-I/O heredoc body consumer and expansion scanner.

Internal helper module; callers should import via `core.shell_lexer`.
Slices ONLY `source[body_start:body_end]` (`O(len)` vs `source[:end]` prefix
copying) and remaps nested `SubstitutionSpan` coordinates back to `source`
indices, including `<<-` leading-tab stripping so nested `$(cat <<INNER ...)`
blocks close accurately.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.shell_lexer_ast import HeredocRedirect
from core.shell_lexer_delim import (
    build_tab_stripped_body_with_map,
    consume_heredoc_body_slice,
)
from core.shell_lexer_quotes import scan_backtick
from core.shell_lexer_sub import ScanContext
from core.shell_lexer_types import (
    HEREDOC_ESCAPABLES,
    SubstitutionSpan,
)
from core.shell_lexer_util import (
    IssueCollector,
    line_continuation_len,
    map_span_offsets,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(slots=True)
class PendingHeredoc:
    """Mutable placeholder queued when `<<` / `<<-` is parsed on a line."""

    delimiter: str
    raw_delimiter: str
    strip_tabs: bool
    delimiter_quoted: bool
    operator_start: int
    operator_end: int
    fd: str | None
    fd_is_var: bool


def _shift_span_linear(
    span: SubstitutionSpan,
    delta: int,
) -> SubstitutionSpan:
    """Adds a constant `delta` offset to a span and all nested children."""
    children = tuple(_shift_span_linear(ch, delta) for ch in span.children)
    return SubstitutionSpan(
        kind=span.kind,
        raw_text=span.raw_text,
        inner_text=span.inner_text,
        start=span.start + delta,
        end=span.end + delta,
        in_double_quotes=span.in_double_quotes,
        in_heredoc=span.in_heredoc,
        unterminated=span.unterminated,
        depth=span.depth,
        var_name=span.var_name,
        children=children,
    )


def scan_heredoc_body_substitutions(
    source: str,
    body_start: int,
    body_end: int,
    *,
    strip_tabs: bool,
    posix: bool,
    allow_crlf: bool,
    strict_posix: bool,
    max_depth: int,
    collector: IssueCollector,
) -> tuple[SubstitutionSpan, ...]:
    """Extracts substitution spans from an unquoted heredoc body in O(len).

    Per POSIX 2.7.4, single and double quotes inside an unquoted heredoc body
    are literal characters (so `'$(cmd)'` STILL executes `cmd`). Backslashes
    escape only `$`, `` ` ``, `\\`, and `<newline>` continuations.
    """
    if not posix or body_start >= body_end:
        return ()
    if strip_tabs:
        buf, offset_map = build_tab_stripped_body_with_map(
            source, body_start, body_end)
        # Keep IssueCollector coordinates aligned with `source`.
        prev_map = collector.offset_map
        collector.offset_map = offset_map
    else:
        buf = source[body_start:body_end]
        offset_map = ()
        prev_map = collector.offset_map
        collector.offset_map = range(body_start, body_end + 1)

    hctx = ScanContext(
        posix=True,
        max_depth=max_depth,
        collector=collector,
        allow_crlf=allow_crlf,
        strict_posix=strict_posix,
        buf_tag=collector.alloc_buf_tag(),
    )
    subs: list[SubstitutionSpan] = []
    pos = 0
    buf_len = len(buf)
    try:
        while pos < buf_len:
            ch = buf[pos]
            if ch == "\\":
                cont = line_continuation_len(buf,
                                             pos,
                                             True,
                                             allow_crlf=allow_crlf)
                if cont:
                    pos += cont
                    continue
                if pos + 1 < buf_len and buf[pos + 1] in HEREDOC_ESCAPABLES:
                    pos += 2
                    continue
                pos += 1
                continue
            if ch == "`":
                pos, bt = scan_backtick(
                    buf,
                    pos,
                    posix=True,
                    allow_crlf=allow_crlf,
                    in_double_quotes=False,
                    in_heredoc=True,
                    depth=1,
                    collector=collector,
                )
                subs.append(bt)
                continue
            if ch == "$":
                res = hctx.scan_dollar(
                    buf,
                    pos,
                    1,
                    in_double_quotes=False,
                    in_heredoc=True,
                )
                if res is not None:
                    pos, span = res
                    subs.append(span)
                    continue
            pos += 1
    finally:
        collector.offset_map = prev_map

    if strip_tabs:
        return tuple(map_span_offsets(s, source, offset_map) for s in subs)
    return tuple(_shift_span_linear(s, body_start) for s in subs)


def resolve_pending_heredoc(
    source: str,
    pending: PendingHeredoc,
    body_start: int,
    *,
    posix: bool,
    allow_crlf: bool,
    strict_posix: bool,
    max_depth: int,
    collector: IssueCollector,
) -> tuple[int, HeredocRedirect]:
    """Reads one heredoc body starting at `body_start` and returns next pos."""
    (
        body_end,
        close_start,
        close_end,
        next_pos,
        body_text,
        unterminated,
    ) = consume_heredoc_body_slice(
        source,
        body_start,
        pending.delimiter,
        pending.strip_tabs,
        allow_crlf=allow_crlf,
        collector=collector,
    )
    raw_body = source[body_start:body_end]
    if unterminated:
        collector.has_unterminated_heredoc = True
        collector.add(
            "unterminated_heredoc",
            f"Unterminated here-document delimited by {pending.delimiter!r}.",
            pending.operator_start,
            len(source),
        )
    subs: tuple[SubstitutionSpan, ...] = ()
    if not pending.delimiter_quoted and body_end > body_start:
        subs = scan_heredoc_body_substitutions(
            source,
            body_start,
            body_end,
            strip_tabs=pending.strip_tabs,
            posix=posix,
            allow_crlf=allow_crlf,
            strict_posix=strict_posix,
            max_depth=max_depth,
            collector=collector,
        )
    return (
        next_pos,
        HeredocRedirect(
            delimiter=pending.delimiter,
            raw_delimiter=pending.raw_delimiter,
            strip_tabs=pending.strip_tabs,
            delimiter_quoted=pending.delimiter_quoted,
            body_text=body_text,
            raw_body_text=raw_body,
            operator_start=pending.operator_start,
            operator_end=pending.operator_end,
            body_start=body_start,
            body_end=body_end,
            closing_line_start=close_start,
            closing_line_end=close_end,
            fd=pending.fd,
            fd_is_var=pending.fd_is_var,
            substitutions=subs,
            unterminated=unterminated,
        ),
    )


def finalize_unfed_heredoc(
    pending: PendingHeredoc,
    source_len: int,
    collector: IssueCollector,
) -> HeredocRedirect:
    """Marks a heredoc whose line ended at EOF without any trailing newline."""
    collector.has_unterminated_heredoc = True
    collector.add(
        "unterminated_heredoc",
        f"Here-document delimited by {pending.delimiter!r} missing newline "
        "and body before EOF.",
        pending.operator_start,
        source_len,
    )
    return HeredocRedirect(
        delimiter=pending.delimiter,
        raw_delimiter=pending.raw_delimiter,
        strip_tabs=pending.strip_tabs,
        delimiter_quoted=pending.delimiter_quoted,
        body_text="",
        raw_body_text="",
        operator_start=pending.operator_start,
        operator_end=pending.operator_end,
        body_start=source_len,
        body_end=source_len,
        closing_line_start=source_len,
        closing_line_end=source_len,
        fd=pending.fd,
        fd_is_var=pending.fd_is_var,
        substitutions=(),
        unterminated=True,
    )
