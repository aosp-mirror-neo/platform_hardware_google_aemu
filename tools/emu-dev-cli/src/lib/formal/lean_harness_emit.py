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
"""Pure zero-I/O emission helpers shared by `lean_harness_gen`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Final, TypeAlias

from core.errors import FormalGateError
from lib.formal.lean_harness_validate import (
    format_app,
    format_args,
    validate_lean_ground_term,
    validate_lean_identifier,
    wrap_arg,
)
from lib.formal.lean_runner_args import validate_positive_int
from lib.formal.lean_runner_requests import (
    LeanCardinalityWitness,
    LeanResetWitness,
    LeanSensitivityWitness,
)
from lib.formal.lean_runner_types import (
    KERNEL_BRIDGE_NAMESPACE,
    ORACLE_HARNESS_MODULE,
    SPEC_CANDIDATE_MODULE,
    SensitivityTactic,
)
from lib.formal.lean_syntax_oracle import (
    LeanParamInfo,
    LeanSyntaxVerdict,
    build_nontrivial_outcome,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

WitnessItem: TypeAlias = (LeanSensitivityWitness | LeanCardinalityWitness |
                          LeanResetWitness)
_SKIP_OPEN_ROOTS: Final[frozenset[str]] = frozenset({
    SPEC_CANDIDATE_MODULE,
    ORACLE_HARNESS_MODULE,
    KERNEL_BRIDGE_NAMESPACE,
    "_root_",
})


def root_qual(name: str) -> str:
    """Returns a `_root_.`-anchored Lean identifier immune to shadowing."""
    return name if name.startswith("_root_.") else f"_root_.{name}"


def header_lines(
    max_heartbeats: int,
    *,
    uses_bv_decide: bool = False,
) -> list[str]:
    """Builds the `_OracleHarness.lean` import and `set_option` prelude."""
    hb = validate_positive_int(max_heartbeats, name="max_heartbeats")
    lines = [
        "-- Auto-generated read-only oracle harness; do not edit.",
        f"import {SPEC_CANDIDATE_MODULE}",
    ]
    if uses_bv_decide:
        lines.append("import Std.Tactic.BVDecide")
    lines.extend((
        "set_option pp.explicit true",
        "set_option pp.sanitizeNames false",
        "set_option autoImplicit false",
        "set_option relaxedAutoImplicit false",
        f"set_option maxHeartbeats {hb}",
        "",
    ))
    return lines


def binder_names(count: int, prefix: str = "_x") -> tuple[str, ...]:
    """Generates alpha-renamed binder names `({prefix}_0, ...)`."""
    return tuple(f"{prefix}_{i}" for i in range(count))


def rename_type_refs(expr: str, subst: Mapping[str, str]) -> str:
    """Alpha-renames word-bounded references to earlier dependent binders."""
    if not expr or not subst:
        return expr
    keys = "|".join(re.escape(k) for k in sorted(subst, key=len, reverse=True))
    pat = re.compile(rf"(?<![A-Za-z0-9_'.])({keys})(?![A-Za-z0-9_'])")
    return pat.sub(lambda m: subst[m.group(1)], expr)


def binder_clause(
    params: Sequence[LeanParamInfo],
    prefix: str = "_x",
) -> tuple[str, dict[str, str]]:
    """Builds `(_x_0 : T0) (_x_1 : T1[_x_0]) ...` preserving dependent refs."""
    subst: dict[str, str] = {}
    parts: list[str] = []
    for i, param in enumerate(params):
        bname = f"{prefix}_{i}"
        ty = rename_type_refs(param.type_expr, subst)
        parts.append(f"({bname} : {ty})")
        if param.name and param.name != "_":
            subst[param.name] = bname
    return " ".join(parts), subst


def eta_step(step_ref: str, params: Sequence[LeanParamInfo], ret_type: str,
             arg_vars: Sequence[str]) -> str:
    """Builds an eta-expanded lambda around `step_ref` guarding arity/types."""
    eta_b, subst = binder_clause(params, "_e")
    eta_v = " ".join(binder_names(len(params), "_e"))
    ren_ret = rename_type_refs(ret_type, subst) if ret_type else ""
    inner = (f"({step_ref} {eta_v} : {ren_ret})"
             if ren_ret else f"({step_ref} {eta_v})")
    return f"((fun {eta_b} => {inner}) {' '.join(arg_vars)})"


def outcome_conjunct(step_ref: str, args: Sequence[str], ret_type: str,
                     p0_type: str, label: str,
                     include_true: bool) -> str | None:
    """Renders `NonTrivialOutcome` conjunct for `step_ref` and `args`."""
    call_expr = format_app(step_ref, args, field_label=label)
    p0_arg = wrap_arg(validate_lean_ground_term(args[0], field_label=label))
    spec = build_nontrivial_outcome(ret_type,
                                    p0_type,
                                    call_expr=call_expr,
                                    state_var_expr=p0_arg,
                                    arity=len(args))
    if spec.expression_template == "True" and not include_true:
        return None
    return f"({spec.expression_template})"


def tactic_str(tactic: SensitivityTactic) -> str:
    """Returns the Lean tactic name (`decide` or `bv_decide`)."""
    return "bv_decide" if tactic == SensitivityTactic.BV_DECIDE else "decide"


def has_bv_tactic(items: Sequence[WitnessItem]) -> bool:
    """Returns True when any witness requires the `bv_decide` tactic."""
    return any(w.tactic == SensitivityTactic.BV_DECIDE for w in items)


def emit_bv_normalize(names: Sequence[str], lines: list[str]) -> None:
    """Emits scoped `attribute [local bv_normalize]` hints for helper defs."""
    seen: set[str] = set()
    for raw in names:
        nm = validate_lean_identifier(raw,
                                      field_label="helper_bv_normalize_names")
        if nm not in seen:
            seen.add(nm)
            lines.append(f"attribute [local bv_normalize] {root_qual(nm)}")


def emit_open_namespaces(names: Sequence[str], lines: list[str]) -> None:
    """Opens enclosing candidate namespaces inside `_KernelBridgeOracle`."""
    seen: list[str] = []
    for raw in names:
        clean = raw[7:] if raw.startswith("_root_.") else raw
        if "." not in clean:
            continue
        ns = clean.rsplit(".", 1)[0]
        head = ns.split(".", 1)[0]
        if head in _SKIP_OPEN_ROOTS or ns in seen:
            continue
        seen.append(ns)
        lines.append(f"open _root_.{ns}")


def require_exclusive_bridge(
    args: tuple[str, ...],
    is_existential: bool,
    *,
    mode_label: str,
    args_field: str,
    flag_field: str,
    arity: int,
) -> None:
    """Fails closed unless exactly one of `<args>` or `<flag>=True` is set."""
    if bool(args) == bool(is_existential):
        raise FormalGateError(
            f"{mode_label} request must set exactly one of `{args_field}` "
            f"or `{flag_field}=True`.",
            remediation=f"Provide {arity} ground `{args_field}` matching "
            f"domain arity or set `{flag_field}=True`.",
            details={
                "mode": mode_label,
                "args_field": args_field,
                "flag_field": flag_field,
                "arity": arity,
            })
    if args and len(args) != arity:
        raise FormalGateError(
            f"{args_field} has {len(args)} arg(s), expected {arity}.",
            remediation=f"Supply {arity} ground term(s) in `{args_field}`.",
            details={
                "field": args_field,
                "actual_arity": len(args),
                "expected_arity": arity,
            })


def validate_pair_arity(
    preflight: LeanSyntaxVerdict,
    *,
    mode_label: str,
) -> tuple[tuple[LeanParamInfo, ...], int, str, str]:
    """Validates non-zero domain arity and returns `(params, n, ret, p0)`."""
    params = preflight.domain_params
    arity = len(params)
    if arity < 1:
        raise FormalGateError(
            f"Cannot synthesize {mode_label} harness with domain arity 0.",
            remediation="Declare at least one explicit parameter on P/step.",
            details={
                "mode": mode_label,
                "domain_arity": arity
            })
    return params, arity, preflight.return_type, params[0].type_expr


def emit_witness_bridge(
    lines: list[str],
    *,
    pre_ref: str,
    step_ref: str,
    wit_ref: str,
    witness_args: tuple[str, ...],
    b_cl: str,
    x_vs: Sequence[str],
    ret_t: str,
    p0_t: str,
    arity: int,
    ground_tail: str,
    exist_tail: str,
) -> str:
    """Emits ground or existential `_witness_bridge` theorem."""
    if witness_args:
        wa = format_args(witness_args, field_label="witness_args")
        oc = outcome_conjunct(step_ref, witness_args, ret_t, p0_t,
                              "witness_args", True)
        lines.append(f"theorem _witness_bridge : ({pre_ref} {wa}) ∧ {oc} ∧ "
                     f"{ground_tail} := {wit_ref}")
    else:
        x_j = " ".join(x_vs)
        oe = build_nontrivial_outcome(ret_t,
                                      p0_t,
                                      call_expr=f"{step_ref} {x_j}",
                                      state_var_expr=x_vs[0],
                                      arity=arity).expression_template
        lines.append(f"theorem _witness_bridge : ∃ {b_cl}, "
                     f"({pre_ref} {x_j}) ∧ ({oe}) ∧ "
                     f"{exist_tail} := {wit_ref}")
    return f"{KERNEL_BRIDGE_NAMESPACE}._witness_bridge"


def emit_sensitivity(
    pre_ref: str,
    step_ref: str,
    ret_type: str,
    p0_type: str,
    arity: int,
    witnesses: Sequence[LeanSensitivityWitness],
    lines: list[str],
) -> tuple[tuple[str, ...], bool]:
    """Emits two-copy ground parameter sensitivity theorems."""
    thms: list[str] = []
    uses_bv = False
    for wit in witnesses:
        if len(wit.args_a) != arity:
            raise FormalGateError(
                f"Sensitivity witness for param {wit.param_index} has arity "
                f"{len(wit.args_a)}, expected {arity}.",
                remediation=f"Supply {arity}-element argument tuples.",
                details={
                    "param_index": wit.param_index,
                    "expected": arity
                })
        uses_bv = uses_bv or (wit.tactic == SensitivityTactic.BV_DECIDE)
        lbl = f"sensitivity[{wit.param_index}]"
        pa = format_app(pre_ref, wit.args_a, field_label=f"{lbl}.a")
        pb = format_app(pre_ref, wit.args_b, field_label=f"{lbl}.b")
        sa = format_app(step_ref, wit.args_a, field_label=f"{lbl}.a")
        sb = format_app(step_ref, wit.args_b, field_label=f"{lbl}.b")
        conj = [f"({pa})", f"({pb})"]
        out_c = outcome_conjunct(step_ref, wit.args_a, ret_type, p0_type,
                                 f"{lbl}.a",
                                 wit.tactic == SensitivityTactic.DECIDE)
        if out_c is not None:
            conj.append(out_c)
        conj.append(f"(({sa}) ≠ ({sb}))")
        tname = f"_sens_param_{wit.param_index}"
        lines.append(f"theorem {tname} : {' ∧ '.join(conj)} := by "
                     f"{tactic_str(wit.tactic)}")
        thms.append(f"{KERNEL_BRIDGE_NAMESPACE}.{tname}")
    return tuple(thms), uses_bv


def emit_cardinality(
    pre_ref: str,
    arity: int,
    witnesses: Sequence[LeanCardinalityWitness],
    lines: list[str],
) -> tuple[tuple[str, ...], bool]:
    """Emits pairwise-distinct cardinality theorems for all witness tuples."""
    thms: list[str] = []
    uses_bv = False
    for wit in witnesses:
        if len(wit.witness_tuples[0]) != arity:
            raise FormalGateError(
                f"Cardinality witness for param {wit.param_index} has arity "
                f"{len(wit.witness_tuples[0])}, expected {arity}.",
                remediation=f"Supply {arity}-element witness tuples.",
                details={
                    "param_index": wit.param_index,
                    "expected": arity
                })
        uses_bv = uses_bv or (wit.tactic == SensitivityTactic.BV_DECIDE)
        conj: list[str] = []
        vals: list[str] = []
        for r_idx, row in enumerate(wit.witness_tuples):
            lbl = f"cardinality[{wit.param_index}][{r_idx}]"
            conj.append(f"({format_app(pre_ref, row, field_label=lbl)})")
            vals.append(
                wrap_arg(
                    validate_lean_ground_term(row[wit.param_index],
                                              field_label=lbl)))
        for i in range(len(vals)):
            for j in range(i + 1, len(vals)):
                conj.append(f"({vals[i]} ≠ {vals[j]})")
        tname = f"_card_param_{wit.param_index}"
        lines.append(f"theorem {tname} : {' ∧ '.join(conj)} := by "
                     f"{tactic_str(wit.tactic)}")
        thms.append(f"{KERNEL_BRIDGE_NAMESPACE}.{tname}")
    return tuple(thms), uses_bv


def append_queries(
    lines: list[str],
    prints: Sequence[str],
    axioms: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Appends deduplicated `#print` and `#print axioms` query commands."""
    uniq_p = tuple(dict.fromkeys(prints))
    uniq_a = tuple(dict.fromkeys(axioms))
    lines.append("")
    lines.extend(f"#print {nm}" for nm in uniq_p)
    lines.extend(f"#print axioms {nm}" for nm in uniq_a)
    lines.append("")
    return uniq_p, uniq_a
