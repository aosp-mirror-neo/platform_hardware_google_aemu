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
"""Pure zero-I/O Phase-1 token helpers (NUL scan, fd prefix, heredoc queue).

Internal helper module; callers should import via `core.shell_lexer`.
"""

from __future__ import annotations

from typing import Final

from core.shell_lexer_delim import parse_heredoc_delimiter
from core.shell_lexer_heredoc import PendingHeredoc
from core.shell_lexer_types import (
    IssueSeverity,
    MAX_NUL_BYTE_ISSUES,
    ShellToken,
    TokenKind,
)
from core.shell_lexer_util import (
    IssueCollector,
    is_ascii_ident_char,
    is_ascii_ident_start,
    skip_line_continuations,
)

__PURE_ZERO_IO__: Final[bool] = True


def scan_raw_nul_bytes(command: str, collector: IssueCollector) -> None:
    """Records bounded fail-closed errors for raw `\\x00` bytes anywhere."""
    found = 0
    idx = command.find("\x00")
    while idx != -1:
        if found < MAX_NUL_BYTE_ISSUES:
            collector.add(
                "nul_byte",
                "Unexpected NUL byte inside shell command; strip NUL bytes "
                "before execution.",
                idx,
                idx + 1,
                severity=IssueSeverity.ERROR)
            found += 1
        else:
            collector.add(
                "nul_byte_truncated",
                f"Additional NUL bytes omitted after {MAX_NUL_BYTE_ISSUES}.",
                idx,
                len(command),
                severity=IssueSeverity.ERROR)
            return
        idx = command.find("\x00", idx + 1)


def match_fd_prefix(
    source: str,
    pos: int,
    *,
    posix: bool,
    allow_crlf: bool,
) -> tuple[int, str, str | None] | None:
    """Matches numeric or `{var}` fd before `<`/`>` across `\\<nl>`."""
    length = len(source)
    ch = source[pos]
    if "0" <= ch <= "9":
        digits = [ch]
        cur = pos + 1
        while cur < length:
            nxt = skip_line_continuations(source,
                                          cur,
                                          posix,
                                          allow_crlf=allow_crlf)
            if nxt < length and "0" <= source[nxt] <= "9":
                digits.append(source[nxt])
                cur = nxt + 1
            else:
                break
        op_pos = skip_line_continuations(source,
                                         cur,
                                         posix,
                                         allow_crlf=allow_crlf)
        if op_pos < length and source[op_pos] in ("<", ">"):
            # Do not treat `2<(cmd)` as a numeric fd redirect: `<(` is a
            # process substitution operand, not a redirection operator.
            after_op = skip_line_continuations(source,
                                               op_pos + 1,
                                               posix,
                                               allow_crlf=allow_crlf)
            if not (after_op < length and source[after_op] == "("):
                return (op_pos, "".join(digits), None)
        return None
    if ch == "{":
        cur = skip_line_continuations(source,
                                      pos + 1,
                                      posix,
                                      allow_crlf=allow_crlf)
        if cur >= length or not is_ascii_ident_start(source[cur]):
            return None
        name_chars = [source[cur]]
        cur += 1
        while cur < length:
            nxt = skip_line_continuations(source,
                                          cur,
                                          posix,
                                          allow_crlf=allow_crlf)
            if nxt < length and is_ascii_ident_char(source[nxt]):
                name_chars.append(source[nxt])
                cur = nxt + 1
            else:
                cur = nxt
                break
        if cur >= length or source[cur] != "}":
            return None
        op_pos = skip_line_continuations(source,
                                         cur + 1,
                                         posix,
                                         allow_crlf=allow_crlf)
        if op_pos < length and source[op_pos] in ("<", ">"):
            # Exclude `{fd}<(cmd)` process substitution operands.
            after_op = skip_line_continuations(source,
                                               op_pos + 1,
                                               posix,
                                               allow_crlf=allow_crlf)
            if not (after_op < length and source[after_op] == "("):
                var_name = "".join(name_chars)
                return (op_pos, "{" + var_name + "}", var_name)
    return None


def queue_heredoc(
    source: str,
    tok_idx: int,
    pos: int,
    *,
    start_off: int,
    op_end: int,
    strip_tabs: bool,
    fd_text: str | None,
    fd_is_var: bool,
    posix: bool,
    allow_crlf: bool,
    pending_heredocs: list[tuple[int, PendingHeredoc]],
    heredoc_delim_toks: dict[int, ShellToken],
    collector: IssueCollector,
) -> int:
    """Parses the heredoc delimiter word and registers a pending body read."""
    res = parse_heredoc_delimiter(source,
                                  pos,
                                  posix,
                                  collector,
                                  allow_crlf=allow_crlf)
    if res.missing:
        collector.add("missing_heredoc_delimiter",
                      "Here-document operator missing delimiter word.",
                      start_off, op_end)
        return res.next_pos
    line, col = collector.line_index.line_col(res.word_start)
    has_nul = "\x00" in res.raw_delimiter or "\x00" in res.delimiter
    heredoc_delim_toks[tok_idx] = ShellToken(
        kind=TokenKind.WORD,
        raw_text=res.raw_delimiter,
        start=res.word_start,
        end=res.next_pos,
        unquoted_literal_value=None if has_nul else res.delimiter,
        line=line,
        column=col,
        has_quotes=res.has_quotes,
        has_backslash_escape=res.has_backslash_escape,
        has_nul_byte=has_nul)
    pending_heredocs.append((tok_idx,
                             PendingHeredoc(delimiter=res.delimiter,
                                            raw_delimiter=res.raw_delimiter,
                                            strip_tabs=strip_tabs,
                                            delimiter_quoted=res.is_quoted,
                                            operator_start=start_off,
                                            operator_end=op_end,
                                            fd=fd_text,
                                            fd_is_var=fd_is_var)))
    return res.next_pos


def emit_redirect_token(
    command: str,
    tokens: list[ShellToken],
    start: int,
    op_end: int,
    op: str,
    fd_text: str | None,
    fd_var: str | None,
    posix: bool,
    allow_crlf: bool,
    pending_heredocs: list[tuple[int, PendingHeredoc]],
    heredoc_delim_toks: dict[int, ShellToken],
    collector: IssueCollector,
) -> int:
    """Appends one `REDIRECT` token and queues any `<<`/`<<-` heredoc."""
    line, col = collector.line_index.line_col(start)
    tok_idx = len(tokens)
    tokens.append(
        ShellToken(kind=TokenKind.REDIRECT,
                   raw_text=command[start:op_end],
                   start=start,
                   end=op_end,
                   operator=op,
                   line=line,
                   column=col,
                   io_number=fd_text,
                   fd_var_name=fd_var))
    if op in ("<<", "<<-"):
        return queue_heredoc(command,
                             tok_idx,
                             op_end,
                             start_off=start,
                             op_end=op_end,
                             strip_tabs=(op == "<<-"),
                             fd_text=fd_text,
                             fd_is_var=(fd_var is not None),
                             posix=posix,
                             allow_crlf=allow_crlf,
                             pending_heredocs=pending_heredocs,
                             heredoc_delim_toks=heredoc_delim_toks,
                             collector=collector)
    return op_end
