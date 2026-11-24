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
"""Pure zero-I/O line index, issue collector, and ASCII lexical helpers.

Internal helper module; callers should import via `core.shell_lexer`.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from typing import Final, Protocol

from core.shell_lexer_types import (DoubleQuoteScanResult, IssueSeverity,
                                    MAX_ALLOWED_NESTING_DEPTH,
                                    SPECIAL_VAR_CHARS, ShellLexIssue,
                                    SubstitutionKind, SubstitutionSpan)

__PURE_ZERO_IO__: Final[bool] = True

FlagTuple = tuple[bool, bool, bool, bool, bool]
SubMemoEntry = tuple[int, SubstitutionSpan, tuple[ShellLexIssue, ...],
                     FlagTuple]
SubMemoKey = tuple[int, int, bool, bool, int]

# Parameter-expansion binary modifier starters that consume a suffix after
# special variable names like `#` (`${#-default}`, `${#?msg}`).
_PARAM_MOD_CHARS: Final[frozenset[str]] = frozenset({"-", "=", "?", "+", ":"})


class LineIndex:
    """Pure O(log L) line/column mapper over a single input string."""

    __slots__ = ("_line_starts",)

    def __init__(self, source: str) -> None:
        starts = [0]
        idx = source.find("\n")
        while idx != -1:
            starts.append(idx + 1)
            idx = source.find("\n", idx + 1)
        self._line_starts: tuple[int, ...] = tuple(starts)

    def line_col(self, offset: int) -> tuple[int, int]:
        """Returns 1-based `(line, column)` for character offset `offset`."""
        safe_off = max(0, offset)
        line_idx = bisect_right(self._line_starts, safe_off) - 1
        line_start = self._line_starts[max(0, line_idx)]
        return (line_idx + 1, (safe_off - line_start) + 1)


class IssueCollector:
    """Mutable issue/flag/memo accumulator finalized into `ShellLexResult`."""

    __slots__ = ("arith_pair_memo", "exceeded_nesting_depth",
                 "has_unclosed_compound", "has_unterminated_heredoc",
                 "has_unterminated_quote", "has_unterminated_substitution",
                 "issues", "line_index", "offset_map", "sub_memo",
                 "_next_buf_tag")

    def __init__(self, source: str) -> None:
        self.line_index = LineIndex(source)
        self.issues: list[ShellLexIssue] = []
        self.has_unterminated_quote: bool = False
        self.has_unterminated_heredoc: bool = False
        self.has_unterminated_substitution: bool = False
        self.has_unclosed_compound: bool = False
        self.exceeded_nesting_depth: bool = False
        # Memo caches keep speculative arithmetic backtracking strictly O(N).
        self.sub_memo: dict[SubMemoKey, SubMemoEntry] = {}
        self.arith_pair_memo: dict[tuple[int, int], int | None] = {}
        self.offset_map: Sequence[int] | None = None
        self._next_buf_tag: int = 1

    def alloc_buf_tag(self) -> int:
        """Returns a fresh cache tag isolating heredoc slice offsets."""
        tag = self._next_buf_tag
        self._next_buf_tag += 1
        return tag

    def map_offset(self, pos: int) -> int:
        """Maps a local buffer offset back to the root `source` index."""
        omap = self.offset_map
        if omap is None or not omap:
            return pos
        if pos <= 0:
            return omap[0]
        if pos >= len(omap):
            return omap[-1]
        return omap[pos]

    def add(self,
            kind: str,
            message: str,
            start: int,
            end: int,
            *,
            severity: IssueSeverity | str = IssueSeverity.ERROR) -> None:
        """Records a structured error or warning with 1-based line/column."""
        src_start = self.map_offset(start)
        src_end = self.map_offset(end)
        line, col = self.line_index.line_col(src_start)
        self.issues.append(
            ShellLexIssue(kind=kind,
                          message=message,
                          start=src_start,
                          end=src_end,
                          line=line,
                          column=col,
                          severity=severity))

    def snapshot_flags(self) -> FlagTuple:
        """Captures boolean error flags for arithmetic backtrack safety."""
        return (self.has_unterminated_quote, self.has_unterminated_heredoc,
                self.has_unterminated_substitution, self.has_unclosed_compound,
                self.exceeded_nesting_depth)

    def restore_to(self, count: int, flags: FlagTuple) -> None:
        """Rolls back speculative issues after arithmetic backtrack."""
        del self.issues[count:]
        (self.has_unterminated_quote, self.has_unterminated_heredoc,
         self.has_unterminated_substitution, self.has_unclosed_compound,
         self.exceeded_nesting_depth) = flags

    def diff_flags(self, before: FlagTuple) -> FlagTuple:
        """Returns newly set flags relative to snapshot `before`."""
        now = self.snapshot_flags()
        return (now[0] and not before[0], now[1] and not before[1], now[2] and
                not before[2], now[3] and not before[3], now[4] and
                not before[4])

    def replay_delta(self, issues_delta: tuple[ShellLexIssue, ...],
                     flags_delta: FlagTuple) -> None:
        """Replays memoized issues and flags from a cached scan."""
        if issues_delta:
            self.issues.extend(issues_delta)
        self.has_unterminated_quote |= flags_delta[0]
        self.has_unterminated_heredoc |= flags_delta[1]
        self.has_unterminated_substitution |= flags_delta[2]
        self.has_unclosed_compound |= flags_delta[3]
        self.exceeded_nesting_depth |= flags_delta[4]


def newline_len(source: str, pos: int, *, allow_crlf: bool = False) -> int:
    """Returns newline slice length (`\\n` only unless `allow_crlf=True`)."""
    if pos >= len(source):
        return 0
    ch = source[pos]
    if ch == "\n":
        return 1
    if (allow_crlf and ch == "\r" and pos + 1 < len(source) and
            source[pos + 1] == "\n"):
        return 2
    return 0


def line_continuation_len(source: str,
                          pos: int,
                          posix: bool,
                          *,
                          allow_crlf: bool = False) -> int:
    """Returns slice length of `\\<LF>` (or `\\<CRLF>` when `allow_crlf`)."""
    if not posix or pos >= len(source) or source[pos] != "\\":
        return 0
    nl = newline_len(source, pos + 1, allow_crlf=allow_crlf)
    return 1 + nl if nl else 0


def skip_line_continuations(source: str,
                            pos: int,
                            posix: bool,
                            *,
                            allow_crlf: bool = False) -> int:
    """Skips zero or more contiguous `\\<newline>` continuations."""
    if not posix:
        return pos
    while True:
        step = line_continuation_len(source, pos, posix, allow_crlf=allow_crlf)
        if not step:
            return pos
        pos += step


def match_prefix_cont(source: str,
                      pos: int,
                      ops: Sequence[str],
                      posix: bool,
                      *,
                      allow_crlf: bool = False) -> tuple[str, int] | None:
    """Matches longest operator in `ops` spanning `\\<newline>` continuations.

    Returns `(canonical_op, end_pos)` so e.g. `&\\<nl>&` resolves to `&&`.
    """
    length = len(source)
    for op in ops:
        if source.startswith(op, pos):
            return (op, pos + len(op))
        if not posix or pos >= length or source[pos] != op[0]:
            continue
        cur = pos + 1
        matched = True
        for ch in op[1:]:
            cur = skip_line_continuations(source,
                                          cur,
                                          True,
                                          allow_crlf=allow_crlf)
            if cur >= length or source[cur] != ch:
                matched = False
                break
            cur += 1
        if matched:
            return (op, cur)
    return None


def scan_comment_end(source: str, pos: int, *, allow_crlf: bool = False) -> int:
    """Returns the index right before the line ending terminating a comment."""
    lf = source.find("\n", pos)
    if lf == -1:
        return len(source)
    if allow_crlf and lf > pos and source[lf - 1] == "\r":
        return lf - 1
    return lf


def make_depth_exceeded_span(kind: SubstitutionKind, source: str, start: int,
                             body_start: int, in_double_quotes: bool,
                             in_heredoc: bool, depth: int,
                             collector: IssueCollector,
                             max_depth: int) -> tuple[int, SubstitutionSpan]:
    """Fails closed in O(1) when nesting exceeds `max_depth`."""
    end = len(source)
    collector.exceeded_nesting_depth = True
    collector.has_unterminated_substitution = True
    collector.add(
        "nesting_depth_exceeded",
        f"Shell nesting depth ({depth}) exceeded maximum ({max_depth}) at "
        f"offset {start}; simplify nesting or raise max_depth "
        f"(up to {MAX_ALLOWED_NESTING_DEPTH}).",
        start,
        end,
    )
    return (end,
            SubstitutionSpan(kind=kind,
                             raw_text=source[start:end],
                             inner_text=source[body_start:end],
                             start=start,
                             end=end,
                             in_double_quotes=in_double_quotes,
                             in_heredoc=in_heredoc,
                             unterminated=True,
                             depth=depth))


def map_span_offsets(span: SubstitutionSpan, root_source: str,
                     offset_map: Sequence[int]) -> SubstitutionSpan:
    """Maps span offsets and children from a sliced buffer to `root_source`."""
    max_i = len(offset_map) - 1
    src_start = offset_map[min(max(span.start, 0), max_i)]
    src_end = offset_map[min(max(span.end, 0), max_i)]
    children = tuple(
        map_span_offsets(ch, root_source, offset_map) for ch in span.children)
    return SubstitutionSpan(kind=span.kind,
                            raw_text=root_source[src_start:src_end],
                            inner_text=span.inner_text,
                            start=src_start,
                            end=src_end,
                            in_double_quotes=span.in_double_quotes,
                            in_heredoc=span.in_heredoc,
                            unterminated=span.unterminated,
                            depth=span.depth,
                            var_name=span.var_name,
                            children=children)


def is_ascii_ident_start(ch: str) -> bool:
    """Returns True for ASCII `[A-Za-z_]` identifier start characters."""
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ch == "_"


def is_ascii_ident_char(ch: str) -> bool:
    """Returns True for ASCII `[A-Za-z0-9_]` identifier body characters."""
    return is_ascii_ident_start(ch) or ("0" <= ch <= "9")


class ScanDispatcher(Protocol):
    """Shared per-invocation scanner context avoiding per-call closures."""

    posix: bool
    allow_crlf: bool
    strict_posix: bool
    max_depth: int
    buf_tag: int
    collector: IssueCollector

    def scan_dquote(self,
                    source: str,
                    start: int,
                    depth: int,
                    *,
                    is_locale: bool = False,
                    quote_off: int | None = None) -> DoubleQuoteScanResult:
        """Scans `"..."` or `$"..."`."""

    def scan_dollar(
            self,
            source: str,
            start: int,
            depth: int,
            *,
            in_double_quotes: bool = False,
            in_heredoc: bool = False) -> tuple[int, SubstitutionSpan] | None:
        """Dispatches `$((...))`, `$(...)`, `${...}`, and `$var`."""

    def scan_cmdsub(self,
                    source: str,
                    start: int,
                    depth: int,
                    *,
                    kind: SubstitutionKind,
                    body_start: int | None = None,
                    in_double_quotes: bool = False,
                    in_heredoc: bool = False) -> tuple[int, SubstitutionSpan]:
        """Scans `$(...)`, `<(...)`, or `>(...)`."""


def split_assignment_prefix(raw_word: str) -> tuple[str, bool, int] | None:
    """Extracts `(name, is_append, value_idx)` for `NAME[sub]=` / `NAME+=`."""
    if not raw_word or not is_ascii_ident_start(raw_word[0]):
        return None
    idx = 1
    length = len(raw_word)
    while idx < length and is_ascii_ident_char(raw_word[idx]):
        idx += 1
    name_end = idx
    # Support Bash indexed/associative array element syntax (`a[0]=1`).
    if idx < length and raw_word[idx] == "[":
        depth = 1
        idx += 1
        while idx < length and depth > 0:
            if raw_word[idx] == "[":
                depth += 1
            elif raw_word[idx] == "]":
                depth -= 1
            idx += 1
        if depth != 0:
            return None
        name_end = idx
    if idx < length and raw_word[idx] == "=":
        return (raw_word[:name_end], False, idx + 1)
    if (idx + 1 < length and raw_word[idx] == "+" and raw_word[idx + 1] == "="):
        return (raw_word[:name_end], True, idx + 2)
    return None


def extract_param_var_name(inner: str) -> str | None:
    """Extracts the primary variable name from the body of `${...}`."""
    if not inner:
        return None
    idx = 0
    if inner[0] in ("#", "!"):
        if len(inner) == 1:
            return inner[0]
        nxt = inner[1]
        # `${#-default}`, `${#-}`, `${#?msg}`, `${#:-0}` expand special var `$#`
        # (POSIX 2.6.2); same for `${!-default}`.
        if nxt in _PARAM_MOD_CHARS:
            return inner[0]
        idx = 1
    first = inner[idx]
    if is_ascii_ident_start(first):
        end = idx + 1
        while end < len(inner) and is_ascii_ident_char(inner[end]):
            end += 1
        return inner[idx:end]
    if first in SPECIAL_VAR_CHARS:
        if "0" <= first <= "9":
            end = idx + 1
            while end < len(inner) and "0" <= inner[end] <= "9":
                end += 1
            return inner[idx:end]
        return first
    return None
