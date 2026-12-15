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
"""Async per-attempt Path `B3` exemption and anchored-proof handlers."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from lib.commit_provider_types import CommitFileProvider
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.gate_v2_artifact_types import SolverDispatchResult
from lib.formal.gate_v2_coordinator_primitives import (
    VALID_ACTIVE_PROOF_MODES,
    freeze_string_tuple,
    validate_text_no_nul,
)
from lib.formal.gate_v2_coordinator_types import (
    ExemptionVerifier,
    SpecialistFileProposal,
    SpecialistRunner,
)
from lib.formal.gate_v2_disposition_builders import (
    build_anchored_disposition,
    build_counterexample_record,
    build_degraded_disposition,
    build_ring2_exemption_disposition,
    degraded_boundary_block_reason,
    is_ring1_decision,
)
from lib.formal.gate_v2_result_types import (
    FileCoordinationRecord,
    FormalCoordinatorConfig,
)
from lib.formal.gate_v2_solver_dispatch import dispatch_proof_artifact
from lib.formal.gate_v2_solver_protocols import (
    EnclosingFileContext,
    LeanSolverProtocol,
    SmtSolverProtocol,
    TlcSolverProtocol,
)
from lib.formal.gate_v2_stage2_runner import run_stage2_audit
from lib.formal.smt_runner import SmtRunner
from lib.formal.state_surface_types import StateSurfaceFileDecision
from lib.formal.tlc_runner import TlcRunner

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class B3RunnerDeps:
    """Injected configuration, async callables, and solver backends for B3."""

    config: FormalCoordinatorConfig
    specialist: SpecialistRunner | None
    exemption_verifier: ExemptionVerifier | None
    tlc_runner: TlcRunner | TlcSolverProtocol | None = None
    smt_runner: SmtRunner | SmtSolverProtocol | None = None
    lean_solver: LeanSolverProtocol | None = None


@dataclass(frozen=True)
class B3AttemptOutcome:
    """Immutable outcome of a single Path `B3` verification attempt."""

    __hash__ = None  # type: ignore[assignment]

    record: FileCoordinationRecord | None = None
    solver_result: SolverDispatchResult | None = None
    error: str = ""
    is_boundary: bool = False
    stage2_reason: str = ""
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (self.record is not None
                and not isinstance(self.record, FileCoordinationRecord)):
            raise ValueError("record must be FileCoordinationRecord or None.")
        if (self.solver_result is not None
                and not isinstance(self.solver_result, SolverDispatchResult)):
            raise ValueError(
                "solver_result must be SolverDispatchResult or None.")
        object.__setattr__(
            self, "error",
            validate_text_no_nul(self.error, label="error").strip())
        object.__setattr__(
            self, "stage2_reason",
            validate_text_no_nul(self.stage2_reason,
                                 label="stage2_reason").strip())
        object.__setattr__(
            self, "warnings",
            freeze_string_tuple(self.warnings, label="warnings"))


def handle_b3_degraded_boundary(
        deps: B3RunnerDeps,
        *,
        dec: StateSurfaceFileDecision,
        prop: SpecialistFileProposal,
        attempt: int,
        blocking_findings: Sequence[str] = (),
) -> B3AttemptOutcome:
    """Accepts a specialist `degraded_boundary` claim only if policy allows."""
    fp = dec.rel_path
    reason = prop.boundary_reason or deps.config.allow_unverified_state_reason
    min_len = deps.config.min_boundary_reason_len
    if not reason:
        err = f"{fp}: degraded_boundary requires a non-empty boundary_reason."
        return B3AttemptOutcome(error=err, warnings=(err, ))
    if len(reason) < min_len:
        err = (f"{fp}: degraded_boundary boundary_reason length "
               f"{len(reason)} < minimum {min_len} characters; supply a "
               "detailed solver/environment boundary justification.")
        return B3AttemptOutcome(error=err, warnings=(err, ))
    disp = build_degraded_disposition(dec, reason)
    err = degraded_boundary_block_reason(deps.config.anchor_checker, disp, dec)
    if err:
        return B3AttemptOutcome(error=err, warnings=(err, ))
    findings = tuple(
        dict.fromkeys((*blocking_findings, *prop.blocking_findings)))
    rec = FileCoordinationRecord(
        file_path=fp,
        resolution_path="B3",
        disposition=disp,
        engine="boundary",
        attempts_used=attempt,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=findings,
    )
    return B3AttemptOutcome(record=rec)


async def handle_b3_exemption_claim(
        deps: B3RunnerDeps,
        *,
        commit_file_provider: CommitFileProvider,
        commit_sha: str,
        dec: StateSurfaceFileDecision,
        diff_span: FileDiffLineSpans | None,
        enclosing: EnclosingFileContext,
        prop: SpecialistFileProposal,
        attempt: int,
        blocking_findings: Sequence[str] = (),
) -> B3AttemptOutcome:
    """Handles a Ring-2 `not_state_mutating` claim via Stage-2 verifier."""
    fp = dec.rel_path
    if is_ring1_decision(dec):
        err = (f"{fp}: Ring-1 hunk cannot be exempted via not_state_mutating "
               "(RING1_EXEMPTION_FORBIDDEN).")
        return B3AttemptOutcome(error=err, warnings=(err, ))
    s2 = await run_stage2_audit(
        deps.exemption_verifier,
        timeout_sec=deps.config.timeouts.exemption_timeout_sec,
        commit_sha=commit_sha,
        dec=dec,
        diff_span=diff_span,
        enclosing=enclosing,
        audit_kind="ring2_exemption",
        source_path="B3",
        proof_mode="not_state_mutating",
        claimed_reason=prop.exemption_reason or prop.notes,
    )
    if not s2.approved:
        err = f"{fp}: Stage-2 Ring-2 exemption rejected: {s2.reason}"
        return B3AttemptOutcome(
            error=err,
            stage2_reason=s2.reason,
            warnings=(err, ),
        )
    disp = build_ring2_exemption_disposition(dec, s2.reason)
    anchor_res = await asyncio.to_thread(
        deps.config.anchor_checker.check_file_disposition,
        disp,
        hunks=dec.stateful_hunks or None,
        diff_span=diff_span,
        commit_provider=commit_file_provider,
        commit_sha=commit_sha,
    )
    if not anchor_res.passed:
        codes = ", ".join(v.code for v in anchor_res.violations)
        err = f"{fp}: exemption anchor check failed [{codes}]."
        return B3AttemptOutcome(
            error=err,
            stage2_reason=s2.reason,
            warnings=(err, ),
        )
    findings = tuple(
        dict.fromkeys((*blocking_findings, *prop.blocking_findings)))
    rec = FileCoordinationRecord(
        file_path=fp,
        resolution_path="B3",
        disposition=disp,
        engine="stage2_exemption",
        attempts_used=attempt,
        stage2_audited=True,
        stage2_audit_kind="ring2_exemption",
        stage2_audit_reason=s2.reason,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=findings,
    )
    return B3AttemptOutcome(record=rec, stage2_reason=s2.reason)


async def handle_b3_anchored_proof(
        deps: B3RunnerDeps,
        *,
        commit_file_provider: CommitFileProvider,
        commit_sha: str,
        dec: StateSurfaceFileDecision,
        diff_span: FileDiffLineSpans | None,
        enclosing: EnclosingFileContext,
        prop: SpecialistFileProposal,
        attempt: int,
        max_att: int,
        scratch_dir: Path | str | None,
        blocking_findings: Sequence[str] = (),
) -> B3AttemptOutcome:
    """Dispatches solver and runs symmetric Stage-2 scope audit when flagged."""
    fp = dec.rel_path
    if prop.proof_mode not in VALID_ACTIVE_PROOF_MODES:
        # Fail before spending a solver run on an unprovable claim.
        err = f"{fp}: invalid anchored proof_mode {prop.proof_mode!r}."
        return B3AttemptOutcome(error=err, warnings=(err, ))
    findings = tuple(
        dict.fromkeys((*blocking_findings, *prop.blocking_findings)))
    solver_res = await asyncio.to_thread(
        dispatch_proof_artifact,
        prop,
        tlc_runner=deps.tlc_runner,
        smt_runner=deps.smt_runner,
        lean_solver=deps.lean_solver,
        timeouts=deps.config.timeouts,
        scratch_dir=scratch_dir,
        allow_pre_verified=False,
    )
    if solver_res.status == "failed_counterexample":
        ce = (solver_res.counterexample_summary or solver_res.reason
              or f"Solver disproved fix for {fp}.")
        rec = build_counterexample_record(
            dec=dec,
            engine=solver_res.engine,
            summary=ce,
            attempts_used=attempt,
            solver_result=solver_res,
            extra_blocking_findings=findings,
        )
        return B3AttemptOutcome(record=rec, solver_result=solver_res)
    if solver_res.status == "inconclusive_boundary":
        err = (f"{fp}: solver inconclusive on attempt {attempt}/{max_att}: "
               f"{solver_res.reason}")
        return B3AttemptOutcome(
            solver_result=solver_res,
            error=err,
            is_boundary=True,
            warnings=(err, ),
        )
    if solver_res.status != "verified" or not solver_res.passed:
        err = (f"{fp}: solver rejected proof on attempt {attempt}/{max_att}: "
               f"{solver_res.reason}")
        return B3AttemptOutcome(
            solver_result=solver_res,
            error=err,
            warnings=(err, ),
        )
    disp = build_anchored_disposition(dec, prop, solver_res)
    anchor_res = await asyncio.to_thread(
        deps.config.anchor_checker.check_file_disposition,
        disp,
        hunks=dec.stateful_hunks or None,
        diff_span=diff_span,
        commit_provider=commit_file_provider,
        commit_sha=commit_sha,
    )
    if not anchor_res.passed:
        codes = ", ".join(v.code for v in anchor_res.violations)
        err = f"{fp}: anchor check failed [{codes}]."
        return B3AttemptOutcome(
            solver_result=solver_res,
            error=err,
            warnings=(err, ),
        )
    if not disp.requires_stage2_scope_audit:
        rec = FileCoordinationRecord(
            file_path=fp,
            resolution_path="B3",
            disposition=disp,
            engine=solver_res.engine,
            attempts_used=attempt,
            solver_result=solver_res,
            verifier_self_modification=dec.verifier_self_modification,
            blocking_reasons=findings,
        )
        return B3AttemptOutcome(record=rec, solver_result=solver_res)
    s2 = await run_stage2_audit(
        deps.exemption_verifier,
        timeout_sec=deps.config.timeouts.exemption_timeout_sec,
        commit_sha=commit_sha,
        dec=dec,
        diff_span=diff_span,
        enclosing=enclosing,
        audit_kind="scope_audit",
        source_path="B3",
        proof_mode=disp.proof_mode,
        is_constant_state_reset=disp.is_constant_state_reset,
        has_domain_restriction=disp.has_domain_restriction,
        claimed_reason=prop.notes or solver_res.reason,
        anchors=disp.anchors,
    )
    if not s2.approved:
        err = f"{fp}: Stage-2 scope audit rejected: {s2.reason}"
        return B3AttemptOutcome(
            solver_result=solver_res,
            error=err,
            stage2_reason=s2.reason,
            warnings=(err, ),
        )
    rec = FileCoordinationRecord(
        file_path=fp,
        resolution_path="B3",
        disposition=disp,
        engine=solver_res.engine,
        attempts_used=attempt,
        stage2_audited=True,
        stage2_audit_kind="scope_audit",
        stage2_audit_reason=s2.reason,
        solver_result=solver_res,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=findings,
    )
    return B3AttemptOutcome(
        record=rec,
        solver_result=solver_res,
        stage2_reason=s2.reason,
    )


__all__ = [
    "B3AttemptOutcome",
    "B3RunnerDeps",
    "handle_b3_anchored_proof",
    "handle_b3_degraded_boundary",
    "handle_b3_exemption_claim",
]
