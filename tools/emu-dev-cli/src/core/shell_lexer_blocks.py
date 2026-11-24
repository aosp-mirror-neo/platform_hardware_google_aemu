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
"""Pure zero-I/O compound-block consumers (`case`, `for`, `[[`, headers).

Internal helper module; callers should import via `core.shell_lexer`.
Delegates all scope stack and `func_stack` transitions to the assembler's
behavioral methods (`push_scope`, `pop_scope`, `abort_pending_func`) so
malformed syntax never leaves dangling function scopes or unpaired events.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Final, Protocol

from core.shell_lexer_ast import CaseArm, FunctionHeader
from core.shell_lexer_compound import (ScopeFrame, finalize_case_arm,
                                       is_compound_opener_tok, is_op,
                                       is_unquoted_keyword,
                                       match_keyword_func_header,
                                       scan_for_arith_end, tokens_adjacent)
from core.shell_lexer_redirect import CmdBuild
from core.shell_lexer_types import (CMD_PREFIX_KEYWORDS, CommandHeaderKind,
                                    FrameEvent, FrameEventKind, PIPE_OPERATORS,
                                    ParenRole, RESERVED_WORDS, ShellToken,
                                    TokenKind)
from core.shell_lexer_util import IssueCollector

__PURE_ZERO_IO__: Final[bool] = True


class AssemblerView(Protocol):
    """Behavioral interface exposed by `_StructAssembler` to block helpers."""

    source: str
    posix: bool
    allow_crlf: bool
    toks: list[ShellToken]
    scopes: list[ScopeFrame]
    case_arms: list[CaseArm]
    pending_prefixes: list[ShellToken]
    sep_before: str
    cmd_pos: bool
    after_compound_close: bool
    cur: CmdBuild | None
    collector: IssueCollector

    def push_scope(self,
                   kind: str,
                   open_pos: int,
                   *,
                   stage: str = "",
                   in_pipe_stdin: bool = False) -> ScopeFrame:
        ...

    def pop_scope(self) -> ScopeFrame:
        ...

    def enter_case_body(self, frame: ScopeFrame) -> None:
        ...

    def register_func_header(self, hdr: FunctionHeader, name: str) -> None:
        ...

    def abort_pending_func(self, start: int, end: int) -> None:
        ...

    def clear_dangling_op(self) -> None:
        ...

    def take_pending_func(self) -> str | None:
        ...

    def emit_event(self, event: FrameEvent, had_cmd: bool) -> None:
        ...

    def start_cmd(
            self,
            start: int,
            end: int,
            header_kind: CommandHeaderKind = CommandHeaderKind.NONE
    ) -> CmdBuild:
        ...

    def finish_cmd(self, sep_after: str) -> None:
        ...


def consume_case_token(ctx: AssemblerView, i: int) -> int | None:
    """Consumes one token in `case` `word`/`in`/`pattern` stages, else None."""
    if not ctx.scopes or ctx.scopes[-1].kind != "case":
        return None
    frame = ctx.scopes[-1]
    if frame.stage not in ("word", "in", "pattern"):
        return None
    tok = ctx.toks[i]
    if is_op(tok, "\n"):
        return i + 1
    if frame.stage == "word":
        if tok.kind == TokenKind.WORD:
            frame.case_word = tok
            if ctx.cur is not None:
                bound = replace(tok, command_index=ctx.cur.index)
                ctx.toks[i] = bound
                ctx.cur.word_tokens.append(bound)
                ctx.cur.tokens.append(bound)
                ctx.cur.substitutions.extend(bound.substitutions)
                ctx.cur.end = max(ctx.cur.end, bound.end)
            frame.stage = "in"
            return i + 1
        ctx.collector.add("malformed_case", "Expected word after 'case'.",
                          tok.start, tok.end)
        ctx.finish_cmd(tok.operator or "")
        ctx.pop_scope()
        return i
    if frame.stage == "in":
        if is_unquoted_keyword(tok, "in"):
            kw = replace(tok,
                         kind=TokenKind.RESERVED_WORD,
                         is_reserved_word=True)
            ctx.toks[i] = kw
            if ctx.cur is not None:
                ctx.cur.tokens.append(replace(kw, command_index=ctx.cur.index))
                ctx.cur.end = max(ctx.cur.end, kw.end)
                ctx.finish_cmd("in")
            frame.reset_case_arm(kw.end)
            return i + 1
        ctx.collector.add("malformed_case",
                          "Expected 'in' keyword in 'case' statement.",
                          tok.start, tok.end)
        ctx.finish_cmd("")
        ctx.pop_scope()
        return i
    if frame.at_pat_start and is_unquoted_keyword(tok, "esac"):
        ctx.toks[i] = replace(tok,
                              kind=TokenKind.RESERVED_WORD,
                              is_reserved_word=True)
        ctx.pop_scope()
        ctx.after_compound_close = True
        ctx.cmd_pos = True
        return i + 1
    if is_op(tok, "("):
        if frame.at_pat_start and not frame.arm_had_lparen:
            ctx.toks[i] = replace(tok, paren_role=ParenRole.CASE_ARM_OPEN)
            frame.arm_had_lparen = True
            frame.arm_start = tok.start
            frame.at_pat_start = False
        else:
            frame.pat_paren_depth += 1
        return i + 1
    if is_op(tok, ")"):
        if frame.pat_paren_depth > 0:
            frame.pat_paren_depth -= 1
            return i + 1
        if not frame.arm_patterns:
            ctx.collector.add("empty_case_pattern",
                              "Empty case arm pattern before ')'.", tok.start,
                              tok.end)
        ctx.toks[i] = replace(tok, paren_role=ParenRole.CASE_ARM_CLOSE)
        ctx.enter_case_body(frame)
        ctx.sep_before = ")"
        ctx.cmd_pos = True
        return i + 1
    if is_op(tok, "|"):
        return i + 1
    if tok.kind == TokenKind.WORD:
        if frame.at_pat_start and not frame.arm_patterns:
            frame.arm_start = tok.start
        frame.at_pat_start = False
        frame.arm_patterns.append(tok)
        return i + 1
    ctx.collector.add("malformed_case_pattern",
                      f"Unexpected token {tok.raw_text!r} in case pattern.",
                      tok.start, tok.end)
    ctx.pop_scope()
    return i


def consume_for_or_select(ctx: AssemblerView, i: int, kind: str) -> int:
    """Consumes `for`/`select` list headers or C-style `for ((...))`."""
    toks = ctx.toks
    n = len(toks)
    kw = replace(toks[i], kind=TokenKind.RESERVED_WORD, is_reserved_word=True)
    toks[i] = kw
    ctx.clear_dangling_op()
    in_pipe = ctx.sep_before in PIPE_OPERATORS
    ctx.push_scope("loop", kw.start, in_pipe_stdin=in_pipe)
    ctx.pending_prefixes.append(kw)
    if (kind == "for" and i + 2 < n and is_op(toks[i + 1], "(") and
            is_op(toks[i + 2], "(") and
            tokens_adjacent(ctx.source,
                            toks[i + 1],
                            toks[i + 2],
                            posix=ctx.posix,
                            allow_crlf=ctx.allow_crlf)):
        end_i = scan_for_arith_end(ctx.source,
                                   toks,
                                   i + 3,
                                   posix=ctx.posix,
                                   allow_crlf=ctx.allow_crlf)
        hdr_end = end_i if end_i is not None else n - 1
        cmd = ctx.start_cmd(toks[i + 1].start,
                            toks[hdr_end].end,
                            header_kind=CommandHeaderKind.FOR_ARITH)
        for k in range(i + 1, hdr_end + 1):
            bt = replace(toks[k], command_index=cmd.index)
            toks[k] = bt
            cmd.tokens.append(bt)
            cmd.substitutions.extend(bt.substitutions)
        if end_i is None:
            ctx.collector.has_unclosed_compound = True
            ctx.collector.add("unclosed_for_arith",
                              "Unterminated C-style for ((...)).",
                              toks[i + 1].start, len(ctx.source))
        ctx.finish_cmd("")
        ctx.cmd_pos = True
        return hdr_end + 1
    hdr_kind = (CommandHeaderKind.FOR
                if kind == "for" else CommandHeaderKind.SELECT)
    cmd = ctx.start_cmd(kw.start, kw.end, header_kind=hdr_kind)
    j = i + 1
    saw_in = False
    while j < n:
        t = toks[j]
        if is_op(t, ";"):
            ctx.finish_cmd(";")
            ctx.cmd_pos = True
            return j + 1
        if is_op(t, "\n"):
            if len(cmd.word_tokens) == 1 and not saw_in:
                k = j + 1
                while k < n and is_op(toks[k], "\n"):
                    k += 1
                if k < n and is_unquoted_keyword(toks[k], "in"):
                    j = k
                    continue
            ctx.finish_cmd("\n")
            ctx.cmd_pos = True
            return j + 1
        # Only bare `for x do ...` terminates at `do`; after `in`, `do` is an
        # ordinary wordlist word (`for x in do a; do ...; done`).
        if not saw_in and is_unquoted_keyword(t, "do"):
            ctx.finish_cmd("")
            ctx.cmd_pos = True
            return j
        if (is_unquoted_keyword(t, "in") and len(cmd.word_tokens) == 1 and
                not saw_in):
            saw_in = True
            nt = replace(t,
                         kind=TokenKind.RESERVED_WORD,
                         is_reserved_word=True,
                         command_index=cmd.index)
            toks[j] = nt
            cmd.tokens.append(nt)
            cmd.end = nt.end
            j += 1
            continue
        bt = replace(t, command_index=cmd.index)
        toks[j] = bt
        cmd.tokens.append(bt)
        if bt.kind == TokenKind.WORD:
            cmd.word_tokens.append(bt)
            cmd.substitutions.extend(bt.substitutions)
        cmd.end = bt.end
        j += 1
    ctx.finish_cmd("")
    return j


def consume_cond_expr(ctx: AssemblerView, i: int) -> int:
    """Consumes Bash `[[ ... ]]` conditional expression as a single span."""
    toks = ctx.toks
    n = len(toks)
    kw = replace(toks[i], kind=TokenKind.RESERVED_WORD, is_reserved_word=True)
    toks[i] = kw
    ctx.clear_dangling_op()
    cmd = ctx.start_cmd(kw.start, kw.end, header_kind=CommandHeaderKind.COND)
    cmd.tokens.append(replace(kw, command_index=cmd.index))
    j = i + 1
    closed = False
    while j < n:
        t = toks[j]
        if is_unquoted_keyword(t, "]]"):
            end_kw = replace(t,
                             kind=TokenKind.RESERVED_WORD,
                             is_reserved_word=True,
                             command_index=cmd.index)
            toks[j] = end_kw
            cmd.tokens.append(end_kw)
            cmd.end = end_kw.end
            j += 1
            closed = True
            break
        role = ParenRole.NONE
        if is_op(t, "("):
            role = ParenRole.COND_GROUP_OPEN
        elif is_op(t, ")"):
            role = ParenRole.COND_GROUP_CLOSE
        nt = replace(t, paren_role=role, command_index=cmd.index)
        toks[j] = nt
        cmd.tokens.append(nt)
        if nt.kind == TokenKind.WORD:
            cmd.word_tokens.append(nt)
        cmd.substitutions.extend(nt.substitutions)
        cmd.end = nt.end
        j += 1
    if not closed:
        ctx.collector.has_unclosed_compound = True
        ctx.collector.add("unclosed_cond_expr",
                          "Unclosed '[[' conditional expression.", kw.start,
                          len(ctx.source))
    ctx.finish_cmd("")
    ctx.after_compound_close = closed
    ctx.cmd_pos = False
    return j


def handle_close_keyword(ctx: AssemblerView, i: int, val: str) -> int | None:
    """Handles standalone `}`, `fi`, `done`, or `esac` closing keywords."""
    tok = ctx.toks[i]
    if val not in ("}", "fi", "done", "esac"):
        return None
    ctx.abort_pending_func(tok.start, tok.end)
    ctx.toks[i] = replace(tok,
                          kind=TokenKind.RESERVED_WORD,
                          is_reserved_word=True)
    expected = {"}": "brace", "fi": "if", "done": "loop", "esac": "case"}[val]
    if ctx.scopes and ctx.scopes[-1].kind == expected:
        if val == "esac" and ctx.scopes[-1].stage == "body":
            ctx.case_arms.append(finalize_case_arm(ctx.scopes[-1], tok.end, ""))
        ctx.pop_scope()
        ctx.after_compound_close = True
    else:
        err_kind = "unmatched_rbrace" if val == "}" else f"unmatched_{val}"
        ctx.collector.add(err_kind, f"Unexpected closing {val!r} token.",
                          tok.start, tok.end)
    ctx.cmd_pos = True
    return i + 1


def _validate_mid_clause_keyword(ctx: AssemblerView, tok: ShellToken,
                                 val: str) -> None:
    """Fails closed when `then`/`else`/`elif`/`do` appears out of scope."""
    top_kind = ctx.scopes[-1].kind if ctx.scopes else ""
    if val in ("then", "else", "elif") and top_kind != "if":
        ctx.collector.add(
            "unexpected_keyword",
            f"Unexpected {val!r} outside an 'if' compound command.", tok.start,
            tok.end)
    elif val == "do" and top_kind != "loop":
        ctx.collector.add("unexpected_keyword",
                          "Unexpected 'do' outside a loop compound command.",
                          tok.start, tok.end)


def handle_reserved_cmd_word(ctx: AssemblerView, i: int,
                             val: str) -> int | None:
    """Handles compound openers & keywords in command position."""
    tok = ctx.toks[i]
    closed = handle_close_keyword(ctx, i, val)
    if closed is not None:
        return closed
    if val == "function":
        ctx.clear_dangling_op()
        nxt, hdr, fn = match_keyword_func_header(ctx.source, ctx.toks, i)
        if hdr is None or fn is None:
            ctx.collector.add("missing_function_name",
                              "'function' keyword missing function name.",
                              tok.start, tok.end)
            return nxt
        ctx.register_func_header(hdr, fn)
        ctx.cmd_pos = True
        return nxt
    if val == "{":
        ctx.toks[i] = replace(tok,
                              kind=TokenKind.RESERVED_WORD,
                              is_reserved_word=True)
        in_pipe = ctx.sep_before in PIPE_OPERATORS
        ctx.clear_dangling_op()
        ctx.push_scope("brace", tok.start, in_pipe_stdin=in_pipe)
        ctx.sep_before = "{"
        ctx.cmd_pos = True
        return i + 1
    if val == "case":
        kw = replace(tok, kind=TokenKind.RESERVED_WORD, is_reserved_word=True)
        ctx.toks[i] = kw
        in_pipe = ctx.sep_before in PIPE_OPERATORS
        ctx.clear_dangling_op()
        ctx.push_scope("case", kw.start, stage="word", in_pipe_stdin=in_pipe)
        ctx.pending_prefixes.append(kw)
        ctx.start_cmd(kw.start, kw.end, header_kind=CommandHeaderKind.CASE)
        ctx.cmd_pos = False
        return i + 1
    if val in ("for", "select"):
        return consume_for_or_select(ctx, i, val)
    if val == "[[":
        return consume_cond_expr(ctx, i)
    if val in CMD_PREFIX_KEYWORDS:
        kw = replace(tok, kind=TokenKind.RESERVED_WORD, is_reserved_word=True)
        ctx.toks[i] = kw
        ctx.clear_dangling_op()
        if val in ("if", "while", "until"):
            in_pipe = ctx.sep_before in PIPE_OPERATORS
            scope_kind = "if" if val == "if" else "loop"
            ctx.push_scope(scope_kind, kw.start, in_pipe_stdin=in_pipe)
        else:
            _validate_mid_clause_keyword(ctx, kw, val)
        ctx.pending_prefixes.append(kw)
        n = len(ctx.toks)
        if (val == "time" and i + 2 < n and
                is_unquoted_keyword(ctx.toks[i + 1], "-p") and
            (ctx.toks[i + 2].kind != TokenKind.OPERATOR or
             is_op(ctx.toks[i + 2], "("))):
            ctx.pending_prefixes.append(ctx.toks[i + 1])
            ctx.cmd_pos = True
            return i + 2
        # Bash named `coproc NAME { ...; }` / `coproc NAME ( ... )`.
        if val == "coproc" and i + 2 < n:
            name_tok = ctx.toks[i + 1]
            name_val = name_tok.unquoted_literal_value
            if (name_tok.kind == TokenKind.WORD and not name_tok.is_quoted and
                    not name_tok.has_dynamic_expansion and name_val and
                    name_val not in RESERVED_WORDS and "=" not in name_val and
                    is_compound_opener_tok(ctx.toks[i + 2])):
                ctx.pending_prefixes.append(name_tok)
                ctx.cmd_pos = True
                return i + 2
        ctx.cmd_pos = True
        return i + 1
    return None
