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
"""Pure zero-I/O capture-avoiding substitution helpers for SMT inlining."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from lib.formal.smt_binders import (
    QUANTIFIER_HEADS,
    alloc_fresh_binder,
    extract_match_pattern_vars,
    iter_annotation_term_values,
    iter_let_bindings,
    iter_match_cases,
    iter_quant_vars,
    map_annotation_attrs,
    require_binder_arity,
    rewrite_match_pattern,
)
from lib.formal.smt_closure import collect_free_symbols
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    make_symbol,
    symbol_name,
)
from lib.formal.smt_types import SmtDefineFun

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


@dataclass
class InlineState:
    """Mutable state shared across one `inline_trivial_aliases` invocation."""

    define_funs: Mapping[str, SmtDefineFun]
    callee_free: Mapping[str, frozenset[str]]
    initial_shadowed: frozenset[str]
    nullary_ctors: frozenset[str]
    arities: Mapping[str, int]
    label: str
    pool: set[str]
    budget: int
    fresh_ctr: list[int] = field(default_factory=lambda: [0])

    def alloc_fresh(self, prefix: str = "__in_") -> str:
        return alloc_fresh_binder(self.pool, prefix, self.fresh_ctr)


def compute_callee_free(
    define_funs: Mapping[str, SmtDefineFun],
    nullary_ctors: frozenset[str],
    arities: Mapping[str, int],
    label: str,
) -> dict[str, frozenset[str]]:
    """Precomputes transitive unshadowed free symbols for each `define-fun`."""
    free_map: dict[str, frozenset[str]] = {}
    for fname, fn in define_funs.items():
        free_map[fname] = collect_free_symbols(
            fn.body,
            bound=frozenset(p.name for p in fn.params),
            nullary_ctors=nullary_ctors,
            ctor_arities=arities,
            label=label,
            parent_cmd=fn.raw_cmd,
        )
    for _ in range(len(define_funs)):
        changed = False
        for fname in define_funs:
            cur = free_map[fname]
            extra = set(cur)
            for sym in cur:
                if sym in free_map and sym != fname:
                    extra |= free_map[sym]
            if len(extra) > len(cur):
                free_map[fname] = frozenset(extra)
                changed = True
        if not changed:
            break
    return free_map


def count_free_uses(expr: SmtExpr, target: str, nullary_ctors: frozenset[str],
                    arities: Mapping[str, int], label: str) -> int:
    """Counts unshadowed free occurrences of `target` inside `expr`."""
    total = [0]

    def _walk(node: SmtExpr) -> None:
        if isinstance(node, SmtAtom):
            if node.kind == "symbol" and node.value == target:
                total[0] += 1
            return
        items = node.items
        if not items:
            return
        head = symbol_name(items[0])
        if head == "_":
            return
        if head == "!" and len(items) >= 2:
            _walk(items[1])
            for attr_term in iter_annotation_term_values(items):
                _walk(attr_term)
            return
        if head == "as" and len(items) == 3:
            _walk(items[1])
            return
        if head == "let":
            require_binder_arity(node, "let", label, None)
            pairs = iter_let_bindings(items[1], label, None)
            for _, val in pairs:
                _walk(val)
            if not any(v == target for v, _ in pairs):
                _walk(items[2])
            return
        if head in QUANTIFIER_HEADS:
            require_binder_arity(node, head, label, None)
            qvars = iter_quant_vars(items[1], label, None, head)
            if not any(v == target for v, _ in qvars):
                _walk(items[2])
            return
        if head == "match":
            require_binder_arity(node, "match", label, None)
            _walk(items[1])
            for pat, body in iter_match_cases(items[2], label, None):
                avars = extract_match_pattern_vars(pat,
                                                   nullary_ctors,
                                                   arities,
                                                   label=label)
                if target not in avars:
                    _walk(body)
            return
        for sub in items:
            _walk(sub)

    _walk(expr)
    return total[0]


def callee_avoid_symbols(
    expr: SmtExpr,
    bound: frozenset[str],
    active: frozenset[str],
    st: InlineState,
) -> frozenset[str]:
    """Collects free symbols of `define-fun` callees referenced in `expr`."""
    refs = collect_free_symbols(
        expr,
        bound=bound,
        nullary_ctors=st.nullary_ctors,
        ctor_arities=st.arities,
        label=st.label,
    )
    avoid: set[str] = set()
    for sym in refs:
        if (sym in st.define_funs and sym not in active and
                not (st.callee_free[sym] & st.initial_shadowed)):
            avoid |= st.callee_free[sym]
    return frozenset(avoid)


def subst_expr(
    node: SmtExpr,
    subst: Mapping[str, SmtExpr],
    avoid: frozenset[str],
    st: InlineState,
) -> SmtExpr:
    """Capture-avoiding term substitution over `node`."""
    if not subst:
        return node
    if isinstance(node, SmtAtom):
        if node.kind == "symbol" and node.value in subst:
            return subst[node.value]
        return node
    items = node.items
    if not items:
        return node
    head = symbol_name(items[0])
    if head == "_":
        return node
    if head == "!" and len(items) >= 2:
        attrs = map_annotation_attrs(items,
                                     lambda e: subst_expr(e, subst, avoid, st))
        return SmtList(
            (items[0], subst_expr(items[1], subst, avoid, st), *attrs),
            node.line, node.col)
    if head == "as" and len(items) == 3:
        return SmtList(
            (items[0], subst_expr(items[1], subst, avoid, st), items[2]),
            node.line, node.col)
    if head == "let" and len(items) == 3:
        pairs = iter_let_bindings(items[1], st.label, None)
        sub_s = dict(subst)
        new_pairs: list[SmtExpr] = []
        for v, e in pairs:
            rhs = subst_expr(e, subst, avoid, st)
            sub_s.pop(v, None)
            if v in avoid:
                fv = st.alloc_fresh()
                sub_s[v] = make_symbol(fv)
                new_pairs.append(SmtList((make_symbol(fv), rhs), 0, 0))
            else:
                new_pairs.append(SmtList((make_symbol(v), rhs), 0, 0))
        return SmtList((items[0], SmtList(
            tuple(new_pairs), 0, 0), subst_expr(items[2], sub_s, avoid, st)), 0,
                       0)
    if head in QUANTIFIER_HEADS and len(items) == 3:
        qvars = iter_quant_vars(items[1], st.label, None, head)
        sub_s = dict(subst)
        new_q: list[SmtExpr] = []
        for q, sort_e in qvars:
            sub_s.pop(q, None)
            if q in avoid:
                fq = st.alloc_fresh()
                sub_s[q] = make_symbol(fq)
                new_q.append(SmtList((make_symbol(fq), sort_e), 0, 0))
            else:
                new_q.append(SmtList((make_symbol(q), sort_e), 0, 0))
        return SmtList((items[0], SmtList(
            tuple(new_q), 0, 0), subst_expr(items[2], sub_s, avoid, st)), 0, 0)
    if head == "match" and len(items) == 3:
        scr = subst_expr(items[1], subst, avoid, st)
        arms: list[SmtExpr] = []
        for pat, body in iter_match_cases(items[2], st.label, None):
            avars = extract_match_pattern_vars(pat,
                                               st.nullary_ctors,
                                               st.arities,
                                               label=st.label)
            sub_s = {k: v for k, v in subst.items() if k not in avars}
            pat_ren: dict[str, str] = {}
            for av in avars:
                if av in avoid:
                    fa = st.alloc_fresh()
                    sub_s[av] = make_symbol(fa)
                    pat_ren[av] = fa
            new_pat = rewrite_match_pattern(pat, pat_ren) if pat_ren else pat
            arms.append(
                SmtList((new_pat, subst_expr(body, sub_s, avoid, st)), 0, 0))
        return SmtList((items[0], scr, SmtList(tuple(arms), 0, 0)), 0, 0)
    return SmtList(tuple(subst_expr(it, subst, avoid, st) for it in items), 0,
                   0)
