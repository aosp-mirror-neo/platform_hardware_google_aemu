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
"""Pure zero-I/O SMT-LIB2 syntax & structural soundness oracle.

Re-exports all AST, lexer, closure, digest, and query symbols alongside
`validate_smt_script`, `validate_differential_pair`,
`assert_shared_differential_smt_env`, and `validate_equivalence_script`.
"""

from __future__ import annotations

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
from lib.formal.smt_ast import extract_parsed_script
from lib.formal.smt_closure import (
    assert_closed_pure_define_funs,
    clone_rename_symbols,
    collect_free_symbols,
    extract_match_pattern_vars,
    has_free_param_occurrence,
    transitive_define_fun_deps,
)
from lib.formal.smt_digest import compute_environment_digest
from lib.formal.smt_equivalence import (
    MODE_EQUIVALENCE,
    validate_equivalence_script,
)
from lib.formal.smt_lexer import MAX_SEXPR_DEPTH, parse_smtlib2
from lib.formal.smt_normalize import (
    alpha_normalize_expr,
    inline_trivial_aliases,
)
from lib.formal.smt_queries import (
    CARDINALITY_COPY_COUNT,
    DEFAULT_AUXILIARY_LOGIC,
    build_cardinality_query,
    build_constant_reset_progress_query,
    build_progress_outcome_query,
    build_sensitivity_query,
)
from lib.formal.smt_sexpr import (
    SmtAtom,
    SmtExpr,
    SmtList,
    collect_named_annotation_labels,
    collect_raw_symbols,
    contains_named_annotation,
    expr_contains_symbol,
    format_smt_string,
    format_smt_symbol,
    is_simple_symbol,
    render_sexpr,
    sexpr_signature,
    strip_all_annotations,
    strip_named_annotations,
    symbol_name,
)
from lib.formal.smt_spine import (
    alpha_inlined_step,
    assert_shared_differential_smt_env,
    expanded_step_body,
)
from lib.formal.smt_state_validator import (
    MODE_STATE_TRANSITION,
    validate_parsed_state_script,
)
from lib.formal.smt_types import (
    ALLOWED_SMT_TOP_COMMANDS,
    SmtDatatypeCtor,
    SmtDefineFun,
    SmtDifferentialPair,
    SmtDifferentialPairVerdict,
    SmtEnvironmentDigest,
    SmtParam,
    SmtParsedScript,
    SmtSyntaxVerdict,
    SmtZeroArityDecl,
    gate_error,
    resolve_sort_alias,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

__all__ = (
    "ALLOWED_SMT_TOP_COMMANDS",
    "CARDINALITY_COPY_COUNT",
    "DEFAULT_AUXILIARY_LOGIC",
    "MAX_SEXPR_DEPTH",
    "MODE_EQUIVALENCE",
    "MODE_STATE_TRANSITION",
    "SmtAtom",
    "SmtDatatypeCtor",
    "SmtDefineFun",
    "SmtDifferentialPair",
    "SmtDifferentialPairVerdict",
    "SmtEnvironmentDigest",
    "SmtExpr",
    "SmtList",
    "SmtParam",
    "SmtParsedScript",
    "SmtSyntaxVerdict",
    "SmtZeroArityDecl",
    "alpha_normalize_expr",
    "assert_closed_pure_define_funs",
    "assert_shared_differential_smt_env",
    "build_cardinality_query",
    "build_constant_reset_progress_query",
    "build_progress_outcome_expr",
    "build_progress_outcome_query",
    "build_sensitivity_query",
    "check_precondition_anti_pinning",
    "classify_domain_restrictions",
    "clone_rename_symbols",
    "collect_free_symbols",
    "collect_named_annotation_labels",
    "collect_raw_symbols",
    "compute_environment_digest",
    "contains_named_annotation",
    "expr_contains_symbol",
    "extract_match_pattern_vars",
    "extract_parsed_script",
    "find_constrained_cardinality_params",
    "format_smt_string",
    "format_smt_symbol",
    "has_free_param_occurrence",
    "inline_trivial_aliases",
    "is_cardinality_check_eligible",
    "is_finite_small_sort",
    "is_simple_symbol",
    "parse_smtlib2",
    "render_sexpr",
    "resolve_sort_alias",
    "sexpr_signature",
    "strip_all_annotations",
    "strip_named_annotations",
    "symbol_name",
    "transitive_define_fun_deps",
    "validate_differential_pair",
    "validate_equivalence_script",
    "validate_smt_script",
    "validate_success_ctor",
)


def validate_smt_script(
    source: str,
    *,
    step_fn: str,
    post_state_var: str,
    success_ctor: str | None = None,
    allow_constant_state_reset: bool = False,
    require_param_sensitivity: bool = True,
    label: str = "<smt>",
) -> SmtSyntaxVerdict:
    """Validates a single 2-query `state_transition_proof` SMT-LIB2 script."""
    script = extract_parsed_script(source, label=label)
    verdict, _ = validate_parsed_state_script(
        script,
        step_fn=step_fn,
        post_state_var=post_state_var,
        success_ctor=success_ctor,
        allow_constant_state_reset=allow_constant_state_reset,
        require_param_sensitivity=require_param_sensitivity,
    )
    return verdict


def validate_differential_pair(
    pair: SmtDifferentialPair,) -> SmtDifferentialPairVerdict:
    """Validates a paired `Buggy.smt2` / `Fixed.smt2` differential model."""
    fixed_script = extract_parsed_script(pair.fixed_source,
                                         label=pair.fixed_label)
    buggy_script = extract_parsed_script(pair.buggy_source,
                                         label=pair.buggy_label)
    fixed_verdict, fixed_digest = validate_parsed_state_script(
        fixed_script,
        step_fn=pair.step_fn,
        post_state_var=pair.post_state_var,
        success_ctor=pair.success_ctor,
        allow_constant_state_reset=pair.allow_constant_state_reset,
        require_param_sensitivity=True,
    )
    buggy_verdict, buggy_digest = validate_parsed_state_script(
        buggy_script,
        step_fn=pair.step_fn,
        post_state_var=pair.post_state_var,
        success_ctor=pair.success_ctor,
        allow_constant_state_reset=False,
        require_param_sensitivity=False,
    )
    digest = assert_shared_differential_smt_env(
        buggy_digest,
        fixed_digest,
        buggy_label=pair.buggy_label,
        fixed_label=pair.fixed_label,
    )
    buggy_sens_query: str | None = None
    if fixed_verdict.is_constant_state_reset:
        buggy_step = buggy_script.define_funs[pair.step_fn]
        p0 = buggy_step.params[0].name
        expanded_bug = expanded_step_body(buggy_script, pair.step_fn)
        if not has_free_param_occurrence(
                expanded_bug,
                p0,
                nullary_ctors=buggy_script.declared_nullary_constructors,
                ctor_arities=buggy_script.constructor_arities,
                bound=frozenset(p.name for p in buggy_step.params),
                label=pair.buggy_label,
                parent_cmd=buggy_step.raw_cmd):
            raise gate_error(
                pair.buggy_label, buggy_step.raw_cmd,
                f"constant-state-reset proof requires parameter {p0!r} to "
                f"occur free and unshadowed in Buggy {pair.step_fn!r}.",
                "Ensure Buggy step_fn genuinely depends on its input state.")
        buggy_sens_query = build_sensitivity_query(buggy_script,
                                                   buggy_step,
                                                   buggy_verdict.root_call_args,
                                                   0, (),
                                                   excluded_consts=frozenset(
                                                       {pair.post_state_var}),
                                                   label=pair.buggy_label)
    if alpha_inlined_step(buggy_script, pair.step_fn) == alpha_inlined_step(
            fixed_script, pair.step_fn):
        raise gate_error(
            f"{pair.buggy_label} vs {pair.fixed_label}", None,
            f"Buggy and Fixed {pair.step_fn!r} are alpha-equivalent after "
            "helper/alias expansion; differential proof cannot separate them.",
            "Modify Fixed step_fn relative to Buggy so they differ in AST.")
    return SmtDifferentialPairVerdict(
        buggy=buggy_verdict,
        fixed=fixed_verdict,
        environment_digest=digest,
        is_constant_state_reset=fixed_verdict.is_constant_state_reset,
        has_domain_restriction=fixed_verdict.has_domain_restriction,
        buggy_sensitivity_query=buggy_sens_query,
    )
