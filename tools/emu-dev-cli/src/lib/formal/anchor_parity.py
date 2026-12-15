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
"""Internal pure zero-I/O diff parity and exemption indexing helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Final

from lib.formal.anchor_types import ApprovedHunkExemption, StatefulHunkSpan
from lib.formal.coverage_map_types import (
    AnchorViolation,
    FileCoverageDisposition,
)
from lib.formal.diff_span_types import FileDiffLineSpans

__PURE_ZERO_IO__: Final[bool] = True


def check_diff_metadata_parity(
    disp: FileCoverageDisposition,
    diff_span: FileDiffLineSpans,
    violations: list[AnchorViolation],
) -> None:
    """Verifies receipt deletion flag and `old_path` match the commit diff."""
    fp = disp.file_path
    if disp.is_file_deletion != diff_span.is_deletion:
        msg = (f"Disposition is_file_deletion={disp.is_file_deletion} "
               f"disagrees with diff is_deletion={diff_span.is_deletion}.")
        violations.append(
            AnchorViolation(
                code="DELETION_FLAG_MISMATCH",
                file_path=fp,
                message=msg,
                remediation="Align FileCoverageDisposition.is_file_deletion "
                "with the commit diff.",
            ))
    if disp.old_path is not None and disp.old_path != diff_span.old_path:
        msg = (f"Disposition old_path={disp.old_path!r} disagrees with diff "
               f"old_path={diff_span.old_path!r}.")
        violations.append(
            AnchorViolation(
                code="OLD_PATH_MISMATCH",
                file_path=fp,
                message=msg,
                remediation="Update FileCoverageDisposition.old_path to match "
                "the authoritative commit diff.",
            ))


def check_degraded_disposition(
    disp: FileCoverageDisposition,
    *,
    allow_degraded_boundary: bool,
    violations: list[AnchorViolation],
) -> None:
    """Validates `degraded_boundary` proof mode and non-empty reason."""
    fp = disp.file_path
    if disp.proof_mode != "inconclusive_boundary":
        msg = (f"degraded_boundary requires 'inconclusive_boundary', got "
               f"{disp.proof_mode!r}.")
        violations.append(
            AnchorViolation(
                code="INVALID_DISPOSITION_MODE",
                file_path=fp,
                message=msg,
                remediation="Set proof_mode='inconclusive_boundary'.",
            ))
    elif not allow_degraded_boundary:
        violations.append(
            AnchorViolation(
                code="DEGRADED_BOUNDARY_DISALLOWED",
                file_path=fp,
                message=f"Strict check disallows degraded_boundary for {fp!r}.",
                remediation="Replace with anchored_proof or Ring-2 exemption.",
            ))
    elif not disp.boundary_reason:
        violations.append(
            AnchorViolation(
                code="MISSING_BOUNDARY_REASON",
                file_path=fp,
                message="degraded_boundary requires a non-empty reason.",
                remediation="Record solver limit in boundary_reason.",
            ))


def collect_hunk_indices(
    disp: FileCoverageDisposition,
    hunks: tuple[StatefulHunkSpan, ...],
    violations: list[AnchorViolation],
) -> set[int]:
    """Collects hunk indices and emits path-mismatch / duplicate errors."""
    seen: set[int] = set()
    fp = disp.file_path
    for hunk in hunks:
        hi = hunk.hunk_index
        if hunk.file_path != fp:
            msg = f"Hunk #{hi} path {hunk.file_path!r} != {fp!r}."
            violations.append(
                AnchorViolation(
                    code="HUNK_PATH_MISMATCH",
                    file_path=fp,
                    hunk_index=hi,
                    message=msg,
                    remediation="Match StatefulHunkSpan file_path.",
                ))
        if hi in seen:
            violations.append(
                AnchorViolation(
                    code="DUPLICATE_HUNK_INDEX",
                    file_path=fp,
                    hunk_index=hi,
                    message=f"Duplicate hunk_index={hi}.",
                    remediation="Deduplicate StatefulHunkSpan entries.",
                ))
        seen.add(hi)
    return seen


def reconcile_hunks_with_diff(
    file_path: str,
    candidate_hunks: Sequence[StatefulHunkSpan],
    authoritative: tuple[StatefulHunkSpan, ...],
    violations: list[AnchorViolation],
) -> tuple[StatefulHunkSpan, ...]:
    """Verifies candidate hunks match authoritative diff spans; merges rings."""
    cand_by_idx: dict[int, StatefulHunkSpan] = {}
    for ch in candidate_hunks:
        if ch.file_path != file_path:
            msg = (f"Hunk #{ch.hunk_index} path {ch.file_path!r} != "
                   f"{file_path!r}.")
            violations.append(
                AnchorViolation(
                    code="HUNK_PATH_MISMATCH",
                    file_path=file_path,
                    hunk_index=ch.hunk_index,
                    message=msg,
                    remediation="Match StatefulHunkSpan file_path.",
                ))
            continue
        if ch.hunk_index in cand_by_idx:
            violations.append(
                AnchorViolation(
                    code="DUPLICATE_HUNK_INDEX",
                    file_path=file_path,
                    hunk_index=ch.hunk_index,
                    message=f"Duplicate hunk_index={ch.hunk_index}.",
                    remediation="Deduplicate StatefulHunkSpan entries.",
                ))
            continue
        cand_by_idx[ch.hunk_index] = ch

    auth_by_idx = {h.hunk_index: h for h in authoritative}
    for idx in sorted(set(cand_by_idx) - set(auth_by_idx)):
        msg = f"Receipt hunk #{idx} is absent from diff for {file_path!r}."
        violations.append(
            AnchorViolation(
                code="DIFF_HUNK_MISMATCH",
                file_path=file_path,
                hunk_index=idx,
                message=msg,
                remediation="Re-anchor receipt against current commit diff.",
            ))

    merged: list[StatefulHunkSpan] = []
    for ah in authoritative:
        ch = cand_by_idx.get(ah.hunk_index)
        if ch is None:
            msg = (f"Diff hunk #{ah.hunk_index} missing from receipt hunks "
                   f"for {file_path!r}.")
            violations.append(
                AnchorViolation(
                    code="DIFF_HUNK_MISMATCH",
                    file_path=file_path,
                    hunk_index=ah.hunk_index,
                    message=msg,
                    remediation="Include all diff hunks in receipt coverage.",
                ))
            merged.append(ah)
            continue
        sig_a = (ah.old_start, ah.old_count, ah.new_start, ah.new_count,
                 ah.pre_removed_lines, ah.post_added_lines, ah.is_file_deletion)
        sig_c = (ch.old_start, ch.old_count, ch.new_start, ch.new_count,
                 ch.pre_removed_lines, ch.post_added_lines, ch.is_file_deletion)
        if sig_a != sig_c:
            msg = (f"Receipt hunk #{ah.hunk_index} disagrees with diff for "
                   f"{file_path!r}.")
            violations.append(
                AnchorViolation(
                    code="DIFF_HUNK_MISMATCH",
                    file_path=file_path,
                    hunk_index=ah.hunk_index,
                    message=msg,
                    remediation="Refresh stateful_hunks from the current diff.",
                ))
            merged.append(ah)
            continue
        merged.append(replace(ah, ring=ch.ring))
    return tuple(merged)


def index_exemptions(
    disp: FileCoverageDisposition,
    known_hunks: set[int],
    violations: list[AnchorViolation],
) -> dict[int, ApprovedHunkExemption]:
    """Indexes and validates exemption paths, indices, and uniqueness."""
    indexed: dict[int, ApprovedHunkExemption] = {}
    fp = disp.file_path
    for ex in disp.exemptions:
        hi = ex.hunk_index
        if ex.file_path != fp:
            msg = f"Exemption targets {ex.file_path!r}, expected {fp!r}."
            violations.append(
                AnchorViolation(
                    code="EXEMPTION_PATH_MISMATCH",
                    file_path=fp,
                    hunk_index=hi,
                    message=msg,
                    remediation="Attach exemptions only to the matching file.",
                ))
        elif hi not in known_hunks:
            msg = (f"Exemption references absent hunk #{hi} "
                   f"(valid: {sorted(known_hunks)}).")
            violations.append(
                AnchorViolation(
                    code="UNKNOWN_EXEMPTION_HUNK",
                    file_path=fp,
                    hunk_index=hi,
                    message=msg,
                    remediation="Re-index or remove stale hunk exemptions.",
                ))
        elif hi in indexed:
            violations.append(
                AnchorViolation(
                    code="DUPLICATE_EXEMPTION",
                    file_path=fp,
                    hunk_index=hi,
                    message=f"Duplicate exemption for hunk #{hi}.",
                    remediation="Keep at most one exemption per hunk_index.",
                ))
        else:
            indexed[hi] = ex
    return indexed


def accept_hunk_exemption(
    hunk: StatefulHunkSpan,
    ex: ApprovedHunkExemption,
    violations: list[AnchorViolation],
) -> bool:
    """Returns True iff `ex` is a verified exemption for a non-Ring-1 hunk."""
    hi = hunk.hunk_index
    fp = hunk.file_path
    if hunk.is_ring1 or ex.ring == "ring1":
        msg = (f"Ring-1 exemption forbidden on hunk #{hi} "
               f"(hunk={hunk.ring!r}, exemption={ex.ring!r}).")
        violations.append(
            AnchorViolation(
                code="RING1_EXEMPTION_FORBIDDEN",
                file_path=fp,
                hunk_index=hi,
                message=msg,
                remediation="Attach a verified formal symbol anchor instead.",
            ))
        return False
    if not ex.stage2_verified:
        violations.append(
            AnchorViolation(
                code="UNVERIFIED_EXEMPTION",
                file_path=fp,
                hunk_index=hi,
                message=f"Exemption for hunk #{hi} is not Stage-2 verified.",
                remediation="Verify this non-Ring-1 exemption with Stage-2.",
            ))
        return False
    return True


__all__ = [
    "accept_hunk_exemption",
    "check_degraded_disposition",
    "check_diff_metadata_parity",
    "collect_hunk_indices",
    "index_exemptions",
    "reconcile_hunks_with_diff",
]
