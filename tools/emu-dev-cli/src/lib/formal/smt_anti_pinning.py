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
"""Pure zero-I/O anti-pinning and domain-fidelity policy checks for SMT-LIB2."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from lib.formal.smt_closure import (
    collect_free_symbols,
    transitive_define_fun_deps,
)
from lib.formal.smt_normalize import inline_trivial_aliases
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    make_symbol,
    render_sexpr,
    sexpr_signature,
    strip_all_annotations,
    symbol_name,
)
from lib.formal.smt_types import (
    SmtDefineFun,
    SmtParam,
    SmtParsedScript,
    gate_error,
    resolve_sort_alias,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_FALLIBLE_SUCCESS_LOWER: Final[frozenset[str]] = frozenset({
    "just",
    "ok",
    "right",
    "some",
    "success",
})


def _sort_head_name(sort_expr: SmtExpr) -> str | None:
    if isinstance(sort_expr, SmtAtom) and sort_expr.kind == "symbol":
        return sort_expr.value
    if isinstance(sort_expr, SmtList) and sort_expr.items:
        return symbol_name(sort_expr.items[0])
    return None


def _is_bitvec_width_one(sort_expr: SmtExpr) -> bool:
    if not isinstance(sort_expr, SmtList) or len(sort_expr.items) != 3:
        return False
    if not (symbol_name(sort_expr.items[0]) == "_" and
            symbol_name(sort_expr.items[1]) == "BitVec"):
        return False
    w_tok = sort_expr.items[2]
    if not (isinstance(w_tok, SmtAtom) and w_tok.kind == "numeral"):
        return False
    stripped = w_tok.value.lstrip("0") or "0"
    return stripped in ("0", "1")


def is_finite_small_sort(sort_expr: SmtExpr, script: SmtParsedScript) -> bool:
    """Returns True for `Bool`, 1-bit `BitVec`, or finite enum datatypes."""
    resolved = resolve_sort_alias(sort_expr, script)
    sname = symbol_name(resolved)
    if sname == "Bool":
        return True
    if sname is not None and sname in script.enum_datatype_names:
        return True
    return _is_bitvec_width_one(resolved)


def is_cardinality_check_eligible(
    sort_expr: SmtExpr,
    script: SmtParsedScript,
) -> bool:
    """Returns True when the 4-copy cardinality check applies to `sort_expr`."""
    return not is_finite_small_sort(sort_expr, script)


def _is_trivially_true_expr(expr: SmtExpr) -> bool:
    clean = strip_all_annotations(expr)
    if symbol_name(clean) == "true":
        return True
    if isinstance(clean, SmtList) and clean.items:
        if symbol_name(clean.items[0]) == "and" and len(clean.items) >= 2:
            return all(_is_trivially_true_expr(c) for c in clean.items[1:])
    return False


def _flatten_op(expr: SmtExpr, op: str) -> tuple[SmtExpr, ...]:
    clean = strip_all_annotations(expr)
    if isinstance(clean, SmtList) and clean.items:
        if symbol_name(clean.items[0]) == op and len(clean.items) >= 2:
            out: list[SmtExpr] = []
            for sub in clean.items[1:]:
                out.extend(_flatten_op(sub, op))
            return tuple(out)
    return (clean,)


def _is_ground_term(expr: SmtExpr, script: SmtParsedScript) -> bool:
    """Returns True if `expr` has zero transitive `zero_arity_decls` refs."""
    free = collect_free_symbols(
        expr,
        nullary_ctors=script.declared_nullary_constructors,
        ctor_arities=script.constructor_arities,
        label=script.label,
    )
    decls = script.zero_arity_decls.keys()
    if free & decls:
        return False
    for hname in transitive_define_fun_deps(script, (expr,)):
        fn = script.define_funs[hname]
        h_free = collect_free_symbols(
            fn.body,
            bound=frozenset(p.name for p in fn.params),
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
            parent_cmd=fn.raw_cmd,
        )
        if h_free & decls:
            return False
    return True


def _extract_pinned_var(
    expr: SmtExpr,
    scalar_vars: frozenset[str],
    script: SmtParsedScript,
) -> str | None:
    clean = strip_all_annotations(expr)
    if (isinstance(clean, SmtList) and len(clean.items) == 2 and
            symbol_name(clean.items[0]) == "not"):
        inner = strip_all_annotations(clean.items[1])
        if (isinstance(inner, SmtList) and len(inner.items) == 3 and
                symbol_name(inner.items[0]) == "distinct"):
            eq = SmtList((make_symbol("="), inner.items[1], inner.items[2]), 0,
                         0)
            return _extract_pinned_var(eq, scalar_vars, script)
        return None
    if not isinstance(clean, SmtList) or len(clean.items) != 3:
        return None
    if symbol_name(clean.items[0]) != "=":
        return None
    lhs, rhs = clean.items[1], clean.items[2]
    for a, b in ((lhs, rhs), (rhs, lhs)):
        asym = symbol_name(a)
        if asym in scalar_vars and _is_ground_term(b, script):
            return asym
        if (isinstance(a, SmtList) and len(a.items) == 3 and
                _is_ground_term(b, script) and
                symbol_name(a.items[0]) in ("+", "-")):
            s1, s2 = symbol_name(a.items[1]), symbol_name(a.items[2])
            if s1 in scalar_vars and _is_ground_term(a.items[2], script):
                return s1
            if s2 in scalar_vars and _is_ground_term(a.items[1], script):
                return s2
    return None


def check_precondition_anti_pinning(
    script: SmtParsedScript,
    pre_exprs: Sequence[SmtExpr],
    root_call_args: tuple[str, ...],
    *,
    pre_cmds: Sequence[SmtList | None] | None = None,
    label: str = "<smt>",
) -> None:
    """Rejects syntactic scalar constant pinning and finite `or` pinning.

    Expands non-recursive helper `define-fun` calls before checking so pinning
    wrapped inside a 0-arity `define-fun` is caught syntactically as well.
    """
    scalar_vars = frozenset(
        arg for arg in root_call_args
        if arg in script.zero_arity_decls and is_cardinality_check_eligible(
            script.zero_arity_decls[arg].sort, script))
    if not scalar_vars:
        return
    cmds: Sequence[SmtList | None] = (pre_cmds if pre_cmds is not None else
                                      (None,) * len(pre_exprs))
    pin_rem = ("Replace constant-equality or finite-disjunction pinning with a "
               "general domain precondition admitting >= 4 distinct values.")
    for raw_expr, cmd in zip(pre_exprs, cmds):
        expanded = inline_trivial_aliases(
            raw_expr,
            script.define_funs,
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=label,
        )
        for conj in _flatten_op(expanded, "and"):
            pinned = _extract_pinned_var(conj, scalar_vars, script)
            if pinned is not None:
                raise gate_error(
                    label, cmd,
                    f"precondition pins scalar input {pinned!r} to a single "
                    f"constant ({render_sexpr(conj)}); use a general "
                    "precondition instead.", pin_rem)
            disjuncts = _flatten_op(conj, "or")
            if len(disjuncts) >= 2:
                targets = [
                    _extract_pinned_var(d, scalar_vars, script)
                    for d in disjuncts
                ]
                if targets[0] is not None and all(
                        t == targets[0] for t in targets):
                    raise gate_error(
                        label, cmd,
                        f"precondition pins scalar input {targets[0]!r} to a "
                        f"finite disjunction of {len(disjuncts)} constants "
                        f"({render_sexpr(conj)}).", pin_rem)


def classify_domain_restrictions(
    script: SmtParsedScript,
    pre_exprs: Sequence[SmtExpr],
    params: tuple[SmtParam, ...],
) -> tuple[bool, tuple[str, ...]]:
    """Tags `has_domain_restriction` for non-trivial preconditions & enums."""
    reasons: list[str] = []
    nontrivial = [e for e in pre_exprs if not _is_trivially_true_expr(e)]
    if nontrivial:
        reasons.append(f"nontrivial_preconditions:{len(nontrivial)}")
    for param in params:
        resolved = resolve_sort_alias(param.sort, script)
        sname = symbol_name(resolved)
        if sname == "Bool":
            reasons.append(f"bool_param:{param.name}")
        elif _is_bitvec_width_one(resolved):
            reasons.append(f"narrow_bitvec_param:{param.name}")
        elif sname is not None and sname in script.enum_datatype_names:
            reasons.append(f"enum_param:{param.name}:{sname}")
    return bool(reasons), tuple(reasons)


def find_constrained_cardinality_params(
    script: SmtParsedScript,
    pre_exprs: Sequence[SmtExpr],
    root_call_args: tuple[str, ...],
    step_def: SmtDefineFun,
) -> tuple[tuple[int, str, str], ...]:
    """Returns `(idx, param_name, arg_name)` needing 4-copy cardinality."""
    constrained: set[str] = set()
    nontrivial: list[SmtExpr] = []
    for expr in pre_exprs:
        if not _is_trivially_true_expr(expr):
            nontrivial.append(expr)
            constrained |= collect_free_symbols(
                expr,
                nullary_ctors=script.declared_nullary_constructors,
                ctor_arities=script.constructor_arities,
                label=script.label,
            )
    for hname in transitive_define_fun_deps(script, nontrivial):
        fn = script.define_funs[hname]
        constrained |= collect_free_symbols(
            fn.body,
            bound=frozenset(p.name for p in fn.params),
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
            parent_cmd=fn.raw_cmd,
        )
    return tuple(
        (idx, param.name, arg)
        for idx, (param, arg) in enumerate(zip(step_def.params, root_call_args))
        if arg in constrained and
        is_cardinality_check_eligible(param.sort, script))


def validate_success_ctor(
    return_sort: SmtExpr,
    success_ctor: str,
    script: SmtParsedScript,
    *,
    label: str = "<smt>",
    cmd: SmtList | None = None,
) -> str:
    """Validates `success_ctor` belongs to `return_sort`'s datatype."""
    ret_r = resolve_sort_alias(return_sort, script)
    dt_head = _sort_head_name(ret_r)
    if dt_head is None or dt_head not in script.declared_datatypes:
        raise gate_error(
            label, cmd,
            f"success_ctor {success_ctor!r} requires a datatype return "
            f"sort, got {sexpr_signature(return_sort)!r}.",
            "Omit success_ctor or return a declared algebraic datatype.")
    valid = {c.name for c in script.declared_datatypes[dt_head]}
    if success_ctor not in valid:
        raise gate_error(
            label, cmd,
            f"success_ctor {success_ctor!r} is not a constructor of "
            f"datatype {dt_head!r}.",
            f"Pass one of {sorted(valid)} as success_ctor.")
    return success_ctor


def build_progress_outcome_expr(
    out_expr: SmtExpr,
    return_sort: SmtExpr,
    param0_expr: SmtExpr,
    param0_sort: SmtExpr,
    script: SmtParsedScript,
    *,
    success_ctor: str | None = None,
    label: str = "<smt>",
) -> SmtExpr | None:
    """Returns `IsProgressOutcome(out)` tester or `distinct`, else `None`."""
    ret_r = resolve_sort_alias(return_sort, script)
    p0_r = resolve_sort_alias(param0_sort, script)
    dt_head = _sort_head_name(ret_r)
    if success_ctor is not None:
        ctor_name = validate_success_ctor(return_sort,
                                          success_ctor,
                                          script,
                                          label=label)
        tester = SmtList(
            (make_symbol("_"), make_symbol("is"), make_symbol(ctor_name)), 0, 0)
        return SmtList((tester, out_expr), 0, 0)
    if sexpr_signature(ret_r) == sexpr_signature(p0_r):
        return SmtList((make_symbol("distinct"), out_expr, param0_expr), 0, 0)
    if dt_head is not None and dt_head in script.declared_datatypes:
        ctors = script.declared_datatypes[dt_head]
        if len(ctors) >= 2:
            matches = [
                c.name
                for c in ctors
                if c.name.lower() in _FALLIBLE_SUCCESS_LOWER
            ]
            if len(matches) == 1:
                tester = SmtList(
                    (make_symbol("_"), make_symbol("is"), make_symbol(
                        matches[0])), 0, 0)
                return SmtList((tester, out_expr), 0, 0)
    return None
