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
"""Pure zero-I/O balanced command & process substitution scanner (`$(...)`).

Internal helper module; callers should import via `core.shell_lexer`.
Coordinates with `SubCmdState` so `case ... in pat) ... ;; esac` arms and
paired `(( ... ))` / `for (( ... ))` arithmetic blocks inside `$(...)` never
close the outer substitution early or queue fake bitshift here-documents.
"""

from __future__ import annotations

from typing import Final

from core.shell_lexer_arith import (find_paired_arith_close,
                                    scan_arith_inside_cmdsub)
from core.shell_lexer_cmdstate import SubCmdState
from core.shell_lexer_delim import (consume_heredoc_body_slice,
                                    parse_heredoc_delimiter)
from core.shell_lexer_expand import scan_nested_quote_or_dollar
from core.shell_lexer_quotes import scan_backtick, scan_single_quote
from core.shell_lexer_types import (MULTI_CHAR_OPERATORS, POSIX_BLANK_CHARS,
                                    POSIX_STRICT_REDIRECT_OPERATORS,
                                    REDIRECT_OPERATORS, SubstitutionKind,
                                    SubstitutionSpan)
from core.shell_lexer_util import (IssueCollector, ScanDispatcher,
                                   line_continuation_len,
                                   make_depth_exceeded_span, match_prefix_cont,
                                   newline_len, scan_comment_end,
                                   skip_line_continuations)

__PURE_ZERO_IO__: Final[bool] = True


def _consume_nested_heredocs(source: str, pos: int,
                             pending: list[tuple[str, bool]], allow_crlf: bool,
                             collector: IssueCollector) -> int:
    """Skips heredoc bodies queued inside a command substitution at newline."""
    length = len(source)
    for delim, strip_tabs in pending:
        _, _, _, pos, _, unterm = consume_heredoc_body_slice(
            source,
            pos,
            delim,
            strip_tabs,
            allow_crlf=allow_crlf,
            collector=collector)
        if unterm:
            collector.has_unterminated_heredoc = True
            collector.add(
                "unterminated_heredoc",
                f"Unterminated heredoc {delim!r} inside substitution.", pos,
                length)
    pending.clear()
    return pos


def _scan_cmdsub_redirect(
        source: str, pos: int, ctx: ScanDispatcher,
        pending_heredocs: list[tuple[str, bool]]) -> int | None:
    """Consumes redirection/heredoc operator at `pos` inside `$(...)`."""
    ops = (POSIX_STRICT_REDIRECT_OPERATORS
           if ctx.strict_posix else REDIRECT_OPERATORS)
    matched = match_prefix_cont(source,
                                pos,
                                ops,
                                ctx.posix,
                                allow_crlf=ctx.allow_crlf)
    if matched is None:
        return None
    op, op_end = matched
    if op in ("<<", "<<-"):
        delim = parse_heredoc_delimiter(source,
                                        op_end,
                                        ctx.posix,
                                        ctx.collector,
                                        allow_crlf=ctx.allow_crlf)
        if not delim.missing:
            pending_heredocs.append((delim.delimiter, op == "<<-"))
        return delim.next_pos
    return op_end


def scan_command_sub_body(source: str, start: int, *, body_start: int,
                          kind: SubstitutionKind, ctx: ScanDispatcher,
                          in_double_quotes: bool, in_heredoc: bool,
                          depth: int) -> tuple[int, SubstitutionSpan]:
    """Scans balanced `$(...)`, `<(...)`, or `>(...)` starting at `start`."""
    collector = ctx.collector
    if depth > ctx.max_depth:
        return make_depth_exceeded_span(kind, source, start, body_start,
                                        in_double_quotes, in_heredoc, depth,
                                        collector, ctx.max_depth)
    length = len(source)
    pos = body_start
    state = SubCmdState()
    children: list[SubstitutionSpan] = []
    pending_heredocs: list[tuple[str, bool]] = []
    word_chars: list[str] = []
    word_quoted = False
    in_word = False

    def flush_word() -> None:
        nonlocal in_word, word_quoted
        if in_word:
            state.on_word("".join(word_chars), word_quoted)
            word_chars.clear()
            word_quoted = False
            in_word = False

    while pos < length:
        ch = source[pos]
        if ch in POSIX_BLANK_CHARS:
            flush_word()
            pos += 1
            continue
        nl = newline_len(source, pos, allow_crlf=ctx.allow_crlf)
        if nl:
            flush_word()
            state.on_separator("\n")
            pos += nl
            if pending_heredocs:
                pos = _consume_nested_heredocs(source, pos, pending_heredocs,
                                               ctx.allow_crlf, collector)
            continue
        if ch == "#" and not in_word:
            pos = scan_comment_end(source, pos, allow_crlf=ctx.allow_crlf)
            continue
        if ctx.posix and ch == "\\":
            cont = line_continuation_len(source,
                                         pos,
                                         True,
                                         allow_crlf=ctx.allow_crlf)
            if cont:
                pos += cont
                continue
            in_word = True
            word_quoted = True
            if pos + 1 < length:
                word_chars.append(source[pos + 1])
                pos += 2
            else:
                pos += 1
            continue
        if ch == "'":
            in_word = True
            word_quoted = True
            pos, _, _ = scan_single_quote(source, pos, collector)
            continue
        if ch == '"':
            in_word = True
            word_quoted = True
            dq = ctx.scan_dquote(source, pos, depth + 1)
            children.extend(dq.substitutions)
            pos = dq.next_pos
            continue
        if ctx.posix and ch == "`":
            in_word = True
            word_quoted = True
            pos, bt = scan_backtick(source,
                                    pos,
                                    posix=True,
                                    allow_crlf=ctx.allow_crlf,
                                    in_double_quotes=False,
                                    in_heredoc=False,
                                    depth=depth + 1,
                                    collector=collector)
            children.append(bt)
            continue
        if ctx.posix and ch == "$":
            adv = scan_nested_quote_or_dollar(
                source,
                pos,
                ctx=ctx,
                depth=depth + 1,
                allow_ansi_c=True,
                in_double_quotes=False,
                in_heredoc=False,
                children=children,
            )
            if adv is not None:
                in_word = True
                word_quoted = True
                pos = adv
                continue
        if ctx.posix and ch in ("<", ">"):
            p_open = skip_line_continuations(source,
                                             pos + 1,
                                             True,
                                             allow_crlf=ctx.allow_crlf)
            if p_open < length and source[p_open] == "(":
                in_word = True
                word_quoted = True
                p_kind = (SubstitutionKind.PROCESS_IN
                          if ch == "<" else SubstitutionKind.PROCESS_OUT)
                pos, p_sub = ctx.scan_cmdsub(source,
                                             pos,
                                             depth + 1,
                                             kind=p_kind,
                                             body_start=p_open + 1)
                children.append(p_sub)
                continue
        if ch in ("<", ">") or (not ctx.strict_posix and ch == "&" and
                                match_prefix_cont(source,
                                                  pos, ("&>>", "&>"),
                                                  ctx.posix,
                                                  allow_crlf=ctx.allow_crlf)):
            flush_word()
            adv_r = _scan_cmdsub_redirect(source, pos, ctx, pending_heredocs)
            if adv_r is not None:
                pos = adv_r
                continue
        if ch == "(":
            flush_word()
            if state.can_open_arith_cmd() and not ctx.strict_posix:
                arith_end = find_paired_arith_close(source, pos, ctx=ctx)
                if arith_end is not None:
                    open2 = skip_line_continuations(source,
                                                    pos + 1,
                                                    ctx.posix,
                                                    allow_crlf=ctx.allow_crlf)
                    pos = scan_arith_inside_cmdsub(source, pos, open2 + 1,
                                                   arith_end, ctx, depth,
                                                   children)
                    state.last_word_is_for = False
                    state.in_cmd_pos = False
                    state.after_close = True
                    continue
            state.on_lparen()
            pos += 1
            continue
        if ch == ")":
            flush_word()
            if state.on_rparen():
                if pending_heredocs:
                    collector.has_unterminated_heredoc = True
                    collector.add(
                        "unterminated_heredoc",
                        "Unfed here-document closed by ')' inside $(...).",
                        start, pos + 1)
                end = pos + 1
                return (end,
                        SubstitutionSpan(kind=kind,
                                         raw_text=source[start:end],
                                         inner_text=source[body_start:pos],
                                         start=start,
                                         end=end,
                                         in_double_quotes=in_double_quotes,
                                         in_heredoc=in_heredoc,
                                         depth=depth,
                                         children=tuple(children)))
            pos += 1
            continue
        if ch in (";", "&", "|"):
            flush_word()
            multi = match_prefix_cont(source,
                                      pos,
                                      MULTI_CHAR_OPERATORS,
                                      ctx.posix,
                                      allow_crlf=ctx.allow_crlf)
            if multi is not None:
                state.on_separator(multi[0])
                pos = multi[1]
            else:
                state.on_separator(ch)
                pos += 1
            continue
        in_word = True
        word_chars.append(ch)
        pos += 1

    flush_word()
    if pending_heredocs:
        collector.has_unterminated_heredoc = True
        collector.add("unterminated_heredoc",
                      "Unfed here-document inside unterminated substitution.",
                      start, length)
    collector.has_unterminated_substitution = True
    is_proc = kind in (SubstitutionKind.PROCESS_IN,
                       SubstitutionKind.PROCESS_OUT)
    collector.add(
        "unterminated_process_sub" if is_proc else "unterminated_command_sub",
        "Unterminated process substitution." if is_proc else
        "Unterminated $(...) command substitution.", start, length)
    return (length,
            SubstitutionSpan(kind=kind,
                             raw_text=source[start:length],
                             inner_text=source[body_start:length],
                             start=start,
                             end=length,
                             in_double_quotes=in_double_quotes,
                             in_heredoc=in_heredoc,
                             unterminated=True,
                             depth=depth,
                             children=tuple(children)))
