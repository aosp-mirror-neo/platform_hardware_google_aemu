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
"""Pure zero-I/O Python token line projection and shared lexical helpers.

Exports `join_code_tokens` and `scan_quoted_step`, shared across Python and
C-like/JS/TS/Kotlin token and template-interpolation scanners.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence
import textwrap
import tokenize
from typing import Final

from lib.formal.anchor_primitives import split_blob_lines

__PURE_ZERO_IO__: Final[bool] = True

_NO_SPACE_BEFORE: Final[frozenset[str]] = frozenset(
    {"::", ".", "->", "?.", "(", "[", ")", "]", ",", ";", ":"})
_NO_SPACE_AFTER: Final[frozenset[str]] = frozenset(
    {"::", ".", "->", "?.", "(", "["})

FSTRING_START: Final[int | None] = getattr(tokenize, "FSTRING_START", None)
FSTRING_MIDDLE: Final[int | None] = getattr(tokenize, "FSTRING_MIDDLE", None)
FSTRING_END: Final[int | None] = getattr(tokenize, "FSTRING_END", None)
PY_STRING_TOKENS: Final[frozenset[int]] = frozenset(
    tok for tok in (tokenize.STRING, FSTRING_START, FSTRING_MIDDLE, FSTRING_END)
    if tok is not None)
_PY_SKIP_TOKS: Final[frozenset[int]] = frozenset(tok for tok in (
    tokenize.COMMENT,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.ENCODING,
    tokenize.ENDMARKER,
    FSTRING_MIDDLE,
    FSTRING_END,
) if tok is not None)


def join_code_tokens(parts: Sequence[str]) -> str:
    """Joins tokens while keeping `::`, `.`, `->`, and call syntax intact."""
    if not parts:
        return ""
    out: list[str] = [parts[0]]
    for tok in parts[1:]:
        prev = out[-1]
        if tok in _NO_SPACE_BEFORE or prev in _NO_SPACE_AFTER:
            out.append(tok)
        else:
            out.append(" ")
            out.append(tok)
    return "".join(out)


def _collect_python_docstring_lines(tree: ast.Module) -> set[int]:
    """Collects 1-based line numbers belonging strictly to AST docstrings."""
    doc_lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(
                node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if (isinstance(first, ast.Expr) and
                isinstance(first.value, ast.Constant) and
                isinstance(first.value.value, str)):
            end_ln = getattr(first, "end_lineno", first.lineno) or first.lineno
            doc_lines.update(range(first.lineno, end_ln + 1))
    return doc_lines


def _is_python_fstring_token(raw: str) -> bool:
    for ch in raw:
        if ch in ("'", '"'):
            return False
        if ch in ("f", "F"):
            return True
    return False


def scan_quoted_step(
    text: str,
    idx: int,
    cur_line: int,
    quote: str | None,
    *,
    quotes: tuple[str, ...],
    allow_triple: bool = False,
) -> tuple[int, int, str | None, str | None]:
    """Advances one quote-entry or in-string step; None chunk when inactive.

    Caller preconditions: `0 <= idx < len(text)` and any unescaped `"\\n"` at
    `text[idx]` must be handled by the caller before invoking this step.
    """
    n = len(text)
    ch = text[idx]
    if quote is not None:
        if text.startswith(quote, idx):
            return (idx + len(quote), cur_line, None, quote)
        if ch == "\\" and idx + 1 < n:
            next_line = cur_line + (1 if text[idx + 1] == "\n" else 0)
            return (idx + 2, next_line, quote, text[idx:idx + 2])
        return (idx + 1, cur_line, quote, ch)
    if ch in quotes:
        delim = (text[idx:idx + 3]
                 if allow_triple and text[idx:idx + 3] == ch * 3 else ch)
        return (idx + len(delim), cur_line, delim, delim)
    return (idx, cur_line, quote, None)


def _step_fstring_expr_delim(
    body: str,
    idx: int,
    brace_d: int,
    paren_d: int,
    bracket_d: int,
) -> tuple[int, int, bool]:
    ch = body[idx]
    if ch == "(":
        return (paren_d + 1, bracket_d, False)
    if ch == ")" and paren_d > 0:
        return (paren_d - 1, bracket_d, False)
    if ch == "[":
        return (paren_d, bracket_d + 1, False)
    if ch == "]" and bracket_d > 0:
        return (paren_d, bracket_d - 1, False)
    at_top = brace_d == 1 and paren_d == 0 and bracket_d == 0
    is_fmt = (ch == "!" and body[idx:idx + 2] != "!=") or (
        ch == ":" and body[idx:idx + 2] != ":=")
    return (paren_d, bracket_d, at_top and is_fmt)


def _scan_py_fstring_field(
    body: str,
    start: int,
    start_line: int,
) -> tuple[int, int, str]:
    """Scans one `{expr[!conv][:fmt]}` Python f-string interpolation field."""
    n = len(body)
    j = start
    cur_line = start_line
    brace_d = 1
    paren_d = 0
    bracket_d = 0
    quote: str | None = None
    in_fmt = False
    line_buf: dict[int, list[str]] = {}
    while j < n and brace_d > 0:
        ch = body[j]
        if ch == "\n":
            cur_line += 1
            j += 1
            continue
        emit_line = cur_line
        nxt, cur_line, quote, chunk = scan_quoted_step(
            body, j, cur_line, quote, quotes=('"', "'"), allow_triple=True)
        if chunk is not None:
            if not in_fmt:
                line_buf.setdefault(emit_line, []).append(chunk)
            j = nxt
            continue
        if not in_fmt and ch == "#":
            nl = body.find("\n", j + 1)
            j = n if nl < 0 else nl
            continue
        if ch == "{":
            brace_d += 1
        elif ch == "}":
            brace_d -= 1
            if brace_d == 0:
                j += 1
                break
        elif not in_fmt:
            paren_d, bracket_d, in_fmt = _step_fstring_expr_delim(
                body, j, brace_d, paren_d, bracket_d)
        if not in_fmt:
            line_buf.setdefault(cur_line, []).append(ch)
        j += 1
    expr = "\n".join(
        "".join(line_buf.get(ln, ())) for ln in range(start_line, cur_line + 1))
    return (j, cur_line, expr)


def _extract_py_fstring_exprs(
    lexeme: str,
    start_line: int,
) -> list[tuple[int, str]]:
    """Extracts `(start_line, expr_src)` pairs from a pre-3.12 f-string."""
    q_idx = 0
    while q_idx < len(lexeme) and lexeme[q_idx] not in ("'", '"'):
        q_idx += 1
    is_raw = "r" in lexeme[:q_idx].lower()
    q_ch = lexeme[q_idx]
    delim = (lexeme[q_idx:q_idx + 3] if lexeme[q_idx:q_idx + 3] == q_ch *
             3 else q_ch)
    body = lexeme[q_idx + len(delim):len(lexeme) - len(delim)]
    n = len(body)
    i = 0
    cur_line = start_line
    exprs: list[tuple[int, str]] = []
    while i < n:
        ch = body[i]
        if not is_raw and ch == "\\" and i + 1 < n:
            if body[i + 1] == "\n":
                cur_line += 1
            i += 2
            continue
        if ch == "\n":
            cur_line += 1
            i += 1
            continue
        if body[i:i + 2] in ("{{", "}}"):
            i += 2
            continue
        if ch == "{":
            fld_start = cur_line
            nxt, cur_line, expr = _scan_py_fstring_field(body, i + 1, cur_line)
            if expr.strip():
                exprs.append((fld_start, expr))
            i = nxt
            continue
        i += 1
    return exprs


def tokenize_python_source(
    src: str,
    *,
    raw_lines: Sequence[str] | None = None,
) -> tuple[tokenize.TokenInfo, ...] | None:
    """Tokenizes Python `src`, returning `None` on lexer/indent errors."""
    lines = split_blob_lines(src) if raw_lines is None else raw_lines
    lines_with_nl = [f"{ln}\n" for ln in lines]
    if not lines_with_nl:
        return ()
    try:
        return tuple(tokenize.generate_tokens(iter(lines_with_nl).__next__))
    except (tokenize.TokenError, IndentationError, RecursionError):
        return None


def parse_and_tokenize_python(
    text: str,
) -> tuple[ast.Module, tuple[str, ...], tuple[tokenize.TokenInfo, ...]] | None:
    """Normalizes CRLF, parses AST, and tokenizes Python source."""
    norm = text.replace("\r\n", "\n")
    try:
        tree = ast.parse(norm)
    except (SyntaxError, ValueError, RecursionError):
        return None
    raw_lines = split_blob_lines(norm)
    tokens = tokenize_python_source(norm, raw_lines=raw_lines)
    if tokens is None:
        return None
    return (tree, raw_lines, tokens)


def _emit_raw_expr_lines(
    expr_src: str,
    expr_ln: int,
    by_line: dict[int, list[str]],
) -> None:
    for off, sub_line in enumerate(expr_src.split("\n")):
        stripped = sub_line.strip()
        if stripped:
            by_line.setdefault(expr_ln + off, []).append(stripped)


def _emit_fstring_expr_tokens(
    raw_string: str,
    start_ln: int,
    by_line: dict[int, list[str]],
) -> None:
    for expr_ln, expr_src in _extract_py_fstring_exprs(raw_string, start_ln):
        dedented = textwrap.dedent(expr_src.lstrip(" \t"))
        sub_tokens = tokenize_python_source(dedented)
        if sub_tokens is not None:
            _emit_python_tokens(sub_tokens, set(), expr_ln - 1, by_line)
        else:
            _emit_raw_expr_lines(expr_src, expr_ln, by_line)


def _append_token_span(
    by_line: dict[int, list[str]], start_ln: int, end_ln: int, val: str
) -> None:
    for ln in range(start_ln, end_ln + 1):
        by_line.setdefault(ln, []).append(val)


def _emit_python_tokens(
    tokens: Iterable[tokenize.TokenInfo],
    doc_lines: set[int],
    line_offset: int,
    by_line: dict[int, list[str]],
) -> None:
    """Projects pre-tokenized Python tokens into `by_line`."""
    for tok in tokens:
        if tok.type in _PY_SKIP_TOKS:
            continue
        start_ln = tok.start[0] + line_offset
        end_ln = tok.end[0] + line_offset
        if tok.type == FSTRING_START:
            if start_ln not in doc_lines:
                by_line.setdefault(start_ln, []).append('""')
            continue
        if tok.type == tokenize.STRING:
            if start_ln in doc_lines:
                continue
            by_line.setdefault(start_ln, []).append('""')
            if _is_python_fstring_token(tok.string):
                _emit_fstring_expr_tokens(tok.string, start_ln, by_line)
            continue
        val = tok.string.strip()
        if val:
            _append_token_span(by_line, start_ln, end_ln, val)


def project_python_lines(text: str) -> dict[int, str] | None:
    """Projects non-comment, non-docstring Python tokens onto 1-based lines."""
    parsed = parse_and_tokenize_python(text)
    if parsed is None:
        return None
    tree, _, tokens = parsed
    doc_lines = _collect_python_docstring_lines(tree)
    by_line: dict[int, list[str]] = {}
    _emit_python_tokens(tokens, doc_lines, 0, by_line)
    return {ln: join_code_tokens(parts) for ln, parts in by_line.items()}


__all__ = (
    "FSTRING_END",
    "FSTRING_MIDDLE",
    "FSTRING_START",
    "PY_STRING_TOKENS",
    "join_code_tokens",
    "parse_and_tokenize_python",
    "project_python_lines",
    "scan_quoted_step",
    "tokenize_python_source",
)
