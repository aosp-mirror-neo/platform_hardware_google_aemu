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
"""Lean 4 runner protocol, witness JSON parser, and preflight CLI adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
from typing import Any, Protocol, runtime_checkable

from core.errors import UsageError
from core.process import ProcessRunner
from lib.formal.lean_runner import (
    LeanCardinalityWitness,
    LeanDifferentialRequest,
    LeanEquivalenceRequest,
    LeanResetWitness,
    LeanRunner,
    LeanSensitivityWitness,
    LeanStandaloneRequest,
    SensitivityTactic,
)
from lib.formal.lean_syntax_oracle import (
    LeanSyntaxVerdict,
    analyze_lean_source,
    validate_lean_differential_spec,
    validate_lean_equivalence_spec,
)

LeanProofRequest = (LeanDifferentialRequest | LeanEquivalenceRequest |
                    LeanStandaloneRequest)


@runtime_checkable
class LeanRunnerProtocol(Protocol):
    """Protocol implemented by constructor-injected Lean 4 proof runners."""

    def run_differential(
        self,
        spec_path: str | os.PathLike[str],
        request: LeanDifferentialRequest,
        *,
        extra_lean_args: Sequence[str] = (),
        timeout_sec: float | None = None,
        bv_cert_timeout_sec: float | None = None,
        max_heartbeats: int | None = None,
        require_sensitivity_witnesses: bool = True,
        require_cardinality_witnesses: bool = True,
        raise_on_inconclusive: bool = False,
    ) -> Any:
        ...

    def run_equivalence(
        self,
        spec_path: str | os.PathLike[str],
        request: LeanEquivalenceRequest,
        *,
        extra_lean_args: Sequence[str] = (),
        timeout_sec: float | None = None,
        bv_cert_timeout_sec: float | None = None,
        max_heartbeats: int | None = None,
        require_sensitivity_witnesses: bool = True,
        require_cardinality_witnesses: bool = True,
        raise_on_inconclusive: bool = False,
    ) -> Any:
        ...

    def run_standalone(
        self,
        spec_path: str | os.PathLike[str],
        request: LeanStandaloneRequest,
        *,
        extra_lean_args: Sequence[str] = (),
        timeout_sec: float | None = None,
        bv_cert_timeout_sec: float | None = None,
        max_heartbeats: int | None = None,
        raise_on_inconclusive: bool = False,
    ) -> Any:
        ...


LeanRunnerFactory = Callable[[str, tuple[str, ...], ProcessRunner],
                             LeanRunnerProtocol]


def make_lean_runner(
    lean_bin: str,
    lean_path: tuple[str, ...],
    process_runner: ProcessRunner,
) -> LeanRunner:
    """Default `LeanRunnerFactory` building the real `LeanRunner`."""
    return LeanRunner(lean_bin=lean_bin,
                      lean_path=lean_path,
                      runner=process_runner)


def _validate_tactic(raw: object) -> SensitivityTactic:
    if raw is None:
        return SensitivityTactic.DECIDE
    if not isinstance(raw, str):
        raise UsageError(
            f"Witness 'tactic' must be a string, got {type(raw).__name__}.",
            remediation="Set 'tactic' to 'decide' or 'bv_decide'.",
        )
    try:
        return SensitivityTactic(raw.strip())
    except ValueError as exc:
        raise UsageError(
            f"Unsupported witness tactic {raw!r}; expected 'decide' or "
            "'bv_decide'.",
            remediation="Set 'tactic' to 'decide' or 'bv_decide'.",
            cause=exc,
        ) from exc


def _validate_param_index(raw: object, *, label: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise UsageError(
            f"{label} 'param_index' must be a non-negative integer, got {raw!r}.",
            remediation="Provide a 0-based integer for 'param_index'.",
        )
    return raw


def _validate_str_list(raw: object, *, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise UsageError(
            f"{label} must be a JSON array of strings, got {type(raw).__name__}.",
            remediation=f"Provide a JSON array of non-empty strings for {label}.",
        )
    out: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise UsageError(
                f"{label}[{idx}] must be a non-empty string, got {item!r}.",
                remediation=f"Provide non-empty string entries in {label}.",
            )
        out.append(item)
    return tuple(out)


def _validate_optional_str(raw: object, *, label: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise UsageError(
            f"{label} must be a string, got {type(raw).__name__}.",
            remediation=f"Provide a string value for {label} or omit it.",
        )
    return raw


def parse_witness_bundle(
    payload: Mapping[str, Any],
) -> tuple[tuple[LeanSensitivityWitness, ...], tuple[
        LeanCardinalityWitness, ...], LeanResetWitness | None]:
    """Parses a Lean witness JSON object into `LeanRunner` witness types."""
    sens_out: list[LeanSensitivityWitness] = []
    raw_sens = payload.get("sensitivity_witnesses", [])
    if not isinstance(raw_sens, list):
        raise UsageError(
            "'sensitivity_witnesses' must be a JSON array.",
            remediation="Set 'sensitivity_witnesses' to a JSON array of objects.",
        )
    for item in raw_sens:
        if not isinstance(item, Mapping):
            raise UsageError(
                "Each sensitivity witness must be a JSON object.",
                remediation="Encode each sensitivity witness as a JSON object.",
            )
        if ("param_index" not in item or "args_a" not in item or
                "args_b" not in item):
            raise UsageError(
                "Sensitivity witness requires 'param_index', 'args_a', 'args_b'.",
                remediation="Include 'param_index', 'args_a', and 'args_b'.",
            )
        sens_out.append(
            LeanSensitivityWitness(
                param_index=_validate_param_index(item["param_index"],
                                                  label="Sensitivity witness"),
                args_a=_validate_str_list(item["args_a"], label="args_a"),
                args_b=_validate_str_list(item["args_b"], label="args_b"),
                tactic=_validate_tactic(item.get("tactic")),
                param_name=_validate_optional_str(
                    item.get("param_name"),
                    label="sensitivity_witness.param_name",
                ),
            ))
    card_out: list[LeanCardinalityWitness] = []
    raw_card = payload.get("cardinality_witnesses", [])
    if not isinstance(raw_card, list):
        raise UsageError(
            "'cardinality_witnesses' must be a JSON array.",
            remediation="Set 'cardinality_witnesses' to a JSON array of objects.",
        )
    for item in raw_card:
        if not isinstance(item, Mapping):
            raise UsageError(
                "Each cardinality witness must be a JSON object.",
                remediation="Encode each cardinality witness as a JSON object.",
            )
        if "param_index" not in item or "witness_tuples" not in item:
            raise UsageError(
                "Cardinality witness requires 'param_index' and "
                "'witness_tuples'.",
                remediation="Include 'param_index' and 'witness_tuples'.",
            )
        raw_tuples = item["witness_tuples"]
        if not isinstance(raw_tuples, list):
            raise UsageError(
                "'witness_tuples' must be a JSON array of string arrays.",
                remediation="Set 'witness_tuples' to a list of string lists.",
            )
        rows = tuple(
            _validate_str_list(row, label="witness_tuples[]")
            for row in raw_tuples)
        card_out.append(
            LeanCardinalityWitness(
                param_index=_validate_param_index(item["param_index"],
                                                  label="Cardinality witness"),
                witness_tuples=rows,
                tactic=_validate_tactic(item.get("tactic")),
                param_name=_validate_optional_str(
                    item.get("param_name"),
                    label="cardinality_witness.param_name",
                ),
            ))
    reset_obj: LeanResetWitness | None = None
    raw_reset = payload.get("reset_witness")
    if raw_reset is not None:
        if not isinstance(raw_reset, Mapping) or "state_value" not in raw_reset:
            raise UsageError(
                "'reset_witness' must be a JSON object with 'state_value'.",
                remediation="Provide a JSON object with a non-empty 'state_value'.",
            )
        state_val = raw_reset["state_value"]
        if not isinstance(state_val, str) or not state_val.strip():
            raise UsageError(
                f"'reset_witness.state_value' must be a non-empty string, "
                f"got {state_val!r}.",
                remediation="Set 'state_value' to a non-empty Lean expression.",
            )
        reset_obj = LeanResetWitness(
            state_value=state_val,
            tactic=_validate_tactic(raw_reset.get("tactic")),
        )
    return tuple(sens_out), tuple(card_out), reset_obj


def run_syntax_preflight(source: str,
                         request: LeanProofRequest) -> LeanSyntaxVerdict:
    """Runs pure `lean_syntax_oracle` preflight for any Lean proof mode."""
    if isinstance(request, LeanDifferentialRequest):
        verdict = validate_lean_differential_spec(
            source,
            precond_name=request.precond_name,
            postcond_name=request.postcond_name,
            buggy_step_name=request.buggy_step_name,
            fixed_step_name=request.fixed_step_name,
            theorem_name=request.theorem_name,
            witness_name=request.witness_name,
            counterexample_name=request.counterexample_name,
            allow_constant_state_reset=request.allow_constant_state_reset,
        )
    elif isinstance(request, LeanEquivalenceRequest):
        verdict = validate_lean_equivalence_spec(
            source,
            precond_name=request.precond_name,
            old_step_name=request.old_step_name,
            new_step_name=request.new_step_name,
            theorem_name=request.theorem_name,
            witness_name=request.witness_name,
        )
    else:
        verdict = analyze_lean_source(source)
    verdict.raise_for_errors()
    return verdict


def summarize_syntax_verdict(verdict: LeanSyntaxVerdict) -> dict[str, Any]:
    """Serializes `LeanSyntaxVerdict` into a compact deterministic dict."""
    return {
        "ok": verdict.ok,
        "proof_mode": verdict.proof_mode,
        "imports": list(verdict.imports),
        "scope_balanced": verdict.scope_balanced,
        "domain_arity": verdict.domain_arity,
        "is_constant_state_reset": verdict.is_constant_state_reset,
        "has_domain_restriction": verdict.has_domain_restriction,
        "requires_stage2_scope_audit": verdict.requires_stage2_scope_audit,
        "requires_four_witness_cardinality":
            verdict.requires_four_witness_cardinality,
        "warning_count": len(verdict.warnings),
        "warnings": [w.format_line() for w in verdict.warnings],
    }


def summarize_run_result(raw_result: Any, spec_path: str) -> dict[str, Any]:
    """Normalizes a `LeanRunnerProtocol` result to a JSON dict."""
    to_summary = getattr(raw_result, "to_summary_dict", None)
    if callable(to_summary):
        data = dict(to_summary())
        data.setdefault("spec_path", spec_path)
        data.setdefault("status", "unknown")
        data.setdefault("passed", False)
        return data
    if isinstance(raw_result, Mapping):
        data = dict(raw_result)
        data.setdefault("spec_path", spec_path)
        data.setdefault("status", "unknown")
        data.setdefault("passed", False)
        return data
    status_raw = getattr(raw_result, "status", "unknown")
    status_val = ("unknown" if status_raw is None else getattr(
        status_raw, "value", status_raw))
    return {
        "status": str(status_val),
        "passed": bool(getattr(raw_result, "passed", False)),
        "proof_mode": str(getattr(raw_result, "proof_mode", "standalone")),
        "spec_path": str(getattr(raw_result, "spec_path", spec_path)),
        "is_constant_state_reset":
            bool(getattr(raw_result, "is_constant_state_reset", False)),
        "has_domain_restriction":
            bool(getattr(raw_result, "has_domain_restriction", False)),
        "requires_stage2_scope_audit":
            bool(getattr(raw_result, "requires_stage2_scope_audit", False)),
    }
