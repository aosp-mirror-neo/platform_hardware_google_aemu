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
"""Pure zero-I/O SMT-LIB2 sensitivity, progress, and cardinality builders."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from lib.formal.smt_anti_pinning import (
    build_progress_outcome_expr,
    check_precondition_anti_pinning,
    classify_domain_restrictions,
    find_constrained_cardinality_params,
    is_cardinality_check_eligible,
    is_finite_small_sort,
    validate_success_ctor,
)
from lib.formal.smt_closure import clone_rename_symbols, collect_free_symbols
from lib.formal.smt_sexpr import (
    SmtExpr,
    SmtList,
    collect_raw_symbols,
    format_smt_symbol,
    make_symbol,
    render_sexpr,
    strip_named_annotations,
    symbol_name,
)
from lib.formal.smt_types import SmtDefineFun, SmtParsedScript

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__ = (
    "CARDINALITY_COPY_COUNT",
    "DEFAULT_AUXILIARY_LOGIC",
    "build_cardinality_query",
    "build_constant_reset_progress_query",
    "build_progress_outcome_expr",
    "build_progress_outcome_query",
    "build_sensitivity_query",
    "check_precondition_anti_pinning",
    "classify_domain_restrictions",
    "find_constrained_cardinality_params",
    "is_cardinality_check_eligible",
    "is_finite_small_sort",
    "validate_success_ctor",
)

DEFAULT_AUXILIARY_LOGIC: Final[str] = "ALL"
CARDINALITY_COPY_COUNT: Final[int] = 4


def _used_symbol_pool(script: SmtParsedScript) -> set[str]:
    pool: set[str] = set(script.zero_arity_decls.keys())
    pool.update(script.define_funs.keys())
    pool.update(script.constructor_arities.keys())
    pool.update(script.selector_names)
    pool.update(script.declared_sorts)
    for cmd in script.commands:
        pool.update(collect_raw_symbols(cmd))
    return pool


def _alloc_clone_names(names: Sequence[str], tag: str,
                       pool: set[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for base in names:
        candidate = f"{base}__{tag}"
        suffix = 1
        while candidate in pool:
            candidate = f"{base}__{tag}_{suffix}"
            suffix += 1
        pool.add(candidate)
        mapping[base] = candidate
    return mapping


def _preamble_lines(script: SmtParsedScript) -> list[str]:
    lines: list[str] = [f"(set-logic {DEFAULT_AUXILIARY_LOGIC})"]
    for cmd in script.decl_commands:
        if symbol_name(cmd.items[0]) in ("declare-sort", "define-sort",
                                         "declare-datatype",
                                         "declare-datatypes"):
            lines.append(render_sexpr(cmd))
    return lines


def _format_define_fun(name: str, fn: SmtDefineFun, body: SmtExpr) -> str:
    params_str = " ".join(
        f"({format_smt_symbol(p.name)} {render_sexpr(p.sort)})"
        for p in fn.params)
    return (f"(define-fun {format_smt_symbol(name)} ({params_str}) "
            f"{render_sexpr(fn.return_sort)} {render_sexpr(body)})")


def _capturing_define_funs(script: SmtParsedScript,
                           clone_targets: set[str]) -> set[str]:
    capturing: set[str] = set()
    for fname in script.define_fun_order:
        fn = script.define_funs[fname]
        free = collect_free_symbols(
            fn.body,
            bound=frozenset(p.name for p in fn.params),
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
        )
        if (free & clone_targets) or (free & capturing):
            capturing.add(fname)
    return capturing


def _emit_cloned_define_funs(
    script: SmtParsedScript,
    copy_maps: Sequence[dict[str, str]],
    tags: Sequence[str],
    pool: set[str],
    clone_targets: set[str],
    label: str,
) -> list[str]:
    capturing = _capturing_define_funs(script, clone_targets)
    lines: list[str] = []
    for fname in script.define_fun_order:
        fn = script.define_funs[fname]
        body_clean = strip_named_annotations(fn.body)
        if fname not in capturing:
            lines.append(_format_define_fun(fn.name, fn, body_clean))
            continue
        p_bound = frozenset(p.name for p in fn.params)
        for mp, tag in zip(copy_maps, tags):
            cloned = _alloc_clone_names((fname,), tag, pool)[fname]
            mp[fname] = cloned
            rw = clone_rename_symbols(
                body_clean,
                mp,
                bound=p_bound,
                nullary_ctors=script.declared_nullary_constructors,
                ctor_arities=script.constructor_arities,
                label=label,
            )
            lines.append(_format_define_fun(cloned, fn, rw))
    return lines


def _define_fun_lines(script: SmtParsedScript) -> list[str]:
    return [
        _format_define_fun(fn.name, fn, strip_named_annotations(fn.body))
        for fname in script.define_fun_order
        for fn in (script.define_funs[fname],)
    ]


def build_sensitivity_query(
    script: SmtParsedScript,
    step_def: SmtDefineFun,
    root_call_args: tuple[str, ...],
    param_index: int,
    pre_exprs: Sequence[SmtExpr],
    *,
    excluded_consts: frozenset[str] = frozenset(),
    label: str = "<smt>",
) -> str:
    """Builds a 2-copy QF witness-cloned sensitivity query under `ALL`.

    Checks `exists x_a, x_b: Pre__a /\\ Pre__b /\\ (x_j__a = x_j__b for j != i)
    /\\ (step(x_a) != step(x_b))`. Non-stuttering / success-constructor progress
    is emitted separately via `build_progress_outcome_query` so guarded boolean
    and conditional transitions like `(and cur en)` stay satisfiable.
    """
    targets = [n for n in script.zero_arity_order if n not in excluded_consts]
    pool = _used_symbol_pool(script)
    map_a = _alloc_clone_names(targets, "a", pool)
    map_b = _alloc_clone_names(targets, "b", pool)
    lines = _preamble_lines(script)
    for cname in targets:
        sort_str = render_sexpr(script.zero_arity_decls[cname].sort)
        lines.append(
            f"(declare-const {format_smt_symbol(map_a[cname])} {sort_str})")
        lines.append(
            f"(declare-const {format_smt_symbol(map_b[cname])} {sort_str})")
    lines.extend(
        _emit_cloned_define_funs(script, (map_a, map_b), ("a", "b"), pool,
                                 set(targets), label))
    for expr in pre_exprs:
        clean = strip_named_annotations(expr)
        for mp in (map_a, map_b):
            rw = clone_rename_symbols(
                clean,
                mp,
                nullary_ctors=script.declared_nullary_constructors,
                ctor_arities=script.constructor_arities,
                label=label,
            )
            lines.append(f"(assert {render_sexpr(rw)})")
    for j, arg in enumerate(root_call_args):
        if j != param_index:
            a_sym = format_smt_symbol(map_a[arg])
            b_sym = format_smt_symbol(map_b[arg])
            lines.append(f"(assert (= {a_sym} {b_sym}))")
    call_a = SmtList((make_symbol(
        step_def.name), *(make_symbol(map_a[arg]) for arg in root_call_args)),
                     0, 0)
    call_b = SmtList((make_symbol(
        step_def.name), *(make_symbol(map_b[arg]) for arg in root_call_args)),
                     0, 0)
    lines.append(
        f"(assert (distinct {render_sexpr(call_a)} {render_sexpr(call_b)}))")
    lines.append("(check-sat)")
    return "\n".join(lines) + "\n"


def build_progress_outcome_query(
    script: SmtParsedScript,
    step_def: SmtDefineFun,
    root_call_args: tuple[str, ...],
    pre_exprs: Sequence[SmtExpr],
    *,
    excluded_consts: frozenset[str] = frozenset(),
    success_ctor: str | None = None,
    label: str = "<smt>",
) -> str | None:
    """Builds a standalone `IsProgressOutcome((step x_1 ... x_k))` query."""
    call_expr = SmtList((make_symbol(
        step_def.name), *(make_symbol(arg) for arg in root_call_args)), 0, 0)
    progress = build_progress_outcome_expr(
        call_expr,
        step_def.return_sort,
        make_symbol(root_call_args[0]),
        step_def.params[0].sort,
        script,
        success_ctor=success_ctor,
        label=label,
    )
    if progress is None:
        return None
    lines = _preamble_lines(script)
    for cname in script.zero_arity_order:
        if cname not in excluded_consts:
            sort_str = render_sexpr(script.zero_arity_decls[cname].sort)
            lines.append(
                f"(declare-const {format_smt_symbol(cname)} {sort_str})")
    lines.extend(_define_fun_lines(script))
    for expr in pre_exprs:
        lines.append(f"(assert {render_sexpr(strip_named_annotations(expr))})")
    lines.append(f"(assert {render_sexpr(progress)})")
    lines.append("(check-sat)")
    return "\n".join(lines) + "\n"


def build_cardinality_query(
    script: SmtParsedScript,
    arg_name: str,
    pre_exprs: Sequence[SmtExpr],
    *,
    excluded_consts: frozenset[str] = frozenset(),
    copy_count: int = CARDINALITY_COPY_COUNT,
    label: str = "<smt>",
) -> str:
    """Builds a 4-copy `(distinct v_1 v_2 v_3 v_4)` `sat` check query."""
    targets = [n for n in script.zero_arity_order if n not in excluded_consts]
    pool = _used_symbol_pool(script)
    tags = [str(idx) for idx in range(1, copy_count + 1)]
    maps = [_alloc_clone_names(targets, tag, pool) for tag in tags]
    lines = _preamble_lines(script)
    for mp in maps:
        for cname in targets:
            sort_str = render_sexpr(script.zero_arity_decls[cname].sort)
            lines.append(
                f"(declare-const {format_smt_symbol(mp[cname])} {sort_str})")
    lines.extend(
        _emit_cloned_define_funs(script, maps, tags, pool, set(targets), label))
    for mp in maps:
        for expr in pre_exprs:
            rw = clone_rename_symbols(
                strip_named_annotations(expr),
                mp,
                nullary_ctors=script.declared_nullary_constructors,
                ctor_arities=script.constructor_arities,
                label=label,
            )
            lines.append(f"(assert {render_sexpr(rw)})")
    distinct_args = " ".join(format_smt_symbol(mp[arg_name]) for mp in maps)
    lines.append(f"(assert (distinct {distinct_args}))")
    lines.append("(check-sat)")
    return "\n".join(lines) + "\n"


def build_constant_reset_progress_query(
    script: SmtParsedScript,
    step_def: SmtDefineFun,
    root_call_args: tuple[str, ...],
    pre_exprs: Sequence[SmtExpr],
    *,
    excluded_consts: frozenset[str] = frozenset(),
    success_ctor: str | None = None,
    label: str = "<smt>",
) -> str:
    """Builds a single-check progress query for 1-arg constant state resets."""
    lines = _preamble_lines(script)
    for cname in script.zero_arity_order:
        if cname not in excluded_consts:
            sort_str = render_sexpr(script.zero_arity_decls[cname].sort)
            lines.append(
                f"(declare-const {format_smt_symbol(cname)} {sort_str})")
    lines.extend(_define_fun_lines(script))
    for expr in pre_exprs:
        lines.append(f"(assert {render_sexpr(strip_named_annotations(expr))})")
    arg0 = format_smt_symbol(root_call_args[0])
    fn = format_smt_symbol(step_def.name)
    if success_ctor is not None:
        ctor = validate_success_ctor(step_def.return_sort,
                                     success_ctor,
                                     script,
                                     label=label)
        lines.append(
            f"(assert ((_ is {format_smt_symbol(ctor)}) ({fn} {arg0})))")
    lines.append(f"(assert (distinct ({fn} {arg0}) {arg0}))")
    lines.append("(check-sat)")
    return "\n".join(lines) + "\n"
