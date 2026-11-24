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
"""Pure zero-I/O differential & equivalence pair contract validators."""

from __future__ import annotations

from collections.abc import Mapping, Set as AbstractSet
from typing import Final

from lib.formal.lean_syntax_alpha import (
    alpha_normalize_lean_expr,
    inline_trivial_aliases,
)
from lib.formal.lean_syntax_expr import unwrap_leading_fun
from lib.formal.lean_syntax_liveness import (
    count_unshadowed_free_occurrences,
    has_transitive_ref,
)
from lib.formal.lean_syntax_pinning import (
    build_nontrivial_outcome,
    evaluate_precondition_anti_pinning,
)
from lib.formal.lean_syntax_telescope import (
    check_zero_implicit_prefix_binders,
    extract_pi_domain_params,
    parse_theorem_telescope,
)
from lib.formal.lean_syntax_types import (
    AuxiliaryParameterSensitivityObligation,
    LeanDifferentialPair,
    LeanEquivalencePair,
    LeanParamInfo,
    LeanPrintDecl,
    LeanViolation,
    PreStateProgressOrSensitivityObligation,
)
from lib.formal.lean_syntax_witness import validate_prop_alias_body

__PURE_ZERO_IO__: Final[bool] = True


def _fn_params_and_body(
    decl: LeanPrintDecl,
    arity: int,
) -> tuple[tuple[str, ...], str]:
    tele = parse_theorem_telescope(decl.type_expr, name=decl.name)
    fnames, inner = unwrap_leading_fun(decl.value_expr, max_params=arity)
    exp = tele.explicit_binders
    names: list[str] = []
    for i in range(arity):
        if i < len(fnames):
            names.append(fnames[i])
        elif i < len(exp) and not exp[i].name.startswith("_param_"):
            names.append(exp[i].name)
        else:
            names.append(f"_param_{i}")
    return tuple(names), inner


def _types_match(
    a: tuple[LeanParamInfo, ...],
    b: tuple[LeanParamInfo, ...],
) -> bool:
    return len(a) == len(b) and all(
        x.type_expr == y.type_expr for x, y in zip(a, b))


def _first_type_mismatch(
    a: tuple[LeanParamInfo, ...],
    b: tuple[LeanParamInfo, ...],
) -> tuple[int, str, str] | None:
    for idx, (x, y) in enumerate(zip(a, b)):
        if x.type_expr != y.type_expr:
            return (idx, x.type_expr, y.type_expr)
    return None


def _describe_sig_mismatch(
    lhs_name: str,
    rhs_name: str,
    a: tuple[LeanParamInfo, ...],
    b: tuple[LeanParamInfo, ...],
    a_ret: str | None = None,
    b_ret: str | None = None,
) -> str:
    if len(a) != len(b):
        return (f"arity differs ({lhs_name}: {len(a)}, {rhs_name}: {len(b)})")
    mm = _first_type_mismatch(a, b)
    if mm is not None:
        return (f"param {mm[0]} type differs "
                f"({lhs_name}: {mm[1]!r} vs {rhs_name}: {mm[2]!r})")
    if a_ret is not None and b_ret is not None and a_ret != b_ret:
        return (f"return type differs "
                f"({lhs_name}: {a_ret!r} vs {rhs_name}: {b_ret!r})")
    return f"signatures differ between {lhs_name} and {rhs_name}"


def _check_domain_signature(
    pre_name: str,
    step_name: str,
    p_params: tuple[LeanParamInfo, ...],
    s_params: tuple[LeanParamInfo, ...],
    errs: list[LeanViolation],
) -> None:
    if len(p_params) != len(s_params):
        errs.append(
            LeanViolation(
                "SIGNATURE_ARITY_MISMATCH",
                f"Arity mismatch: {pre_name} ({len(p_params)}) vs "
                f"{step_name} ({len(s_params)}).",
                remediation=f"Align parameter count of {pre_name} and {step_name}."))
    elif not _types_match(p_params, s_params):
        detail = _describe_sig_mismatch(pre_name, step_name, p_params, s_params)
        errs.append(
            LeanViolation(
                "SIGNATURE_TYPE_MISMATCH",
                f"Parameter types differ between {pre_name} and {step_name}: {detail}.",
                remediation=f"Align domain parameter types of {pre_name} and {step_name}."))


def _check_implicit_free(
    decls: tuple[tuple[str, LeanPrintDecl], ...],
    errs: list[LeanViolation],
) -> None:
    for role, decl in decls:
        tele = parse_theorem_telescope(decl.type_expr, name=decl.name)
        errs.extend(
            check_zero_implicit_prefix_binders(tele, label=decl.name or role))


def _check_step_body_present(
    decl: LeanPrintDecl,
    role: str,
    errs: list[LeanViolation],
) -> None:
    if not decl.value_expr.strip():
        errs.append(
            LeanViolation(
                "EMPTY_STEP_BODY",
                f"Step declaration {decl.name or role} has an empty body.",
                token=decl.name or role,
                remediation="Provide a full definition body for each step."))


def _aux_obligation(
    index: int,
    param: LeanParamInfo,
    occ: int,
    *,
    is_het: bool,
    step_name: str,
    detail: str,
    errs: list[LeanViolation],
) -> AuxiliaryParameterSensitivityObligation:
    ok = occ > 0
    if not ok:
        errs.append(
            LeanViolation(
                "AUXILIARY_PARAM_UNUSED",
                f"Parameter {param.name} (index {index}) has zero live "
                f"unshadowed occurrences in {step_name}.",
                token=param.name,
                remediation="Avoid dead params, dead lets, or Function.const."))
    return AuxiliaryParameterSensitivityObligation(index, param.name,
                                                   param.type_expr, is_het, occ,
                                                   True, ok, detail)


def _eval_pre_state(
    p0: LeanParamInfo,
    fixed_name: str,
    buggy_name: str,
    fixed_occ: int,
    buggy_occ: int,
    ret_type: str,
    allow_reset: bool,
    errs: list[LeanViolation],
) -> tuple[PreStateProgressOrSensitivityObligation, bool]:
    if fixed_occ > 0:
        return PreStateProgressOrSensitivityObligation(
            p0.name, p0.type_expr, ret_type, True, False, True, buggy_occ > 0,
            False, "two_copy_sensitivity",
            "Pre-state parameter is live in fixed_step."), False
    if allow_reset and buggy_occ > 0:
        return PreStateProgressOrSensitivityObligation(
            p0.name, p0.type_expr, ret_type, True, True, False, True, True,
            "constant_state_reset",
            "Constant-target 1-arg reset tagged for Stage 2 audit."), True
    if not allow_reset:
        errs.append(
            LeanViolation(
                "CONSTANT_STATE_RESET_DISALLOWED",
                f"Parameter {p0.name} is unused in {fixed_name} and resets "
                "are disallowed.",
                token=p0.name,
                remediation=f"Reference {p0.name} inside {fixed_name} or allow constant resets."))
        return PreStateProgressOrSensitivityObligation(
            p0.name, p0.type_expr, ret_type, True, False, False, buggy_occ > 0,
            True, "two_copy_sensitivity", "Constant reset disallowed."), False
    errs.append(
        LeanViolation(
            "RESET_BUGGY_MISSING_PARAM0",
            f"Pre-state parameter {p0.name} is unused in both {fixed_name} "
            f"and {buggy_name}.",
            token=p0.name,
            remediation="Ensure buggy_step reads pre-state on resets."))
    return PreStateProgressOrSensitivityObligation(
        p0.name, p0.type_expr, ret_type, True, False, False, False, True,
        "constant_state_reset", "Pre-state unused in both steps."), False


def _call_template(step_name: str, arity: int) -> str:
    args = " ".join(f"w_{i + 1}" for i in range(max(1, arity)))
    return f"{step_name} {args}"


def validate_differential_pair(
    *,
    precond_decl: LeanPrintDecl,
    postcond_decl: LeanPrintDecl,
    buggy_step_decl: LeanPrintDecl,
    fixed_step_decl: LeanPrintDecl,
    theorem_name: str,
    witness_name: str,
    counterexample_name: str,
    known_enums: AbstractSet[str] = frozenset(),
    helper_defs: Mapping[str, tuple[tuple[str, ...], str]] | None = None,
    allow_constant_state_reset: bool = True,
) -> LeanDifferentialPair:
    """Validates a shared-`(P, R)` `state_transition_proof` contract."""
    errs: list[LeanViolation] = []
    helpers = helper_defs or {}
    _check_implicit_free(
        (("precondition", precond_decl), ("postcondition", postcond_decl),
         ("buggy_step", buggy_step_decl), ("fixed_step", fixed_step_decl)),
        errs)
    _check_step_body_present(buggy_step_decl, "buggy_step", errs)
    _check_step_body_present(fixed_step_decl, "fixed_step", errs)

    p_params, p_ret = extract_pi_domain_params(precond_decl.type_expr,
                                               known_enums=known_enums)
    f_params, f_ret = extract_pi_domain_params(fixed_step_decl.type_expr,
                                               known_enums=known_enums)
    b_params, b_ret = extract_pi_domain_params(buggy_step_decl.type_expr,
                                               known_enums=known_enums)
    r_params, r_ret = extract_pi_domain_params(postcond_decl.type_expr,
                                               known_enums=known_enums)

    if p_ret != "Prop":
        errs.append(
            LeanViolation("PRECOND_NOT_PROP",
                          f"{precond_decl.name} must return Prop; got {p_ret}.",
                          token=precond_decl.name,
                          remediation="Change precondition return type to Prop."))
    if r_ret != "Prop":
        errs.append(
            LeanViolation(
                "POSTCOND_NOT_PROP",
                f"{postcond_decl.name} must return Prop; got {r_ret}.",
                token=postcond_decl.name,
                remediation="Change postcondition return type to Prop."))
    errs.extend(validate_prop_alias_body(precond_decl, allow_trivial_true=True))
    errs.extend(
        validate_prop_alias_body(postcond_decl, allow_trivial_true=False))

    if not f_params or not p_params:
        errs.append(
            LeanViolation("ZERO_DOMAIN_ARITY",
                          "Domain parameter arity must be >= 1.",
                          remediation="Add at least one explicit state parameter."))
    _check_domain_signature(precond_decl.name, fixed_step_decl.name, p_params,
                            f_params, errs)
    if b_ret != f_ret or not _types_match(b_params, f_params):
        detail = _describe_sig_mismatch(buggy_step_decl.name,
                                        fixed_step_decl.name, b_params,
                                        f_params, b_ret, f_ret)
        errs.append(
            LeanViolation(
                "BUGGY_FIXED_SIGNATURE_MISMATCH",
                f"Step signatures differ between {buggy_step_decl.name} and "
                f"{fixed_step_decl.name}: {detail}.",
                remediation="Match parameter and return types of buggy and fixed steps."))
    if (len(r_params) != len(f_params) + 1 or
        (r_params and r_params[-1].type_expr != f_ret) or
            not _types_match(r_params[:-1], f_params)):
        errs.append(
            LeanViolation(
                "POSTCOND_SIGNATURE_MISMATCH",
                f"Postcondition {postcond_decl.name} must match domain + "
                f"{f_ret} (got {len(r_params)} params vs expected {len(f_params) + 1}).",
                token=postcond_decl.name,
                remediation="Use domain parameter types followed by the step return type."))

    p0_type = f_params[0].type_expr if f_params else ""
    outcome = build_nontrivial_outcome(f_ret,
                                       p0_type,
                                       call_expr=_call_template(
                                           fixed_step_decl.name, len(f_params)),
                                       state_var_expr="w_1",
                                       arity=len(f_params))
    f_names, f_body = _fn_params_and_body(fixed_step_decl, len(f_params))
    b_names, b_body = _fn_params_and_body(buggy_step_decl, len(b_params))
    if f_body and b_body and len(f_params) == len(b_params):
        fi = alpha_normalize_lean_expr(inline_trivial_aliases(f_body, helpers),
                                       f_names)
        bi = alpha_normalize_lean_expr(inline_trivial_aliases(b_body, helpers),
                                       b_names)
        if fi == bi:
            errs.append(
                LeanViolation(
                    "IDENTICAL_BUGGY_FIXED_STEPS",
                    f"{buggy_step_decl.name} and {fixed_step_decl.name} are "
                    "alpha-equivalent.",
                    remediation="Supply genuinely distinct buggy and fixed step bodies."))

    anti_pin, fidelity = evaluate_precondition_anti_pinning(
        precond_decl.value_expr, p_params or f_params, known_enums=known_enums)
    errs.extend(anti_pin.violations)

    is_hom = bool(f_ret and p0_type and f_ret == p0_type)
    is_reset = False
    pre_ob: PreStateProgressOrSensitivityObligation | None = None
    aux_obs: list[AuxiliaryParameterSensitivityObligation] = []
    if f_params:
        occ0 = count_unshadowed_free_occurrences(f_body, f_names[0])
        b_occ0 = (count_unshadowed_free_occurrences(b_body, b_names[0])
                  if b_names else 0)
        if is_hom and len(f_params) == 1:
            pre_ob, is_reset = _eval_pre_state(f_params[0],
                                               fixed_step_decl.name,
                                               buggy_step_decl.name, occ0,
                                               b_occ0, f_ret,
                                               allow_constant_state_reset, errs)
        else:
            aux_obs.append(
                _aux_obligation(0,
                                f_params[0],
                                occ0,
                                is_het=not is_hom,
                                step_name=fixed_step_decl.name,
                                detail="Heterogeneous/multi-arg param 0.",
                                errs=errs))
        for i in range(1, len(f_params)):
            occ = count_unshadowed_free_occurrences(f_body, f_names[i])
            aux_obs.append(
                _aux_obligation(i,
                                f_params[i],
                                occ,
                                is_het=not is_hom,
                                step_name=fixed_step_decl.name,
                                detail="Auxiliary parameter sensitivity.",
                                errs=errs))

    return LeanDifferentialPair(precond_decl.name, postcond_decl.name,
                                buggy_step_decl.name, fixed_step_decl.name,
                                theorem_name, witness_name, counterexample_name,
                                len(f_params), f_params, f_ret, outcome, pre_ob,
                                tuple(aux_obs), is_reset, fidelity, tuple(errs))


def validate_equivalence_pair(
    *,
    precond_decl: LeanPrintDecl,
    old_step_decl: LeanPrintDecl,
    new_step_decl: LeanPrintDecl,
    theorem_name: str,
    witness_name: str,
    known_enums: AbstractSet[str] = frozenset(),
    helper_defs: Mapping[str, tuple[tuple[str, ...], str]] | None = None,
) -> LeanEquivalencePair:
    """Validates an `EquivalenceSoundnessContract` `LeanEquivalencePair`."""
    errs: list[LeanViolation] = []
    helpers = dict(helper_defs or {})
    _check_implicit_free(
        (("precondition", precond_decl), ("old_step", old_step_decl),
         ("new_step", new_step_decl)), errs)
    _check_step_body_present(old_step_decl, "old_step", errs)
    _check_step_body_present(new_step_decl, "new_step", errs)

    p_params, p_ret = extract_pi_domain_params(precond_decl.type_expr,
                                               known_enums=known_enums)
    o_params, o_ret = extract_pi_domain_params(old_step_decl.type_expr,
                                               known_enums=known_enums)
    n_params, n_ret = extract_pi_domain_params(new_step_decl.type_expr,
                                               known_enums=known_enums)

    if p_ret != "Prop":
        errs.append(
            LeanViolation("PRECOND_NOT_PROP",
                          f"{precond_decl.name} must return Prop; got {p_ret}.",
                          token=precond_decl.name,
                          remediation="Change precondition return type to Prop."))
    errs.extend(validate_prop_alias_body(precond_decl, allow_trivial_true=True))
    if not n_params or not p_params:
        errs.append(
            LeanViolation("ZERO_DOMAIN_ARITY",
                          "Equivalence steps must have arity >= 1.",
                          remediation="Add at least one explicit state parameter."))
    if o_ret != n_ret or not _types_match(o_params, n_params):
        detail = _describe_sig_mismatch(old_step_decl.name,
                                        new_step_decl.name, o_params, n_params,
                                        o_ret, n_ret)
        errs.append(
            LeanViolation(
                "EQUIV_SIGNATURE_MISMATCH",
                f"Step signatures differ between {old_step_decl.name} and "
                f"{new_step_decl.name}: {detail}.",
                remediation="Match parameter and return types of old and new steps."))
    _check_domain_signature(precond_decl.name, new_step_decl.name, p_params,
                            n_params, errs)

    o_names, o_body = _fn_params_and_body(old_step_decl, len(o_params))
    n_names, n_body = _fn_params_and_body(new_step_decl, len(n_params))
    mutual_ok = not (has_transitive_ref(o_body, old_step_decl.name,
                                        new_step_decl.name, helpers) or
                     has_transitive_ref(n_body, new_step_decl.name,
                                        old_step_decl.name, helpers))
    if not mutual_ok:
        errs.append(
            LeanViolation(
                "EQUIV_MUTUAL_REFERENCE",
                f"{old_step_decl.name} and {new_step_decl.name} must not "
                "reference each other transitively.",
                remediation="Define old and new step functions independently."))

    o_norm = alpha_normalize_lean_expr(inline_trivial_aliases(o_body, helpers),
                                       o_names)
    n_norm = alpha_normalize_lean_expr(inline_trivial_aliases(n_body, helpers),
                                       n_names)
    ast_ineq = bool(o_norm and n_norm and o_norm != n_norm)
    if not ast_ineq:
        errs.append(
            LeanViolation(
                "EQUIV_ALPHA_IDENTICAL",
                f"{old_step_decl.name} and {new_step_decl.name} normalize to "
                "identical ASTs after alias inlining.",
                remediation="Supply genuinely distinct before/after bodies."))

    anti_pin, fidelity = evaluate_precondition_anti_pinning(
        precond_decl.value_expr, p_params or n_params, known_enums=known_enums)
    errs.extend(anti_pin.violations)

    p0_type = n_params[0].type_expr if n_params else ""
    outcome = build_nontrivial_outcome(n_ret,
                                       p0_type,
                                       call_expr=_call_template(
                                           new_step_decl.name, len(n_params)),
                                       state_var_expr="w_1",
                                       arity=len(n_params))
    is_het = bool(n_ret and p0_type and n_ret != p0_type)
    aux_obs = tuple(
        _aux_obligation(i,
                        param,
                        count_unshadowed_free_occurrences(n_body, n_names[i]),
                        is_het=is_het,
                        step_name=new_step_decl.name,
                        detail="Equivalence new_step sensitivity.",
                        errs=errs) for i, param in enumerate(n_params))

    return LeanEquivalencePair(precond_decl.name, old_step_decl.name,
                               new_step_decl.name, theorem_name, witness_name,
                               len(n_params), n_params, n_ret, outcome,
                               mutual_ok, ast_ineq, o_norm, n_norm, aux_obs,
                               fidelity, tuple(errs))
