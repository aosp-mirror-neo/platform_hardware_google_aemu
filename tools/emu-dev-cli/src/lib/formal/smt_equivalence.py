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
"""Pure zero-I/O `EquivalenceSoundnessContract` validator."""

from __future__ import annotations

from typing import Final

from lib.formal.smt_anti_pinning import (
    check_precondition_anti_pinning,
    classify_domain_restrictions,
    find_constrained_cardinality_params,
)
from lib.formal.smt_ast import extract_parsed_script
from lib.formal.smt_closure import (
    assert_closed_pure_define_funs,
    collect_free_symbols,
    has_free_param_occurrence,
    transitive_define_fun_deps,
)
from lib.formal.smt_queries import (
    DEFAULT_AUXILIARY_LOGIC,
    build_cardinality_query,
    build_progress_outcome_query,
    build_sensitivity_query,
)
from lib.formal.smt_sexpr import (
    SmtExpr,
    contains_named_annotation,
    strip_named_annotations,
    symbol_name,
)
from lib.formal.smt_spine import (
    alpha_inlined_step,
    forbid_symbol_in_other_funs,
    match_fn_call,
    match_inequality_pair,
    match_root_binding,
    validate_call_spine,
)
from lib.formal.smt_types import (
    SmtDefineFun,
    SmtParsedScript,
    SmtSyntaxVerdict,
    gate_error,
    resolved_signature_str,
    resolved_sort_str,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

MODE_EQUIVALENCE: Final[str] = "equivalence_proof"


def _resolve_bound_spine(
    script: SmtParsedScript,
    old_def: SmtDefineFun,
    new_def: SmtDefineFun,
    old_post_var: str,
    new_post_var: str,
    post_pair: tuple[SmtExpr, SmtExpr],
) -> tuple[tuple[str, ...], frozenset[int]]:
    lbl = script.label
    if old_post_var == new_post_var:
        raise gate_error(lbl, None,
                         "old_post_var and new_post_var must be distinct.",
                         "Declare two separate output constants.")
    excluded = frozenset({old_post_var, new_post_var})
    ret_sort = resolved_sort_str(old_def.return_sort, script)
    for pvar, role in ((old_post_var, "old_post_var"), (new_post_var,
                                                        "new_post_var")):
        if pvar not in script.zero_arity_decls:
            raise gate_error(lbl, None, f"missing {role} {pvar!r}.",
                             f"Declare (declare-const {pvar} <Sort>).")
        decl_sort = resolved_sort_str(script.zero_arity_decls[pvar].sort,
                                      script)
        if decl_sort != ret_sort:
            raise gate_error(
                lbl, script.zero_arity_decls[pvar].raw_cmd,
                f"{role} {pvar!r} sort {decl_sort!r} mismatches return sort "
                f"{ret_sort!r}.",
                f"Match {pvar!r} sort to {old_def.name!r} return sort.")
        forbid_symbol_in_other_funs(script,
                                    pvar,
                                    skip_funs=frozenset(),
                                    role=role)
    old_hits = [
        (i, m)
        for i, c in enumerate(script.pre_assertions)
        if (m := match_root_binding(c.items[1], old_post_var, old_def.name)
           ) is not None
    ]
    new_hits = [
        (i, m)
        for i, c in enumerate(script.pre_assertions)
        if (m := match_root_binding(c.items[1], new_post_var, new_def.name)
           ) is not None
    ]
    if len(old_hits) != 1 or len(new_hits) != 1:
        raise gate_error(
            lbl, None,
            "expected literally 1 pre-#1 root binding assertion each for "
            f"{old_post_var!r} and {new_post_var!r}.",
            "Emit exactly one (= old_out (old_step ...)) and one "
            "(= new_out (new_step ...)) before check-sat #1.")
    o_idx, o_raw = old_hits[0]
    n_idx, n_raw = new_hits[0]
    for ridx in (o_idx, n_idx):
        if contains_named_annotation(script.pre_assertions[ridx]):
            raise gate_error(
                lbl, script.pre_assertions[ridx],
                "':named' annotation is forbidden inside root binding "
                "assertions.",
                "Remove (! ... :named ...) wrappers from root bindings.")
    o_args = validate_call_spine(script,
                                 old_def,
                                 o_raw,
                                 forbidden_syms=excluded,
                                 cmd=script.pre_assertions[o_idx],
                                 context="old_step root")
    n_args = validate_call_spine(script,
                                 new_def,
                                 n_raw,
                                 forbidden_syms=excluded,
                                 cmd=script.pre_assertions[n_idx],
                                 context="new_step root")
    if o_args != n_args:
        raise gate_error(
            lbl, None,
            f"old_step args {o_args} differ from new_step args {n_args}.",
            "Pass identical argument tuples to old_step and new_step.")
    pa = symbol_name(strip_named_annotations(post_pair[0]))
    pb = symbol_name(strip_named_annotations(post_pair[1]))
    if {pa, pb} != {old_post_var, new_post_var}:
        raise gate_error(
            lbl, script.post_assertion,
            f"post-#1 inequality must compare {old_post_var!r} and "
            f"{new_post_var!r}.",
            f"Write (assert (distinct {old_post_var} {new_post_var})).")
    return o_args, frozenset({o_idx, n_idx})


def _resolve_direct_spine(
    script: SmtParsedScript,
    old_def: SmtDefineFun,
    new_def: SmtDefineFun,
    post_pair: tuple[SmtExpr, SmtExpr],
) -> tuple[str, ...]:
    a, b = post_pair
    c_old = match_fn_call(a, old_def.name)
    c_new = match_fn_call(b, new_def.name)
    if c_old is None or c_new is None:
        c_old = match_fn_call(b, old_def.name)
        c_new = match_fn_call(a, new_def.name)
    if c_old is None or c_new is None:
        raise gate_error(
            script.label, script.post_assertion,
            f"post-#1 inequality must compare ({old_def.name} ...) and "
            f"({new_def.name} ...).",
            f"Write (assert (distinct ({old_def.name} ...) "
            f"({new_def.name} ...))).")
    o_args = validate_call_spine(script,
                                 old_def,
                                 c_old,
                                 forbidden_syms=frozenset(),
                                 cmd=script.post_assertion,
                                 context="old_step")
    n_args = validate_call_spine(script,
                                 new_def,
                                 c_new,
                                 forbidden_syms=frozenset(),
                                 cmd=script.post_assertion,
                                 context="new_step")
    if o_args != n_args:
        raise gate_error(
            script.label, script.post_assertion,
            f"old_step args {o_args} differ from new_step args {n_args}.",
            "Pass identical argument tuples to old_step and new_step.")
    return o_args


def _validate_equiv_targets(
    script: SmtParsedScript,
    old_step_fn: str,
    new_step_fn: str,
) -> tuple[SmtDefineFun, SmtDefineFun, frozenset[str], frozenset[str]]:
    """Validates `old_step_fn` and `new_step_fn` signatures, closure, and AST diff."""
    label = script.label
    for target in (old_step_fn, new_step_fn):
        if target not in script.define_funs:
            raise gate_error(
                label, None, f"missing target (define-fun {target} ...).",
                f"Define {target!r} before the first (check-sat).")
    old_def = script.define_funs[old_step_fn]
    new_def = script.define_funs[new_step_fn]
    if not old_def.params:
        raise gate_error(label, old_def.raw_cmd,
                         f"{old_step_fn!r} must declare >= 1 parameter.",
                         "Add at least one formal parameter.")
    old_sig = resolved_signature_str(old_def, script)
    new_sig = resolved_signature_str(new_def, script)
    if old_sig != new_sig:
        raise gate_error(
            label, new_def.raw_cmd,
            f"signature mismatch: {old_step_fn!r} has {old_sig} "
            f"vs {new_step_fn!r} {new_sig}.",
            "Align parameter and return sorts between old_step and new_step.")
    old_cl = assert_closed_pure_define_funs(script, (old_step_fn,))
    new_cl = assert_closed_pure_define_funs(script, (new_step_fn,))
    if new_step_fn in old_cl or old_step_fn in new_cl:
        raise gate_error(
            label, None, f"mutual/cross reference between {old_step_fn!r} and "
            f"{new_step_fn!r} is forbidden.",
            "Keep old_step and new_step call graphs strictly independent.")
    forbid_symbol_in_other_funs(script,
                                old_step_fn,
                                skip_funs=frozenset({old_step_fn}),
                                role="old_step_fn")
    forbid_symbol_in_other_funs(script,
                                new_step_fn,
                                skip_funs=frozenset({new_step_fn}),
                                role="new_step_fn")
    if alpha_inlined_step(script, old_step_fn) == alpha_inlined_step(
            script, new_step_fn):
        raise gate_error(
            label, new_def.raw_cmd,
            f"{old_step_fn!r} and {new_step_fn!r} are alpha-equivalent after "
            "trivial alias/helper inlining (reflexive equivalence rejected).",
            "Ensure old_step and new_step represent genuinely distinct ASTs.")
    return old_def, new_def, old_cl, new_cl


def _isolate_equiv_assertions(
    script: SmtParsedScript,
    old_def: SmtDefineFun,
    new_def: SmtDefineFun,
    old_post_var: str | None,
    new_post_var: str | None,
) -> tuple[tuple[str, ...], frozenset[str], tuple[SmtExpr, ...]]:
    """Validates post-#1 inequality, spine parity, and pre-#1 anti-pinning."""
    label = script.label
    if contains_named_annotation(script.post_assertion):
        raise gate_error(
            label, script.post_assertion,
            "':named' annotation is forbidden inside the post-#1 inequality.",
            "Remove (! ... :named ...) from the post-#1 assertion.")
    post_pair = match_inequality_pair(script.post_assertion.items[1])
    if post_pair is None:
        raise gate_error(
            label, script.post_assertion,
            "post-#1 assertion must be (distinct A B) or (not (= A B)).",
            "Use (assert (distinct ...)) or (assert (not (= ...))).")
    if old_post_var is not None and new_post_var is not None:
        excluded = frozenset({old_post_var, new_post_var})
        call_args, skip_pre = _resolve_bound_spine(script, old_def, new_def,
                                                   old_post_var, new_post_var,
                                                   post_pair)
    else:
        excluded, skip_pre = frozenset(), frozenset()
        call_args = _resolve_direct_spine(script, old_def, new_def, post_pair)
    banned_pre = frozenset((old_def.name, new_def.name, *excluded))
    other_cmds = []
    other_pre: list[SmtExpr] = []
    for idx, cmd in enumerate(script.pre_assertions):
        if idx in skip_pre:
            continue
        free = collect_free_symbols(
            cmd.items[1],
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=label,
            parent_cmd=cmd,
        )
        leaked = sorted(free & banned_pre)
        if leaked:
            raise gate_error(
                label, cmd,
                f"{leaked[0]!r} may not appear free in pre-#1 assertion "
                "outside the root output binding.",
                "Remove references to step functions/outputs from pre-#1 "
                "assertions.")
        other_cmds.append(cmd)
        other_pre.append(cmd.items[1])
    other_pre_t = tuple(other_pre)
    check_precondition_anti_pinning(script,
                                    other_pre_t,
                                    call_args,
                                    pre_cmds=tuple(other_cmds),
                                    label=label)
    return call_args, excluded, other_pre_t


def _build_equiv_auxiliary_queries(
    script: SmtParsedScript,
    new_def: SmtDefineFun,
    call_args: tuple[str, ...],
    other_pre: tuple[SmtExpr, ...],
    excluded: frozenset[str],
    success_ctor: str | None,
) -> tuple[dict[str, str], str | None, bool, tuple[str, ...], dict[str, str],
           tuple[str, ...]]:
    """Checks `new_def` param occurrence and builds auxiliary SMT queries."""
    label = script.label
    p_bound = frozenset(p.name for p in new_def.params)
    sens: dict[str, str] = {}
    for p_idx, param in enumerate(new_def.params):
        if not has_free_param_occurrence(
                new_def.body,
                param.name,
                nullary_ctors=script.declared_nullary_constructors,
                ctor_arities=script.constructor_arities,
                bound=p_bound,
                label=label,
                parent_cmd=new_def.raw_cmd,
                include_annotation_patterns=False):
            raise gate_error(
                label, new_def.raw_cmd,
                f"parameter {param.name!r} has no unshadowed free occurrence "
                f"in {new_def.name!r}.",
                f"Use parameter {param.name!r} inside {new_def.name!r}'s body.")
        sens[param.name] = build_sensitivity_query(script,
                                                   new_def,
                                                   call_args,
                                                   p_idx,
                                                   other_pre,
                                                   excluded_consts=excluded,
                                                   label=label)
    progress_q = build_progress_outcome_query(script,
                                              new_def,
                                              call_args,
                                              other_pre,
                                              excluded_consts=excluded,
                                              success_ctor=success_ctor,
                                              label=label)
    has_dom, dom_reasons = classify_domain_restrictions(script, other_pre,
                                                        new_def.params)
    card_params = find_constrained_cardinality_params(script, other_pre,
                                                      call_args, new_def)
    cards = {
        pname:
            build_cardinality_query(script,
                                    arg_name,
                                    other_pre,
                                    excluded_consts=excluded,
                                    label=label)
        for _, pname, arg_name in card_params
    }
    return (sens, progress_q, has_dom, dom_reasons, cards,
            tuple(p for _, p, _ in card_params))


def validate_equivalence_script(
    source: str,
    *,
    old_step_fn: str = "old_step",
    new_step_fn: str = "new_step",
    old_post_var: str | None = None,
    new_post_var: str | None = None,
    success_ctor: str | None = None,
    label: str = "<equiv.smt2>",
) -> SmtSyntaxVerdict:
    """Validates an `equivalence_proof` (`EquivalenceSoundnessContract`)."""
    if old_step_fn == new_step_fn:
        raise gate_error(
            label, None, "old_step_fn and new_step_fn must be distinct names.",
            "Pass two distinct define-fun names for old_step and new_step.")
    if (old_post_var is None) != (new_post_var is None):
        raise gate_error(
            label, None,
            "old_post_var and new_post_var must both be set or both be None.",
            "Pass both output symbol names or omit both for direct mode.")
    script = extract_parsed_script(source, label=label)
    old_def, new_def, old_cl, new_cl = _validate_equiv_targets(
        script, old_step_fn, new_step_fn)
    call_args, excluded, other_pre = _isolate_equiv_assertions(
        script, old_def, new_def, old_post_var, new_post_var)
    sens, progress_q, has_dom, dom_reasons, cards, card_names = (
        _build_equiv_auxiliary_queries(script, new_def, call_args, other_pre,
                                       excluded, success_ctor))
    shared = transitive_define_fun_deps(script, other_pre)
    priv = ((old_cl | new_cl) - {old_step_fn, new_step_fn}) - shared
    return SmtSyntaxVerdict(
        mode=MODE_EQUIVALENCE,
        logic=script.logic or DEFAULT_AUXILIARY_LOGIC,
        step_fn=new_step_fn,
        old_step_fn=old_step_fn,
        post_state_var=None,
        old_post_var=old_post_var,
        new_post_var=new_post_var,
        param_names=tuple(p.name for p in new_def.params),
        param_sorts=tuple(
            resolved_sort_str(p.sort, script) for p in new_def.params),
        return_sort=resolved_sort_str(new_def.return_sort, script),
        root_call_args=call_args,
        declared_nullary_constructors=script.declared_nullary_constructors,
        constructor_arities=script.constructor_arities,
        enum_datatype_names=script.enum_datatype_names,
        zero_arity_symbols=frozenset(script.zero_arity_decls.keys()),
        check_sat_count=2,
        is_constant_state_reset=False,
        has_domain_restriction=has_dom,
        domain_restriction_reasons=dom_reasons,
        constrained_cardinality_params=card_names,
        sensitivity_queries=sens,
        cardinality_queries=cards,
        progress_query=progress_q,
        environment_digest=None,
        private_helper_names=priv,
        shared_helper_names=shared,
    )
