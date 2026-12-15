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
"""Pure zero-I/O SMT-LIB2 S-expression AST nodes and canonical renderer."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from core.errors import FormalGateError

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

SYMBOL_EXTRA_CHARS: Final[frozenset[str]] = frozenset("~!@$%^&*_+=<>.?/-")


def is_symbol_char(ch: str) -> bool:
    """Returns True if `ch` is valid inside an SMT-LIB2 simple symbol."""
    return ch.isascii() and (ch.isalnum() or ch in SYMBOL_EXTRA_CHARS)


def is_symbol_start(ch: str) -> bool:
    """Returns True if `ch` may begin an SMT-LIB2 simple symbol."""
    return ch.isascii() and (ch.isalpha() or ch in SYMBOL_EXTRA_CHARS)


def is_simple_symbol(name: str) -> bool:
    """Returns True when `name` can render without `|...|` quoting."""
    return bool(name) and is_symbol_start(name[0]) and all(
        is_symbol_char(c) for c in name[1:])


def format_smt_symbol(name: str) -> str:
    """Formats a symbol name, wrapping in `|...|` when required.

    Per SMT-LIB 2.6 §3.1, quoted symbols may not contain `\\` or `|`.
    """
    if is_simple_symbol(name):
        return name
    if "\\" in name or "|" in name:
        raise FormalGateError(
            f"SMT-LIB2 quoted symbol cannot contain '\\\\' or '|': {name!r}.",
            remediation=(
                "Use valid SMT-LIB 2.6 symbol names without '\\' or '|'."),
            details={"symbol": name},
        )
    return f"|{name}|"


def format_smt_string(value: str) -> str:
    """Formats an SMT-LIB2 string literal using §3.1 quote doubling."""
    return '"' + value.replace('"', '""') + '"'


@dataclass(frozen=True)
class SmtAtom:
    """Immutable atomic SMT-LIB2 token (`|...|` stripped for symbols)."""

    kind: str
    value: str
    raw: str
    line: int
    col: int

    @property
    def is_quoted_symbol(self) -> bool:
        """Returns True when the atom originated from a `|...|` symbol."""
        return self.kind == "symbol" and self.raw.startswith("|")


@dataclass(frozen=True)
class SmtList:
    """Immutable parenthesized SMT-LIB2 S-expression list."""

    items: tuple[SmtExpr, ...]
    line: int
    col: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))


SmtExpr = SmtAtom | SmtList


def symbol_name(expr: SmtExpr) -> str | None:
    """Returns canonical symbol text if `expr` is a symbol atom, else None."""
    if isinstance(expr, SmtAtom) and expr.kind == "symbol":
        return expr.value
    return None


def make_symbol(name: str, line: int = 0, col: int = 0) -> SmtAtom:
    """Constructs a canonical `SmtAtom` representing symbol `name`."""
    return SmtAtom("symbol", name, format_smt_symbol(name), line, col)


def render_sexpr(expr: SmtExpr) -> str:
    """Renders an `SmtExpr` back into canonical SMT-LIB2 text."""
    if isinstance(expr, SmtAtom):
        if expr.kind == "symbol":
            return format_smt_symbol(expr.value)
        if expr.kind == "string":
            return format_smt_string(expr.value)
        return expr.value
    return "(" + " ".join(render_sexpr(item) for item in expr.items) + ")"


def strip_named_annotations(expr: SmtExpr) -> SmtExpr:
    """Recursively strips `:named <sym>` attributes from `(! <term> ...)`."""
    if isinstance(expr, SmtAtom):
        return expr
    items = expr.items
    if items and symbol_name(items[0]) == "!" and len(items) >= 2:
        inner = strip_named_annotations(items[1])
        kept: list[SmtExpr] = []
        i = 2
        while i < len(items):
            attr = items[i]
            if isinstance(attr, SmtAtom) and attr.kind == "keyword":
                if attr.value == ":named":
                    i += 2
                    continue
                kept.append(attr)
                if i + 1 < len(items):
                    nxt = items[i + 1]
                    if not (isinstance(nxt, SmtAtom) and nxt.kind == "keyword"):
                        kept.append(strip_named_annotations(nxt))
                        i += 2
                        continue
                i += 1
            else:
                kept.append(strip_named_annotations(attr))
                i += 1
        if not kept:
            return inner
        return SmtList((items[0], inner, *kept), expr.line, expr.col)
    stripped = tuple(strip_named_annotations(it) for it in items)
    return SmtList(stripped, expr.line, expr.col)


def strip_all_annotations(expr: SmtExpr) -> SmtExpr:
    """Recursively unwraps all `(! <term> ...)` annotation wrappers."""
    if isinstance(expr, SmtAtom):
        return expr
    items = expr.items
    if items and symbol_name(items[0]) == "!" and len(items) >= 2:
        return strip_all_annotations(items[1])
    return SmtList(tuple(strip_all_annotations(it) for it in items), expr.line,
                   expr.col)


def contains_named_annotation(expr: SmtExpr) -> bool:
    """Returns True if `expr` contains any `(! ... :named ...)` annotation."""
    stack: list[SmtExpr] = [expr]
    while stack:
        cur = stack.pop()
        if not isinstance(cur, SmtList) or not cur.items:
            continue
        if symbol_name(cur.items[0]) == "!" and len(cur.items) >= 2:
            if any(
                    isinstance(tok, SmtAtom) and tok.kind == "keyword" and
                    tok.value == ":named" for tok in cur.items[2:]):
                return True
        stack.extend(cur.items)
    return False


def _consume_named_label(
    items: tuple[SmtExpr, ...],
    idx: int,
    found: set[str],
    label: str,
) -> int:
    """Validates one `:named <sym>` attribute at `items[idx]` and records it."""
    tok = items[idx]
    assert isinstance(tok, SmtAtom)
    loc = {"label": label, "line": tok.line, "col": tok.col}
    if idx + 1 >= len(items):
        raise FormalGateError(
            f"SMT oracle rejected {label}:{tok.line}:{tok.col}: malformed "
            "':named' annotation missing label symbol.",
            remediation=("Provide a unique symbol right after :named, "
                         "e.g. (! term :named tag)."),
            details=loc,
        )
    sym = symbol_name(items[idx + 1])
    if sym is None:
        raise FormalGateError(
            f"SMT oracle rejected {label}:{tok.line}:{tok.col}: ':named' "
            "label must be a symbol atom.",
            remediation="Replace the :named value with a bare symbol.",
            details=loc,
        )
    if sym in found:
        raise FormalGateError(
            f"SMT oracle rejected {label}:{tok.line}:{tok.col}: duplicate "
            f"':named' label {sym!r}.",
            remediation="Give each :named annotation a unique label symbol.",
            details=loc,
        )
    found.add(sym)
    return idx + 2


def collect_named_annotation_labels(
    exprs: Sequence[SmtExpr],
    *,
    label: str = "<smt>",
) -> frozenset[str]:
    """Collects and validates all unique `:named <sym>` labels in `exprs`."""
    found: set[str] = set()
    stack: list[SmtExpr] = list(exprs)
    while stack:
        cur = stack.pop()
        if not isinstance(cur, SmtList) or not cur.items:
            continue
        items = cur.items
        if symbol_name(items[0]) != "!" or len(items) < 2:
            stack.extend(items)
            continue
        stack.append(items[1])
        i = 2
        while i < len(items):
            tok = items[i]
            if not (isinstance(tok, SmtAtom) and tok.kind == "keyword"):
                stack.append(tok)
                i += 1
                continue
            if tok.value == ":named":
                i = _consume_named_label(items, i, found, label)
                continue
            if i + 1 < len(items):
                nxt = items[i + 1]
                if not (isinstance(nxt, SmtAtom) and nxt.kind == "keyword"):
                    stack.append(nxt)
                    i += 2
                    continue
            i += 1
    return frozenset(found)


def sexpr_signature(expr: SmtExpr) -> str:
    """Returns canonical rendered form with `:named` annotations removed."""
    return render_sexpr(strip_named_annotations(expr))


def collect_raw_symbols(expr: SmtExpr) -> frozenset[str]:
    """Collects all symbol atom names appearing anywhere in `expr`."""
    found: set[str] = set()
    stack: list[SmtExpr] = [expr]
    while stack:
        cur = stack.pop()
        if isinstance(cur, SmtAtom):
            if cur.kind == "symbol":
                found.add(cur.value)
        else:
            stack.extend(cur.items)
    return frozenset(found)


def expr_contains_symbol(expr: SmtExpr, name: str) -> bool:
    """Returns True if `name` appears as a raw symbol inside `expr`."""
    return name in collect_raw_symbols(strip_named_annotations(expr))
