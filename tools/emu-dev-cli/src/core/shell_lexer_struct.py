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
"""Pure zero-I/O structural pass assembling frozen `ShellLexResult` objects.

Internal helper module; callers should import via `core.shell_lexer`.
Encapsulates scope stacks (`scopes`, `func_stack`, `case_body_stack`) behind
`O(1)`-amortized push/pop transitions so nested commands stay strictly `O(N)`
and malformed syntax can never leak `func_stack` frames or orphan heredocs.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Final

from core.shell_lexer_ast import (CaseArm, FunctionHeader, HeredocRedirect,
                                  HerestringRedirect, ShellComment,
                                  ShellLexResult, ShellRedirect)
from core.shell_lexer_blocks import (consume_case_token, handle_close_keyword,
                                     handle_reserved_cmd_word)
from core.shell_lexer_compound import (ScopeFrame, finalize_case_arm,
                                       is_unquoted_keyword,
                                       try_match_posix_func_header)
from core.shell_lexer_finalize import (bind_arith_cmd_tokens,
                                       bind_word_or_assignment,
                                       finalize_lex_result)
from core.shell_lexer_redirect import CmdBuild, attach_redirect_token
from core.shell_lexer_types import (
    CASE_TERMINATOR_OPERATORS, CommandHeaderKind, FrameEvent, FrameEventKind,
    FunctionBodyKind, IssueSeverity, PIPELINE_AND_LIST_CONTINUATION_OPS,
    PIPE_OPERATORS, ParenRole, ShellToken, TokenKind)
from core.shell_lexer_util import IssueCollector

__PURE_ZERO_IO__: Final[bool] = True


class _StructAssembler:
    """Two-phase lookahead structural builder over flat lexed tokens."""

    def __init__(self, source: str, posix: bool, allow_crlf: bool,
                 tokens: list[ShellToken],
                 heredocs_by_tok: dict[int, HeredocRedirect],
                 heredoc_delim_toks: dict[int, ShellToken],
                 comments: list[ShellComment],
                 collector: IssueCollector) -> None:
        self.source = source
        self.posix = posix
        self.allow_crlf = allow_crlf
        self.toks = list(tokens)
        self.heredocs_by_tok = heredocs_by_tok
        self.heredoc_delim_toks = heredoc_delim_toks
        self.comments = comments
        self.collector = collector
        self.commands: list[CmdBuild] = []
        self.compound_redirects: list[ShellRedirect] = []
        self.all_heredocs: list[HeredocRedirect] = []
        self.all_herestrings: list[HerestringRedirect] = []
        self.func_headers: list[FunctionHeader] = []
        self.case_arms: list[CaseArm] = []
        self.scopes: list[ScopeFrame] = []
        self.case_body_stack: list[ScopeFrame] = []
        self.func_stack: list[str] = []
        self.pending_func: str | None = None
        self.pending_events: list[FrameEvent] = []
        self.pending_prefixes: list[ShellToken] = []
        self.sep_before: str = ""
        self.dangling_op: tuple[str, int, int] | None = None
        self.cmd_pos: bool = True
        self.after_compound_close: bool = False
        self.subshell_depth: int = 0
        self.brace_depth: int = 0
        self.pipe_scope_depth: int = 0
        self.cur: CmdBuild | None = None
        self.cur_simple_func: str | None = None
        self.active_tok_indices: list[int] = []
        self._warned_amp_cmd: int = -1

    def take_pending_func(self) -> str | None:
        """Consumes and returns an awaiting function name, if any."""
        fn = self.pending_func
        self.pending_func = None
        return fn

    def clear_dangling_op(self) -> None:
        """Clears any tracked dangling pipeline/boolean operator."""
        self.dangling_op = None

    def emit_event(self, event: FrameEvent, had_cmd: bool) -> None:
        """Attaches a closing frame event right after the closing command."""
        if had_cmd and self.commands:
            self.commands[-1].frame_events_after.append(event)
        else:
            self.pending_events.append(event)

    def push_scope(self,
                   kind: str,
                   open_pos: int,
                   *,
                   stage: str = "",
                   in_pipe_stdin: bool = False) -> ScopeFrame:
        """Pushes a compound scope and binds any pending function/pipe state."""
        fn = self.take_pending_func()
        if fn is not None:
            self.func_stack.append(fn)
        # A pipeline feeding a function definition doesn't pipe into its body.
        eff_pipe = in_pipe_stdin and fn is None
        if eff_pipe:
            self.pipe_scope_depth += 1
        frame = ScopeFrame(kind=kind,
                           open_pos=open_pos,
                           func_name=fn,
                           in_pipe_stdin=eff_pipe,
                           stage=stage)
        self.scopes.append(frame)
        if kind == "brace":
            self.brace_depth += 1
            self.pending_events.append(FrameEvent(FrameEventKind.PUSH_BRACE))
        elif kind == "subshell":
            self.subshell_depth += 1
            self.pending_events.append(FrameEvent(FrameEventKind.PUSH_SUBSHELL))
        return frame

    def pop_scope(self) -> ScopeFrame:
        """Pops a scope and keeps `func_stack`, pipe, and case stacks synced."""
        popped = self.scopes.pop()
        if self.case_body_stack and self.case_body_stack[-1] is popped:
            self.case_body_stack.pop()
        if popped.in_pipe_stdin:
            self.pipe_scope_depth = max(0, self.pipe_scope_depth - 1)
        if popped.kind == "brace":
            self.brace_depth = max(0, self.brace_depth - 1)
            self.emit_event(FrameEvent(FrameEventKind.POP_BRACE),
                            popped.had_command)
        elif popped.kind == "subshell":
            self.subshell_depth = max(0, self.subshell_depth - 1)
            self.emit_event(FrameEvent(FrameEventKind.POP_SUBSHELL),
                            popped.had_command)
        if popped.func_name is not None:
            self.func_stack.pop()
            self.emit_event(
                FrameEvent(FrameEventKind.EXIT_FUNC, popped.func_name),
                popped.had_command)
        return popped

    def enter_case_body(self, frame: ScopeFrame) -> None:
        """Marks `frame` as executing a `case` arm body (`O(1)` tracking)."""
        frame.stage = "body"
        self.case_body_stack.append(frame)

    def register_func_header(self, hdr: FunctionHeader, name: str) -> None:
        """Registers a stripped function header, aborting any pending one."""
        self.abort_pending_func(hdr.start, hdr.end)
        self.func_headers.append(hdr)
        if hdr.body_kind == FunctionBodyKind.MISSING:
            self.collector.add("missing_function_body",
                               f"Function {hdr.name!r} has no body.", hdr.start,
                               hdr.end)
            return
        self.pending_func = name
        self.pending_events.append(FrameEvent(FrameEventKind.ENTER_FUNC, name))

    def abort_pending_func(self, start: int, end: int) -> None:
        """Closes a stranded `pending_func` with `missing_function_body`."""
        fn = self.take_pending_func()
        if fn is None:
            return
        self.collector.add("missing_function_body",
                           f"Function {fn!r} has no body.", start, end)
        self.pending_events.append(FrameEvent(FrameEventKind.EXIT_FUNC, fn))

    def _mark_scopes_had_command(self) -> None:
        # Stop at the first scope already marked: amortized O(1) per command.
        for frame in reversed(self.scopes):
            if frame.had_command:
                break
            frame.had_command = True

    def _record_case_cmd(self, cmd_idx: int) -> None:
        if self.case_body_stack:
            self.case_body_stack[-1].arm_cmd_indices.append(cmd_idx)

    def _close_simple_func(self, cmd: CmdBuild) -> None:
        if self.cur_simple_func is None:
            return
        fn = self.cur_simple_func
        self.cur_simple_func = None
        self.func_stack.pop()
        cmd.frame_events_after.append(FrameEvent(FrameEventKind.EXIT_FUNC, fn))

    def start_cmd(
            self,
            start: int,
            end: int,
            header_kind: CommandHeaderKind = CommandHeaderKind.NONE
    ) -> CmdBuild:
        """Starts or returns the active command accumulator."""
        if self.cur is not None:
            return self.cur
        self.clear_dangling_op()
        fn = self.take_pending_func()
        if fn is not None:
            self.func_stack.append(fn)
            self.cur_simple_func = fn
        idx = len(self.commands)
        full_start = (self.pending_prefixes[0].start
                      if self.pending_prefixes else start)
        cmd = CmdBuild(
            index=idx,
            start=start,
            end=end,
            full_start=full_start,
            subshell_depth=self.subshell_depth,
            brace_depth=self.brace_depth,
            enclosing_function=self.func_stack[-1] if self.func_stack else None,
            in_case_arm=bool(self.case_body_stack),
            in_pipe_stdin=(self.pipe_scope_depth > 0),
            separator_before=self.sep_before,
            header_kind=header_kind,
            prefix_keywords=list(self.pending_prefixes),
            frame_events_before=list(self.pending_events))
        self.pending_prefixes.clear()
        self.pending_events.clear()
        self.cur = cmd
        return cmd

    def finish_cmd(self, sep_after: str) -> None:
        """Closes the active command span and records trailing separator."""
        if self.cur is None:
            # Bare `time` (no trailing pipeline) still executes as a command in
            # Bash/POSIX, printing `real/user/sys` 0.000s summary to stderr.
            if (len(self.pending_prefixes) == 1 and
                    self.pending_prefixes[0].unquoted_literal_value == "time"):
                kw = self.pending_prefixes[0]
                cmd = self.start_cmd(kw.start, kw.end)
                cmd.separator_after = sep_after
                self.commands.append(cmd)
                self._record_case_cmd(cmd.index)
                self._mark_scopes_had_command()
                self._close_simple_func(cmd)
                self.cur = None
                self.sep_before = sep_after
                return
            # Preserve `|`, `|&`, `&&`, `||` (and prefix keywords) across blank
            # newlines so `cmd1 |\ncmd2` keeps `piped_from_previous == True`.
            if (sep_after == "\n" and
                    self.sep_before in PIPELINE_AND_LIST_CONTINUATION_OPS):
                return
            if sep_after == "\n" and self.pending_prefixes:
                return
            self.pending_prefixes.clear()
            self.sep_before = sep_after
            return
        cmd = self.cur
        cmd.separator_after = sep_after
        self.commands.append(cmd)
        self._record_case_cmd(cmd.index)
        self._mark_scopes_had_command()
        for t_idx in self.active_tok_indices:
            self.toks[t_idx] = replace(self.toks[t_idx],
                                       command_index=cmd.index)
        self.active_tok_indices.clear()
        self._close_simple_func(cmd)
        self.cur = None
        self.sep_before = sep_after

    def _consume_arith_cmd(self, i: int) -> int:
        """Consumes paired `(( ... ))` tagged by Phase 1 as `ARITH_CMD`."""
        open_tok = self.toks[i]
        if self.cur is not None:
            self.finish_cmd("(")
        cmd = self.start_cmd(open_tok.start,
                             open_tok.end,
                             header_kind=CommandHeaderKind.ARITH_CMD)
        paired_end = bind_arith_cmd_tokens(self.toks, i, cmd)
        self.finish_cmd("")
        self.after_compound_close = True
        self.cmd_pos = False
        return paired_end

    def _handle_operator(self, i: int, tok: ShellToken) -> int:
        op = tok.operator or tok.raw_text
        if (op == "(" and tok.paren_role == ParenRole.ARITH_OPEN and
                i + 1 < len(self.toks) and
                self.toks[i + 1].paren_role == ParenRole.ARITH_OPEN):
            return self._consume_arith_cmd(i)
        if op == "(":
            in_pipe = self.cur is None and self.sep_before in PIPE_OPERATORS
            self.clear_dangling_op()
            self.finish_cmd("(")
            self.toks[i] = replace(tok, paren_role=ParenRole.SUBSHELL_OPEN)
            self.push_scope("subshell", tok.start, in_pipe_stdin=in_pipe)
            self.cmd_pos = True
            self.after_compound_close = False
            return i + 1
        if op == ")":
            self.abort_pending_func(tok.start, tok.end)
            self.finish_cmd(")")
            self.toks[i] = replace(tok, paren_role=ParenRole.SUBSHELL_CLOSE)
            if self.scopes and self.scopes[-1].kind == "subshell":
                self.pop_scope()
                self.after_compound_close = True
            else:
                self.collector.add("unmatched_rparen",
                                   "Unexpected closing ')' token.", tok.start,
                                   tok.end)
            self.cmd_pos = False
            return i + 1
        if op in CASE_TERMINATOR_OPERATORS:
            self.abort_pending_func(tok.start, tok.end)
            self.clear_dangling_op()
            self.finish_cmd(op)
            if (self.scopes and self.scopes[-1].kind == "case" and
                    self.scopes[-1].stage == "body"):
                frame = self.scopes[-1]
                self.case_arms.append(finalize_case_arm(frame, tok.end, op))
                if self.case_body_stack and self.case_body_stack[-1] is frame:
                    self.case_body_stack.pop()
                frame.reset_case_arm(tok.end)
            else:
                self.collector.add(
                    "unexpected_case_terminator",
                    f"Unexpected case terminator {op!r} outside 'case' body.",
                    tok.start, tok.end)
            self.after_compound_close = False
            self.cmd_pos = True
            return i + 1
        if op != "\n":
            self.abort_pending_func(tok.start, tok.end)
        self.finish_cmd(op)
        if op in PIPELINE_AND_LIST_CONTINUATION_OPS:
            self.dangling_op = (op, tok.start, tok.end)
        elif op != "\n":
            self.dangling_op = None
        self.after_compound_close = False
        self.cmd_pos = True
        return i + 1

    def _consume_word_token(self, i: int, tok: ShellToken) -> int:
        self.after_compound_close = False
        cmd = self.start_cmd(tok.start, tok.end)
        if cmd.saw_bash_amp_redir and self._warned_amp_cmd != cmd.index:
            self._warned_amp_cmd = cmd.index
            self.collector.add(
                "dialect_ampersand_redirect",
                "Words after '&>'/'&>>' execute as a second command under "
                "strict POSIX sh/dash; pass strict_posix=True to split on '&'.",
                tok.start,
                tok.end,
                severity=IssueSeverity.WARNING)
        self.cmd_pos = False
        return bind_word_or_assignment(self.source,
                                       self.toks,
                                       i,
                                       cmd,
                                       self.collector,
                                       posix=self.posix,
                                       allow_crlf=self.allow_crlf)

    def run(self) -> ShellLexResult:
        """Executes the structural pass and returns frozen `ShellLexResult`."""
        i = 0
        n = len(self.toks)
        while i < n:
            case_next = consume_case_token(self, i)
            if case_next is not None:
                i = case_next
                continue
            tok = self.toks[i]
            if tok.kind == TokenKind.OPERATOR:
                i = self._handle_operator(i, tok)
                continue
            if tok.kind == TokenKind.REDIRECT:
                is_comp = self.after_compound_close and self.cur is None
                cmd = None if is_comp else self.start_cmd(tok.start, tok.end)
                i = attach_redirect_token(
                    self.toks,
                    i,
                    i + 1 if i + 1 < n else None,
                    cmd,
                    heredocs_by_tok=self.heredocs_by_tok,
                    heredoc_delim_toks=self.heredoc_delim_toks,
                    all_heredocs=self.all_heredocs,
                    all_herestrings=self.all_herestrings,
                    compound_redirects=self.compound_redirects,
                    active_tok_indices=self.active_tok_indices,
                    collector=self.collector)
                self.cmd_pos = False
                continue
            if self.after_compound_close and self.cur is None:
                if is_unquoted_keyword(tok):
                    closed = handle_close_keyword(
                        self, i, tok.unquoted_literal_value or "")
                    if closed is not None:
                        i = closed
                        continue
            if self.cmd_pos and self.cur is None:
                if is_unquoted_keyword(tok):
                    handled = handle_reserved_cmd_word(
                        self, i, tok.unquoted_literal_value or "")
                    if handled is not None:
                        i = handled
                        continue
                fn_match = try_match_posix_func_header(self.source, self.toks,
                                                       i)
                if fn_match is not None:
                    nxt, hdr, fn = fn_match
                    self.clear_dangling_op()
                    self.register_func_header(hdr, fn)
                    self.cmd_pos = True
                    i = nxt
                    continue
            i = self._consume_word_token(i, tok)

        self.finish_cmd("")
        src_len = len(self.source)
        self.abort_pending_func(src_len, src_len)
        return finalize_lex_result(source=self.source,
                                   posix=self.posix,
                                   toks=self.toks,
                                   commands=self.commands,
                                   scopes=self.scopes,
                                   dangling_op=self.dangling_op,
                                   heredocs_by_tok=self.heredocs_by_tok,
                                   all_heredocs=self.all_heredocs,
                                   all_herestrings=self.all_herestrings,
                                   compound_redirects=self.compound_redirects,
                                   comments=self.comments,
                                   func_headers=self.func_headers,
                                   case_arms=self.case_arms,
                                   pending_events=self.pending_events,
                                   collector=self.collector)


def assemble_lex_result(source: str,
                        posix: bool,
                        tokens: list[ShellToken],
                        heredocs_by_tok: dict[int, HeredocRedirect],
                        heredoc_delim_toks: dict[int, ShellToken],
                        comments: list[ShellComment],
                        collector: IssueCollector,
                        *,
                        allow_crlf: bool = False) -> ShellLexResult:
    """Runs Phase-2 structural analysis and builds a frozen `ShellLexResult`."""
    return _StructAssembler(source=source,
                            posix=posix,
                            allow_crlf=allow_crlf,
                            tokens=tokens,
                            heredocs_by_tok=heredocs_by_tok,
                            heredoc_delim_toks=heredoc_delim_toks,
                            comments=comments,
                            collector=collector).run()
