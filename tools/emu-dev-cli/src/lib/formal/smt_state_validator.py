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
"""Pure zero-I/O validator for `state_transition_proof` SMT-LIB2 scripts."""

from __future__ import annotations

from typing import Final

from lib.formal.smt_anti_pinning import (
    check_precondition_anti_pinning,
    classify_domain_restrictions,
    find_constrained_cardinality_params,
    validate_success_ctor,
)
from lib.formal.smt_closure import (
    assert_closed_pure_define_funs,
    collect_free_symbols,
    has_free_param_occurrence,
)
from lib.formal.smt_digest import compute_environment_digest
from lib.formal.smt_queries import (
    DEFAULT_AUXILIARY_LOGIC,
    build_cardinality_query,
    build_constant_reset_progress_query,
    build_progress_outcome_query,
    build_sensitivity_query,
)
from lib.formal.smt_sexpr import SmtExpr, contains_named_annotation
from lib.formal.smt_spine import (
    forbid_symbol_in_other_funs,
    match_root_binding,
    validate_call_spine,
)
from lib.formal.smt_types import (
    SmtDefineFun,
    SmtEnvironmentDigest,
    SmtParsedScript,
    SmtSyntaxVerdict,
    gate_error,
    resolved_sort_str,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

MODE_STATE_TRANSITION: Final[str] = "state_transition_proof"


def is_reset_eligible(step_def: SmtDefineFun, script: SmtParsedScript) -> bool:
    """Returns True if `step_def` is a 1-arg same-sort `State -> State` fn."""
    if len(step_def.params) != 1:
        return False
    return resolved_sort_str(step_def.return_sort, script) == resolved_sort_str(
        step_def.params[0].sort, script)


def _validate_step_and_post_var(
    script: SmtParsedScript,
    step_fn: str,
    post_state_var: str,
) -> tuple[SmtDefineFun, str]:
    """Validates `step_fn` signature, `post_state_var` sort, and closure."""
    label = script.label
    if step_fn not in script.define_funs:
        raise gate_error(label, None,
                         f"missing target (define-fun {step_fn} ...).",
                         f"Define {step_fn!r} before the first (check-sat).")
    step_def = script.define_funs[step_fn]
    if not step_def.params:
        raise gate_error(label, step_def.raw_cmd,
                         f"step_fn {step_fn!r} must declare >= 1 parameter.",
                         "Add at least one formal parameter to step_fn.")
    if post_state_var not in script.zero_arity_decls:
        raise gate_error(
            label, None,
            f"missing 0-arity post-state symbol {post_state_var!r}.",
            f"Declare (declare-const {post_state_var} <Sort>).")
    post_decl = script.zero_arity_decls[post_state_var]
    post_sort = resolved_sort_str(post_decl.sort, script)
    ret_sort = resolved_sort_str(step_def.return_sort, script)
    if post_sort != ret_sort:
        raise gate_error(
            label, post_decl.raw_cmd,
            f"post_state_var {post_state_var!r} sort {post_sort!r} mismatches "
            f"{step_fn!r} return sort {ret_sort!r}.",
            f"Match {post_state_var!r} sort to {step_fn!r} return sort.")
    assert_closed_pure_define_funs(script, (step_fn,))
    return step_def, ret_sort


def _isolate_pre_assertions(
    script: SmtParsedScript,
    step_def: SmtDefineFun,
    post_state_var: str,
) -> tuple[int, tuple[str, ...], tuple[SmtExpr, ...]]:
    """Validates the single root binding spine and isolates preconditions."""
    label = script.label
    step_fn = step_def.name
    root_hits = [
        (i, m)
        for i, c in enumerate(script.pre_assertions)
        if (m := match_root_binding(c.items[1], post_state_var, step_fn)
           ) is not None
    ]
    if len(root_hits) != 1:
        raise gate_error(
            label, None, f"expected literally 1 pre-#1 root binding assertion "
            f"(= {post_state_var} ({step_fn} x_1 ... x_k)), found "
            f"{len(root_hits)}.",
            f"Emit exactly one (assert (= {post_state_var} "
            f"({step_fn} ...))) before (check-sat) #1.")
    root_idx, root_raw_args = root_hits[0]
    root_cmd = script.pre_assertions[root_idx]
    if contains_named_annotation(root_cmd):
        raise gate_error(
            label, root_cmd,
            "':named' annotation is forbidden inside the root binding "
            "assertion.",
            "Remove (! ... :named ...) from the root binding assertion.")
    call_args = validate_call_spine(script,
                                    step_def,
                                    root_raw_args,
                                    forbidden_syms=frozenset({post_state_var}),
                                    cmd=root_cmd,
                                    context="root")
    other_cmds = []
    other_pre: list[SmtExpr] = []
    for idx, cmd in enumerate(script.pre_assertions):
        if idx == root_idx:
            continue
        free = collect_free_symbols(
            cmd.items[1],
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            label=label,
            parent_cmd=cmd,
        )
        if post_state_var in free:
            raise gate_error(
                label, cmd,
                f"post_state_var {post_state_var!r} may not appear free in "
                "any pre-#1 assertion outside the single root binding.",
                f"Reference {post_state_var!r} only in the root binding and "
                "post-#1 invariant.")
        if step_fn in free:
            raise gate_error(
                label, cmd,
                f"step_fn {step_fn!r} may not appear free in any pre-#1 "
                "assertion outside the single root binding.",
                f"Remove extra calls to {step_fn!r} before (check-sat) #1.")
        other_cmds.append(cmd)
        other_pre.append(cmd.items[1])
    forbid_symbol_in_other_funs(script,
                                step_fn,
                                skip_funs=frozenset({step_fn}),
                                role="step_fn")
    forbid_symbol_in_other_funs(script,
                                post_state_var,
                                skip_funs=frozenset(),
                                role="post_state_var")
    other_pre_t = tuple(other_pre)
    check_precondition_anti_pinning(script,
                                    other_pre_t,
                                    call_args,
                                    pre_cmds=tuple(other_cmds),
                                    label=label)
    return root_idx, call_args, other_pre_t


def _validate_post_invariant(
    script: SmtParsedScript,
    step_def: SmtDefineFun,
    post_state_var: str,
    success_ctor: str | None,
) -> None:
    """Validates post-#1 invariant free-symbol usage and optional `success_ctor`."""
    label = script.label
    step_fn = step_def.name
    post_free = collect_free_symbols(
        script.post_assertion.items[1],
        nullary_ctors=script.declared_nullary_constructors,
        ctor_arities=script.constructor_arities,
        label=label,
        parent_cmd=script.post_assertion,
        include_annotation_patterns=False,
    )
    if step_fn in post_free:
        raise gate_error(
            label, script.post_assertion,
            f"step_fn {step_fn!r} must not appear free in post-#1 negated "
            f"invariant; reference {post_state_var!r} instead.",
            f"Rewrite the post-#1 assertion in terms of {post_state_var!r}.")
    if post_state_var not in post_free:
        raise gate_error(
            label, script.post_assertion,
            f"post_state_var {post_state_var!r} must appear free in post-#1 "
            "negated invariant.",
            f"Ensure the post-#1 assertion constrains {post_state_var!r}.")
    if success_ctor is not None:
        validate_success_ctor(step_def.return_sort,
                              success_ctor,
                              script,
                              label=label,
                              cmd=step_def.raw_cmd)


def _build_auxiliary_queries(
    script: SmtParsedScript,
    step_def: SmtDefineFun,
    post_state_var: str,
    call_args: tuple[str, ...],
    other_pre: tuple[SmtExpr, ...],
    *,
    success_ctor: str | None,
    allow_constant_state_reset: bool,
    require_param_sensitivity: bool,
) -> tuple[bool, str | None, dict[str, str], dict[str, str], bool, tuple[
        str, ...], tuple[str, ...]]:
    """Checks parameter occurrence and builds sensitivity/progress/cardinality."""
    label = script.label
    param_bound = frozenset(p.name for p in step_def.params)
    is_const_reset = False
    progress_query: str | None = None
    sensitivity_queries: dict[str, str] = {}
    excluded = frozenset({post_state_var})
    for p_idx, param in enumerate(step_def.params):
        is_free = has_free_param_occurrence(
            step_def.body,
            param.name,
            nullary_ctors=script.declared_nullary_constructors,
            ctor_arities=script.constructor_arities,
            bound=param_bound,
            label=label,
            parent_cmd=step_def.raw_cmd,
            include_annotation_patterns=False,
        )
        if not is_free:
            if (p_idx == 0 and allow_constant_state_reset and
                    is_reset_eligible(step_def, script)):
                is_const_reset = True
                progress_query = build_constant_reset_progress_query(
                    script,
                    step_def,
                    call_args,
                    other_pre,
                    excluded_consts=excluded,
                    success_ctor=success_ctor,
                    label=label)
                continue
            if require_param_sensitivity:
                raise gate_error(
                    label, step_def.raw_cmd,
                    f"parameter {param.name!r} has no unshadowed free "
                    f"occurrence in {step_def.name!r}.",
                    f"Use parameter {param.name!r} inside {step_def.name!r} "
                    "or pass allow_constant_state_reset=True for a 1-arg reset."
                )
            continue
        if require_param_sensitivity:
            sensitivity_queries[param.name] = build_sensitivity_query(
                script,
                step_def,
                call_args,
                p_idx,
                other_pre,
                excluded_consts=excluded,
                label=label)
    if not is_const_reset and require_param_sensitivity:
        progress_query = build_progress_outcome_query(script,
                                                      step_def,
                                                      call_args,
                                                      other_pre,
                                                      excluded_consts=excluded,
                                                      success_ctor=success_ctor,
                                                      label=label)
    has_dom, dom_reasons = classify_domain_restrictions(script, other_pre,
                                                        step_def.params)
    card_params = find_constrained_cardinality_params(script, other_pre,
                                                      call_args, step_def)
    card_queries = {
        pname:
            build_cardinality_query(script,
                                    arg_name,
                                    other_pre,
                                    excluded_consts=excluded,
                                    label=label)
        for _, pname, arg_name in card_params
    }
    return (is_const_reset, progress_query, sensitivity_queries, card_queries,
            has_dom, dom_reasons, tuple(p for _, p, _ in card_params))


def validate_parsed_state_script(
    script: SmtParsedScript,
    *,
    step_fn: str,
    post_state_var: str,
    success_ctor: str | None = None,
    allow_constant_state_reset: bool = False,
    require_param_sensitivity: bool = True,
) -> tuple[SmtSyntaxVerdict, SmtEnvironmentDigest]:
    """Validates a parsed `state_transition_proof` SMT-LIB2 script."""
    step_def, ret_sort = _validate_step_and_post_var(script, step_fn,
                                                     post_state_var)
    root_idx, call_args, other_pre = _isolate_pre_assertions(
        script, step_def, post_state_var)
    _validate_post_invariant(script, step_def, post_state_var, success_ctor)
    (is_const_reset, progress_query, sensitivity_queries, card_queries, has_dom,
     dom_reasons, card_names) = _build_auxiliary_queries(
         script,
         step_def,
         post_state_var,
         call_args,
         other_pre,
         success_ctor=success_ctor,
         allow_constant_state_reset=allow_constant_state_reset,
         require_param_sensitivity=require_param_sensitivity,
     )
    digest, priv_helpers, shared_helpers = compute_environment_digest(
        script,
        step_fn=step_fn,
        post_state_var=post_state_var,
        root_assertion_indices=frozenset({root_idx}),
        root_call_args=call_args)
    verdict = SmtSyntaxVerdict(
        mode=MODE_STATE_TRANSITION,
        logic=script.logic or DEFAULT_AUXILIARY_LOGIC,
        step_fn=step_fn,
        old_step_fn=None,
        post_state_var=post_state_var,
        old_post_var=None,
        new_post_var=None,
        param_names=tuple(p.name for p in step_def.params),
        param_sorts=tuple(
            resolved_sort_str(p.sort, script) for p in step_def.params),
        return_sort=ret_sort,
        root_call_args=call_args,
        declared_nullary_constructors=script.declared_nullary_constructors,
        constructor_arities=script.constructor_arities,
        enum_datatype_names=script.enum_datatype_names,
        zero_arity_symbols=frozenset(script.zero_arity_decls.keys()),
        check_sat_count=2,
        is_constant_state_reset=is_const_reset,
        has_domain_restriction=has_dom,
        domain_restriction_reasons=dom_reasons,
        constrained_cardinality_params=card_names,
        sensitivity_queries=sensitivity_queries,
        cardinality_queries=card_queries,
        progress_query=progress_query,
        environment_digest=digest,
        private_helper_names=priv_helpers,
        shared_helper_names=shared_helpers,
    )
    return verdict, digest
