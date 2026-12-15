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
"""Pure zero-I/O capture-avoiding `define-fun` and trivial `let` inliner."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from lib.formal.smt_binders import (
    QUANTIFIER_HEADS,
    extract_match_pattern_vars,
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
    collect_raw_symbols,
    make_symbol,
    strip_named_annotations,
    symbol_name,
)
from lib.formal.smt_subst import (
    InlineState,
    callee_avoid_symbols,
    compute_callee_free,
    count_free_uses,
    subst_expr,
)
from lib.formal.smt_types import SmtDefineFun

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

MAX_INLINE_NODES: Final[int] = 4096


def _expand_quant(
    node: SmtList,
    head: str,
    active: frozenset[str],
    shadowed: frozenset[str],
    st: InlineState,
) -> SmtExpr:
    items = node.items
    require_binder_arity(node, head, st.label)
    qvars = iter_quant_vars(items[1], st.label, node if node.line else None,
                            head)
    avoid = callee_avoid_symbols(items[2], shadowed | {v for v, _ in qvars},
                                 active, st)
    q_ren: dict[str, SmtExpr] = {}
    q_avoid: set[str] = set()
    new_q: list[SmtExpr] = []
    new_names: set[str] = set()
    for v, sort_e in qvars:
        if v in avoid:
            fv = st.alloc_fresh()
            q_ren[v] = make_symbol(fv)
            q_avoid.add(fv)
            new_names.add(fv)
            new_q.append(SmtList((make_symbol(fv), sort_e), 0, 0))
        else:
            new_names.add(v)
            new_q.append(SmtList((make_symbol(v), sort_e), 0, 0))
    body_in = (subst_expr(items[2], q_ren, frozenset(q_avoid), st)
               if q_ren else items[2])
    q_list = (SmtList(tuple(new_q), items[1].line, items[1].col)
              if q_ren else items[1])
    return SmtList(
        (items[0], q_list,
         _expand_expr(body_in, active, shadowed | new_names, st)),
        node.line,
        node.col,
    )


def _expand_match(
    node: SmtList,
    active: frozenset[str],
    shadowed: frozenset[str],
    st: InlineState,
) -> SmtExpr:
    items = node.items
    require_binder_arity(node, "match", st.label)
    scr = _expand_expr(items[1], active, shadowed, st)
    arms: list[SmtExpr] = []
    for pat, body in iter_match_cases(items[2], st.label,
                                      node if node.line else None):
        avars = extract_match_pattern_vars(pat,
                                           st.nullary_ctors,
                                           st.arities,
                                           label=st.label)
        avoid = callee_avoid_symbols(body, shadowed | set(avars), active, st)
        pat_ren: dict[str, str] = {}
        body_ren: dict[str, SmtExpr] = {}
        for av in avars:
            if av in avoid:
                fa = st.alloc_fresh()
                pat_ren[av] = fa
                body_ren[av] = make_symbol(fa)
        new_pat = rewrite_match_pattern(pat, pat_ren) if pat_ren else pat
        body_in = (subst_expr(body, body_ren, frozenset(pat_ren.values()), st)
                   if pat_ren else body)
        new_avars = {pat_ren.get(av, av) for av in avars}
        arms.append(
            SmtList(
                (new_pat, _expand_expr(body_in, active, shadowed | new_avars,
                                       st)), 0, 0))
    return SmtList((items[0], scr, SmtList(tuple(arms), 0, 0)), node.line,
                   node.col)


def _expand_let(
    node: SmtList,
    active: frozenset[str],
    shadowed: frozenset[str],
    st: InlineState,
) -> SmtExpr:
    items = node.items
    require_binder_arity(node, "let", st.label)
    pairs = iter_let_bindings(items[1], st.label, node if node.line else None)
    raw_rhs = {v: _expand_expr(e, active, shadowed, st) for v, e in pairs}
    avoid = callee_avoid_symbols(items[2], shadowed | set(raw_rhs), active, st)
    let_ren: dict[str, SmtExpr] = {}
    let_avoid: set[str] = set()
    rhs_map: dict[str, SmtExpr] = {}
    for v, rhs in raw_rhs.items():
        if v in avoid:
            fv = st.alloc_fresh()
            let_ren[v] = make_symbol(fv)
            let_avoid.add(fv)
            rhs_map[fv] = rhs
        else:
            rhs_map[v] = rhs
    body_in = (subst_expr(items[2], let_ren, frozenset(let_avoid), st)
               if let_ren else items[2])
    body = _expand_expr(body_in, active, shadowed | set(rhs_map), st)
    uses_map = {
        v: count_free_uses(body, v, st.nullary_ctors, st.arities, st.label)
        for v in rhs_map
    }
    kept_names = {
        v for v, rhs in rhs_map.items() if uses_map[v] > 0 and
        not (isinstance(rhs, SmtAtom) or uses_map[v] == 1)
    }
    rhs_free_map = {
        v:
            collect_free_symbols(rhs,
                                 nullary_ctors=st.nullary_ctors,
                                 ctor_arities=st.arities,
                                 label=st.label)
        for v, rhs in rhs_map.items()
        if uses_map[v] > 0
    }
    changed = True
    while changed:
        changed = False
        for v, rf in rhs_free_map.items():
            if v not in kept_names and (rf & kept_names):
                kept_names.add(v)
                changed = True
    inline_map: dict[str, SmtExpr] = {}
    kept: list[SmtExpr] = []
    for v, rhs in rhs_map.items():
        if uses_map[v] == 0:
            continue
        if v in kept_names:
            kept.append(SmtList((make_symbol(v), rhs), 0, 0))
        else:
            inline_map[v] = rhs
    if inline_map:
        avoid_set: set[str] = set()
        for rv in inline_map.values():
            avoid_set |= collect_free_symbols(rv,
                                              nullary_ctors=st.nullary_ctors,
                                              ctor_arities=st.arities,
                                              label=st.label)
        body = subst_expr(body, inline_map, frozenset(avoid_set), st)
    if not kept:
        return body
    return SmtList((items[0], SmtList(tuple(kept), 0, 0), body), 0, 0)


def _expand_call(
    fn: SmtDefineFun,
    raw_args: tuple[SmtExpr, ...],
    active: frozenset[str],
    shadowed: frozenset[str],
    st: InlineState,
) -> SmtExpr:
    args = [_expand_expr(a, active, shadowed, st) for a in raw_args]
    p_names = frozenset(p.name for p in fn.params)
    fn_body = strip_named_annotations(fn.body)
    avoid_p = callee_avoid_symbols(fn_body, p_names, active | {fn.name}, st)
    p_ren: dict[str, SmtExpr] = {}
    p_avoid: set[str] = set()
    subst: dict[str, SmtExpr] = {}
    fn_shadowed: set[str] = set()
    for p, arg in zip(fn.params, args):
        if p.name in avoid_p:
            fp = st.alloc_fresh()
            p_ren[p.name] = make_symbol(fp)
            p_avoid.add(fp)
            subst[fp] = arg
            fn_shadowed.add(fp)
        else:
            subst[p.name] = arg
            fn_shadowed.add(p.name)
    if p_ren:
        fn_body = subst_expr(fn_body, p_ren, frozenset(p_avoid), st)
    avoid_set: set[str] = set()
    for a in args:
        avoid_set |= collect_free_symbols(a,
                                          nullary_ctors=st.nullary_ctors,
                                          ctor_arities=st.arities,
                                          label=st.label)
    callee = _expand_expr(fn_body, active | {fn.name}, frozenset(fn_shadowed),
                          st)
    return subst_expr(callee, subst, frozenset(avoid_set), st)


def _expand_expr(
    node: SmtExpr,
    active: frozenset[str],
    shadowed: frozenset[str],
    st: InlineState,
) -> SmtExpr:
    if st.budget <= 0:
        return node
    st.budget -= 1
    if isinstance(node, SmtAtom):
        if (node.kind == "symbol" and node.value in st.define_funs and
                node.value not in active and node.value not in shadowed):
            fn = st.define_funs[node.value]
            if (not fn.params and
                    not (st.callee_free[fn.name] & st.initial_shadowed)):
                return _expand_expr(strip_named_annotations(fn.body),
                                    active | {fn.name}, frozenset(), st)
        return node
    items = node.items
    if not items:
        return node
    head = symbol_name(items[0])
    if head == "_":
        return node
    if head == "!" and len(items) >= 2:
        attrs = map_annotation_attrs(
            items, lambda e: _expand_expr(e, active, shadowed, st))
        return SmtList(
            (items[0], _expand_expr(items[1], active, shadowed, st), *attrs),
            node.line, node.col)
    if head == "as" and len(items) == 3:
        return SmtList(
            (items[0], _expand_expr(items[1], active, shadowed, st), items[2]),
            node.line, node.col)
    if head in QUANTIFIER_HEADS:
        return _expand_quant(node, head, active, shadowed, st)
    if head == "match":
        return _expand_match(node, active, shadowed, st)
    if head == "let":
        return _expand_let(node, active, shadowed, st)
    if (head is not None and head in st.define_funs and head not in active and
            head not in shadowed and
            not (st.callee_free[head] & st.initial_shadowed)):
        fn = st.define_funs[head]
        if len(items) - 1 == len(fn.params):
            return _expand_call(fn, items[1:], active, shadowed, st)
    return SmtList(
        tuple(_expand_expr(it, active, shadowed, st) for it in items), 0, 0)


def inline_trivial_aliases(
    expr: SmtExpr,
    define_funs: Mapping[str, SmtDefineFun],
    *,
    initial_shadowed: frozenset[str] = frozenset(),
    nullary_ctors: frozenset[str] = frozenset(),
    ctor_arities: Mapping[str, int] | None = None,
    max_nodes: int = MAX_INLINE_NODES,
    label: str = "<smt>",
) -> SmtExpr:
    """Capture-avoidingly expands pure `define-fun` helpers and trivial `let`."""
    arities = ctor_arities or {}
    clean_root = strip_named_annotations(expr)
    pool: set[str] = (set(collect_raw_symbols(clean_root)) |
                      set(initial_shadowed))
    for fn in define_funs.values():
        pool |= collect_raw_symbols(fn.body)
        pool.update(p.name for p in fn.params)
    callee_free = compute_callee_free(define_funs, nullary_ctors, arities,
                                      label)
    st = InlineState(
        define_funs=define_funs,
        callee_free=callee_free,
        initial_shadowed=initial_shadowed,
        nullary_ctors=nullary_ctors,
        arities=arities,
        label=label,
        pool=pool,
        budget=max_nodes,
    )
    return _expand_expr(clean_root, frozenset(), initial_shadowed, st)
