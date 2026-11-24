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
"""Pure zero-I/O `BareDistinctVariableCallSpine` & AST matching helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from lib.formal.smt_binders import (
    QUANTIFIER_HEADS,
    extract_match_pattern_vars,
    iter_let_bindings,
    iter_match_cases,
    iter_quant_vars,
    require_binder_arity,
)
from lib.formal.smt_closure import collect_free_symbols
from lib.formal.smt_normalize import (
    alpha_normalize_expr,
    inline_trivial_aliases,
)
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    make_symbol,
    render_sexpr,
    strip_all_annotations,
    strip_named_annotations,
    symbol_name,
)
from lib.formal.smt_types import (
    SmtDefineFun,
    SmtEnvironmentDigest,
    SmtParsedScript,
    gate_error,
    resolved_sort_str,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


def match_fn_call(expr: SmtExpr, fn_name: str) -> tuple[SmtExpr, ...] | None:
    """Matches `(<fn_name> arg_1 ... arg_k)` after stripping `:named`."""
    clean = strip_named_annotations(expr)
    if not isinstance(clean, SmtList) or not clean.items:
        return None
    if symbol_name(clean.items[0]) != fn_name:
        return None
    return clean.items[1:]


def match_root_binding(term: SmtExpr, out_var: str,
                       fn_name: str) -> tuple[SmtExpr, ...] | None:
    """Matches `(= <out_var> (<fn_name> ...))` in either operand order."""
    clean = strip_named_annotations(term)
    if not isinstance(clean, SmtList) or len(clean.items) != 3:
        return None
    if symbol_name(clean.items[0]) != "=":
        return None
    lhs, rhs = clean.items[1], clean.items[2]
    if symbol_name(strip_named_annotations(lhs)) == out_var:
        return match_fn_call(rhs, fn_name)
    if symbol_name(strip_named_annotations(rhs)) == out_var:
        return match_fn_call(lhs, fn_name)
    return None


def match_inequality_pair(expr: SmtExpr) -> tuple[SmtExpr, SmtExpr] | None:
    """Matches `(distinct a b)` or `(not (= a b))` returning `(a, b)`."""
    clean = strip_named_annotations(expr)
    if not isinstance(clean, SmtList) or not clean.items:
        return None
    head = symbol_name(clean.items[0])
    if head == "distinct" and len(clean.items) == 3:
        return clean.items[1], clean.items[2]
    if head == "not" and len(clean.items) == 2:
        inner = strip_named_annotations(clean.items[1])
        if (isinstance(inner, SmtList) and len(inner.items) == 3 and
                symbol_name(inner.items[0]) == "="):
            return inner.items[1], inner.items[2]
    return None


def validate_call_spine(
    script: SmtParsedScript,
    fn_def: SmtDefineFun,
    raw_args: Sequence[SmtExpr],
    *,
    forbidden_syms: frozenset[str],
    cmd: SmtList,
    context: str,
) -> tuple[str, ...]:
    """Enforces `BareDistinctVariableCallSpine` arity, distinctness, sorts."""
    lbl = script.label
    rem = (f"Call {fn_def.name!r} with {len(fn_def.params)} pairwise-distinct "
           "bare 0-arity declare-const/declare-fun symbol(s) matching sorts.")
    if len(raw_args) != len(fn_def.params):
        raise gate_error(
            lbl, cmd,
            f"{context} call to {fn_def.name!r} has {len(raw_args)} arg(s), "
            f"expected {len(fn_def.params)}.", rem)
    arg_names: list[str] = []
    for idx, (arg_expr, param) in enumerate(zip(raw_args, fn_def.params)):
        asym = symbol_name(strip_named_annotations(arg_expr))
        if asym is None:
            raise gate_error(
                lbl, cmd,
                f"{context} arg #{idx} of {fn_def.name!r} must be a bare "
                f"0-arity declared symbol, got {render_sexpr(arg_expr)!r}.",
                rem)
        if asym in forbidden_syms:
            raise gate_error(
                lbl, cmd,
                f"{context} arg #{idx} {asym!r} aliases an output binding "
                "variable.", rem)
        if asym not in script.zero_arity_decls:
            raise gate_error(
                lbl, cmd,
                f"{context} arg #{idx} {asym!r} is not a declared 0-arity "
                "constant (declare-const / declare-fun () Sort).", rem)
        decl_sort = resolved_sort_str(script.zero_arity_decls[asym].sort,
                                      script)
        param_sort = resolved_sort_str(param.sort, script)
        if decl_sort != param_sort:
            raise gate_error(
                lbl, cmd,
                f"{context} arg #{idx} {asym!r} has sort {decl_sort!r}, "
                f"expected {param_sort!r} for param {param.name!r}.", rem)
        arg_names.append(asym)
    if len(set(arg_names)) != len(arg_names):
        raise gate_error(
            lbl, cmd, f"{context} call spine ({', '.join(arg_names)}) contains "
            "duplicate aliased arguments; all arguments must be distinct.", rem)
    return tuple(arg_names)


def forbid_symbol_in_other_funs(
    script: SmtParsedScript,
    forbidden: str,
    *,
    skip_funs: frozenset[str],
    role: str,
) -> None:
    """Rejects unshadowed free references to `forbidden` in `define-fun`s."""
    for fname in script.define_fun_order:
        if fname in skip_funs:
            continue
        fn_def = script.define_funs[fname]
        free = collect_free_symbols(
            fn_def.body,
            bound=frozenset(p.name for p in fn_def.params),
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=script.label,
            parent_cmd=fn_def.raw_cmd,
        )
        if forbidden in free:
            raise gate_error(
                script.label, fn_def.raw_cmd,
                f"{role} {forbidden!r} must not appear free inside define-fun "
                f"{fname!r}.",
                f"Remove free reference(s) to {forbidden!r} from {fname!r}.")


def expanded_step_body(script: SmtParsedScript, fn_name: str) -> SmtExpr:
    """Returns `fn_name` body expanded via capture-safe alias inlining."""
    fn = script.define_funs[fn_name]
    others = {k: v for k, v in script.define_funs.items() if k != fn_name}
    return inline_trivial_aliases(
        fn.body,
        others,
        initial_shadowed=frozenset(p.name for p in fn.params),
        nullary_ctors=script.declared_nullary_constructors,
        ctor_arities=script.constructor_arities,
        label=script.label,
    )


def _canon_number(atom: SmtAtom) -> SmtAtom:
    if atom.kind == "numeral":
        val = atom.value.lstrip("0") or "0"
        return SmtAtom("numeral", val, val, atom.line, atom.col)
    if atom.kind == "decimal":
        int_p, frac_p = atom.value.split(".", 1)
        val = f"{int_p.lstrip('0') or '0'}.{frac_p.rstrip('0') or '0'}"
        return SmtAtom("decimal", val, val, atom.line, atom.col)
    return atom


def _canonicalize_step_expr(
    expr: SmtExpr,
    *,
    bound: frozenset[str],
    nullary_ctors: frozenset[str],
    ctor_arities: Mapping[str, int],
    label: str,
) -> SmtExpr:
    """Strips `(! ...)` wrappers, bare-var `(as v S)`, and zero-padded nums."""
    clean = strip_all_annotations(expr)

    def _walk(node: SmtExpr, scope: frozenset[str]) -> SmtExpr:
        if isinstance(node, SmtAtom):
            return _canon_number(node)
        items = node.items
        if not items:
            return node
        head = symbol_name(items[0])
        if head == "_":
            if len(items) < 2:
                raise gate_error(
                    label, node if node.line else None,
                    "malformed (_ ...) indexed identifier.",
                    "Write indexed identifiers as (_ <symbol> <index>...).")
            return SmtList(
                (items[0], items[1],
                 *(_canon_number(it) if isinstance(it, SmtAtom) else it
                   for it in items[2:])), node.line, node.col)
        if head == "as" and len(items) == 3:
            inner = _walk(items[1], scope)
            sym = symbol_name(inner)
            if sym is not None and sym in scope:
                return inner
            return SmtList((items[0], inner, items[2]), node.line, node.col)
        if head == "let":
            require_binder_arity(node, "let", label, None)
            pairs = iter_let_bindings(items[1], label, None)
            new_pairs = tuple(
                SmtList((make_symbol(v), _walk(e, scope)), 0, 0)
                for v, e in pairs)
            new_body = _walk(items[2], scope | {v for v, _ in pairs})
            return SmtList((items[0], SmtList(new_pairs, 0, 0), new_body),
                           node.line, node.col)
        if head in QUANTIFIER_HEADS:
            require_binder_arity(node, head, label, None)
            qvars = iter_quant_vars(items[1], label, None, head)
            new_body = _walk(items[2], scope | {q for q, _ in qvars})
            return SmtList((items[0], items[1], new_body), node.line, node.col)
        if head == "match":
            require_binder_arity(node, "match", label, None)
            scr = _walk(items[1], scope)
            arms: list[SmtExpr] = []
            for pat, body in iter_match_cases(items[2], label, None):
                avars = extract_match_pattern_vars(pat,
                                                   nullary_ctors,
                                                   ctor_arities,
                                                   label=label)
                arms.append(
                    SmtList((pat, _walk(body, scope | set(avars))), 0, 0))
            return SmtList((items[0], scr, SmtList(tuple(arms), 0, 0)),
                           node.line, node.col)
        return SmtList(tuple(_walk(it, scope) for it in items), node.line,
                       node.col)

    return _walk(clean, bound)


def alpha_inlined_step(script: SmtParsedScript, fn_name: str) -> str:
    """Returns alpha-normalized `fn_name` body after helper/alias inlining."""
    fn = script.define_funs[fn_name]
    param_names = frozenset(p.name for p in fn.params)
    expanded = expanded_step_body(script, fn_name)
    canon = _canonicalize_step_expr(
        expanded,
        bound=param_names,
        nullary_ctors=script.declared_nullary_constructors,
        ctor_arities=script.constructor_arities,
        label=script.label,
    )
    re_inlined = inline_trivial_aliases(
        canon,
        {},
        initial_shadowed=param_names,
        nullary_ctors=script.declared_nullary_constructors,
        ctor_arities=script.constructor_arities,
        label=script.label,
    )
    return alpha_normalize_expr(
        re_inlined,
        param_order=tuple(p.name for p in fn.params),
        nullary_ctors=script.declared_nullary_constructors,
        ctor_arities=script.constructor_arities,
        label=script.label,
    )


def assert_shared_differential_smt_env(
    buggy_digest: SmtEnvironmentDigest,
    fixed_digest: SmtEnvironmentDigest,
    *,
    buggy_label: str = "Buggy.smt2",
    fixed_label: str = "Fixed.smt2",
) -> SmtEnvironmentDigest:
    """Asserts exact cross-file `SmtEnvironmentDigest` identity."""
    checks = (
        ("step_fn", buggy_digest.step_fn, fixed_digest.step_fn),
        ("post_state_var", buggy_digest.post_state_var,
         fixed_digest.post_state_var),
        ("step_signature", buggy_digest.step_signature,
         fixed_digest.step_signature),
        ("root_call_args", buggy_digest.root_call_args,
         fixed_digest.root_call_args),
        ("declarations", buggy_digest.declarations, fixed_digest.declarations),
        ("pre_assertions", buggy_digest.pre_assertions,
         fixed_digest.pre_assertions),
        ("negated_invariant", buggy_digest.negated_invariant,
         fixed_digest.negated_invariant),
        ("shared_helpers", dict(buggy_digest.shared_helpers),
         dict(fixed_digest.shared_helpers)),
    )
    mismatches = [name for name, bv, fv in checks if bv != fv]
    if mismatches or buggy_digest.sha256 != fixed_digest.sha256:
        cols = ", ".join(mismatches or ["sha256"])
        raise gate_error(
            f"{buggy_label} vs {fixed_label}",
            None,
            f"environment digest mismatch on: {cols}; cross-file diffs must be "
            "confined strictly to step_fn and its private helpers.",
            remediation=(
                "Keep all declarations, preconditions, root call spine, "
                "shared helper define-funs, and the negated invariant "
                "identical between Buggy and Fixed."),
        )
    return fixed_digest
