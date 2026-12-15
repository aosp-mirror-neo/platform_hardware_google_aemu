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
"""Pure zero-I/O 6-mode `FormalProofReceipt` assembly."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from lib.formal.coverage_map_types import (
    FileCoverageDisposition,
    ReceiptCoverageMap,
)
from lib.formal.gate_v2_coordinator_primitives import (
    EscalationState,
    format_coordinator_banners,
)
from lib.formal.gate_v2_receipt_telemetry import (
    ReceiptBuildMetadata,
    build_stage_funnel_metrics,
)
from lib.formal.gate_v2_result_types import (
    CommitBoundaryEvidence,
    FileCoordinationRecord,
    FormalCoordinatorConfig,
    FormalCoordinatorResult,
)
from lib.formal.receipt_primitives import (
    VerifiedMode,
    normalize_git_oid,
    normalize_optional_git_oid,
)
from lib.formal.receipt_provenance_types import AuthoringFileProvenance
from lib.formal.receipt_types import FormalProofReceipt
from lib.formal.spec_hygiene import FormalSpecHygieneResult
from lib.formal.state_surface_types import StateSurfaceVerdict

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class _CollectedDispositions:
    """Intermediate aggregation produced by `_collect_file_dispositions`."""

    coverage_map: ReceiptCoverageMap
    provenances: dict[str, AuthoringFileProvenance]
    scope_audited: frozenset[str]
    degraded_reasons: tuple[str, ...]
    blocking_reasons: list[str]
    warnings: list[str]
    has_counterexample: bool
    has_unverified: bool
    has_hygiene_fail: bool
    expected_files: frozenset[str]


@dataclass(frozen=True)
class _ResolvedModeAndBoundary:
    """Intermediate mode and boundary evaluation for receipt assembly."""

    verified_mode: VerifiedMode
    combined_reason: str
    has_delta: bool
    evidence_sha: str | None
    blocking_reasons: tuple[str, ...]


@dataclass(frozen=True)
class _EnforcementDecision:
    """Final enforcement verdict derived from `state_gate_mode` and blocks."""

    passed: bool
    blocked: bool
    escalation: EscalationState
    would_block: bool
    warnings: tuple[str, ...]


def _provenance_matches_disposition(
    prov: AuthoringFileProvenance,
    disp: FileCoverageDisposition,
) -> bool:
    return (prov.rel_path == disp.file_path and prov.old_path == disp.old_path
            and prov.is_deleted == disp.is_file_deletion
            and prov.is_constant_state_reset == disp.is_constant_state_reset
            and prov.has_domain_restriction == disp.has_domain_restriction)


def _validate_commit_evidence_binding(
    *,
    clean_sha: str,
    clean_parent: str | None,
    state_surface_verdict: StateSurfaceVerdict,
    boundary_evidence: CommitBoundaryEvidence | None,
) -> None:
    if boundary_evidence is not None:
        if boundary_evidence.commit_sha != clean_sha:
            raise ValueError(f"boundary_evidence.commit_sha "
                             f"{boundary_evidence.commit_sha!r} != commit_sha "
                             f"{clean_sha!r}.")
        if boundary_evidence.parent_sha != clean_parent:
            raise ValueError(f"boundary_evidence.parent_sha "
                             f"{boundary_evidence.parent_sha!r} != parent_sha "
                             f"{clean_parent!r}.")
    if state_surface_verdict.commit_sha is not None:
        ss_sha = normalize_git_oid(
            state_surface_verdict.commit_sha,
            label="state_surface_verdict.commit_sha",
        )
        if ss_sha != clean_sha:
            raise ValueError(f"state_surface_verdict.commit_sha {ss_sha!r} != "
                             f"commit_sha {clean_sha!r}.")


def _collect_file_dispositions(
    *,
    state_surface_verdict: StateSurfaceVerdict,
    records: tuple[FileCoordinationRecord, ...],
    spec_hygiene_result: FormalSpecHygieneResult | None,
    extra_warnings: tuple[str, ...],
) -> _CollectedDispositions:
    dispositions: dict[str, FileCoverageDisposition] = {}
    provenances: dict[str, AuthoringFileProvenance] = {}
    scope_audited: set[str] = set()
    degraded_reasons: list[str] = []
    blocking_reasons: list[str] = []
    warnings: list[str] = list(extra_warnings)
    has_counterexample = False
    has_unverified = False
    has_hygiene_fail = (spec_hygiene_result is not None
                        and not spec_hygiene_result.ok)

    if has_hygiene_fail and spec_hygiene_result is not None:
        for msg in spec_hygiene_result.violations:
            blocking_reasons.append(f"[spec_hygiene] {msg}")

    recorded_paths: set[str] = set()
    for rec in records:
        recorded_paths.add(rec.file_path)
        warnings.extend(rec.warnings)
        blocking_reasons.extend(rec.blocking_reasons)
        if rec.has_counterexample:
            has_counterexample = True
        disp = rec.disposition
        if disp is None:
            has_unverified = True
            continue
        dispositions[rec.file_path] = disp
        if (rec.authoring_provenance is not None
                and _provenance_matches_disposition(rec.authoring_provenance,
                                                    disp)):
            provenances[rec.file_path] = rec.authoring_provenance
        if rec.stage2_audited and rec.stage2_audit_kind == "scope_audit":
            scope_audited.add(rec.file_path)
        if disp.disposition_kind == "degraded_boundary" and disp.boundary_reason:
            degraded_reasons.append(disp.boundary_reason)

    expected_files = frozenset(d.rel_path
                               for d in state_surface_verdict.file_decisions
                               if d.requires_formal_receipt)
    for fp in sorted(expected_files - set(dispositions)):
        has_unverified = True
        if fp not in recorded_paths:
            blocking_reasons.append(
                f"{fp}: missing formal disposition for required stateful file."
            )

    return _CollectedDispositions(
        coverage_map=ReceiptCoverageMap(dispositions=dispositions),
        provenances=provenances,
        scope_audited=frozenset(scope_audited),
        degraded_reasons=tuple(degraded_reasons),
        blocking_reasons=blocking_reasons,
        warnings=warnings,
        has_counterexample=has_counterexample,
        has_unverified=has_unverified,
        has_hygiene_fail=has_hygiene_fail,
        expected_files=expected_files,
    )


def _resolve_verified_mode_and_boundary(
    *,
    clean_sha: str,
    config: FormalCoordinatorConfig,
    collected: _CollectedDispositions,
    has_records: bool,
    boundary_evidence: CommitBoundaryEvidence | None,
) -> _ResolvedModeAndBoundary:
    blocks = list(collected.blocking_reasons)
    if not has_records and not collected.expected_files:
        verified_mode: VerifiedMode = ("advisory_unverified"
                                       if collected.has_hygiene_fail else
                                       "stateless_fast_skip")
    elif (collected.has_counterexample or collected.has_unverified
          or collected.has_hygiene_fail):
        verified_mode = "advisory_unverified"
    else:
        verified_mode = collected.coverage_map.aggregate_mode()

    combined_reason = "; ".join(dict.fromkeys(collected.degraded_reasons))
    if not combined_reason and verified_mode == "inconclusive_boundary":
        combined_reason = config.allow_unverified_state_reason

    has_delta = bool(boundary_evidence and boundary_evidence.has_test_delta)
    ev_sha = (clean_sha if
              (boundary_evidence
               and boundary_evidence.red_green_verdict_bound) else None)

    if verified_mode == "inconclusive_boundary":
        if len(combined_reason) < config.min_boundary_reason_len:
            blocks.append(
                f"Degraded boundary reason length {len(combined_reason)} "
                f"< minimum {config.min_boundary_reason_len} characters.")
        if config.require_boundary_evidence and not (has_delta
                                                     or ev_sha == clean_sha):
            detail = (boundary_evidence.missing_reason
                      if boundary_evidence and boundary_evidence.missing_reason
                      else "missing single-commit test delta or "
                      "commit_sha-bound RedGreenVerdict.")
            blocks.append(f"inconclusive_boundary: {detail}")

    scope_req_files = {
        p
        for p, d in collected.coverage_map.dispositions.items()
        if d.requires_stage2_scope_audit
    }
    for fp in sorted(scope_req_files - collected.scope_audited):
        blocks.append(
            f"File {fp!r} requires Stage-2 ExemptionVerifier scope audit.")

    return _ResolvedModeAndBoundary(
        verified_mode=verified_mode,
        combined_reason=combined_reason,
        has_delta=has_delta,
        evidence_sha=ev_sha,
        blocking_reasons=tuple(dict.fromkeys(blocks)),
    )


def _resolve_enforcement_decision(
    *,
    config: FormalCoordinatorConfig,
    collected: _CollectedDispositions,
    resolved: _ResolvedModeAndBoundary,
) -> _EnforcementDecision:
    warnings = list(collected.warnings)
    would_block = bool(resolved.blocking_reasons
                       or collected.has_counterexample
                       or collected.has_unverified
                       or collected.has_hygiene_fail
                       or resolved.verified_mode == "advisory_unverified")
    if collected.has_counterexample:
        return _EnforcementDecision(
            passed=False,
            blocked=True,
            escalation="WAITING_HUMAN",
            would_block=would_block,
            warnings=tuple(dict.fromkeys(warnings)),
        )
    if would_block and config.state_gate_mode == "ENFORCE":
        return _EnforcementDecision(
            passed=False,
            blocked=True,
            escalation="STUCK",
            would_block=would_block,
            warnings=tuple(dict.fromkeys(warnings)),
        )
    if would_block:
        warnings.append("ADVISORY mode: commit passes without blocking, but "
                        "would_block_under_enforce=True.")
    return _EnforcementDecision(
        passed=True,
        blocked=False,
        escalation="NONE",
        would_block=would_block,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def build_commit_receipt_and_result(
    *,
    commit_sha: str,
    parent_sha: str | None,
    config: FormalCoordinatorConfig,
    state_surface_verdict: StateSurfaceVerdict,
    file_records: Sequence[FileCoordinationRecord],
    spec_hygiene_result: FormalSpecHygieneResult | None = None,
    boundary_evidence: CommitBoundaryEvidence | None = None,
    receipt_meta: ReceiptBuildMetadata | None = None,
) -> FormalCoordinatorResult:
    """Assembles the immutable 6-mode `FormalProofReceipt` and result DTO."""
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    clean_parent = normalize_optional_git_oid(parent_sha, label="parent_sha")
    _validate_commit_evidence_binding(
        clean_sha=clean_sha,
        clean_parent=clean_parent,
        state_surface_verdict=state_surface_verdict,
        boundary_evidence=boundary_evidence,
    )
    meta = receipt_meta or ReceiptBuildMetadata()
    records = tuple(file_records)
    collected = _collect_file_dispositions(
        state_surface_verdict=state_surface_verdict,
        records=records,
        spec_hygiene_result=spec_hygiene_result,
        extra_warnings=meta.extra_warnings,
    )
    resolved = _resolve_verified_mode_and_boundary(
        clean_sha=clean_sha,
        config=config,
        collected=collected,
        has_records=bool(records),
        boundary_evidence=boundary_evidence,
    )
    decision = _resolve_enforcement_decision(
        config=config,
        collected=collected,
        resolved=resolved,
    )
    funnel = build_stage_funnel_metrics(
        verdict=state_surface_verdict,
        file_records=records,
        spec_hygiene_result=spec_hygiene_result,
        verified_mode=resolved.verified_mode,
        would_block_under_enforce=decision.would_block,
        config=config,
    )
    meta_payload: dict[str, Any] = dict(meta.extra_metadata or {})
    meta_payload["state_gate_mode"] = config.state_gate_mode
    meta_payload["escalation_state"] = decision.escalation
    meta_payload["expected_review_verdict_filename"] = (
        config.expected_review_verdict_filename)
    meta_payload["stage_funnel"] = dict(funnel)

    receipt = FormalProofReceipt(
        commit_sha=clean_sha,
        parent_sha=clean_parent,
        verified_mode=resolved.verified_mode,
        would_block_under_enforce=decision.would_block,
        coverage_map=collected.coverage_map,
        authoring_provenance=collected.provenances,
        blocking_finding_count=len(resolved.blocking_reasons),
        boundary_reason=resolved.combined_reason,
        boundary_evidence_commit_sha=resolved.evidence_sha,
        has_commit_boundary_test_delta=resolved.has_delta,
        verifier_self_modified_files=frozenset(
            state_surface_verdict.verifier_self_modification_files),
        stage2_scope_audited_files=collected.scope_audited,
        patch_id=meta.patch_id,
        change_key=meta.change_key,
        recorded_at=meta.recorded_at,
        formal_scratch_dir=meta.formal_scratch_dir,
        metadata=meta_payload,
    )
    banners = format_coordinator_banners(
        verifier_self_modified_files=receipt.verifier_self_modified_files,
        is_degraded=receipt.is_degraded,
        boundary_reason=receipt.boundary_reason,
    )
    return FormalCoordinatorResult(
        commit_sha=clean_sha,
        parent_sha=clean_parent,
        state_gate_mode=config.state_gate_mode,
        can_mutate_remote=config.can_mutate_remote,
        expected_review_verdict_filename=(
            config.expected_review_verdict_filename),
        receipt=receipt,
        passed=decision.passed,
        blocked=decision.blocked,
        escalation_state=decision.escalation,
        verified_mode=resolved.verified_mode,
        would_block_under_enforce=decision.would_block,
        state_surface_verdict=state_surface_verdict,
        spec_hygiene_result=spec_hygiene_result,
        boundary_evidence=boundary_evidence,
        file_records=records,
        banners=banners,
        blocking_reasons=resolved.blocking_reasons,
        warnings=decision.warnings,
        stage_funnel=funnel,
    )


__all__ = [
    "ReceiptBuildMetadata",
    "build_commit_receipt_and_result",
    "build_stage_funnel_metrics",
]
