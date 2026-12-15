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
"""Pure zero-I/O generator for separate `_OracleHarness.lean` modules."""

from __future__ import annotations

from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_harness_emit import (
    WitnessItem,
    append_queries,
    binder_clause,
    binder_names,
    emit_bv_normalize,
    emit_cardinality,
    emit_open_namespaces,
    emit_sensitivity,
    emit_witness_bridge,
    eta_step,
    has_bv_tactic,
    header_lines,
    require_exclusive_bridge,
    root_qual,
    tactic_str,
    validate_pair_arity,
)
from lib.formal.lean_harness_validate import (
    check_required_witness_coverage,
    format_args,
    validate_lean_ground_term,
    validate_lean_identifier,
    wrap_arg,
)
from lib.formal.lean_runner_requests import (
    LeanDifferentialRequest,
    LeanEquivalenceRequest,
    LeanStandaloneRequest,
)
from lib.formal.lean_runner_types import (
    DEFAULT_MAX_HEARTBEATS,
    KERNEL_BRIDGE_NAMESPACE,
    LeanHarnessSpec,
    ORACLE_HARNESS_MODULE,
    SensitivityTactic,
)
from lib.formal.lean_syntax_oracle import LeanProofMode, LeanSyntaxVerdict

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


def build_differential_harness(
    request: LeanDifferentialRequest,
    preflight: LeanSyntaxVerdict,
    *,
    max_heartbeats: int = DEFAULT_MAX_HEARTBEATS,
    require_sensitivity_witnesses: bool = True,
    require_cardinality_witnesses: bool = True,
) -> LeanHarnessSpec:
    """Generates `_OracleHarness.lean` for a shared-`(P, R)` diff spec."""
    pre = validate_lean_identifier(request.precond_name,
                                   field_label="precond_name")
    post = validate_lean_identifier(request.postcond_name,
                                    field_label="postcond_name")
    buggy = validate_lean_identifier(request.buggy_step_name,
                                     field_label="buggy_step_name")
    fixed = validate_lean_identifier(request.fixed_step_name,
                                     field_label="fixed_step_name")
    thm = validate_lean_identifier(request.theorem_name,
                                   field_label="theorem_name")
    wit = validate_lean_identifier(request.witness_name,
                                   field_label="witness_name")
    ce = validate_lean_identifier(request.counterexample_name,
                                  field_label="counterexample_name")
    extras = tuple(
        validate_lean_identifier(e, field_label="extra_print_names")
        for e in request.extra_print_names)
    params, arity, ret_t, p0_t = validate_pair_arity(preflight,
                                                     mode_label="differential")
    require_exclusive_bridge(request.witness_args,
                             request.witness_is_existential,
                             mode_label="Differential",
                             args_field="witness_args",
                             flag_field="witness_is_existential",
                             arity=arity)
    require_exclusive_bridge(request.counterexample_args,
                             request.counterexample_is_existential,
                             mode_label="Differential",
                             args_field="counterexample_args",
                             flag_field="counterexample_is_existential",
                             arity=arity)
    fb = request.witness_args[0] if len(request.witness_args) == 1 else None
    eff_reset = check_required_witness_coverage(
        preflight,
        request.sensitivity_witnesses,
        request.cardinality_witnesses,
        reset_witness=request.reset_witness,
        fallback_reset_arg=fb,
        require_sensitivity=require_sensitivity_witnesses,
        require_cardinality=require_cardinality_witnesses)
    bv_pool: list[WitnessItem] = [
        *request.sensitivity_witnesses,
        *request.cardinality_witnesses,
    ]
    if eff_reset is not None:
        bv_pool.append(eff_reset)
    needs_bv = has_bv_tactic(bv_pool)
    lines = header_lines(max_heartbeats, uses_bv_decide=needs_bv)
    if request.helper_bv_normalize_names and needs_bv:
        emit_bv_normalize(request.helper_bv_normalize_names, lines)
    lines.append(f"namespace {KERNEL_BRIDGE_NAMESPACE}")
    emit_open_namespaces((pre, post, buggy, fixed, thm, wit, ce), lines)
    pre_r, post_r = root_qual(pre), root_qual(post)
    buggy_r, fixed_r = root_qual(buggy), root_qual(fixed)
    thm_r, wit_r, ce_r = root_qual(thm), root_qual(wit), root_qual(ce)
    b_cl, _ = binder_clause(params, "_x")
    x_vs = binder_names(arity, "_x")
    x_j = " ".join(x_vs)
    eta_f = eta_step(fixed_r, params, ret_t, x_vs)
    eta_b = eta_step(buggy_r, params, ret_t, x_vs)
    lines.append(f"theorem _diff_bridge : ∀ {b_cl}, {pre_r} {x_j} → "
                 f"{post_r} {x_j} {eta_f} := {thm_r}")
    wa_str = (format_args(request.witness_args, field_label="witness_args")
              if request.witness_args else "")
    w_bridge = emit_witness_bridge(
        lines,
        pre_ref=pre_r,
        step_ref=fixed_r,
        wit_ref=wit_r,
        witness_args=request.witness_args,
        b_cl=b_cl,
        x_vs=x_vs,
        ret_t=ret_t,
        p0_t=p0_t,
        arity=arity,
        ground_tail=f"({post_r} {wa_str} ({fixed_r} {wa_str}))",
        exist_tail=f"({post_r} {x_j} {eta_f})")
    if request.counterexample_args:
        ca = format_args(request.counterexample_args,
                         field_label="counterexample_args")
        lines.append(f"theorem _counterexample_bridge : ({pre_r} {ca}) ∧ "
                     f"¬ ({post_r} {ca} ({buggy_r} {ca})) := {ce_r}")
    else:
        lines.append(f"theorem _counterexample_bridge : ∃ {b_cl}, "
                     f"({pre_r} {x_j}) ∧ ¬ ({post_r} {x_j} {eta_b}) := {ce_r}")
    bridges = (
        f"{KERNEL_BRIDGE_NAMESPACE}._diff_bridge",
        w_bridge,
        f"{KERNEL_BRIDGE_NAMESPACE}._counterexample_bridge",
    )
    sens, s_bv = emit_sensitivity(pre_r, fixed_r, ret_t, p0_t, arity,
                                  request.sensitivity_witnesses, lines)
    resets: list[str] = []
    r_bv = False
    if eff_reset is not None:
        rv = wrap_arg(
            validate_lean_ground_term(eff_reset.state_value,
                                      field_label="reset_witness"))
        lines.append(f"theorem _reset_progress_param_0 : ({pre_r} {rv}) ∧ "
                     f"(({fixed_r} {rv}) ≠ {rv}) := by "
                     f"{tactic_str(eff_reset.tactic)}")
        resets.append(f"{KERNEL_BRIDGE_NAMESPACE}._reset_progress_param_0")
        r_bv = eff_reset.tactic == SensitivityTactic.BV_DECIDE
    cards, c_bv = emit_cardinality(pre_r, arity, request.cardinality_witnesses,
                                   lines)
    lines.append(f"end {KERNEL_BRIDGE_NAMESPACE}")
    up, ua = append_queries(
        lines, [pre, post, buggy, fixed, thm, wit, ce, *extras, *bridges],
        [thm, wit, ce, *bridges, *sens, *resets, *cards])
    return LeanHarnessSpec(ORACLE_HARNESS_MODULE,
                           LeanProofMode.STATE_TRANSITION.value,
                           "\n".join(lines), up, ua, bridges, sens, cards,
                           tuple(resets), bool(s_bv or r_bv or c_bv))


def build_equivalence_harness(
    request: LeanEquivalenceRequest,
    preflight: LeanSyntaxVerdict,
    *,
    max_heartbeats: int = DEFAULT_MAX_HEARTBEATS,
    require_sensitivity_witnesses: bool = True,
    require_cardinality_witnesses: bool = True,
) -> LeanHarnessSpec:
    """Generates `_OracleHarness.lean` for an `equivalence_proof` spec."""
    pre = validate_lean_identifier(request.precond_name,
                                   field_label="precond_name")
    old_s = validate_lean_identifier(request.old_step_name,
                                     field_label="old_step_name")
    new_s = validate_lean_identifier(request.new_step_name,
                                     field_label="new_step_name")
    thm = validate_lean_identifier(request.theorem_name,
                                   field_label="theorem_name")
    wit = validate_lean_identifier(request.witness_name,
                                   field_label="witness_name")
    extras = tuple(
        validate_lean_identifier(e, field_label="extra_print_names")
        for e in request.extra_print_names)
    params, arity, ret_t, p0_t = validate_pair_arity(preflight,
                                                     mode_label="equivalence")
    require_exclusive_bridge(request.witness_args,
                             request.witness_is_existential,
                             mode_label="Equivalence",
                             args_field="witness_args",
                             flag_field="witness_is_existential",
                             arity=arity)
    check_required_witness_coverage(
        preflight,
        request.sensitivity_witnesses,
        request.cardinality_witnesses,
        reset_witness=None,
        fallback_reset_arg=None,
        require_sensitivity=require_sensitivity_witnesses,
        require_cardinality=require_cardinality_witnesses)
    needs_bv = has_bv_tactic(
        (*request.sensitivity_witnesses, *request.cardinality_witnesses))
    lines = header_lines(max_heartbeats, uses_bv_decide=needs_bv)
    if request.helper_bv_normalize_names and needs_bv:
        emit_bv_normalize(request.helper_bv_normalize_names, lines)
    lines.append(f"namespace {KERNEL_BRIDGE_NAMESPACE}")
    emit_open_namespaces((pre, old_s, new_s, thm, wit), lines)
    pre_r, old_r, new_r = root_qual(pre), root_qual(old_s), root_qual(new_s)
    thm_r, wit_r = root_qual(thm), root_qual(wit)
    b_cl, _ = binder_clause(params, "_x")
    x_vs = binder_names(arity, "_x")
    x_j = " ".join(x_vs)
    eta_o = eta_step(old_r, params, ret_t, x_vs)
    eta_n = eta_step(new_r, params, ret_t, x_vs)
    lines.append(f"theorem _equiv_bridge : ∀ {b_cl}, {pre_r} {x_j} → "
                 f"{eta_o} = {eta_n} := {thm_r}")
    wa_str = (format_args(request.witness_args, field_label="witness_args")
              if request.witness_args else "")
    w_bridge = emit_witness_bridge(
        lines,
        pre_ref=pre_r,
        step_ref=new_r,
        wit_ref=wit_r,
        witness_args=request.witness_args,
        b_cl=b_cl,
        x_vs=x_vs,
        ret_t=ret_t,
        p0_t=p0_t,
        arity=arity,
        ground_tail=f"(({old_r} {wa_str}) = ({new_r} {wa_str}))",
        exist_tail=f"({eta_o} = {eta_n})")
    bridges = (f"{KERNEL_BRIDGE_NAMESPACE}._equiv_bridge", w_bridge)
    sens, s_bv = emit_sensitivity(pre_r, new_r, ret_t, p0_t, arity,
                                  request.sensitivity_witnesses, lines)
    cards, c_bv = emit_cardinality(pre_r, arity, request.cardinality_witnesses,
                                   lines)
    lines.append(f"end {KERNEL_BRIDGE_NAMESPACE}")
    up, ua = append_queries(lines,
                            [pre, old_s, new_s, thm, wit, *extras, *bridges],
                            [thm, wit, *bridges, *sens, *cards])
    return LeanHarnessSpec(ORACLE_HARNESS_MODULE,
                           LeanProofMode.EQUIVALENCE.value, "\n".join(lines),
                           up, ua, bridges, sens, cards, (), bool(s_bv or c_bv))


def build_standalone_harness(
    request: LeanStandaloneRequest,
    *,
    max_heartbeats: int = DEFAULT_MAX_HEARTBEATS,
) -> LeanHarnessSpec:
    """Generates `_OracleHarness.lean` for standalone `#print`/`axioms`."""
    names = [
        validate_lean_identifier(t, field_label="target_names")
        for t in request.target_names
    ]
    if request.theorem_name is not None:
        names.append(
            validate_lean_identifier(request.theorem_name,
                                     field_label="theorem_name"))
    if request.witness_name is not None:
        names.append(
            validate_lean_identifier(request.witness_name,
                                     field_label="witness_name"))
    if not names:
        raise FormalGateError(
            "Standalone Lean verification requires at least one target "
            "declaration name.",
            remediation="Pass `target_names=(...)` or `theorem_name=...`.",
            details={"mode": LeanProofMode.STANDALONE.value})
    lines = header_lines(max_heartbeats)
    up, ua = append_queries(lines, names, names)
    return LeanHarnessSpec(ORACLE_HARNESS_MODULE,
                           LeanProofMode.STANDALONE.value, "\n".join(lines), up,
                           ua)
