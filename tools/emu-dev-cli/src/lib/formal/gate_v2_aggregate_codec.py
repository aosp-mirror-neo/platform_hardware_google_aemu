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
"""Pure zero-I/O synchronous `--aggregate-from` record composer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import normalize_relative_path
from lib.formal.gate_v2_context_and_audit import parse_stage2_audit_response
from lib.formal.gate_v2_coordinator_primitives import (
    PROOF_SOLVER_ENGINES,
    ProofPathKind,
    Stage2AuditKind,
    VALID_ACTIVE_PROOF_MODES,
)
from lib.formal.gate_v2_coordinator_types import SpecialistFileProposal
from lib.formal.gate_v2_disposition_builders import (
    anchor_violation_codes,
    build_anchored_disposition,
    build_counterexample_record,
    build_degraded_record,
    build_ring2_exemption_disposition,
    is_ring1_decision,
)
from lib.formal.gate_v2_proposal_parser import parse_specialist_proposal
from lib.formal.gate_v2_result_types import FileCoordinationRecord
from lib.formal.receipt_codec import authoring_receipt_from_dict
from lib.formal.receipt_primitives import FormalEngine
from lib.formal.receipt_types import AuthoringFileReceipt
from lib.formal.state_surface_types import (
    StateSurfaceFileDecision,
    StateSurfaceVerdict,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _blocked_record(
    dec: StateSurfaceFileDecision,
    *,
    path_kind: ProofPathKind,
    engine: FormalEngine,
    primary_reason: str,
    extra_blocks: Sequence[str] = (),
    attempts_used: int = 1,
    audit_kind: Stage2AuditKind | None = None,
    audit_reason: str = "",
    solver_result: Any = None,
) -> FileCoordinationRecord:
    return FileCoordinationRecord(
        file_path=dec.rel_path,
        resolution_path=path_kind,
        disposition=None,
        engine=engine,
        attempts_used=attempts_used,
        stage2_audited=False,
        stage2_audit_kind=audit_kind,
        stage2_audit_reason=audit_reason,
        solver_result=solver_result,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=tuple(dict.fromkeys((primary_reason, *extra_blocks))),
    )


def _exemption_record_from_payload(
        dec: StateSurfaceFileDecision,
        raw_payload: object,
        claimed_reason: str,
        checker: StateAnchorChecker,
        extra_blocks: tuple[str, ...] = (),
) -> FileCoordinationRecord:
    fp = dec.rel_path
    if is_ring1_decision(dec):
        return _blocked_record(
            dec,
            path_kind="B3",
            engine="stage2_exemption",
            primary_reason=(f"{fp}: Ring-1 hunk cannot be exempted via "
                            "not_state_mutating."),
            extra_blocks=extra_blocks,
            attempts_used=0,
        )
    s2 = parse_stage2_audit_response(fp,
                                     raw_payload,
                                     audit_kind="ring2_exemption")
    if not s2.approved:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine="stage2_exemption",
            primary_reason=f"{fp}: Stage-2 exemption rejected: {s2.reason}",
            extra_blocks=extra_blocks,
            attempts_used=0,
            audit_kind="ring2_exemption",
            audit_reason=s2.reason,
        )
    disp = build_ring2_exemption_disposition(
        dec, s2.reason or claimed_reason or "Stage-2 approved")
    codes = anchor_violation_codes(checker, disp, dec)
    if codes:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine="stage2_exemption",
            primary_reason=(f"{fp}: aggregate exemption anchor check failed "
                            f"[{codes}]."),
            extra_blocks=extra_blocks,
            audit_kind="ring2_exemption",
            audit_reason=s2.reason,
        )
    return FileCoordinationRecord(
        file_path=fp,
        resolution_path="B3",
        disposition=disp,
        engine="stage2_exemption",
        attempts_used=1,
        stage2_audited=True,
        stage2_audit_kind="ring2_exemption",
        stage2_audit_reason=s2.reason,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=extra_blocks,
    )


def _record_from_b1_authoring(
    dec: StateSurfaceFileDecision,
    auth: AuthoringFileReceipt,
    exemption_payload: object | None,
    checker: StateAnchorChecker,
) -> FileCoordinationRecord:
    fp = dec.rel_path
    codes = anchor_violation_codes(checker, auth.disposition, dec)
    if codes:
        return _blocked_record(
            dec,
            path_kind="B1",
            engine=auth.provenance.engine,
            primary_reason=f"{fp}: B1 anchor check failed [{codes}].",
            attempts_used=0,
        )
    if not auth.requires_stage2_scope_audit:
        return FileCoordinationRecord(
            file_path=fp,
            resolution_path="B1",
            disposition=auth.disposition,
            engine=auth.provenance.engine,
            verifier_self_modification=dec.verifier_self_modification,
            authoring_provenance=auth.provenance,
        )
    s2 = parse_stage2_audit_response(fp,
                                     exemption_payload,
                                     audit_kind="scope_audit")
    if s2.approved:
        return FileCoordinationRecord(
            file_path=fp,
            resolution_path="B1",
            disposition=auth.disposition,
            engine=auth.provenance.engine,
            stage2_audited=True,
            stage2_audit_kind="scope_audit",
            stage2_audit_reason=s2.reason,
            verifier_self_modification=dec.verifier_self_modification,
            authoring_provenance=auth.provenance,
        )
    return _blocked_record(
        dec,
        path_kind="B1",
        engine=auth.provenance.engine,
        primary_reason=f"{fp}: B1 Stage-2 scope audit rejected: {s2.reason}",
        attempts_used=0,
        audit_kind="scope_audit",
        audit_reason=s2.reason,
    )


def _record_from_proposal(
    dec: StateSurfaceFileDecision,
    prop: SpecialistFileProposal,
    exemption_payload: object | None,
    allow_reason: str,
    checker: StateAnchorChecker,
) -> FileCoordinationRecord:
    fp = dec.rel_path
    pre_res = prop.pre_verified_solver_result
    if prop.kind == "failed_counterexample" or (
            pre_res is not None and pre_res.status == "failed_counterexample"):
        summary = (prop.counterexample_summary
                   or (pre_res.counterexample_summary if pre_res else "")
                   or f"Solver counterexample reported for {fp}.")
        return build_counterexample_record(
            dec=dec,
            engine=pre_res.engine if pre_res is not None else prop.engine,
            summary=summary,
            attempts_used=1,
            solver_result=pre_res,
            extra_blocking_findings=prop.blocking_findings,
        )
    if prop.kind == "exemption_claim":
        return _exemption_record_from_payload(dec, exemption_payload,
                                              prop.exemption_reason, checker,
                                              prop.blocking_findings)
    if prop.kind == "degraded_boundary":
        why = prop.boundary_reason or allow_reason
        if not why:
            return _blocked_record(
                dec,
                path_kind="B3",
                engine="boundary",
                primary_reason=(f"{fp}: degraded_boundary requires non-empty "
                                "boundary_reason."),
                extra_blocks=prop.blocking_findings,
            )
        return build_degraded_record(
            dec,
            why,
            checker,
            attempts_used=1,
            blocking_reasons=prop.blocking_findings,
        )
    if prop.proof_mode not in VALID_ACTIVE_PROOF_MODES:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine=prop.engine,
            primary_reason=(f"{fp}: invalid anchored proof_mode "
                            f"{prop.proof_mode!r}."),
            extra_blocks=prop.blocking_findings,
        )
    if pre_res is None:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine=prop.engine,
            primary_reason=(f"{fp}: aggregate anchored_proof requires a "
                            "verified pre_verified_solver_result."),
            extra_blocks=prop.blocking_findings,
        )
    if pre_res.status != "verified" or not pre_res.passed:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine=pre_res.engine,
            primary_reason=(f"{fp}: solver did not verify proof "
                            f"({pre_res.status}): {pre_res.reason}"),
            extra_blocks=prop.blocking_findings,
            solver_result=pre_res,
        )
    if pre_res.engine not in PROOF_SOLVER_ENGINES:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine=pre_res.engine,
            primary_reason=(f"{fp}: anchored_proof needs a tlc/lean/smt "
                            "pre_verified_solver_result, got engine "
                            f"{pre_res.engine!r}."),
            extra_blocks=prop.blocking_findings,
            solver_result=pre_res,
        )
    disp = build_anchored_disposition(dec, prop, pre_res)
    codes = anchor_violation_codes(checker, disp, dec)
    if codes:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine=pre_res.engine,
            primary_reason=f"{fp}: aggregate anchor check failed [{codes}].",
            extra_blocks=prop.blocking_findings,
            solver_result=pre_res,
        )
    if not disp.requires_stage2_scope_audit:
        return FileCoordinationRecord(
            file_path=fp,
            resolution_path="B3",
            disposition=disp,
            engine=pre_res.engine,
            attempts_used=1,
            solver_result=pre_res,
            verifier_self_modification=dec.verifier_self_modification,
            blocking_reasons=prop.blocking_findings,
        )
    s2 = parse_stage2_audit_response(fp,
                                     exemption_payload,
                                     audit_kind="scope_audit")
    if not s2.approved:
        return _blocked_record(
            dec,
            path_kind="B3",
            engine=pre_res.engine,
            primary_reason=(f"{fp}: B3 Stage-2 scope audit rejected: "
                            f"{s2.reason}"),
            extra_blocks=prop.blocking_findings,
            audit_kind="scope_audit",
            audit_reason=s2.reason,
            solver_result=pre_res,
        )
    return FileCoordinationRecord(
        file_path=fp,
        resolution_path="B3",
        disposition=disp,
        engine=pre_res.engine,
        attempts_used=1,
        stage2_audited=True,
        stage2_audit_kind="scope_audit",
        stage2_audit_reason=s2.reason,
        solver_result=pre_res,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=prop.blocking_findings,
    )


def compose_aggregate_file_records(
    verdict: StateSurfaceVerdict,
    *,
    authoring_receipts: Sequence[AuthoringFileReceipt
                                 | Mapping[str, Any]] = (),
    proposals: Sequence[SpecialistFileProposal | Mapping[str, Any]] = (),
    exemption_payload: object | None = None,
    allow_unverified_reason: str = "",
    anchor_checker: StateAnchorChecker | None = None,
) -> tuple[FileCoordinationRecord, ...]:
    """Synchronously composes per-file records for CLI `--aggregate-from`."""
    checker = anchor_checker or StateAnchorChecker()
    auth_by_path: dict[str, AuthoringFileReceipt] = {}
    for item in authoring_receipts:
        rec = (item if isinstance(item, AuthoringFileReceipt) else
               authoring_receipt_from_dict(item))
        fp = rec.provenance.rel_path
        if fp in auth_by_path:
            raise ValueError(
                f"Duplicate authoring_receipts entry for path {fp!r}.")
        auth_by_path[fp] = rec
    prop_by_path: dict[str, SpecialistFileProposal] = {}
    for item in proposals:
        if isinstance(item, SpecialistFileProposal):
            parsed = parse_specialist_proposal(
                item,
                expected_file_path=item.file_path,
                allow_pre_verified=True)
            fp = parsed.file_path
        elif isinstance(item, Mapping) and isinstance(item.get("file_path"),
                                                      str):
            fp = normalize_relative_path(item["file_path"], label="file_path")
            parsed = parse_specialist_proposal(item,
                                               expected_file_path=fp,
                                               allow_pre_verified=True)
        else:
            raise ValueError(
                "Each aggregate proposal must be SpecialistFileProposal or "
                "a mapping with string 'file_path'.")
        if fp in prop_by_path:
            raise ValueError(f"Duplicate proposals entry for path {fp!r}.")
        prop_by_path[fp] = parsed

    allow_clean = allow_unverified_reason.strip()
    out: list[FileCoordinationRecord] = []
    for dec in verdict.file_decisions:
        if not dec.requires_formal_receipt:
            continue
        fp = dec.rel_path
        auth = auth_by_path.get(fp)
        if (auth is not None
                and auth.disposition.disposition_kind == "anchored_proof"):
            out.append(
                _record_from_b1_authoring(dec, auth, exemption_payload,
                                          checker))
            continue
        prop = prop_by_path.get(fp)
        if prop is not None:
            out.append(
                _record_from_proposal(dec, prop, exemption_payload,
                                      allow_clean, checker))
            continue
        if allow_clean:
            out.append(build_degraded_record(dec, allow_clean, checker))
        else:
            out.append(
                _blocked_record(
                    dec,
                    path_kind="advisory",
                    engine="none",
                    primary_reason=(f"{fp}: missing authoring receipt or "
                                    "proposal."),
                    attempts_used=0,
                ))
    return tuple(out)


__all__ = [
    "compose_aggregate_file_records",
    "parse_specialist_proposal",
]
