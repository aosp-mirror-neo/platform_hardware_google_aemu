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
"""Pure zero-I/O redirection attachment helpers and mutable `CmdBuild`.

Internal helper module; callers should import via `core.shell_lexer`.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Final

from core.shell_lexer_ast import (
    HeredocRedirect,
    HerestringRedirect,
    ShellCommandSpan,
    ShellRedirect,
)
from core.shell_lexer_types import (
    CommandHeaderKind,
    FrameEvent,
    ParenRole,
    ShellToken,
    SubstitutionSpan,
    TokenKind,
)
from core.shell_lexer_util import IssueCollector

__PURE_ZERO_IO__: Final[bool] = True


@dataclass
class CmdBuild:
    """Mutable working accumulator finalized into a `ShellCommandSpan`."""

    index: int
    start: int
    end: int
    full_start: int
    subshell_depth: int
    brace_depth: int
    enclosing_function: str | None
    in_case_arm: bool
    separator_before: str
    in_pipe_stdin: bool = False
    header_kind: CommandHeaderKind = CommandHeaderKind.NONE
    separator_after: str = ""
    saw_bash_amp_redir: bool = False
    tokens: list[ShellToken] = field(default_factory=list)
    prefix_keywords: list[ShellToken] = field(default_factory=list)
    assignments: list[ShellToken] = field(default_factory=list)
    word_tokens: list[ShellToken] = field(default_factory=list)
    redirects: list[ShellRedirect] = field(default_factory=list)
    heredocs: list[HeredocRedirect] = field(default_factory=list)
    herestrings: list[HerestringRedirect] = field(default_factory=list)
    substitutions: list[SubstitutionSpan] = field(default_factory=list)
    frame_events_before: list[FrameEvent] = field(default_factory=list)
    frame_events_after: list[FrameEvent] = field(default_factory=list)

    def freeze(self, source: str) -> ShellCommandSpan:
        """Converts this accumulator into a deep-frozen `ShellCommandSpan`."""
        return ShellCommandSpan(
            index=self.index,
            start=self.start,
            end=self.end,
            raw_text=source[self.start:self.end],
            full_start=self.full_start,
            tokens=tuple(self.tokens),
            prefix_keywords=tuple(self.prefix_keywords),
            assignments=tuple(self.assignments),
            word_tokens=tuple(self.word_tokens),
            redirects=tuple(self.redirects),
            heredocs=tuple(self.heredocs),
            herestrings=tuple(self.herestrings),
            substitutions=tuple(self.substitutions),
            separator_before=self.separator_before,
            separator_after=self.separator_after,
            subshell_depth=self.subshell_depth,
            brace_depth=self.brace_depth,
            enclosing_function=self.enclosing_function,
            in_case_arm=self.in_case_arm,
            in_pipe_stdin=self.in_pipe_stdin,
            header_kind=self.header_kind,
            frame_events_before=tuple(self.frame_events_before),
            frame_events_after=tuple(self.frame_events_after),
        )


def _record_redirect(
    cmd: CmdBuild | None,
    compound_redirects: list[ShellRedirect],
    toks: list[ShellToken],
    active_tok_indices: list[int],
    idx: int,
    target_tok: ShellToken | None,
    redir: ShellRedirect,
    heredoc: HeredocRedirect | None = None,
    herestring: HerestringRedirect | None = None,
) -> None:
    """Appends a built redirection onto its owning command or compound list."""
    if cmd is None:
        compound_redirects.append(redir)
        return
    cmd.tokens.append(replace(toks[idx], command_index=cmd.index))
    active_tok_indices.append(idx)
    if target_tok is not None:
        cmd.tokens.append(target_tok)
        cmd.substitutions.extend(target_tok.substitutions)
    cmd.redirects.append(redir)
    if heredoc is not None:
        cmd.heredocs.append(heredoc)
    if herestring is not None:
        cmd.herestrings.append(herestring)
    cmd.end = max(cmd.end, redir.end)


def _attach_heredoc(
    toks: list[ShellToken],
    idx: int,
    op: str,
    cmd: CmdBuild | None,
    heredocs_by_tok: dict[int, HeredocRedirect],
    heredoc_delim_toks: dict[int, ShellToken],
    all_heredocs: list[HeredocRedirect],
    compound_redirects: list[ShellRedirect],
    active_tok_indices: list[int],
) -> int:
    """Attaches a `<<` or `<<-` heredoc redirect whose body was resolved."""
    tok = toks[idx]
    cmd_idx = -1 if cmd is None else cmd.index
    raw_hd = heredocs_by_tok.get(idx)
    delim = heredoc_delim_toks.get(idx)
    bound_delim = (replace(delim, command_index=cmd_idx)
                   if delim is not None else None)
    hd = (replace(raw_hd, command_index=cmd_idx)
          if raw_hd is not None else None)
    end_off = bound_delim.end if bound_delim is not None else tok.end
    redir = ShellRedirect(
        operator=op,
        start=tok.start,
        end=end_off,
        fd=tok.io_number,
        fd_is_var=tok.fd_var_name is not None,
        target_token=bound_delim,
        heredoc=hd,
        missing_target=delim is None,
        command_index=cmd_idx,
    )
    if hd is not None:
        all_heredocs.append(hd)
    _record_redirect(cmd,
                     compound_redirects,
                     toks,
                     active_tok_indices,
                     idx,
                     bound_delim,
                     redir,
                     heredoc=hd)
    return idx + 1


def _attach_herestring(
    toks: list[ShellToken],
    idx: int,
    target_idx: int | None,
    cmd: CmdBuild | None,
    all_herestrings: list[HerestringRedirect],
    compound_redirects: list[ShellRedirect],
    active_tok_indices: list[int],
    collector: IssueCollector,
) -> int:
    """Attaches a `<<<` here-string redirect and its optional word operand."""
    tok = toks[idx]
    fd = tok.io_number
    fd_is_var = tok.fd_var_name is not None
    cmd_idx = -1 if cmd is None else cmd.index
    nxt = (toks[target_idx] if target_idx is not None and
           toks[target_idx].kind == TokenKind.WORD else None)
    if nxt is None or target_idx is None:
        collector.add("missing_herestring_word",
                      "Here-string operator '<<<' missing word operand.",
                      tok.start, tok.end)
        hs = HerestringRedirect(
            word_token=None,
            operator_start=tok.start,
            operator_end=tok.end,
            fd=fd,
            fd_is_var=fd_is_var,
            missing_word=True,
            command_index=cmd_idx,
        )
        redir = ShellRedirect("<<<",
                              tok.start,
                              tok.end,
                              fd,
                              fd_is_var,
                              herestring=hs,
                              missing_target=True,
                              command_index=cmd_idx)
        all_herestrings.append(hs)
        _record_redirect(cmd,
                         compound_redirects,
                         toks,
                         active_tok_indices,
                         idx,
                         None,
                         redir,
                         herestring=hs)
        return idx + 1
    bound = replace(nxt, command_index=cmd_idx)
    toks[target_idx] = bound
    hs = HerestringRedirect(
        word_token=bound,
        substitutions=bound.substitutions,
        raw_text=bound.raw_text,
        unquoted_literal_value=bound.unquoted_literal_value,
        operator_start=tok.start,
        operator_end=tok.end,
        fd=fd,
        fd_is_var=fd_is_var,
        has_dynamic_expansion=bound.has_dynamic_expansion,
        command_index=cmd_idx,
    )
    redir = ShellRedirect("<<<",
                          tok.start,
                          bound.end,
                          fd,
                          fd_is_var,
                          target_token=bound,
                          herestring=hs,
                          command_index=cmd_idx)
    all_herestrings.append(hs)
    _record_redirect(cmd,
                     compound_redirects,
                     toks,
                     active_tok_indices,
                     idx,
                     bound,
                     redir,
                     herestring=hs)
    return target_idx + 1


def _attach_simple_redirect(
    toks: list[ShellToken],
    idx: int,
    target_idx: int | None,
    op: str,
    cmd: CmdBuild | None,
    compound_redirects: list[ShellRedirect],
    active_tok_indices: list[int],
    collector: IssueCollector,
) -> int:
    """Attaches a standard redirection (`<`, `>`, `>>`, `&>`, etc.)."""
    tok = toks[idx]
    fd = tok.io_number
    fd_is_var = tok.fd_var_name is not None
    cmd_idx = -1 if cmd is None else cmd.index
    nxt = (toks[target_idx] if target_idx is not None and
           toks[target_idx].kind == TokenKind.WORD else None)
    if nxt is None or target_idx is None:
        collector.add("missing_redirect_target",
                      f"Redirection operator {op!r} missing target word.",
                      tok.start, tok.end)
        redir = ShellRedirect(op,
                              tok.start,
                              tok.end,
                              fd,
                              fd_is_var,
                              missing_target=True,
                              command_index=cmd_idx)
        _record_redirect(cmd, compound_redirects, toks, active_tok_indices, idx,
                         None, redir)
        return idx + 1
    bound = replace(nxt, command_index=cmd_idx)
    toks[target_idx] = bound
    if cmd is not None and op in ("&>", "&>>"):
        cmd.saw_bash_amp_redir = True
    redir = ShellRedirect(op,
                          tok.start,
                          bound.end,
                          fd,
                          fd_is_var,
                          target_token=bound,
                          command_index=cmd_idx)
    _record_redirect(cmd, compound_redirects, toks, active_tok_indices, idx,
                     bound, redir)
    return target_idx + 1


def attach_redirect_token(
    toks: list[ShellToken],
    idx: int,
    target_idx: int | None,
    cmd: CmdBuild | None,
    *,
    heredocs_by_tok: dict[int, HeredocRedirect],
    heredoc_delim_toks: dict[int, ShellToken],
    all_heredocs: list[HeredocRedirect],
    all_herestrings: list[HerestringRedirect],
    compound_redirects: list[ShellRedirect],
    active_tok_indices: list[int],
    collector: IssueCollector,
) -> int:
    """Dispatches `<<`/`<<-`, `<<<`, or general redirect starting at `idx`."""
    tok = toks[idx]
    op = tok.operator or tok.raw_text
    if op in ("<<", "<<-"):
        return _attach_heredoc(toks, idx, op, cmd, heredocs_by_tok,
                               heredoc_delim_toks, all_heredocs,
                               compound_redirects, active_tok_indices)
    if op == "<<<":
        return _attach_herestring(toks, idx, target_idx, cmd, all_herestrings,
                                  compound_redirects, active_tok_indices,
                                  collector)
    return _attach_simple_redirect(toks, idx, target_idx, op, cmd,
                                   compound_redirects, active_tok_indices,
                                   collector)


def consume_array_literal(
    source: str,
    toks: list[ShellToken],
    i: int,
    assign_tok: ShellToken,
    cmd: CmdBuild,
    collector: IssueCollector,
) -> int:
    """Consumes `NAME=(...)` / `NAME+=(...)` Bash array literal."""
    n = len(toks)
    open_tok = replace(toks[i + 1],
                       paren_role=ParenRole.ARRAY_OPEN,
                       command_index=cmd.index)
    toks[i + 1] = open_tok
    cmd.tokens.append(open_tok)
    depth = 0
    j = i + 2
    closed = False
    while j < n:
        t = toks[j]
        if t.kind == TokenKind.OPERATOR and t.operator == "(":
            depth += 1
            role = ParenRole.ARRAY_OPEN
        elif t.kind == TokenKind.OPERATOR and t.operator == ")":
            nt = replace(t,
                         paren_role=ParenRole.ARRAY_CLOSE,
                         command_index=cmd.index)
            toks[j] = nt
            cmd.tokens.append(nt)
            cmd.end = nt.end
            j += 1
            if depth == 0:
                closed = True
                break
            depth -= 1
            continue
        else:
            role = t.paren_role
        nt = replace(t, paren_role=role, command_index=cmd.index)
        toks[j] = nt
        cmd.tokens.append(nt)
        cmd.substitutions.extend(nt.substitutions)
        cmd.end = nt.end
        j += 1
    if not closed:
        collector.has_unclosed_compound = True
        collector.add(
            "unclosed_array_literal",
            f"Unclosed array literal for {assign_tok.raw_text!r}.",
            open_tok.start,
            len(source),
        )
    return j
