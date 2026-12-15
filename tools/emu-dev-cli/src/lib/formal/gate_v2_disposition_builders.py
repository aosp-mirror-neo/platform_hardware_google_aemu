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
"""Pure zero-I/O shared disposition and record builders for Gate v2."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_types import ApprovedHunkExemption
from lib.formal.coverage_map_types import FileCoverageDisposition
from lib.formal.gate_v2_artifact_types import SolverDispatchResult
from lib.formal.gate_v2_coordinator_types import SpecialistFileProposal
from lib.formal.gate_v2_result_types import FileCoordinationRecord
from lib.formal.receipt_primitives import FormalEngine
from lib.formal.state_surface_types import StateSurfaceFileDecision

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def is_ring1_decision(dec: StateSurfaceFileDecision) -> bool:
    """Returns True if `dec` or any of its stateful hunks is Ring-1."""
    return dec.matched_ring == "ring1" or any(h.is_ring1
                                              for h in dec.stateful_hunks)


def _old_rel_path(dec: StateSurfaceFileDecision) -> str | None:
    return dec.old_path if dec.old_path != dec.rel_path else None


def anchor_violation_codes(
    checker: StateAnchorChecker,
    disp: FileCoverageDisposition,
    dec: StateSurfaceFileDecision,
) -> str:
    """Returns comma-joined `checker` violation codes for `disp` ('' if ok)."""
    res = checker.check_file_disposition(disp,
                                         hunks=dec.stateful_hunks or None)
    return ", ".join(v.code for v in res.violations)


def build_degraded_disposition(
    dec: StateSurfaceFileDecision,
    reason: str,
) -> FileCoverageDisposition:
    """Constructs a `degraded_boundary` disposition for one stateful file."""
    return FileCoverageDisposition(
        file_path=dec.rel_path,
        disposition_kind="degraded_boundary",
        proof_mode="inconclusive_boundary",
        old_path=_old_rel_path(dec),
        is_file_deletion=dec.is_file_deletion,
        stateful_hunks=dec.stateful_hunks,
        boundary_reason=reason.strip(),
    )


def degraded_boundary_block_reason(
    checker: StateAnchorChecker,
    disp: FileCoverageDisposition,
    dec: StateSurfaceFileDecision,
) -> str:
    """Returns why `checker` forbids degraded `disp` ('' when permitted)."""
    codes = anchor_violation_codes(checker, disp, dec)
    if not codes:
        return ""
    return f"{dec.rel_path}: degraded_boundary anchor check failed [{codes}]."


def build_degraded_record(
        dec: StateSurfaceFileDecision,
        reason: str,
        checker: StateAnchorChecker,
        *,
        attempts_used: int = 0,
        solver_result: SolverDispatchResult | None = None,
        blocking_reasons: Sequence[str] = (),
        warnings: Sequence[str] = (),
) -> FileCoordinationRecord:
    """Builds a `degraded_boundary` record, blocked when `checker` forbids it.

    Every degraded path funnels through here so a strict
    `StateAnchorChecker(allow_degraded_boundary=False)` is never bypassed.
    """
    disp = build_degraded_disposition(dec, reason)
    block_reason = degraded_boundary_block_reason(checker, disp, dec)
    blocks = tuple(blocking_reasons)
    if block_reason:
        blocks = tuple(dict.fromkeys((block_reason, *blocks)))
    return FileCoordinationRecord(
        file_path=dec.rel_path,
        resolution_path="B3",
        disposition=None if block_reason else disp,
        engine="boundary",
        attempts_used=attempts_used,
        solver_result=solver_result,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=blocks,
        warnings=tuple(warnings),
    )


def build_ring2_exemption_disposition(
    dec: StateSurfaceFileDecision,
    reason: str,
) -> FileCoverageDisposition:
    """Constructs a Stage-2-verified Ring-2 `not_state_mutating` disposition."""
    clean_reason = reason.strip() or "Stage-2 approved"
    exemptions = tuple(
        ApprovedHunkExemption(
            file_path=dec.rel_path,
            hunk_index=h.hunk_index,
            reason=clean_reason,
            stage2_verified=True,
            ring=h.ring,
        ) for h in dec.stateful_hunks)
    return FileCoverageDisposition(
        file_path=dec.rel_path,
        disposition_kind="approved_ring2_exemption",
        proof_mode="not_state_mutating",
        old_path=_old_rel_path(dec),
        is_file_deletion=dec.is_file_deletion,
        stateful_hunks=dec.stateful_hunks,
        exemptions=exemptions,
    )


def build_anchored_disposition(
    dec: StateSurfaceFileDecision,
    prop: SpecialistFileProposal,
    solver_res: SolverDispatchResult | None = None,
) -> FileCoverageDisposition:
    """Constructs an `anchored_proof` disposition merging proposal & solver."""
    is_reset = prop.is_constant_state_reset or (
        solver_res is not None and solver_res.is_constant_state_reset)
    has_dom = prop.has_domain_restriction or (
        solver_res is not None and solver_res.has_domain_restriction)
    return FileCoverageDisposition(
        file_path=dec.rel_path,
        disposition_kind="anchored_proof",
        proof_mode=prop.proof_mode,
        old_path=_old_rel_path(dec),
        is_file_deletion=dec.is_file_deletion,
        stateful_hunks=dec.stateful_hunks,
        anchors=prop.anchors,
        exemptions=prop.exemptions,
        is_constant_state_reset=is_reset,
        has_domain_restriction=has_dom,
    )


def build_counterexample_record(
        *,
        dec: StateSurfaceFileDecision,
        engine: FormalEngine,
        summary: str,
        attempts_used: int = 1,
        solver_result: SolverDispatchResult | None = None,
        extra_blocking_findings: Sequence[str] = (),
        warnings: Sequence[str] = (),
) -> FileCoordinationRecord:
    """Constructs an unconditional `WAITING_HUMAN` counterexample record."""
    fp = dec.rel_path
    clean_summary = summary.strip() or f"Solver counterexample for {fp}."
    blocks = tuple(
        dict.fromkeys((f"{fp}: counterexample: {clean_summary}",
                       *extra_blocking_findings)))
    return FileCoordinationRecord(
        file_path=fp,
        resolution_path="B3",
        disposition=None,
        engine=engine,
        attempts_used=attempts_used,
        solver_result=solver_result,
        has_counterexample=True,
        counterexample_summary=clean_summary,
        verifier_self_modification=dec.verifier_self_modification,
        blocking_reasons=blocks,
        warnings=tuple(warnings),
    )


__all__ = [
    "anchor_violation_codes",
    "build_anchored_disposition",
    "build_counterexample_record",
    "build_degraded_disposition",
    "build_degraded_record",
    "build_ring2_exemption_disposition",
    "degraded_boundary_block_reason",
    "is_ring1_decision",
]
