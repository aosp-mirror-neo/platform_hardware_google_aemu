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
"""Bounded PGID-safe SMT-LIB2 / Z3 solver dispatch adapter."""

from __future__ import annotations

import time
from typing import Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.gate_v2_artifact_types import (
    SmtProofArtifact,
    SolverDispatchResult,
)
from lib.formal.gate_v2_coordinator_primitives import (
    DEFAULT_SOLVER_TIMEOUT_SEC,
    validate_positive_timeout,
)
from lib.formal.gate_v2_solver_protocols import (
    SECURITY_SOLVER_CODES,
    SmtSolverProtocol,
    is_timeout_error,
)
from lib.formal.smt_runner import (
    STATUS_COUNTEREXAMPLE,
    STATUS_INCONCLUSIVE,
    STATUS_VERIFIED,
    SmtRunner,
)
from lib.formal.smt_types import SmtDifferentialPair

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _smt_error_to_result(
    exc: FormalGateError,
    elapsed: float,
) -> SolverDispatchResult:
    if exc.error_code in SECURITY_SOLVER_CODES:
        raise exc
    status = str((exc.details or {}).get("status", "")).lower()
    if is_timeout_error(exc) or status == STATUS_INCONCLUSIVE:
        return SolverDispatchResult(
            engine="smt",
            status="inconclusive_boundary",
            passed=False,
            timed_out=is_timeout_error(exc),
            duration_sec=elapsed,
            reason=f"SMT solver inconclusive: {exc.message}",
        )
    if status == STATUS_COUNTEREXAMPLE:
        return SolverDispatchResult(
            engine="smt",
            status="failed_counterexample",
            passed=False,
            duration_sec=elapsed,
            reason=exc.message,
            counterexample_summary=exc.message,
        )
    return SolverDispatchResult(
        engine="smt",
        status="rejected",
        passed=False,
        duration_sec=elapsed,
        reason=exc.message,
    )


def dispatch_smt_proof(
    smt_runner: SmtRunner | SmtSolverProtocol | None,
    artifact: SmtProofArtifact,
    *,
    timeout_sec: float = DEFAULT_SOLVER_TIMEOUT_SEC,
) -> SolverDispatchResult:
    """Executes SMT-LIB2 differential or equivalence proof via `SmtRunner`."""
    limit = validate_positive_timeout(timeout_sec, label="timeout_sec")
    if smt_runner is None:
        return SolverDispatchResult(
            engine="smt",
            status="inconclusive_boundary",
            passed=False,
            reason="SmtRunner is not configured for SMT/Z3 verification.",
        )
    if isinstance(smt_runner, SmtSolverProtocol):
        t0 = time.monotonic()
        try:
            return smt_runner.verify_smt(artifact, timeout_sec=limit)
        except FormalGateError as exc:
            return _smt_error_to_result(exc, max(0.0, time.monotonic() - t0))
    t0 = time.monotonic()
    try:
        if artifact.mode == "state_transition_proof":
            pair = SmtDifferentialPair(
                buggy_source=artifact.buggy_source,
                fixed_source=artifact.fixed_source,
                step_fn=artifact.step_fn,
                post_state_var=artifact.post_state_var,
                success_ctor=artifact.success_ctor,
                allow_constant_state_reset=artifact.allow_constant_state_reset,
            )
            res = smt_runner.run_differential_pair(
                pair,
                timeout_sec=limit,
                strict=False,
            )
            is_rst = bool(res.is_constant_state_reset)
            has_dom = bool(res.has_domain_restriction)
            timed_out = bool(res.buggy_outcome.timed_out
                             or (res.fixed_outcome is not None
                                 and res.fixed_outcome.timed_out))
        else:
            res = smt_runner.run_equivalence_proof(
                artifact.equiv_source,
                old_step_fn=artifact.old_step_fn,
                new_step_fn=artifact.new_step_fn,
                old_post_var=artifact.old_post_var,
                new_post_var=artifact.new_post_var,
                success_ctor=artifact.success_ctor,
                timeout_sec=limit,
                label=artifact.label,
                strict=False,
            )
            is_rst = False
            has_dom = bool(res.has_domain_restriction)
            timed_out = bool(res.main_outcome.timed_out)
    except FormalGateError as exc:
        return _smt_error_to_result(exc, max(0.0, time.monotonic() - t0))
    elapsed = max(0.0, time.monotonic() - t0)
    if res.status == STATUS_VERIFIED and res.passed:
        return SolverDispatchResult(
            engine="smt",
            status="verified",
            passed=True,
            is_constant_state_reset=is_rst,
            has_domain_restriction=has_dom,
            duration_sec=elapsed,
            reason=res.reason or f"SMT {artifact.mode} verified.",
        )
    if res.status == STATUS_COUNTEREXAMPLE:
        return SolverDispatchResult(
            engine="smt",
            status="failed_counterexample",
            passed=False,
            is_constant_state_reset=is_rst,
            has_domain_restriction=has_dom,
            duration_sec=elapsed,
            reason=res.reason or "SMT solver found a counterexample.",
            counterexample_summary=res.reason or "SMT sat counterexample.",
        )
    if res.status == STATUS_INCONCLUSIVE or timed_out:
        return SolverDispatchResult(
            engine="smt",
            status="inconclusive_boundary",
            passed=False,
            is_constant_state_reset=is_rst,
            has_domain_restriction=has_dom,
            timed_out=timed_out,
            duration_sec=elapsed,
            reason=res.reason or "SMT solver returned unknown/timeout.",
        )
    return SolverDispatchResult(
        engine="smt",
        status="rejected",
        passed=False,
        is_constant_state_reset=is_rst,
        has_domain_restriction=has_dom,
        duration_sec=elapsed,
        reason=res.reason or "SMT oracle rejected script.",
    )


__all__ = ["dispatch_smt_proof"]
