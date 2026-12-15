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
"""Pure zero-I/O immutable evaluation and outcome records for upload gate."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from core.errors import FormalGateError
from lib.formal.anchor_primitives import (
    normalize_relative_path,
    require_bool,
    require_int,
    require_nonempty_str,
    require_str,
)
from lib.formal.normalizer_types import NormalizationFallbackReason
from lib.formal.receipt_schema import (
    B2CarryForwardDecision,
    FormalProofReceipt,
    ReceiptValidationIssue,
    ReceiptValidationResult,
    StateGateMode,
    VerifiedMode,
    deep_freeze_json_value,
    normalize_git_oid,
    normalize_optional_git_oid,
    normalize_patch_id,
    normalize_path_frozenset,
    normalize_state_gate_mode,
    normalize_verified_mode,
)
from lib.formal.state_surface_types import StateSurfaceVerdict
from lib.formal.upload_gate_types import (
    B2FileStatus,
    B2PartitionKind,
    CommitUploadStatus,
    EMPTY_DETAILS_MAP,
    EMPTY_LINE_PAIRS_MAP,
    LinePair,
    VALID_B2_FILE_STATUSES,
    VALID_B2_PARTITIONS,
    VALID_UPLOAD_STATUSES,
    freeze_line_pairs_map,
)

__PURE_ZERO_IO__: Final[bool] = True


def _set_str_fields(obj: object, *names: str) -> None:
    for name in names:
        raw = require_str(getattr(obj, name), label=name).strip()
        object.__setattr__(obj, name, raw)


def _set_bool_fields(obj: object, *names: str) -> None:
    for name in names:
        object.__setattr__(obj, name,
                           require_bool(getattr(obj, name), label=name))


def _set_path_sets(obj: object, *names: str) -> None:
    for name in names:
        val = normalize_path_frozenset(getattr(obj, name), label=name)
        object.__setattr__(obj, name, val)


@dataclass(frozen=True)
class B2FileEvaluation:
    """Deep-frozen diagnostic record for one file checked by `B2InterdiffGate`."""

    file_path: str
    partition: B2PartitionKind
    status: B2FileStatus
    detail: str = ""
    origin_blob_oid: str | None = None
    candidate_blob_oid: str | None = None
    fallback_reason: NormalizationFallbackReason | None = None
    aligned_line_pairs_count: int = 0

    def __post_init__(self) -> None:
        if self.partition not in VALID_B2_PARTITIONS:
            raise ValueError(f"Invalid partition={self.partition!r}.")
        if self.status not in VALID_B2_FILE_STATUSES:
            raise ValueError(f"Invalid status={self.status!r}.")
        if (self.fallback_reason is not None and not isinstance(
                self.fallback_reason, NormalizationFallbackReason)):
            raise TypeError(
                "fallback_reason must be NormalizationFallbackReason | None.")
        object.__setattr__(
            self, "file_path",
            normalize_relative_path(self.file_path, label="file_path"))
        _set_str_fields(self, "detail")
        object.__setattr__(
            self, "origin_blob_oid",
            normalize_optional_git_oid(self.origin_blob_oid,
                                       label="origin_blob_oid"))
        object.__setattr__(
            self, "candidate_blob_oid",
            normalize_optional_git_oid(self.candidate_blob_oid,
                                       label="candidate_blob_oid"))
        object.__setattr__(
            self, "aligned_line_pairs_count",
            require_int(self.aligned_line_pairs_count,
                        label="aligned_line_pairs_count",
                        minimum=0))

    def to_dict(self) -> dict[str, Any]:
        """Serializes this evaluation into a deterministic JSON dict."""
        reason = (None if self.fallback_reason is None else
                  self.fallback_reason.value)
        return {
            "aligned_line_pairs_count": self.aligned_line_pairs_count,
            "candidate_blob_oid": self.candidate_blob_oid,
            "detail": self.detail,
            "fallback_reason": reason,
            "file_path": self.file_path,
            "origin_blob_oid": self.origin_blob_oid,
            "partition": self.partition,
            "status": self.status,
        }


@dataclass(frozen=True)
class B2InterdiffEvaluation:
    """Deep-frozen result of evaluating `B2InterdiffGate` on a candidate SHA."""

    __hash__ = None  # type: ignore[assignment]

    decision: B2CarryForwardDecision
    origin_commit_sha: str
    candidate_commit_sha: str
    origin_parent_sha: str | None = None
    candidate_parent_sha: str | None = None
    error_code: str = ""
    remediation: str = ""
    origin_patch_id: str = ""
    candidate_patch_id: str = ""
    origin_aggregate_mode: VerifiedMode = "state_transition_proof"
    file_evaluations: tuple[B2FileEvaluation, ...] = ()
    aligned_post_pairs_by_file: Mapping[str, tuple[LinePair, ...]] = field(
        default_factory=lambda: EMPTY_LINE_PAIRS_MAP)
    aligned_pre_pairs_by_file: Mapping[str, tuple[LinePair, ...]] = field(
        default_factory=lambda: EMPTY_LINE_PAIRS_MAP)
    sensitivity_closure: frozenset[str] = frozenset()
    origin_surface_files: frozenset[str] = frozenset()
    unchecked_candidate_files: frozenset[str] = frozenset()
    candidate_changed_files: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.decision, B2CarryForwardDecision):
            raise ValueError(
                "Invalid decision: expected B2CarryForwardDecision.")
        object.__setattr__(
            self, "origin_commit_sha",
            normalize_git_oid(self.origin_commit_sha,
                              label="origin_commit_sha"))
        object.__setattr__(
            self, "candidate_commit_sha",
            normalize_git_oid(self.candidate_commit_sha,
                              label="candidate_commit_sha"))
        object.__setattr__(
            self, "origin_parent_sha",
            normalize_optional_git_oid(self.origin_parent_sha,
                                       label="origin_parent_sha"))
        object.__setattr__(
            self, "candidate_parent_sha",
            normalize_optional_git_oid(self.candidate_parent_sha,
                                       label="candidate_parent_sha"))
        _set_str_fields(self, "error_code", "remediation")
        object.__setattr__(
            self, "origin_patch_id",
            normalize_patch_id(self.origin_patch_id, label="origin_patch_id"))
        object.__setattr__(
            self, "candidate_patch_id",
            normalize_patch_id(self.candidate_patch_id,
                               label="candidate_patch_id"))
        object.__setattr__(
            self, "origin_aggregate_mode",
            normalize_verified_mode(self.origin_aggregate_mode,
                                    label="origin_aggregate_mode"))
        object.__setattr__(self, "file_evaluations",
                           tuple(self.file_evaluations))
        object.__setattr__(
            self, "aligned_post_pairs_by_file",
            freeze_line_pairs_map(self.aligned_post_pairs_by_file,
                                  label="aligned_post_pairs_by_file"))
        object.__setattr__(
            self, "aligned_pre_pairs_by_file",
            freeze_line_pairs_map(self.aligned_pre_pairs_by_file,
                                  label="aligned_pre_pairs_by_file"))
        _set_path_sets(self, "sensitivity_closure", "origin_surface_files",
                       "unchecked_candidate_files", "candidate_changed_files")

    @property
    def allowed(self) -> bool:
        """Returns True iff `B2` carry-forward is approved."""
        return self.decision.allowed

    @property
    def is_rebase(self) -> bool:
        """Returns True iff candidate parent differs from origin parent."""
        return self.origin_parent_sha != self.candidate_parent_sha

    @property
    def requires_boundary_precondition(self) -> bool:
        """Returns True when origin lattice-meet is `inconclusive_boundary`."""
        return self.origin_aggregate_mode == "inconclusive_boundary"


@dataclass(frozen=True)
class CommitBoundaryCheckResult:
    """Result of checking single-commit `parent(C)..C` boundary evidence."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    parent_sha: str | None
    passed: bool
    has_test_delta: bool
    test_delta_files: tuple[str, ...] = ()
    red_green_verdict_bound: bool = False
    boundary_evidence_commit_sha: str | None = None
    issues: tuple[ReceiptValidationIssue, ...] = ()

    def __post_init__(self) -> None:
        c_sha = normalize_git_oid(self.commit_sha, label="commit_sha")
        ev_sha = normalize_optional_git_oid(
            self.boundary_evidence_commit_sha,
            label="boundary_evidence_commit_sha")
        if ev_sha is not None and ev_sha != c_sha:
            raise ValueError(
                f"boundary_evidence_commit_sha {ev_sha!r} != {c_sha!r}.")
        files = tuple(
            sorted({
                normalize_relative_path(fp, label="test_delta_files")
                for fp in self.test_delta_files
            }))
        object.__setattr__(self, "commit_sha", c_sha)
        object.__setattr__(
            self, "parent_sha",
            normalize_optional_git_oid(self.parent_sha, label="parent_sha"))
        _set_bool_fields(self, "passed", "has_test_delta",
                         "red_green_verdict_bound")
        object.__setattr__(self, "test_delta_files", files)
        object.__setattr__(self, "boundary_evidence_commit_sha", ev_sha)
        object.__setattr__(self, "issues", tuple(self.issues))

    def blocking_issues(
        self,
        require_evidence: bool = True,
    ) -> tuple[ReceiptValidationIssue, ...]:
        """Returns boundary issues that block under the evidence policy."""
        if require_evidence:
            return self.issues
        return tuple(
            i for i in self.issues if i.code != "MISSING_BOUNDARY_EVIDENCE")


@dataclass(frozen=True)
class CommitUploadCheckOutcome:
    """Deep-frozen outcome for one commit evaluated by the upload gate."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    parent_sha: str | None
    passed: bool
    status: CommitUploadStatus
    verified_mode: VerifiedMode | None = None
    hygiene_ok: bool = True
    hygiene_violations: tuple[str, ...] = ()
    stray_spec_paths: tuple[str, ...] = ()
    receipt: FormalProofReceipt | None = None
    receipt_path_used: str = ""
    wrote_through_receipt: bool = False
    validation_result: ReceiptValidationResult | None = None
    b2_evaluation: B2InterdiffEvaluation | None = None
    state_surface_verdict: StateSurfaceVerdict | None = None
    boundary_check: CommitBoundaryCheckResult | None = None
    error_code: str = ""
    message: str = ""
    remediation: str = ""
    details: Mapping[str,
                     Any] = field(default_factory=lambda: EMPTY_DETAILS_MAP)

    def __post_init__(self) -> None:
        if self.status not in VALID_UPLOAD_STATUSES:
            raise ValueError(f"Invalid status={self.status!r}.")
        object.__setattr__(
            self, "commit_sha",
            normalize_git_oid(self.commit_sha, label="commit_sha"))
        object.__setattr__(
            self, "parent_sha",
            normalize_optional_git_oid(self.parent_sha, label="parent_sha"))
        mode = (None if self.verified_mode is None else normalize_verified_mode(
            self.verified_mode, label="verified_mode"))
        object.__setattr__(self, "verified_mode", mode)
        _set_bool_fields(self, "passed", "hygiene_ok", "wrote_through_receipt")
        object.__setattr__(self, "hygiene_violations",
                           tuple(str(v) for v in self.hygiene_violations))
        object.__setattr__(self, "stray_spec_paths",
                           tuple(str(p) for p in self.stray_spec_paths))
        object.__setattr__(
            self, "receipt_path_used",
            require_str(self.receipt_path_used, label="receipt_path_used"))
        _set_str_fields(self, "error_code", "message", "remediation")
        object.__setattr__(
            self, "details",
            deep_freeze_json_value(self.details, label="details"))

    def to_dict(self) -> dict[str, Any]:
        """Serializes the commit outcome into a deterministic summary dict."""
        return {
            "commit_sha": self.commit_sha,
            "error_code": self.error_code,
            "hygiene_ok": self.hygiene_ok,
            "hygiene_violations": list(self.hygiene_violations),
            "message": self.message,
            "parent_sha": self.parent_sha,
            "passed": self.passed,
            "receipt_path_used": self.receipt_path_used,
            "remediation": self.remediation,
            "status": self.status,
            "stray_spec_paths": list(self.stray_spec_paths),
            "verified_mode": self.verified_mode,
            "wrote_through_receipt": self.wrote_through_receipt,
        }


@dataclass(frozen=True)
class StackUploadVerificationResult:
    """Deep-frozen result for `verify_stack_upload_receipts(base..tip)`."""

    __hash__ = None  # type: ignore[assignment]

    base_sha: str | None
    tip_sha: str
    state_gate_mode: StateGateMode
    passed: bool
    commit_shas: tuple[str, ...] = ()
    commit_outcomes: tuple[CommitUploadCheckOutcome, ...] = ()
    error_code: str = ""
    summary: str = ""
    remediation: str = ""

    def __post_init__(self) -> None:
        base = (None
                if self.base_sha is None else self.base_sha.strip() or None)
        object.__setattr__(self, "base_sha", base)
        object.__setattr__(
            self, "tip_sha",
            require_nonempty_str(self.tip_sha, label="tip_sha").strip())
        object.__setattr__(
            self, "state_gate_mode",
            normalize_state_gate_mode(self.state_gate_mode,
                                      label="state_gate_mode"))
        _set_bool_fields(self, "passed")
        shas = tuple(
            normalize_git_oid(s, label="commit_shas") for s in self.commit_shas)
        object.__setattr__(self, "commit_shas", shas)
        object.__setattr__(self, "commit_outcomes", tuple(self.commit_outcomes))
        _set_str_fields(self, "error_code", "summary", "remediation")

    @property
    def blocked_commits(self) -> tuple[str, ...]:
        """Returns commit SHAs whose gate checks did not pass."""
        return tuple(o.commit_sha for o in self.commit_outcomes if not o.passed)

    @property
    def wrote_through_commits(self) -> tuple[str, ...]:
        """Returns commit SHAs whose receipts were written through to cache."""
        return tuple(o.commit_sha
                     for o in self.commit_outcomes
                     if o.wrote_through_receipt)

    def raise_for_failures(self) -> None:
        """Raises `FormalGateError` when `not self.passed`."""
        if self.passed:
            return
        raise FormalGateError(
            self.summary or "Stack formal upload verification failed.",
            error_code=self.error_code or "UPLOAD_GATE_BLOCKED",
            remediation=(self.remediation or
                         "Run formal verification for the blocked commit(s)."),
            details={
                "base_sha": self.base_sha,
                "blocked_commits": list(self.blocked_commits),
                "commit_count": len(self.commit_shas),
                "state_gate_mode": self.state_gate_mode,
                "tip_sha": self.tip_sha,
            },
        )

    def to_dict(self) -> dict[str, Any]:
        """Serializes this stack verification result to a JSON-safe dict."""
        return {
            "base_sha": self.base_sha,
            "blocked_commits": list(self.blocked_commits),
            "commit_outcomes": [o.to_dict() for o in self.commit_outcomes],
            "commit_shas": list(self.commit_shas),
            "error_code": self.error_code,
            "passed": self.passed,
            "remediation": self.remediation,
            "state_gate_mode": self.state_gate_mode,
            "summary": self.summary,
            "tip_sha": self.tip_sha,
            "wrote_through_commits": list(self.wrote_through_commits),
        }


__all__ = [
    "B2FileEvaluation",
    "B2InterdiffEvaluation",
    "CommitBoundaryCheckResult",
    "CommitUploadCheckOutcome",
    "StackUploadVerificationResult",
]
