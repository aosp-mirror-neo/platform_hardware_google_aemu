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
"""Pure zero-I/O EOF finalization and frozen `ShellLexResult` builder.

Internal helper module; callers should import via `core.shell_lexer`.
Closes unclosed compound scopes, rejects dangling control operators, retains
any Phase-1 heredocs that appeared inside compound headers (fail-closed), and
deduplicates sorted `SubstitutionSpan` tuples.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Final

from core.shell_lexer_ast import (
    CaseArm,
    FunctionHeader,
    HeredocRedirect,
    HerestringRedirect,
    ShellComment,
    ShellLexResult,
    ShellRedirect,
)
from core.shell_lexer_compound import (
    ScopeFrame,
    finalize_case_arm,
    is_op,
    split_assignment_word,
    tokens_adjacent,
)
from core.shell_lexer_redirect import CmdBuild, consume_array_literal
from core.shell_lexer_types import (
    FrameEvent,
    IssueSeverity,
    ParenRole,
    ShellToken,
    SubstitutionSpan,
    TokenKind,
)
from core.shell_lexer_util import IssueCollector

__PURE_ZERO_IO__: Final[bool] = True


def bind_arith_cmd_tokens(
    toks: list[ShellToken],
    i: int,
    cmd: CmdBuild,
) -> int:
    """Attaches Phase-1 tagged `(( ... ))` tokens to `cmd` `ARITH_CMD` span."""
    n = len(toks)
    j = i
    while j < n:
        t = toks[j]
        bt = replace(t, command_index=cmd.index)
        toks[j] = bt
        cmd.tokens.append(bt)
        if bt.kind == TokenKind.WORD:
            cmd.word_tokens.append(bt)
            cmd.substitutions.extend(bt.substitutions)
        cmd.end = max(cmd.end, bt.end)
        if (j > i + 1 and t.paren_role == ParenRole.ARITH_CLOSE and
                j + 1 < n and toks[j + 1].paren_role == ParenRole.ARITH_CLOSE):
            c2 = replace(toks[j + 1], command_index=cmd.index)
            toks[j + 1] = c2
            cmd.tokens.append(c2)
            cmd.end = max(cmd.end, c2.end)
            return j + 2
        j += 1
    return n


def bind_word_or_assignment(
    source: str,
    toks: list[ShellToken],
    i: int,
    cmd: CmdBuild,
    collector: IssueCollector,
    *,
    posix: bool,
    allow_crlf: bool,
) -> int:
    """Appends one `WORD` or leading assignment/array-literal to `cmd`."""
    tok = toks[i]
    n = len(toks)
    if not cmd.word_tokens:
        assign = split_assignment_word(tok)
        if assign is not None:
            name, is_app, raw_val, lit_val = assign
            bound = replace(tok,
                            is_assignment_word=True,
                            assignment_name=name,
                            assignment_append=is_app,
                            assignment_value_raw=raw_val,
                            assignment_value_literal=lit_val,
                            command_index=cmd.index)
            toks[i] = bound
            cmd.tokens.append(bound)
            cmd.assignments.append(bound)
            cmd.substitutions.extend(bound.substitutions)
            cmd.end = max(cmd.end, bound.end)
            # Check `lit_val == ""` so `A=\<nl>(a b)` attaches as array literal.
            if (lit_val == "" and not tok.is_quoted and i + 1 < n and
                    is_op(toks[i + 1], "(") and
                    tokens_adjacent(source,
                                    tok,
                                    toks[i + 1],
                                    posix=posix,
                                    allow_crlf=allow_crlf)):
                return consume_array_literal(source, toks, i, bound, cmd,
                                             collector)
            return i + 1
    bound = replace(tok, command_index=cmd.index)
    toks[i] = bound
    cmd.tokens.append(bound)
    cmd.word_tokens.append(bound)
    cmd.substitutions.extend(bound.substitutions)
    cmd.end = max(cmd.end, bound.end)
    return i + 1


def collect_unique_substitutions(
    toks: Sequence[ShellToken],
    heredocs: Sequence[HeredocRedirect],
) -> tuple[SubstitutionSpan, ...]:
    """Deduplicates and sorts substitution spans across tokens and heredocs."""
    all_subs: list[SubstitutionSpan] = []
    seen: set[tuple[int, int, str]] = set()
    for t in toks:
        for s in t.substitutions:
            key = (s.start, s.end, s.kind.value)
            if key not in seen:
                seen.add(key)
                all_subs.append(s)
    for hd in heredocs:
        for s in hd.substitutions:
            key = (s.start, s.end, s.kind.value)
            if key not in seen:
                seen.add(key)
                all_subs.append(s)
    all_subs.sort(key=lambda sp: (sp.start, sp.end))
    return tuple(all_subs)


def finalize_lex_result(
    *,
    source: str,
    posix: bool,
    toks: list[ShellToken],
    commands: list[CmdBuild],
    scopes: list[ScopeFrame],
    dangling_op: tuple[str, int, int] | None,
    heredocs_by_tok: dict[int, HeredocRedirect],
    all_heredocs: list[HeredocRedirect],
    all_herestrings: list[HerestringRedirect],
    compound_redirects: list[ShellRedirect],
    comments: list[ShellComment],
    func_headers: list[FunctionHeader],
    case_arms: list[CaseArm],
    pending_events: list[FrameEvent],
    collector: IssueCollector,
) -> ShellLexResult:
    """Checks EOF invariants and returns the deep-frozen `ShellLexResult`."""
    src_len = len(source)
    if dangling_op is not None:
        op, start, end = dangling_op
        collector.add(
            "unexpected_eof_operator",
            f"Trailing control operator {op!r} missing following command.",
            start, end)
    for frame in reversed(scopes):
        collector.has_unclosed_compound = True
        collector.add(f"unclosed_{frame.kind}",
                      f"Unclosed {frame.kind!r} compound construct.",
                      frame.open_pos, src_len)
        if frame.kind == "case" and frame.stage == "body":
            case_arms.append(finalize_case_arm(frame, src_len, ""))
    # Safety net: never silently discard a Phase-1 heredoc that fell inside a
    # compound header (`[[ <<EOF ]]`, `A=(<<EOF)`, etc.).
    attached_starts = {hd.operator_start for hd in all_heredocs}
    for hd in heredocs_by_tok.values():
        if hd.operator_start not in attached_starts:
            all_heredocs.append(hd)
            collector.add(
                "unattached_heredoc",
                f"Here-document {hd.delimiter!r} appeared inside a compound "
                "header or literal without attaching.", hd.operator_start,
                hd.operator_end)
    frozen_cmds = tuple(c.freeze(source) for c in commands)
    cmd_hd_map = {c.index: c.heredocs for c in frozen_cmds if c.heredocs}
    issues = tuple(collector.issues)
    return ShellLexResult(
        source=source,
        posix=posix,
        tokens=tuple(toks),
        commands=frozen_cmds,
        heredocs=tuple(all_heredocs),
        herestrings=tuple(all_herestrings),
        compound_redirects=tuple(compound_redirects),
        command_heredocs=cmd_hd_map,
        substitutions=collect_unique_substitutions(toks, all_heredocs),
        comments=tuple(comments),
        function_headers=tuple(func_headers),
        case_arms=tuple(case_arms),
        issues=issues,
        warnings=tuple(
            x.message for x in issues if x.severity == IssueSeverity.WARNING),
        errors=tuple(
            x.message for x in issues if x.severity != IssueSeverity.WARNING),
        trailing_frame_events=tuple(pending_events),
        has_unterminated_quote=collector.has_unterminated_quote,
        has_unterminated_heredoc=collector.has_unterminated_heredoc,
        has_unterminated_substitution=collector.has_unterminated_substitution,
        has_unclosed_compound=collector.has_unclosed_compound,
        exceeded_nesting_depth=collector.exceeded_nesting_depth)
