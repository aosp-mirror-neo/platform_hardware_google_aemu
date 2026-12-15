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
"""Pure zero-I/O SMT-LIB 2.6 binder, annotation, and pattern utilities."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Final

from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    make_symbol,
    symbol_name,
)
from lib.formal.smt_types import gate_error

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

TERM_ANNOTATION_KEYWORDS: Final[frozenset[str]] = frozenset({
    ":no-pattern",
    ":pattern",
})

QUANTIFIER_HEADS: Final[frozenset[str]] = frozenset({
    "exists",
    "forall",
    "lambda",
})

_BINDER_REMEDIATIONS: Final[dict[str, str]] = {
    "let": "Write let bindings as (let ((v1 e1) ...) body).",
    "forall": "Write quantifier as (forall ((v1 Sort1) ...) body).",
    "exists": "Write quantifier as (exists ((v1 Sort1) ...) body).",
    "lambda": "Write lambda as (lambda ((v1 Sort1) ...) body).",
    "match": "Write match as (match scrutinee ((pat1 body1) ...)).",
}


def require_binder_arity(
    node: SmtList,
    head: str,
    label: str,
    parent_cmd: SmtList | None = None,
) -> None:
    """Validates that binder expression `node` has 3 S-expression items."""
    if len(node.items) == 3:
        return
    kind = "quantifier" if head in ("forall", "exists") else "expression"
    rem = _BINDER_REMEDIATIONS.get(head, f"Provide 3 items for ({head} ...).")
    raise gate_error(
        label,
        parent_cmd or (node if node.line else None),
        f"malformed ({head} ...) {kind}: expected 3 items, "
        f"got {len(node.items)}.",
        rem,
    )


def extract_match_pattern_vars(
    pattern: SmtExpr,
    nullary_ctors: frozenset[str],
    ctor_arities: Mapping[str, int],
    *,
    label: str = "<smt>",
    parent_cmd: SmtList | None = None,
) -> tuple[str, ...]:
    """Extracts bound pattern variables from an SMT-LIB 2.6 `(match ...)` arm.

    Per SMT-LIB 2.6 §3.6.3, `_` is a wildcard that binds nothing. Any other
    bare pattern symbol NOT in `nullary_ctors` binds as a catch-all pattern
    variable. In `(<Ctor> v_1 ... v_m)`, every non-`_` symbol `v_j` binds a
    local pattern variable shadowing any outer symbol or nullary constructor.
    """
    pat_rem = "Check SMT-LIB 2.6 (match scrutinee ((pattern body)...)) syntax."
    if isinstance(pattern, SmtAtom):
        sym = symbol_name(pattern)
        if sym is None:
            raise gate_error(label, parent_cmd,
                             "match pattern atom must be a symbol.", pat_rem)
        return () if (sym == "_" or sym in nullary_ctors) else (sym,)
    if not pattern.items:
        raise gate_error(label, parent_cmd, "empty match pattern ().", pat_rem)
    ctor = symbol_name(pattern.items[0])
    if ctor is None:
        raise gate_error(label, parent_cmd,
                         "match constructor pattern head must be a symbol.",
                         pat_rem)
    raw_vars = pattern.items[1:]
    if ctor in ctor_arities and len(raw_vars) != ctor_arities[ctor]:
        raise gate_error(
            label,
            parent_cmd,
            f"match pattern constructor {ctor!r} expects "
            f"{ctor_arities[ctor]} arg(s), got {len(raw_vars)}.",
            pat_rem,
        )
    bound: list[str] = []
    seen: set[str] = set()
    for arg in raw_vars:
        vname = symbol_name(arg)
        if vname is None:
            raise gate_error(
                label, parent_cmd,
                f"match pattern variable in {ctor!r} must be a symbol.",
                pat_rem)
        if vname == "_":
            continue
        if vname in seen:
            raise gate_error(
                label, parent_cmd,
                f"duplicate match pattern variable {vname!r} in {ctor!r}.",
                "Use unique pattern variable names inside each match arm.")
        seen.add(vname)
        bound.append(vname)
    return tuple(bound)


def iter_let_bindings(bindings_expr: SmtExpr, label: str,
                      cmd: SmtList | None) -> tuple[tuple[str, SmtExpr], ...]:
    """Validates and extracts `(var expr)` pairs from an SMT-LIB2 `let`."""
    rem = "Write let bindings as (let ((v1 e1) ...) body)."
    if not isinstance(bindings_expr, SmtList):
        raise gate_error(label, cmd, "let bindings must be a list.", rem)
    pairs: list[tuple[str, SmtExpr]] = []
    seen: set[str] = set()
    for pair in bindings_expr.items:
        if not isinstance(pair, SmtList) or len(pair.items) != 2:
            raise gate_error(label, cmd, "malformed (var expr) in let.", rem)
        vname = symbol_name(pair.items[0])
        if vname is None:
            raise gate_error(label, cmd, "let binder name must be a symbol.",
                             rem)
        if vname in seen:
            raise gate_error(label, cmd, f"duplicate let binder {vname!r}.",
                             "Use unique binder names inside a single let.")
        seen.add(vname)
        pairs.append((vname, pair.items[1]))
    return tuple(pairs)


def iter_quant_vars(vars_expr: SmtExpr, label: str, cmd: SmtList | None,
                    kw: str) -> tuple[tuple[str, SmtExpr], ...]:
    """Validates and extracts `(var Sort)` binders from `forall`/`exists`."""
    rem = f"Write quantifier as ({kw} ((v1 Sort1) ...) body)."
    if not isinstance(vars_expr, SmtList) or not vars_expr.items:
        raise gate_error(label, cmd, f"{kw} binder list must be non-empty.",
                         rem)
    pairs: list[tuple[str, SmtExpr]] = []
    seen: set[str] = set()
    for item in vars_expr.items:
        if not isinstance(item, SmtList) or len(item.items) != 2:
            raise gate_error(label, cmd, f"malformed binder in {kw}.", rem)
        vname = symbol_name(item.items[0])
        if vname is None:
            raise gate_error(label, cmd, f"{kw} binder must be a symbol.", rem)
        if vname in seen:
            raise gate_error(label, cmd, f"duplicate {kw} binder {vname!r}.",
                             f"Use unique binder names inside {kw}.")
        seen.add(vname)
        pairs.append((vname, item.items[1]))
    return tuple(pairs)


def iter_match_cases(
        cases_expr: SmtExpr, label: str,
        cmd: SmtList | None) -> tuple[tuple[SmtExpr, SmtExpr], ...]:
    """Validates and extracts `(pattern body)` arms from a `match`."""
    rem = "Write match as (match scrutinee ((pat1 body1) ...))."
    if not isinstance(cases_expr, SmtList) or not cases_expr.items:
        raise gate_error(label, cmd, "match requires a non-empty case list.",
                         rem)
    cases: list[tuple[SmtExpr, SmtExpr]] = []
    for arm in cases_expr.items:
        if not isinstance(arm, SmtList) or len(arm.items) != 2:
            raise gate_error(label, cmd, "malformed match case arm.", rem)
        cases.append((arm.items[0], arm.items[1]))
    return tuple(cases)


def iter_annotation_term_values(
        items: tuple[SmtExpr, ...]) -> tuple[SmtExpr, ...]:
    """Extracts term-valued attribute expressions (`:pattern`, `:no-pattern`)."""
    out: list[SmtExpr] = []
    i = 2
    while i < len(items):
        attr = items[i]
        if (isinstance(attr, SmtAtom) and attr.kind == "keyword" and
                attr.value in TERM_ANNOTATION_KEYWORDS and i + 1 < len(items)):
            out.append(items[i + 1])
            i += 2
            continue
        i += 1
    return tuple(out)


def map_annotation_attrs(
    items: tuple[SmtExpr, ...],
    transform: Callable[[SmtExpr], SmtExpr],
) -> tuple[SmtExpr, ...]:
    """Maps `transform` over term-valued `:pattern` / `:no-pattern` attrs."""
    out: list[SmtExpr] = []
    i = 2
    while i < len(items):
        attr = items[i]
        out.append(attr)
        if (isinstance(attr, SmtAtom) and attr.kind == "keyword" and
                attr.value in TERM_ANNOTATION_KEYWORDS and i + 1 < len(items)):
            out.append(transform(items[i + 1]))
            i += 2
            continue
        i += 1
    return tuple(out)


def rewrite_match_pattern(
    pat: SmtExpr,
    renames: Mapping[str, str],
) -> SmtExpr:
    """Rewrites bound variable symbols inside a `match` arm pattern."""
    if isinstance(pat, SmtAtom):
        psym = symbol_name(pat)
        if psym is not None and psym in renames:
            return make_symbol(renames[psym], pat.line, pat.col)
        return pat
    items: list[SmtExpr] = [pat.items[0]]
    for arg in pat.items[1:]:
        asym = symbol_name(arg)
        if asym is not None and asym in renames:
            items.append(make_symbol(renames[asym], arg.line, arg.col))
        else:
            items.append(arg)
    return SmtList(tuple(items), pat.line, pat.col)


def alloc_fresh_binder(pool: set[str], prefix: str, counter: list[int]) -> str:
    """Allocates a fresh simple binder name disjoint from `pool`."""
    while True:
        counter[0] += 1
        cand = f"{prefix}{counter[0]}"
        if cand not in pool:
            pool.add(cand)
            return cand
