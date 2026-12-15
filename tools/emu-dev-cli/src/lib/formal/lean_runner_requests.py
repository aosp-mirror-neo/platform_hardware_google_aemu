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
"""Pure zero-I/O request & witness contract dataclasses for `LeanRunner`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_runner_args import check_sequence_not_scalar
from lib.formal.lean_runner_types import SensitivityTactic, freeze_attr

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)


def _freeze_args(raw: Sequence[str], *, label: str) -> tuple[str, ...]:
    check_sequence_not_scalar(raw, field_name=label)
    items = tuple(str(a).strip() for a in raw)
    if not items:
        raise FormalGateError(
            f"{label} must contain at least one Lean ground term.",
            remediation=f"Provide concrete Lean expressions for {label}.",
            details={"field": label})
    for idx, val in enumerate(items):
        if not val:
            raise FormalGateError(
                f"{label}[{idx}] must be a non-empty Lean expression.",
                remediation=f"Replace the blank term at {label}[{idx}].",
                details={
                    "field": label,
                    "index": idx
                })
    return items


def _freeze_str_seq(raw: Sequence[str], *, label: str) -> tuple[str, ...]:
    check_sequence_not_scalar(raw, field_name=label)
    return tuple(str(x).strip() for x in raw)


def _check_index(value: int, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise FormalGateError(
            f"{label} must be a non-negative integer, got {value!r}.",
            remediation=f"Pass a 0-based integer parameter index for {label}.",
            details={
                "field": label,
                "value": repr(value)
            })
    return value


def _normalize_base_args(base_args: Sequence[str],
                         param_index: int) -> tuple[int, list[str]]:
    """Validates `param_index` and non-scalar `base_args` tuple bounds."""
    idx = _check_index(param_index, label="param_index")
    check_sequence_not_scalar(base_args, field_name="base_args")
    base = [str(v).strip() for v in base_args]
    if idx >= len(base):
        raise FormalGateError(
            f"param_index={idx} out of range for base_args length "
            f"{len(base)}.",
            remediation="Pass base_args matching the domain arity.",
            details={
                "param_index": idx,
                "arity": len(base)
            })
    return idx, base


def _coerce_tactic(raw: object) -> SensitivityTactic:
    if isinstance(raw, SensitivityTactic):
        return raw
    try:
        return SensitivityTactic(str(raw))
    except ValueError as exc:
        raise FormalGateError(
            f"Unsupported witness tactic {raw!r}; expected 'decide' or "
            "'bv_decide'.",
            remediation="Use SensitivityTactic.DECIDE or BV_DECIDE.",
            details={"tactic": repr(raw)},
            cause=exc) from exc


def _reject_exclusive_bridge_pair(
    args: tuple[str, ...],
    is_existential: bool,
    *,
    args_field: str,
    flag_field: str,
    mode_label: str,
) -> None:
    if args and is_existential:
        raise FormalGateError(
            f"{mode_label} cannot set both `{args_field}` and "
            f"`{flag_field}=True`.",
            remediation=f"Supply either concrete `{args_field}` or "
            f"`{flag_field}=True`, not both.",
            details={
                "args_field": args_field,
                "flag_field": flag_field
            })


@dataclass(frozen=True)
class LeanSensitivityWitness:
    """Two-copy concrete ground witness pair proving parameter sensitivity."""

    param_index: int
    args_a: tuple[str, ...]
    args_b: tuple[str, ...]
    tactic: SensitivityTactic = SensitivityTactic.DECIDE
    param_name: str = ""

    def __post_init__(self) -> None:
        idx = _check_index(self.param_index, label="param_index")
        a_vals = _freeze_args(self.args_a, label="args_a")
        b_vals = _freeze_args(self.args_b, label="args_b")
        if len(a_vals) != len(b_vals):
            raise FormalGateError(
                f"Sensitivity witness arity mismatch: args_a has "
                f"{len(a_vals)} arg(s), args_b has {len(b_vals)}.",
                remediation="Supply equal-length argument tuples.",
                details={
                    "param_index": idx,
                    "args_a_len": len(a_vals),
                    "args_b_len": len(b_vals),
                })
        if idx >= len(a_vals):
            raise FormalGateError(
                f"Sensitivity witness param_index={idx} out of range for "
                f"{len(a_vals)} argument(s).",
                remediation=f"Choose param_index in 0..{len(a_vals) - 1}.",
                details={
                    "param_index": idx,
                    "arity": len(a_vals)
                })
        if a_vals[idx] == b_vals[idx]:
            raise FormalGateError(
                f"Sensitivity witness for parameter {idx} must vary the target "
                f"value, but both copies are {a_vals[idx]!r}.",
                remediation="Provide distinct values at the target index.",
                details={
                    "param_index": idx,
                    "value": a_vals[idx]
                })
        for j, (va, vb) in enumerate(zip(a_vals, b_vals)):
            if j != idx and va != vb:
                raise FormalGateError(
                    f"Sensitivity witness for parameter {idx} also changed "
                    f"non-target argument {j} ({va!r} vs {vb!r}).",
                    remediation="Hold all non-target args identical across "
                    "copy A and copy B.",
                    details={
                        "param_index": idx,
                        "differing_index": j
                    })
        freeze_attr(self, "param_index", idx)
        freeze_attr(self, "args_a", a_vals)
        freeze_attr(self, "args_b", b_vals)
        freeze_attr(self, "tactic", _coerce_tactic(self.tactic))
        freeze_attr(self, "param_name", self.param_name.strip())

    @classmethod
    def from_value_pair(
        cls,
        *,
        param_index: int,
        base_args: Sequence[str],
        value_a: str,
        value_b: str,
        tactic: SensitivityTactic = SensitivityTactic.DECIDE,
        param_name: str = "",
    ) -> LeanSensitivityWitness:
        """Builds a pair holding non-target arguments equal to `base_args`."""
        idx, base = _normalize_base_args(base_args, param_index)
        left, right = list(base), list(base)
        left[idx] = str(value_a).strip()
        right[idx] = str(value_b).strip()
        return cls(param_index=idx,
                   args_a=tuple(left),
                   args_b=tuple(right),
                   tactic=tactic,
                   param_name=param_name)


@dataclass(frozen=True)
class LeanResetWitness:
    """Ground witness `w` proving `P w ∧ fixed_step w ≠ w` on constant reset."""

    state_value: str
    tactic: SensitivityTactic = SensitivityTactic.DECIDE

    def __post_init__(self) -> None:
        val = str(self.state_value).strip()
        if not val:
            raise FormalGateError(
                "LeanResetWitness.state_value must be non-empty.",
                remediation="Supply a ground pre-state differing from the "
                "constant reset target.",
                details={"field": "state_value"})
        freeze_attr(self, "state_value", val)
        freeze_attr(self, "tactic", _coerce_tactic(self.tactic))


@dataclass(frozen=True)
class LeanCardinalityWitness:
    """Four-witness pairwise-distinct ground cardinality check for wide `P`."""

    param_index: int
    witness_tuples: tuple[tuple[str, ...], ...]
    tactic: SensitivityTactic = SensitivityTactic.DECIDE
    param_name: str = ""

    def __post_init__(self) -> None:
        idx = _check_index(self.param_index, label="param_index")
        check_sequence_not_scalar(self.witness_tuples,
                                  field_name="witness_tuples")
        rows = tuple(
            _freeze_args(row, label=f"witness_tuples[{i}]")
            for i, row in enumerate(self.witness_tuples))
        if len(rows) < 4:
            raise FormalGateError(
                f"Cardinality witness for parameter {idx} requires at least 4 "
                f"witness tuples, got {len(rows)}.",
                remediation="Provide 4 pairwise-distinct ground witness tuples "
                "satisfying precondition P.",
                details={
                    "param_index": idx,
                    "count": len(rows)
                })
        arity = len(rows[0])
        if idx >= arity:
            raise FormalGateError(
                f"Cardinality witness param_index={idx} out of range for "
                f"arity {arity}.",
                remediation=f"Choose param_index in 0..{arity - 1}.",
                details={
                    "param_index": idx,
                    "arity": arity
                })
        for i, row in enumerate(rows):
            if len(row) != arity:
                raise FormalGateError(
                    f"Cardinality witness tuple {i} has length {len(row)}, "
                    f"expected {arity}.",
                    remediation="Ensure all tuples share the same arity.",
                    details={
                        "param_index": idx,
                        "tuple_index": i,
                        "expected_arity": arity,
                        "actual_arity": len(row),
                    })
        target_vals = [row[idx] for row in rows]
        if len(set(target_vals)) != len(target_vals):
            raise FormalGateError(
                f"Cardinality witness for parameter {idx} contains duplicate "
                f"values: {target_vals!r}.",
                remediation="Provide pairwise-distinct values at target index.",
                details={
                    "param_index": idx,
                    "values": target_vals
                })
        freeze_attr(self, "param_index", idx)
        freeze_attr(self, "witness_tuples", rows)
        freeze_attr(self, "tactic", _coerce_tactic(self.tactic))
        freeze_attr(self, "param_name", self.param_name.strip())

    @classmethod
    def from_values(
        cls,
        *,
        param_index: int,
        base_args: Sequence[str],
        values: Sequence[str],
        tactic: SensitivityTactic = SensitivityTactic.DECIDE,
        param_name: str = "",
    ) -> LeanCardinalityWitness:
        """Builds tuples replacing `param_index` across `values`."""
        idx, base = _normalize_base_args(base_args, param_index)
        check_sequence_not_scalar(values, field_name="values")
        built: list[tuple[str, ...]] = []
        for val in values:
            row = list(base)
            row[idx] = str(val).strip()
            built.append(tuple(row))
        return cls(param_index=idx,
                   witness_tuples=tuple(built),
                   tactic=tactic,
                   param_name=param_name)


@dataclass(frozen=True)
class LeanDifferentialRequest:
    """Contract binding a shared-`(P, R)` `state_transition_proof` Lean run.

    Caller contract:
      - Exactly one of `witness_args` (ground witness arguments matching domain
        arity) or `witness_is_existential=True` MUST be supplied; both set
        raises `FormalGateError` on init, and neither set raises during harness
        generation so `_witness_bridge` is always kernel-checked.
      - Same exclusivity applies to `counterexample_args` vs
        `counterexample_is_existential=True` (`_counterexample_bridge`).
      - `sensitivity_witnesses` / `cardinality_witnesses` cover 2-copy domain
        sensitivity and 4-witness anti-pinning checks.
      - `reset_witness` is permitted only on 1-arg constant-state-reset specs.
      - `require_witness_saturation` enforces that `witness_name` applies
        `theorem_name` across all binders (`allow_and_intro_root=True` permits
        a 3-conjunct `And.intro ... (safe ...)` root spine).
    """

    precond_name: str
    postcond_name: str
    buggy_step_name: str
    fixed_step_name: str
    theorem_name: str
    witness_name: str
    counterexample_name: str
    witness_args: tuple[str, ...] = ()
    witness_is_existential: bool = False
    counterexample_args: tuple[str, ...] = ()
    counterexample_is_existential: bool = False
    sensitivity_witnesses: tuple[LeanSensitivityWitness, ...] = ()
    cardinality_witnesses: tuple[LeanCardinalityWitness, ...] = ()
    reset_witness: LeanResetWitness | None = None
    extra_print_names: tuple[str, ...] = ()
    helper_bv_normalize_names: tuple[str, ...] = ()
    allow_constant_state_reset: bool = True
    require_witness_saturation: bool = False
    allow_and_intro_root: bool = False

    def __post_init__(self) -> None:
        for attr in ("witness_args", "counterexample_args", "extra_print_names",
                     "helper_bv_normalize_names"):
            val = _freeze_str_seq(getattr(self, attr), label=attr)
            freeze_attr(self, attr, val)
        check_sequence_not_scalar(self.sensitivity_witnesses,
                                  field_name="sensitivity_witnesses")
        check_sequence_not_scalar(self.cardinality_witnesses,
                                  field_name="cardinality_witnesses")
        freeze_attr(self, "sensitivity_witnesses",
                    tuple(self.sensitivity_witnesses))
        freeze_attr(self, "cardinality_witnesses",
                    tuple(self.cardinality_witnesses))
        _reject_exclusive_bridge_pair(self.witness_args,
                                      bool(self.witness_is_existential),
                                      args_field="witness_args",
                                      flag_field="witness_is_existential",
                                      mode_label="LeanDifferentialRequest")
        _reject_exclusive_bridge_pair(
            self.counterexample_args,
            bool(self.counterexample_is_existential),
            args_field="counterexample_args",
            flag_field="counterexample_is_existential",
            mode_label="LeanDifferentialRequest")


@dataclass(frozen=True)
class LeanEquivalenceRequest:
    """Contract binding an `equivalence_proof` (`old_step = new_step`) run.

    Caller contract:
      - Exactly one of `witness_args` or `witness_is_existential=True` MUST be
        supplied; both set raises `FormalGateError` on init, and neither set
        raises during harness generation so `_witness_bridge` is always emitted.
      - `require_witness_saturation` / `allow_and_intro_root` mirror
        `LeanDifferentialRequest`.
    """

    precond_name: str
    old_step_name: str
    new_step_name: str
    theorem_name: str
    witness_name: str
    witness_args: tuple[str, ...] = ()
    witness_is_existential: bool = False
    sensitivity_witnesses: tuple[LeanSensitivityWitness, ...] = ()
    cardinality_witnesses: tuple[LeanCardinalityWitness, ...] = ()
    extra_print_names: tuple[str, ...] = ()
    helper_bv_normalize_names: tuple[str, ...] = ()
    require_witness_saturation: bool = False
    allow_and_intro_root: bool = False

    def __post_init__(self) -> None:
        for attr in ("witness_args", "extra_print_names",
                     "helper_bv_normalize_names"):
            val = _freeze_str_seq(getattr(self, attr), label=attr)
            freeze_attr(self, attr, val)
        check_sequence_not_scalar(self.sensitivity_witnesses,
                                  field_name="sensitivity_witnesses")
        check_sequence_not_scalar(self.cardinality_witnesses,
                                  field_name="cardinality_witnesses")
        freeze_attr(self, "sensitivity_witnesses",
                    tuple(self.sensitivity_witnesses))
        freeze_attr(self, "cardinality_witnesses",
                    tuple(self.cardinality_witnesses))
        _reject_exclusive_bridge_pair(self.witness_args,
                                      bool(self.witness_is_existential),
                                      args_field="witness_args",
                                      flag_field="witness_is_existential",
                                      mode_label="LeanEquivalenceRequest")


@dataclass(frozen=True)
class LeanStandaloneRequest:
    """Contract binding a standalone `#print` / `#print axioms` verification.

    At least one of `target_names`, `theorem_name`, or `witness_name` must be
    supplied before calling `build_standalone_harness` / `run_standalone`.
    """

    target_names: tuple[str, ...] = ()
    theorem_name: str | None = None
    witness_name: str | None = None
    require_witness_saturation: bool = False
    allow_and_intro_root: bool = False

    def __post_init__(self) -> None:
        vals = _freeze_str_seq(self.target_names, label="target_names")
        freeze_attr(self, "target_names", vals)
