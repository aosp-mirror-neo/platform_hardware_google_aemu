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
"""Pluggable Lean 4 solver dispatch with full syntax & anti-pinning gates."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time
from typing import Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.gate_v2_artifact_types import (
    LeanProofArtifact,
    SolverDispatchResult,
)
from lib.formal.gate_v2_coordinator_primitives import (
    DEFAULT_SOLVER_TIMEOUT_SEC,
    validate_positive_timeout,
)
from lib.formal.gate_v2_solver_protocols import (
    LeanSolverProtocol,
    SECURITY_SOLVER_CODES,
    is_timeout_error,
)
from lib.formal.lean_syntax_oracle import (
    LeanSyntaxVerdict,
    validate_lean_differential_spec,
    validate_lean_equivalence_spec,
)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _validate_lean_artifact_syntax(
    artifact: LeanProofArtifact, ) -> LeanSyntaxVerdict:
    """Runs mode-dispatched differential or equivalence Lean syntax oracle."""
    if artifact.mode == "state_transition_proof":
        return validate_lean_differential_spec(
            artifact.source,
            precond_name=artifact.precond_name,
            postcond_name=artifact.postcond_name,
            buggy_step_name=artifact.buggy_step_name,
            fixed_step_name=artifact.fixed_step_name,
            theorem_name=artifact.theorem_name,
            witness_name=artifact.witness_name,
            counterexample_name=artifact.counterexample_name,
        )
    return validate_lean_equivalence_spec(
        artifact.source,
        precond_name=artifact.precond_name,
        old_step_name=artifact.old_step_name,
        new_step_name=artifact.new_step_name,
        theorem_name=artifact.theorem_name,
        witness_name=artifact.witness_name,
    )


def dispatch_lean_proof(
    lean_solver: LeanSolverProtocol | None,
    artifact: LeanProofArtifact,
    *,
    timeout_sec: float = DEFAULT_SOLVER_TIMEOUT_SEC,
    scratch_dir: Path | str | None = None,
) -> SolverDispatchResult:
    """Runs Lean differential/equivalence syntax oracle & injected solver."""
    limit = validate_positive_timeout(timeout_sec, label="timeout_sec")
    syntax_verdict = _validate_lean_artifact_syntax(artifact)
    pre_reset = (artifact.is_constant_state_reset
                 or syntax_verdict.is_constant_state_reset)
    pre_dom = (artifact.has_domain_restriction
               or syntax_verdict.has_domain_restriction)
    if not syntax_verdict.ok:
        summary = "; ".join(f"{v.code}: {v.message}"
                            for v in syntax_verdict.violations[:5])
        return SolverDispatchResult(
            engine="lean",
            status="rejected",
            passed=False,
            is_constant_state_reset=pre_reset,
            has_domain_restriction=pre_dom,
            reason=f"Lean syntax oracle rejected spec: {summary}",
        )
    if lean_solver is None:
        return SolverDispatchResult(
            engine="lean",
            status="inconclusive_boundary",
            passed=False,
            is_constant_state_reset=pre_reset,
            has_domain_restriction=pre_dom,
            reason="Lean 4 solver backend is not configured.",
        )
    effective_artifact = (replace(
        artifact,
        is_constant_state_reset=pre_reset,
        has_domain_restriction=pre_dom,
    ) if (pre_reset != artifact.is_constant_state_reset
          or pre_dom != artifact.has_domain_restriction) else artifact)
    t0 = time.monotonic()
    try:
        res = lean_solver.verify_lean(
            effective_artifact,
            timeout_sec=limit,
            scratch_dir=None if scratch_dir is None else str(scratch_dir),
        )
    except FormalGateError as exc:
        if exc.error_code in SECURITY_SOLVER_CODES:
            raise
        elapsed = max(0.0, time.monotonic() - t0)
        if is_timeout_error(exc):
            return SolverDispatchResult(
                engine="lean",
                status="inconclusive_boundary",
                passed=False,
                is_constant_state_reset=pre_reset,
                has_domain_restriction=pre_dom,
                timed_out=True,
                duration_sec=elapsed,
                reason=f"Lean solver timed out after {limit:.1f}s: "
                f"{exc.message}",
            )
        if str((exc.details or {}).get("status",
                                       "")).lower() == "failed_counterexample":
            return SolverDispatchResult(
                engine="lean",
                status="failed_counterexample",
                passed=False,
                is_constant_state_reset=pre_reset,
                has_domain_restriction=pre_dom,
                duration_sec=elapsed,
                reason=exc.message,
                counterexample_summary=exc.message,
            )
        return SolverDispatchResult(
            engine="lean",
            status="rejected",
            passed=False,
            is_constant_state_reset=pre_reset,
            has_domain_restriction=pre_dom,
            duration_sec=elapsed,
            reason=exc.message,
        )
    eff_reset = res.is_constant_state_reset or pre_reset
    eff_dom = res.has_domain_restriction or pre_dom
    if (eff_reset != res.is_constant_state_reset
            or eff_dom != res.has_domain_restriction):
        return replace(
            res,
            is_constant_state_reset=eff_reset,
            has_domain_restriction=eff_dom,
        )
    return res


__all__ = ["dispatch_lean_proof"]
