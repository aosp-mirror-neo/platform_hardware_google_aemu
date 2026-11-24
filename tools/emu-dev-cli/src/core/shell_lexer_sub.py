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
"""Pure zero-I/O `ScanContext` dispatching quotes and memoized substitutions.

Internal helper module; callers should import via `core.shell_lexer`.
Allocated once per `lex_shell_command` call (and once per heredoc slice),
avoiding per-expansion closure allocations and memoizing `$((...))` probes so
backtracking stays `O(N)` instead of exponential `O(2^depth)`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.shell_lexer_cmdsub import scan_command_sub_body
from core.shell_lexer_expand import (
    scan_arith_sub_body,
    scan_param_expansion_body,
)
from core.shell_lexer_quotes import scan_backtick, scan_simple_var
from core.shell_lexer_types import (
    DQUOTE_ESCAPABLES,
    DoubleQuoteScanResult,
    IssueSeverity,
    SubstitutionKind,
    SubstitutionSpan,
)
from core.shell_lexer_util import (
    IssueCollector,
    line_continuation_len,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(slots=True)
class ScanContext:
    """Shared per-invocation scanner configuration and dispatch hub."""

    posix: bool
    max_depth: int
    collector: IssueCollector
    allow_crlf: bool = False
    strict_posix: bool = False
    buf_tag: int = 0

    def scan_dquote(
        self,
        source: str,
        start: int,
        depth: int,
        *,
        is_locale: bool = False,
        quote_off: int | None = None,
    ) -> DoubleQuoteScanResult:
        """Scans `"..."` or `$"..."` (`is_locale=True`)."""
        length = len(source)
        open_end = ((start + 2 if is_locale else start +
                     1) if quote_off is None else quote_off)
        pos = open_end
        lit_parts: list[str] = []
        subs: list[SubstitutionSpan] = []
        has_dynamic = is_locale
        has_backslash = False
        inner_depth = depth + (1 if is_locale else 0)
        while pos < length:
            ch = source[pos]
            if ch == '"':
                end = pos + 1
                if is_locale:
                    span = SubstitutionSpan(
                        kind=SubstitutionKind.LOCALE_QUOTE,
                        raw_text=source[start:end],
                        inner_text=source[open_end:pos],
                        start=start,
                        end=end,
                        depth=depth,
                        children=tuple(subs),
                    )
                    return DoubleQuoteScanResult(end, None, (span,),
                                                 has_backslash, False)
                lit = None if has_dynamic else "".join(lit_parts)
                return DoubleQuoteScanResult(end, lit, tuple(subs),
                                             has_backslash, False)
            if self.posix and ch == "\\":
                cont = line_continuation_len(source,
                                             pos,
                                             True,
                                             allow_crlf=self.allow_crlf)
                if cont:
                    pos += cont
                    continue
                if (not self.allow_crlf and pos + 2 < length and
                        source[pos + 1] == "\r" and source[pos + 2] == "\n"):
                    self.collector.add(
                        "crlf_ambiguity",
                        "Backslash before CRLF (`\\r\\n`) inside double quote; "
                        "normalize line endings to LF.",
                        pos,
                        pos + 3,
                        severity=IssueSeverity.ERROR,
                    )
                if pos + 1 < length:
                    nxt = source[pos + 1]
                    if nxt in DQUOTE_ESCAPABLES:
                        has_backslash = True
                        lit_parts.append(nxt)
                    else:
                        lit_parts.append("\\" + nxt)
                    pos += 2
                    continue
                lit_parts.append("\\")
                pos += 1
                continue
            if self.posix and ch == "`":
                pos, bt_span = scan_backtick(
                    source,
                    pos,
                    posix=True,
                    allow_crlf=self.allow_crlf,
                    in_double_quotes=True,
                    in_heredoc=False,
                    depth=inner_depth,
                    collector=self.collector,
                )
                subs.append(bt_span)
                has_dynamic = True
                continue
            if self.posix and ch == "$":
                res = self.scan_dollar(source,
                                       pos,
                                       inner_depth,
                                       in_double_quotes=True,
                                       in_heredoc=False)
                if res is not None:
                    pos, span = res
                    subs.append(span)
                    has_dynamic = True
                    continue
            lit_parts.append(ch)
            pos += 1
        self.collector.has_unterminated_quote = True
        self.collector.add(
            "unterminated_locale_quote"
            if is_locale else "unterminated_double_quote",
            ("Unterminated locale $\"...\" quote."
             if is_locale else "Unterminated double-quoted string."),
            start,
            length,
        )
        if is_locale:
            span = SubstitutionSpan(
                kind=SubstitutionKind.LOCALE_QUOTE,
                raw_text=source[start:length],
                inner_text=source[open_end:length],
                start=start,
                end=length,
                unterminated=True,
                depth=depth,
                children=tuple(subs),
            )
            return DoubleQuoteScanResult(length, None, (span,), has_backslash,
                                         True)
        lit = None if has_dynamic else "".join(lit_parts)
        return DoubleQuoteScanResult(length, lit, tuple(subs), has_backslash,
                                     True)

    def scan_cmdsub(
        self,
        source: str,
        start: int,
        depth: int,
        *,
        kind: SubstitutionKind,
        body_start: int | None = None,
        in_double_quotes: bool = False,
        in_heredoc: bool = False,
    ) -> tuple[int, SubstitutionSpan]:
        """Scans balanced `$(...)`, `<(...)`, or `>(...)`."""
        b_start = start + 2 if body_start is None else body_start
        return scan_command_sub_body(
            source,
            start,
            body_start=b_start,
            kind=kind,
            ctx=self,
            in_double_quotes=in_double_quotes,
            in_heredoc=in_heredoc,
            depth=depth,
        )

    def scan_dollar(
        self,
        source: str,
        start: int,
        depth: int,
        *,
        in_double_quotes: bool = False,
        in_heredoc: bool = False,
    ) -> tuple[int, SubstitutionSpan] | None:
        """Dispatches `$((...))`, `$(...)`, `${...}`, and `$var` expansions."""
        length = len(source)
        # Skip POSIX `\<nl>` line continuations between `$` and `(`, `{`, etc.
        nxt_pos = skip_line_continuations(source,
                                          start + 1,
                                          self.posix,
                                          allow_crlf=self.allow_crlf)
        if nxt_pos >= length:
            return None
        nxt = source[nxt_pos]
        if nxt == "(":
            p2 = skip_line_continuations(source,
                                         nxt_pos + 1,
                                         self.posix,
                                         allow_crlf=self.allow_crlf)
            if p2 < length and source[p2] == "(":
                memo_key = (self.buf_tag, start, in_double_quotes, in_heredoc,
                            depth)
                cached = self.collector.sub_memo.get(memo_key)
                if cached is not None:
                    end_pos, span, issues_d, flags_d = cached
                    self.collector.replay_delta(issues_d, flags_d)
                    return (end_pos, span)
                snap_i = len(self.collector.issues)
                snap_f = self.collector.snapshot_flags()
                res = scan_arith_sub_body(
                    source,
                    start,
                    body_start=p2 + 1,
                    cmdsub_body_start=nxt_pos + 1,
                    ctx=self,
                    in_double_quotes=in_double_quotes,
                    in_heredoc=in_heredoc,
                    depth=depth,
                )
                self.collector.sub_memo[memo_key] = (
                    res[0],
                    res[1],
                    tuple(self.collector.issues[snap_i:]),
                    self.collector.diff_flags(snap_f),
                )
                return res
            return self.scan_cmdsub(
                source,
                start,
                depth,
                kind=SubstitutionKind.COMMAND,
                body_start=nxt_pos + 1,
                in_double_quotes=in_double_quotes,
                in_heredoc=in_heredoc,
            )
        if nxt == "{":
            return scan_param_expansion_body(
                source,
                start,
                body_start=nxt_pos + 1,
                ctx=self,
                in_double_quotes=in_double_quotes,
                in_heredoc=in_heredoc,
                depth=depth,
            )
        return scan_simple_var(
            source,
            start,
            posix=self.posix,
            allow_crlf=self.allow_crlf,
            in_double_quotes=in_double_quotes,
            in_heredoc=in_heredoc,
            depth=depth,
        )
