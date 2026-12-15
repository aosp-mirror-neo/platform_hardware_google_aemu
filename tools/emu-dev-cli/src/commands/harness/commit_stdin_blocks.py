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
"""Pure zero-I/O compound-block matcher for `commit_stdin_redirects.py`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, TYPE_CHECKING

from core.shell_lexer import ParenRole, TokenKind

if TYPE_CHECKING:
    from core.shell_lexer import ShellLexResult, ShellRedirect, ShellToken
    from core.shell_segments import LexScopeMap, ScannedShellSegment

__PURE_ZERO_IO__: Final[bool] = True

PIPE_OPS: Final[frozenset[str]] = frozenset({"|", "|&"})
_OPEN_TO_KIND: Final[dict[str, str]] = {
    "{": "brace",
    "if": "if",
    "case": "case",
    "[[": "cond",
    "for": "loop",
    "select": "loop",
    "until": "loop",
    "while": "loop",
}
_CLOSE_TO_KIND: Final[dict[str, str]] = {
    "}": "brace",
    "fi": "if",
    "esac": "case",
    "]]": "cond",
    "done": "loop",
}


@dataclass(frozen=True, slots=True)
class CompoundBlock:
    """Matched compound construct span `[open_start, close_end)` plus pipe bit."""

    kind: str
    open_start: int
    close_end: int
    is_piped: bool


def _pop_block(
    stack: list[tuple[str, int, bool]],
    expected: str,
) -> tuple[int, bool] | None:
    for i in range(len(stack) - 1, -1, -1):
        if stack[i][0] == expected:
            _, open_start, is_piped = stack.pop(i)
            return (open_start, is_piped)
    return None


def scan_compound_blocks(tokens: Sequence[ShellToken]) -> list[CompoundBlock]:
    """Matches compound constructs recording whether each follows `|`/`|&`."""
    blocks: list[CompoundBlock] = []
    stack: list[tuple[str, int, bool]] = []
    after_pipe = expect_time_flag = expect_coproc_name = False
    n_tok = len(tokens)
    for i, tok in enumerate(tokens):
        if tok.kind == TokenKind.RESERVED_WORD:
            raw = tok.raw_text
            if raw in ("!", "time", "coproc"):
                expect_time_flag = raw == "time"
                expect_coproc_name = raw == "coproc"
                continue
            if (ok := _OPEN_TO_KIND.get(raw)) is not None:
                stack.append((ok, tok.start, after_pipe))
            elif (ck := _CLOSE_TO_KIND.get(raw)) is not None:
                hit = _pop_block(stack, ck)
                if hit is not None:
                    blocks.append(CompoundBlock(ck, hit[0], tok.end, hit[1]))
        elif tok.paren_role == ParenRole.SUBSHELL_OPEN:
            stack.append(("subshell", tok.start, after_pipe))
        elif tok.paren_role == ParenRole.SUBSHELL_CLOSE:
            hit = _pop_block(stack, "subshell")
            if hit is not None:
                blocks.append(CompoundBlock("subshell", hit[0], tok.end,
                                            hit[1]))
        elif tok.paren_role == ParenRole.ARITH_OPEN:
            if i == 0 or tokens[i - 1].paren_role != ParenRole.ARITH_OPEN:
                stack.append(("arith", tok.start, after_pipe))
        elif tok.paren_role == ParenRole.ARITH_CLOSE:
            if (i + 1 >= n_tok or
                    tokens[i + 1].paren_role != ParenRole.ARITH_CLOSE):
                hit = _pop_block(stack, "arith")
                if hit is not None:
                    blocks.append(
                        CompoundBlock("arith", hit[0], tok.end, hit[1]))
        elif tok.kind == TokenKind.OPERATOR:
            if tok.raw_text in PIPE_OPS:
                after_pipe = True
            elif tok.raw_text != "\n":
                after_pipe = False
            expect_time_flag = expect_coproc_name = False
            continue
        elif expect_time_flag and tok.unquoted_literal_value in ("-p", "--"):
            expect_time_flag = tok.unquoted_literal_value == "-p"
            continue
        elif expect_coproc_name and tok.kind == TokenKind.WORD:
            expect_coproc_name = False
            continue
        after_pipe = expect_time_flag = expect_coproc_name = False
    return blocks


def enclosing_redirect_pairs(
    span_start: int,
    span_end: int,
    lex_result: ShellLexResult,
    blocks: Sequence[CompoundBlock],
) -> list[tuple[CompoundBlock, ShellRedirect]]:
    """Returns `(owner_block, redirect)` pairs enclosing `[span_start, span_end)`."""
    by_close = sorted(blocks, key=lambda b: (b.close_end, -b.open_start))
    pairs: list[tuple[CompoundBlock, ShellRedirect]] = []
    for cr in lex_result.compound_redirects:
        owner: CompoundBlock | None = None
        for blk in by_close:
            if blk.close_end <= cr.start:
                owner = blk
            else:
                break
        if owner is not None and (owner.open_start <= span_start and
                                  span_end <= owner.close_end):
            pairs.append((owner, cr))
    pairs.sort(key=lambda x: (x[0].open_start, -x[0].close_end, x[1].start))
    return pairs


def split_enclosing_compound_redirects(
    seg: ScannedShellSegment,
    lex_result: ShellLexResult,
    scope_map: LexScopeMap,
) -> tuple[tuple[ShellRedirect, ...], tuple[ShellRedirect, ...]]:
    """Splits ordered enclosing compound redirects into `(pre_pipe, post_pipe)`."""
    del scope_map
    span = seg.source_span
    if seg.depth != 0 or span is None:
        return ((), ())
    blocks = scan_compound_blocks(lex_result.tokens)
    enclosing = enclosing_redirect_pairs(span.start, span.end, lex_result,
                                         blocks)
    if not enclosing:
        return ((), ())
    if not seg.piped_from_previous or span.separator_before in PIPE_OPS:
        return (tuple(cr for _, cr in enclosing), ())
    piped_starts = [
        b.open_start
        for b in blocks
        if b.is_piped and b.open_start <= span.start and span.end <= b.close_end
    ]
    if not piped_starts:
        return (tuple(cr for _, cr in enclosing), ())
    pivot = max(piped_starts)
    return (
        tuple(cr for o, cr in enclosing if o.open_start < pivot),
        tuple(cr for o, cr in enclosing if o.open_start >= pivot),
    )


__all__: Final[tuple[str, ...]] = (
    "CompoundBlock",
    "PIPE_OPS",
    "enclosing_redirect_pairs",
    "scan_compound_blocks",
    "split_enclosing_compound_redirects",
)
