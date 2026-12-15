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
"""Pure zero-I/O lexical scope and capture-avoiding cloning for SMT-LIB 2.6."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from lib.formal.smt_binders import (
    QUANTIFIER_HEADS,
    TERM_ANNOTATION_KEYWORDS,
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
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    collect_raw_symbols,
    make_symbol,
    strip_named_annotations,
    symbol_name,
)
from lib.formal.smt_types import SmtParsedScript, gate_error

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__ = (
    "QUANTIFIER_HEADS",
    "TERM_ANNOTATION_KEYWORDS",
    "alloc_fresh_binder",
    "assert_closed_pure_define_funs",
    "clone_rename_symbols",
    "collect_free_symbols",
    "extract_match_pattern_vars",
    "has_free_param_occurrence",
    "iter_annotation_term_values",
    "iter_let_bindings",
    "iter_match_cases",
    "iter_quant_vars",
    "map_annotation_attrs",
    "require_binder_arity",
    "rewrite_match_pattern",
    "transitive_define_fun_deps",
)


def collect_free_symbols(
    expr: SmtExpr,
    *,
    bound: frozenset[str] = frozenset(),
    nullary_ctors: frozenset[str] = frozenset(),
    ctor_arities: Mapping[str, int] | None = None,
    label: str = "<smt>",
    parent_cmd: SmtList | None = None,
    include_annotation_patterns: bool = True,
) -> frozenset[str]:
    """Collects unshadowed free symbol references inside `expr`."""
    arities = ctor_arities or {}
    found: set[str] = set()

    def _walk(node: SmtExpr, scope: frozenset[str]) -> None:
        if isinstance(node, SmtAtom):
            if node.kind == "symbol" and node.value not in scope:
                found.add(node.value)
            return
        items = node.items
        if not items:
            return
        head = symbol_name(items[0])
        if head == "!" and len(items) >= 2:
            _walk(items[1], scope)
            if include_annotation_patterns:
                for attr_term in iter_annotation_term_values(items):
                    _walk(attr_term, scope)
            return
        if head == "_":
            return
        if head == "as" and len(items) == 3:
            _walk(items[1], scope)
            return
        if head == "let":
            require_binder_arity(node, "let", label, parent_cmd)
            pairs = iter_let_bindings(items[1], label, parent_cmd)
            for _, val_expr in pairs:
                _walk(val_expr, scope)
            _walk(items[2], scope | {v for v, _ in pairs})
            return
        if head in QUANTIFIER_HEADS:
            require_binder_arity(node, head, label, parent_cmd)
            qvars = iter_quant_vars(items[1], label, parent_cmd, head)
            _walk(items[2], scope | {v for v, _ in qvars})
            return
        if head == "match":
            require_binder_arity(node, "match", label, parent_cmd)
            _walk(items[1], scope)
            for pat, arm_body in iter_match_cases(items[2], label, parent_cmd):
                avars = extract_match_pattern_vars(pat,
                                                   nullary_ctors,
                                                   arities,
                                                   label=label,
                                                   parent_cmd=parent_cmd)
                _walk(arm_body, scope | set(avars))
            return
        for sub in items:
            _walk(sub, scope)

    _walk(strip_named_annotations(expr), bound)
    return frozenset(found)


def has_free_param_occurrence(
    expr: SmtExpr,
    param_name: str,
    *,
    nullary_ctors: frozenset[str] = frozenset(),
    ctor_arities: Mapping[str, int] | None = None,
    bound: frozenset[str] = frozenset(),
    label: str = "<smt>",
    parent_cmd: SmtList | None = None,
    include_annotation_patterns: bool = False,
) -> bool:
    """Returns True if `param_name` has an unshadowed logical free reference."""
    free = collect_free_symbols(
        expr,
        bound=bound - {param_name},
        nullary_ctors=nullary_ctors,
        ctor_arities=ctor_arities,
        label=label,
        parent_cmd=parent_cmd,
        include_annotation_patterns=include_annotation_patterns,
    )
    return param_name in free


def clone_rename_symbols(
    expr: SmtExpr,
    rename_map: Mapping[str, str],
    *,
    bound: frozenset[str] = frozenset(),
    nullary_ctors: frozenset[str] = frozenset(),
    ctor_arities: Mapping[str, int] | None = None,
    label: str = "<smt>",
) -> SmtExpr:
    """Capture-avoiding symbol renaming over `expr` (`:named` stripped)."""
    arities = ctor_arities or {}
    clean = strip_named_annotations(expr)
    init_map = {k: v for k, v in rename_map.items() if k not in bound}
    pool: set[str] = set(collect_raw_symbols(clean))
    pool.update(rename_map.keys())
    pool.update(rename_map.values())
    pool.update(bound)
    fresh_ctr = [0]

    def _rw(node: SmtExpr, active: Mapping[str, str]) -> SmtExpr:
        if isinstance(node, SmtAtom):
            if node.kind == "symbol" and node.value in active:
                return make_symbol(active[node.value], node.line, node.col)
            return node
        items = node.items
        if not items:
            return node
        head = symbol_name(items[0])
        if head == "!" and len(items) >= 2:
            attrs = map_annotation_attrs(items, lambda e: _rw(e, active))
            return SmtList((items[0], _rw(items[1], active), *attrs), node.line,
                           node.col)
        if head == "_":
            return node
        if head == "as" and len(items) == 3:
            return SmtList((items[0], _rw(items[1], active), items[2]),
                           node.line, node.col)
        if head == "let":
            require_binder_arity(node, "let", label, None)
            pairs = iter_let_bindings(items[1], label, None)
            sub_map = dict(active)
            targets = set(active.values())
            new_pairs: list[SmtExpr] = []
            for v, e in pairs:
                rhs = _rw(e, active)
                sub_map.pop(v, None)
                if v in targets:
                    fv = alloc_fresh_binder(pool, "__cl_", fresh_ctr)
                    sub_map[v] = fv
                    new_pairs.append(SmtList((make_symbol(fv), rhs), 0, 0))
                else:
                    new_pairs.append(SmtList((make_symbol(v), rhs), 0, 0))
            return SmtList((items[0], SmtList(
                tuple(new_pairs), 0, 0), _rw(items[2], sub_map)), node.line,
                           node.col)
        if head in QUANTIFIER_HEADS:
            require_binder_arity(node, head, label, None)
            qvars = iter_quant_vars(items[1], label, None, head)
            sub_map = dict(active)
            targets = set(active.values())
            new_q: list[SmtExpr] = []
            for q, sort_e in qvars:
                sub_map.pop(q, None)
                if q in targets:
                    fq = alloc_fresh_binder(pool, "__cl_", fresh_ctr)
                    sub_map[q] = fq
                    new_q.append(SmtList((make_symbol(fq), sort_e), 0, 0))
                else:
                    new_q.append(SmtList((make_symbol(q), sort_e), 0, 0))
            return SmtList(
                (items[0], SmtList(tuple(new_q), 0, 0), _rw(items[2], sub_map)),
                node.line, node.col)
        if head == "match":
            require_binder_arity(node, "match", label, None)
            scr = _rw(items[1], active)
            targets = set(active.values())
            arms: list[SmtExpr] = []
            for pat, body in iter_match_cases(items[2], label, None):
                avars = extract_match_pattern_vars(pat,
                                                   nullary_ctors,
                                                   arities,
                                                   label=label)
                sub_map = dict(active)
                pat_ren: dict[str, str] = {}
                for av in avars:
                    sub_map.pop(av, None)
                    if av in targets:
                        fa = alloc_fresh_binder(pool, "__cl_", fresh_ctr)
                        sub_map[av] = fa
                        pat_ren[av] = fa
                new_pat = (rewrite_match_pattern(pat, pat_ren)
                           if pat_ren else pat)
                arms.append(SmtList((new_pat, _rw(body, sub_map)), 0, 0))
            return SmtList((items[0], scr, SmtList(tuple(arms), 0, 0)),
                           node.line, node.col)
        return SmtList(tuple(_rw(it, active) for it in items), node.line,
                       node.col)

    return _rw(clean, init_map)


def transitive_define_fun_deps(
        script: SmtParsedScript,
        seed_exprs: Sequence[SmtExpr],
        *,
        seed_fn_names: Sequence[str] = (),
) -> frozenset[str]:
    """Returns transitive `define-fun` names referenced by seeds."""
    visited: set[str] = set()
    work: list[str] = []
    for expr in seed_exprs:
        free = collect_free_symbols(
            expr,
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
        )
        for name in free:
            if name in script.define_funs and name not in visited:
                visited.add(name)
                work.append(name)
    for fn_name in seed_fn_names:
        if fn_name in script.define_funs and fn_name not in visited:
            visited.add(fn_name)
            work.append(fn_name)
    while work:
        cur = work.pop()
        fn_def = script.define_funs[cur]
        refs = collect_free_symbols(
            fn_def.body,
            bound=frozenset(p.name for p in fn_def.params),
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
            parent_cmd=fn_def.raw_cmd,
        )
        for ref in refs:
            if ref not in script.define_funs:
                continue
            if script.define_funs[ref].index >= fn_def.index:
                raise gate_error(
                    script.label,
                    fn_def.raw_cmd,
                    f"non-recursive define-fun {cur!r} references "
                    f"self/later define-fun {ref!r}.",
                    "Define helper functions ahead of callers with no cycles.",
                )
            if ref not in visited:
                visited.add(ref)
                work.append(ref)
    return frozenset(visited)


def assert_closed_pure_define_funs(
    script: SmtParsedScript,
    root_names: Sequence[str],
) -> frozenset[str]:
    """Enforces lexical parameter closure over `root_names` and helpers."""
    closure = transitive_define_fun_deps(script, (), seed_fn_names=root_names)
    globals_set = frozenset(script.zero_arity_decls.keys())
    for fn_name in sorted(closure):
        fn_def = script.define_funs[fn_name]
        free = collect_free_symbols(
            fn_def.body,
            bound=frozenset(p.name for p in fn_def.params),
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
            parent_cmd=fn_def.raw_cmd,
        )
        captured = sorted(free & globals_set)
        if captured:
            raise gate_error(
                script.label,
                fn_def.raw_cmd,
                f"define-fun {fn_name!r} captures free global declaration(s) "
                f"{', '.join(captured)}; transition helpers must be closed "
                "over their own formal parameters.",
                "Pass captured constants explicitly as formal parameters.",
            )
    return closure
