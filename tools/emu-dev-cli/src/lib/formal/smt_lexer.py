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
"""Pure zero-I/O SMT-LIB2 §3.1 lexer and S-expression parser."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from core.errors import FormalGateError
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    collect_named_annotation_labels,
    collect_raw_symbols,
    contains_named_annotation,
    expr_contains_symbol,
    format_smt_string,
    format_smt_symbol,
    is_simple_symbol,
    is_symbol_char,
    is_symbol_start,
    make_symbol,
    render_sexpr,
    sexpr_signature,
    strip_named_annotations,
    symbol_name,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__ = (
    "MAX_SEXPR_DEPTH",
    "SmtAtom",
    "SmtExpr",
    "SmtList",
    "collect_named_annotation_labels",
    "collect_raw_symbols",
    "contains_named_annotation",
    "expr_contains_symbol",
    "format_smt_string",
    "format_smt_symbol",
    "is_simple_symbol",
    "make_symbol",
    "parse_smtlib2",
    "render_sexpr",
    "sexpr_signature",
    "strip_named_annotations",
    "symbol_name",
)

MAX_SEXPR_DEPTH: Final[int] = 256
_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")


@dataclass(frozen=True)
class _ParenToken:
    kind: str
    line: int
    col: int


_Token = SmtAtom | _ParenToken


def _syntax_error(label: str, line: int, col: int,
                  message: str) -> FormalGateError:
    return FormalGateError(
        f"SMT-LIB2 syntax error in {label}:{line}:{col}: {message}",
        remediation=(
            "Ensure valid SMT-LIB2 syntax with balanced parentheses, "
            'quote-doubled string literals (""), and closed |...| symbols '
            "without backslashes."),
        details={
            "label": label,
            "line": line,
            "col": col,
        },
    )


def _advance_pos(ch: str, line: int, col: int) -> tuple[int, int]:
    return (line + 1, 1) if ch == "\n" else (line, col + 1)


def _is_ascii_digit(ch: str) -> bool:
    return ch.isascii() and ch.isdigit()


def _scan_string(source: str, start: int, line: int, col: int,
                 label: str) -> tuple[SmtAtom, int, int, int]:
    """Scans an SMT-LIB2 §3.1 string literal (`""` escape only, not `\\`)."""
    n = len(source)
    i = start + 1
    cur_line, cur_col = line, col + 1
    chars: list[str] = []
    while i < n:
        ch = source[i]
        if ch == '"':
            if i + 1 < n and source[i + 1] == '"':
                chars.append('"')
                i += 2
                cur_col += 2
                continue
            raw = source[start:i + 1]
            return (SmtAtom("string", "".join(chars), raw, line,
                            col), i + 1, cur_line, cur_col + 1)
        chars.append(ch)
        cur_line, cur_col = _advance_pos(ch, cur_line, cur_col)
        i += 1
    raise _syntax_error(label, line, col, "unterminated string literal.")


def _scan_quoted_symbol(source: str, start: int, line: int, col: int,
                        label: str) -> tuple[SmtAtom, int, int, int]:
    """Scans a `|...|` quoted symbol per SMT-LIB 2.6 §3.1 (forbids `\\`)."""
    n = len(source)
    i = start + 1
    cur_line, cur_col = line, col + 1
    chars: list[str] = []
    while i < n:
        ch = source[i]
        if ch == "|":
            raw = source[start:i + 1]
            return (SmtAtom("symbol", "".join(chars), raw, line,
                            col), i + 1, cur_line, cur_col + 1)
        if ch == "\\":
            raise _syntax_error(
                label, cur_line, cur_col,
                "backslash is forbidden inside SMT-LIB2 |...| quoted symbols.")
        chars.append(ch)
        cur_line, cur_col = _advance_pos(ch, cur_line, cur_col)
        i += 1
    raise _syntax_error(label, line, col, "unterminated |...| quoted symbol.")


def _scan_hash_literal(source: str, start: int, line: int, col: int,
                       label: str) -> tuple[SmtAtom, int, int]:
    """Scans `#x...` hexadecimal or `#b...` binary bit-vector literals."""
    n = len(source)
    if start + 1 >= n:
        raise _syntax_error(label, line, col,
                            "incomplete '#' bit-vector literal.")
    prefix = source[start + 1]
    if prefix not in ("x", "b"):
        raise _syntax_error(
            label, line, col,
            f"unsupported literal prefix '#{prefix}'; expected '#b' or '#x'.")
    allowed = _HEX_DIGITS if prefix == "x" else ("0", "1")
    kind = "hexadecimal" if prefix == "x" else "binary"
    j = start + 2
    while j < n and source[j] in allowed:
        j += 1
    if j == start + 2:
        raise _syntax_error(label, line, col,
                            f"empty '#{prefix}' {kind} literal.")
    if j < n and is_symbol_char(source[j]):
        raise _syntax_error(
            label, line, col,
            f"invalid character {source[j]!r} in {kind} literal.")
    raw = source[start:j]
    val = raw.lower() if prefix == "x" else raw
    return SmtAtom(kind, val, raw, line, col), j, col + (j - start)


def _scan_number(source: str, start: int, line: int, col: int,
                 label: str) -> tuple[SmtAtom, int, int]:
    """Scans ASCII decimal numeral (`[0-9]+`) or decimal (`[0-9]+.[0-9]+`)."""
    n = len(source)
    j = start
    while j < n and _is_ascii_digit(source[j]):
        j += 1
    if j < n and source[j] == ".":
        k = j + 1
        while k < n and _is_ascii_digit(source[k]):
            k += 1
        if k == j + 1:
            raise _syntax_error(label, line, col,
                                "decimal literal missing fractional digits.")
        if k < n and is_symbol_char(source[k]):
            raise _syntax_error(
                label, line, col,
                f"invalid trailing char {source[k]!r} in decimal literal.")
        raw = source[start:k]
        return SmtAtom("decimal", raw, raw, line, col), k, col + (k - start)
    if j < n and is_symbol_char(source[j]):
        raise _syntax_error(
            label, line, col,
            f"invalid trailing char {source[j]!r} in numeral literal.")
    raw = source[start:j]
    return SmtAtom("numeral", raw, raw, line, col), j, col + (j - start)


def _tokenize_smtlib2(source: str, *, label: str) -> tuple[_Token, ...]:
    if "\x00" in source:
        raise FormalGateError(
            f"SMT-LIB2 input {label} contains a NUL byte.",
            remediation="Remove NUL bytes from the SMT-LIB2 script.",
            details={"label": label},
        )
    tokens: list[_Token] = []
    i, n, line, col = 0, len(source), 1, 1
    while i < n:
        ch = source[i]
        if ch in (" ", "\t", "\r", "\n"):
            line, col = _advance_pos(ch, line, col)
            i += 1
        elif ch == ";":
            while i < n and source[i] != "\n":
                i += 1
            if i < n:
                line, col, i = line + 1, 1, i + 1
        elif ch in ("(", ")"):
            tokens.append(_ParenToken(ch, line, col))
            i, col = i + 1, col + 1
        elif ch == '"':
            atom, i, line, col = _scan_string(source, i, line, col, label)
            tokens.append(atom)
        elif ch == "|":
            atom, i, line, col = _scan_quoted_symbol(source, i, line, col,
                                                     label)
            tokens.append(atom)
        elif ch == "#":
            atom, i, col = _scan_hash_literal(source, i, line, col, label)
            tokens.append(atom)
        elif ch == ":":
            j = i + 1
            while j < n and is_symbol_char(source[j]):
                j += 1
            if j == i + 1:
                raise _syntax_error(label, line, col, "bare ':' keyword token.")
            raw = source[i:j]
            tokens.append(SmtAtom("keyword", raw, raw, line, col))
            col += j - i
            i = j
        elif _is_ascii_digit(ch):
            atom, i, col = _scan_number(source, i, line, col, label)
            tokens.append(atom)
        elif is_symbol_start(ch):
            j = i + 1
            while j < n and is_symbol_char(source[j]):
                j += 1
            raw = source[i:j]
            tokens.append(SmtAtom("symbol", raw, raw, line, col))
            col += j - i
            i = j
        else:
            raise _syntax_error(label, line, col,
                                f"unexpected character {ch!r}.")
    return tuple(tokens)


def parse_smtlib2(
    source: str,
    *,
    label: str = "<smt>",
    max_depth: int = MAX_SEXPR_DEPTH,
) -> tuple[SmtList, ...]:
    """Parses `source` into a tuple of top-level non-empty S-expr commands."""
    if isinstance(max_depth, bool) or max_depth <= 0:
        raise FormalGateError(
            f"max_depth must be a positive integer, got {max_depth!r}.",
            remediation="Pass a positive max_depth limit (default 256).",
            details={"label": label},
        )
    tokens = _tokenize_smtlib2(source, label=label)
    stack: list[tuple[int, int, list[SmtExpr]]] = []
    top_level: list[SmtList] = []
    for tok in tokens:
        if isinstance(tok, _ParenToken):
            if tok.kind == "(":
                if len(stack) >= max_depth:
                    raise _syntax_error(
                        label, tok.line, tok.col,
                        f"S-expression nesting exceeds max depth {max_depth}.")
                stack.append((tok.line, tok.col, []))
                continue
            if not stack:
                raise _syntax_error(label, tok.line, tok.col,
                                    "unexpected closing ')'.")
            open_line, open_col, items = stack.pop()
            node = SmtList(tuple(items), open_line, open_col)
            if stack:
                stack[-1][2].append(node)
                continue
            if not node.items:
                raise _syntax_error(label, open_line, open_col,
                                    "empty top-level command ().")
            if not (isinstance(node.items[0], SmtAtom) and
                    node.items[0].kind == "symbol"):
                raise _syntax_error(label, open_line, open_col,
                                    "top-level command head must be a symbol.")
            top_level.append(node)
        else:
            if not stack:
                raise _syntax_error(
                    label, tok.line, tok.col,
                    f"unexpected top-level atom {tok.raw!r} outside (...).")
            stack[-1][2].append(tok)
    if stack:
        open_line, open_col, _ = stack[-1]
        raise _syntax_error(label, open_line, open_col,
                            "unterminated '(' S-expression before EOF.")
    return tuple(top_level)
