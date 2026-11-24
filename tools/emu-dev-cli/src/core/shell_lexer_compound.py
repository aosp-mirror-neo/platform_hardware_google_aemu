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
"""Pure zero-I/O compound/function/case helpers for the structural pass.

Internal helper module; callers should import via `core.shell_lexer`.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Final

from core.shell_lexer_ast import CaseArm, FunctionHeader
from core.shell_lexer_types import (
    FunctionBodyKind,
    FunctionStyle,
    ParenRole,
    QuoteKind,
    RESERVED_WORDS,
    ShellToken,
    TokenKind,
)
from core.shell_lexer_util import (
    skip_line_continuations,
    split_assignment_prefix,
)

__PURE_ZERO_IO__: Final[bool] = True

COMPOUND_OPEN_WORDS: Final[frozenset[str]] = frozenset({
    "[[",
    "case",
    "for",
    "if",
    "select",
    "until",
    "while",
})


@dataclass
class ScopeFrame:
    """Active compound construct scope on the structural parser stack."""

    kind: str
    open_pos: int
    func_name: str | None = None
    in_pipe_stdin: bool = False
    had_command: bool = False
    stage: str = ""
    case_word: ShellToken | None = None
    arm_start: int = 0
    arm_patterns: list[ShellToken] = field(default_factory=list)
    arm_had_lparen: bool = False
    arm_cmd_indices: list[int] = field(default_factory=list)
    pat_paren_depth: int = 0
    at_pat_start: bool = True

    def reset_case_arm(self, arm_start: int) -> None:
        """Resets pattern accumulator state for the next `case` arm."""
        self.stage = "pattern"
        self.at_pat_start = True
        self.pat_paren_depth = 0
        self.arm_patterns.clear()
        self.arm_had_lparen = False
        self.arm_cmd_indices.clear()
        self.arm_start = arm_start


def split_assignment_word(
    token: ShellToken,) -> tuple[str, bool, str, str | None] | None:
    """Parses an unquoted-name `NAME=val`, `NAME+=val`, or `a[k]=val` word.

    Returns `(name, is_append, raw_value, literal_value)` or `None` when the
    leading name/equals prefix is quoted, escaped, or not a valid POSIX name.
    `literal_value` is `None` whenever the token contains dynamic expansion or
    a NUL byte.
    """
    if token.kind != TokenKind.WORD or not token.parts:
        return None
    first = token.parts[0]
    if first.kind != QuoteKind.UNQUOTED or first.literal_value is None:
        return None
    parsed = split_assignment_prefix(first.literal_value)
    if parsed is None:
        return None
    name, is_append, lit_val_off = parsed
    raw = first.raw_text
    lit = first.literal_value
    if len(raw) == len(lit):
        raw_idx = lit_val_off
    else:
        raw_idx = 0
        for ch in lit[:lit_val_off]:
            while raw_idx < len(raw) and raw[raw_idx] != ch:
                if raw.startswith("\\\n", raw_idx):
                    raw_idx += 2
                elif raw.startswith("\\\r\n", raw_idx):
                    raw_idx += 3
                else:
                    return None
            if raw_idx >= len(raw):
                return None
            raw_idx += 1
    raw_val = token.raw_text[raw_idx:]
    if token.has_dynamic_expansion or token.unquoted_literal_value is None:
        lit_val = None
    else:
        lit_val = token.unquoted_literal_value[lit_val_off:]
    return (name, is_append, raw_val, lit_val)


def is_unquoted_keyword(tok: ShellToken, value: str | None = None) -> bool:
    """Returns True for an unquoted, static `WORD` or `RESERVED_WORD`."""
    if tok.kind not in (TokenKind.WORD, TokenKind.RESERVED_WORD):
        return False
    if tok.is_quoted or tok.has_dynamic_expansion:
        return False
    if tok.unquoted_literal_value is None:
        return False
    return True if value is None else tok.unquoted_literal_value == value


def is_op(tok: ShellToken, op: str) -> bool:
    """Returns True if `tok` is an `OPERATOR` matching canonical `op`."""
    return tok.kind == TokenKind.OPERATOR and tok.operator == op


def is_compound_opener_tok(tok: ShellToken) -> bool:
    """Returns True when `tok` starts a brace group, subshell, or compound."""
    if is_op(tok, "("):
        return True
    if is_unquoted_keyword(tok, "{"):
        return True
    return (is_unquoted_keyword(tok) and
            tok.unquoted_literal_value in COMPOUND_OPEN_WORDS)


def peek_body_kind(tokens: list[ShellToken], idx: int) -> FunctionBodyKind:
    """Skips blank newlines starting at `idx` to classify a function body."""
    j = idx
    n = len(tokens)
    while j < n and is_op(tokens[j], "\n"):
        j += 1
    if j >= n:
        return FunctionBodyKind.MISSING
    nxt = tokens[j]
    if is_unquoted_keyword(nxt, "{"):
        return FunctionBodyKind.BRACE_GROUP
    if (is_op(nxt, "(") and nxt.paren_role == ParenRole.ARITH_OPEN and
            j + 1 < n and is_op(tokens[j + 1], "(") and
            tokens[j + 1].paren_role == ParenRole.ARITH_OPEN):
        return FunctionBodyKind.COMPOUND
    if is_op(nxt, "("):
        return FunctionBodyKind.SUBSHELL
    if (is_unquoted_keyword(nxt) and
            nxt.unquoted_literal_value in COMPOUND_OPEN_WORDS):
        return FunctionBodyKind.COMPOUND
    if nxt.kind == TokenKind.OPERATOR:
        return FunctionBodyKind.MISSING
    if (is_unquoted_keyword(nxt) and
            nxt.unquoted_literal_value in ("}", "fi", "done", "esac")):
        return FunctionBodyKind.MISSING
    return FunctionBodyKind.SIMPLE


def try_match_posix_func_header(
    source: str,
    tokens: list[ShellToken],
    idx: int,
) -> tuple[int, FunctionHeader, str] | None:
    """Detects `fname ()` at `idx`. Returns `(next_idx, header, name)`."""
    n = len(tokens)
    if idx + 2 >= n:
        return None
    name_tok = tokens[idx]
    if name_tok.kind != TokenKind.WORD or name_tok.has_dynamic_expansion:
        return None
    if name_tok.is_quoted:
        return None
    name_val = name_tok.unquoted_literal_value
    if not name_val or name_val in RESERVED_WORDS or "=" in name_val:
        return None
    open_tok = tokens[idx + 1]
    close_tok = tokens[idx + 2]
    if not (is_op(open_tok, "(") and is_op(close_tok, ")")):
        return None
    tokens[idx + 1] = replace(open_tok, paren_role=ParenRole.FUNC_DEF_OPEN)
    tokens[idx + 2] = replace(close_tok, paren_role=ParenRole.FUNC_DEF_CLOSE)
    body_kind = peek_body_kind(tokens, idx + 3)
    hdr = FunctionHeader(
        name=name_val,
        raw_text=source[name_tok.start:close_tok.end],
        start=name_tok.start,
        end=close_tok.end,
        style=FunctionStyle.POSIX,
        has_parens=True,
        body_kind=body_kind,
    )
    next_idx = idx + 3
    while next_idx < n and is_op(tokens[next_idx], "\n"):
        next_idx += 1
    return (next_idx, hdr, name_val)


def match_keyword_func_header(
    source: str,
    tokens: list[ShellToken],
    idx: int,
) -> tuple[int, FunctionHeader | None, str | None]:
    """Consumes Bash/Ksh `function fname [()]` at `idx`."""
    n = len(tokens)
    kw_tok = tokens[idx]
    tokens[idx] = replace(
        kw_tok,
        kind=TokenKind.RESERVED_WORD,
        is_reserved_word=True,
    )
    if idx + 1 >= n or tokens[idx + 1].kind != TokenKind.WORD:
        return (idx + 1, None, None)
    name_tok = tokens[idx + 1]
    name_val = name_tok.effective_text
    end_off = name_tok.end
    cur = idx + 2
    has_parens = False
    if (cur + 1 < n and is_op(tokens[cur], "(") and
            is_op(tokens[cur + 1], ")")):
        tokens[cur] = replace(tokens[cur], paren_role=ParenRole.FUNC_DEF_OPEN)
        tokens[cur + 1] = replace(tokens[cur + 1],
                                  paren_role=ParenRole.FUNC_DEF_CLOSE)
        end_off = tokens[cur + 1].end
        cur += 2
        has_parens = True
    body_kind = peek_body_kind(tokens, cur)
    hdr = FunctionHeader(
        name=name_val,
        raw_text=source[kw_tok.start:end_off],
        start=kw_tok.start,
        end=end_off,
        style=FunctionStyle.KEYWORD,
        has_parens=has_parens,
        body_kind=body_kind,
    )
    while cur < n and is_op(tokens[cur], "\n"):
        cur += 1
    return (cur, hdr, name_val)


def finalize_case_arm(
    frame: ScopeFrame,
    end_off: int,
    terminator: str,
) -> CaseArm:
    """Creates an immutable `CaseArm` snapshot from an active `case` frame."""
    return CaseArm(
        case_word=frame.case_word,
        patterns=tuple(frame.arm_patterns),
        start=frame.arm_start,
        end=end_off,
        had_leading_paren=frame.arm_had_lparen,
        terminator=terminator,
        command_indices=tuple(frame.arm_cmd_indices),
    )


def tokens_adjacent(
    source: str,
    first: ShellToken,
    second: ShellToken,
    *,
    posix: bool,
    allow_crlf: bool,
) -> bool:
    """Returns True if `first` precedes `second` (ignoring `\\<nl>`)."""
    return skip_line_continuations(source,
                                   first.end,
                                   posix,
                                   allow_crlf=allow_crlf) == second.start


def scan_for_arith_end(
    source: str,
    tokens: list[ShellToken],
    idx: int,
    *,
    posix: bool,
    allow_crlf: bool,
) -> int | None:
    """Finds matching adjacent `))` token index for C-style `for ((...))`."""
    n = len(tokens)
    depth = 0
    j = idx
    while j < n:
        tok = tokens[j]
        if is_op(tok, "("):
            depth += 1
        elif is_op(tok, ")"):
            if depth > 0:
                depth -= 1
            elif (j + 1 < n and is_op(tokens[j + 1], ")") and tokens_adjacent(
                    source, tok, tokens[j + 1], posix=posix,
                    allow_crlf=allow_crlf)):
                return j + 1
            else:
                return None
        j += 1
    return None
