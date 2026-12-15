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
"""Async-first Gate v2 formal verification coordinator facade."""

from __future__ import annotations

import asyncio
from typing import Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_token_normalizer import MAX_FULL_TOKENIZE_BYTES
from lib.formal.gate_v2_aggregate_codec import (
    compose_aggregate_file_records,
    parse_specialist_proposal,
)
from lib.formal.gate_v2_artifact_types import (
    LeanProofArtifact,
    SmtProofArtifact,
    SolverDispatchResult,
    SolverTimeoutPolicy,
    TlcProofArtifact,
)
from lib.formal.gate_v2_b1_resolver import (
    resolve_b1_authoring_receipt,
    resolve_b1_batch,
)
from lib.formal.gate_v2_b3_handlers import B3AttemptOutcome, B3RunnerDeps
from lib.formal.gate_v2_b3_runner import run_b3_file_async
from lib.formal.gate_v2_boundary import verify_commit_boundary_preconditions
from lib.formal.gate_v2_context_and_audit import (
    build_enclosing_file_context,
    parse_stage2_audit_response,
)
from lib.formal.gate_v2_coordinator_primitives import (
    DEFAULT_SOLVER_TIMEOUT_SEC,
    MAX_FORMAL_ATTEMPTS,
    build_stage2_exemption_schema,
    coerce_state_gate_mode,
    format_coordinator_banners,
    resolve_expected_review_verdict_filename,
)
from lib.formal.gate_v2_coordinator_types import (
    ExemptionVerifier,
    SpecialistFileProposal,
    SpecialistFileRequest,
    SpecialistRunner,
    Stage2AuditRequest,
    Stage2AuditVerdict,
)
from lib.formal.gate_v2_disposition_builders import (
    build_anchored_disposition,
    build_counterexample_record,
    build_degraded_disposition,
    build_ring2_exemption_disposition,
    is_ring1_decision,
)
from lib.formal.gate_v2_hygiene import (
    merge_spans_by_path,
    run_commit_spec_hygiene,
    validate_state_surface_coverage,
)
from lib.formal.gate_v2_lean_dispatch import dispatch_lean_proof
from lib.formal.gate_v2_receipt_builder import (
    ReceiptBuildMetadata,
    build_commit_receipt_and_result,
    build_stage_funnel_metrics,
)
from lib.formal.gate_v2_request_types import (
    AggregatePayloadsRequest,
    CoordinateCommitRequest,
    PersistenceOptions,
)
from lib.formal.gate_v2_result_types import (
    CommitBoundaryEvidence,
    FileCoordinationRecord,
    FormalCoordinatorConfig,
    FormalCoordinatorResult,
)
from lib.formal.gate_v2_solver_dispatch import (
    dispatch_proof_artifact,
    dispatch_smt_proof,
    dispatch_tlc_proof,
)
from lib.formal.gate_v2_solver_protocols import (
    B1LookupResult,
    B1ProbeOptions,
    EnclosingFileContext,
    LeanSolverProtocol,
    SmtSolverProtocol,
    TlcSolverProtocol,
)
from lib.formal.gate_v2_stage2_runner import (
    persist_coordinator_outputs_async,
    persist_coordinator_outputs_sync,
    resolve_b1_file_async,
    run_stage2_audit,
)
from lib.formal.manifest import ProtectedPackageBoundary
from lib.formal.receipt_validator import ReceiptSoundnessValidator
from lib.formal.smt_runner import SmtRunner
from lib.formal.spec_hygiene import FormalSpecHygieneResult
from lib.formal.state_surface import analyze_state_surface
from lib.formal.state_surface_types import StateSurfaceFileDecision
from lib.formal.tlc_runner import TlcRunner

__GATE_CLOSURE_ENTRYPOINT__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


class GateV2FormalCoordinator:
    """Async-first Layer-3 formal gate coordinator across `B1` and `B3`."""

    def __init__(
        self,
        *,
        config: FormalCoordinatorConfig | None = None,
        specialist_runner: SpecialistRunner | None = None,
        exemption_verifier: ExemptionVerifier | None = None,
        tlc_runner: TlcRunner | TlcSolverProtocol | None = None,
        smt_runner: SmtRunner | SmtSolverProtocol | None = None,
        lean_solver: LeanSolverProtocol | None = None,
        boundary: ProtectedPackageBoundary | None = None,
        validator: ReceiptSoundnessValidator | None = None,
    ) -> None:
        self._config = config or FormalCoordinatorConfig()
        self._specialist = specialist_runner
        self._exemption_verifier = exemption_verifier
        self._tlc_runner = tlc_runner
        self._smt_runner = smt_runner
        self._lean_solver = lean_solver
        self._boundary = boundary
        self._validator = validator or ReceiptSoundnessValidator(
            anchor_checker=self._config.anchor_checker,
            min_boundary_reason_len=self._config.min_boundary_reason_len,
            max_blob_bytes=self._config.max_blob_bytes,
        )

    @property
    def config(self) -> FormalCoordinatorConfig:
        """Returns immutable coordinator configuration."""
        return self._config

    async def coordinate(
        self,
        request: CoordinateCommitRequest,
    ) -> FormalCoordinatorResult:
        """Executes Gate v2 formal verification asynchronously for a commit."""
        if not isinstance(request, CoordinateCommitRequest):
            raise ValueError(
                "coordinate() requires a CoordinateCommitRequest, got "
                f"{type(request).__name__}.")
        clean_sha = request.commit_sha
        spans_by_path = merge_spans_by_path(request.diff_text,
                                            request.diffs_by_file)
        boundary_ev = await asyncio.to_thread(
            verify_commit_boundary_preconditions,
            request.commit_file_provider,
            clean_sha,
            parent_sha=request.parent_sha,
            diff_text=request.diff_text,
            diffs_by_file=spans_by_path if spans_by_path else None,
            red_green_verdict=request.red_green_verdict,
            red_green_verdicts=request.red_green_verdicts,
        )
        eff_parent = boundary_ev.parent_sha
        hygiene_res: FormalSpecHygieneResult | None = None
        if self._config.verify_spec_hygiene:
            hygiene_res = await asyncio.to_thread(
                run_commit_spec_hygiene,
                request.commit_file_provider,
                eff_parent,
                clean_sha,
                is_root=boundary_ev.is_root_commit,
            )
        if request.state_surface_verdict is None:
            tokenize_limit = min(self._config.max_blob_bytes,
                                 MAX_FULL_TOKENIZE_BYTES)
            ss_verdict = await asyncio.to_thread(
                analyze_state_surface,
                request.diff_text,
                commit_file_provider=request.commit_file_provider,
                commit_sha=clean_sha,
                pre_texts=request.pre_texts,
                post_texts=request.post_texts,
                boundary=self._boundary,
                max_tokenize_bytes=tokenize_limit,
            )
        else:
            ss_verdict = request.state_surface_verdict

        validate_state_surface_coverage(
            clean_sha=clean_sha,
            ss_verdict=ss_verdict,
            boundary_ev=boundary_ev,
        )

        b3_deps = B3RunnerDeps(
            config=self._config,
            specialist=self._specialist,
            exemption_verifier=self._exemption_verifier,
            tlc_runner=self._tlc_runner,
            smt_runner=self._smt_runner,
            lean_solver=self._lean_solver,
        )
        records: list[FileCoordinationRecord] = []
        for dec in sorted(ss_verdict.file_decisions, key=lambda d: d.rel_path):
            if not dec.requires_formal_receipt:
                continue
            record = await self._coordinate_file(
                request,
                dec,
                diff_span=spans_by_path.get(dec.rel_path),
                parent_sha=eff_parent,
                b3_deps=b3_deps,
            )
            records.append(record)

        receipt_meta = ReceiptBuildMetadata(
            patch_id=request.patch_id,
            change_key=request.change_key,
            recorded_at=request.recorded_at,
            formal_scratch_dir=("" if request.scratch_dir is None else str(
                request.scratch_dir)),
            extra_metadata=request.metadata,
        )
        result = build_commit_receipt_and_result(
            commit_sha=clean_sha,
            parent_sha=eff_parent,
            config=self._config,
            state_surface_verdict=ss_verdict,
            file_records=records,
            spec_hygiene_result=hygiene_res,
            boundary_evidence=boundary_ev,
            receipt_meta=receipt_meta,
        )
        return await persist_coordinator_outputs_async(
            result=result,
            config=self._config,
            commit_file_provider=request.commit_file_provider,
            persistence=request.to_persistence_options(),
            validator=self._validator,
        )

    async def _coordinate_file(
        self,
        request: CoordinateCommitRequest,
        dec: StateSurfaceFileDecision,
        *,
        diff_span: FileDiffLineSpans | None,
        parent_sha: str | None,
        b3_deps: B3RunnerDeps,
    ) -> FileCoordinationRecord:
        """Resolves one stateful file via Path `B1`, falling back to `B3`."""
        prior_err = ""
        if request.formal_cache_root is not None:
            b1_rec, prior_err = await resolve_b1_file_async(
                formal_cache_root=request.formal_cache_root,
                commit_file_provider=request.commit_file_provider,
                commit_sha=request.commit_sha,
                dec=dec,
                diff_span=diff_span,
                config=self._config,
                validator=self._validator,
                exemption_verifier=self._exemption_verifier,
                has_specialist_fallback=self._specialist is not None,
            )
            if b1_rec is not None:
                return b1_rec
        return await run_b3_file_async(
            b3_deps,
            commit_file_provider=request.commit_file_provider,
            commit_sha=request.commit_sha,
            parent_sha=parent_sha,
            dec=dec,
            diff_span=diff_span,
            prior_error=prior_err,
            scratch_dir=request.scratch_dir,
        )

    def coordinate_sync(
        self,
        request: CoordinateCommitRequest,
    ) -> FormalCoordinatorResult:
        """Runs `coordinate(request)` synchronously; rejects active loops."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.coordinate(request))
        raise FormalGateError(
            "coordinate_sync() cannot run inside an already-running asyncio "
            "event loop.",
            error_code="ACTIVE_EVENT_LOOP",
            remediation="Use `await coordinator.coordinate(request)` directly "
            "on the caller's event loop.",
        )

    def aggregate_from_payloads(
        self,
        request: AggregatePayloadsRequest,
    ) -> FormalCoordinatorResult:
        """Synchronous CLI `--aggregate-from` receipt composition entrypoint."""
        if not isinstance(request, AggregatePayloadsRequest):
            raise ValueError(
                "aggregate_from_payloads() requires AggregatePayloadsRequest, "
                f"got {type(request).__name__}.")
        if request.boundary_evidence is not None:
            validate_state_surface_coverage(
                clean_sha=request.commit_sha,
                ss_verdict=request.state_surface_verdict,
                boundary_ev=request.boundary_evidence,
            )
        records = compose_aggregate_file_records(
            request.state_surface_verdict,
            authoring_receipts=request.authoring_receipts,
            proposals=request.proposals,
            exemption_payload=request.exemption_payload,
            allow_unverified_reason=self._config.allow_unverified_state_reason,
            anchor_checker=self._config.anchor_checker,
        )
        receipt_meta = ReceiptBuildMetadata(
            patch_id=request.patch_id,
            change_key=request.change_key,
            recorded_at=request.recorded_at,
            formal_scratch_dir=request.formal_scratch_dir,
            extra_metadata=request.metadata,
        )
        res = build_commit_receipt_and_result(
            commit_sha=request.commit_sha,
            parent_sha=request.parent_sha,
            config=self._config,
            state_surface_verdict=request.state_surface_verdict,
            file_records=records,
            spec_hygiene_result=request.spec_hygiene_result,
            boundary_evidence=request.boundary_evidence,
            receipt_meta=receipt_meta,
        )
        return persist_coordinator_outputs_sync(
            result=res,
            config=self._config,
            persistence=request.to_persistence_options(),
            stateful_deps=request.stateful_deps,
        )


__all__ = [
    "AggregatePayloadsRequest",
    "B1LookupResult",
    "B1ProbeOptions",
    "B3AttemptOutcome",
    "B3RunnerDeps",
    "CommitBoundaryEvidence",
    "CoordinateCommitRequest",
    "DEFAULT_SOLVER_TIMEOUT_SEC",
    "EnclosingFileContext",
    "ExemptionVerifier",
    "FileCoordinationRecord",
    "FormalCoordinatorConfig",
    "FormalCoordinatorResult",
    "GateV2FormalCoordinator",
    "LeanProofArtifact",
    "LeanSolverProtocol",
    "MAX_FORMAL_ATTEMPTS",
    "PersistenceOptions",
    "ReceiptBuildMetadata",
    "SmtProofArtifact",
    "SmtSolverProtocol",
    "SolverDispatchResult",
    "SolverTimeoutPolicy",
    "SpecialistFileProposal",
    "SpecialistFileRequest",
    "SpecialistRunner",
    "Stage2AuditRequest",
    "Stage2AuditVerdict",
    "TlcProofArtifact",
    "TlcSolverProtocol",
    "__GATE_CLOSURE_ENTRYPOINT__",
    "build_anchored_disposition",
    "build_commit_receipt_and_result",
    "build_counterexample_record",
    "build_degraded_disposition",
    "build_enclosing_file_context",
    "build_ring2_exemption_disposition",
    "build_stage2_exemption_schema",
    "build_stage_funnel_metrics",
    "coerce_state_gate_mode",
    "compose_aggregate_file_records",
    "dispatch_lean_proof",
    "dispatch_proof_artifact",
    "dispatch_smt_proof",
    "dispatch_tlc_proof",
    "format_coordinator_banners",
    "is_ring1_decision",
    "parse_specialist_proposal",
    "parse_stage2_audit_response",
    "resolve_b1_authoring_receipt",
    "resolve_b1_batch",
    "resolve_expected_review_verdict_filename",
    "run_commit_spec_hygiene",
    "run_stage2_audit",
    "verify_commit_boundary_preconditions",
]
