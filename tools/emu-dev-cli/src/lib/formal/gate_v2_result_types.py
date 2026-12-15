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
"""Pure zero-I/O boundary evidence, config, and result DTOs for Gate v2."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from lib.commit_provider_types import DEFAULT_MAX_BLOB_BYTES
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import (
    normalize_relative_path,
    require_bool,
    require_int,
    require_nonempty_str,
)
from lib.formal.coverage_map_types import FileCoverageDisposition
from lib.formal.gate_v2_artifact_types import (
    SolverDispatchResult,
    SolverTimeoutPolicy,
)
from lib.formal.gate_v2_coordinator_primitives import (
    DEFAULT_CONTEXT_WINDOW_RADIUS,
    DEFAULT_ENGINES_ORDER,
    EscalationState,
    MAX_ENCLOSING_CONTEXT_CHARS,
    MAX_FORMAL_ATTEMPTS,
    ProofPathKind,
    Stage2AuditKind,
    coerce_state_gate_mode,
    freeze_string_tuple,
    normalize_audit_kind,
    normalize_escalation_state,
    normalize_proof_path_kind,
    resolve_expected_review_verdict_filename,
    validate_text_no_nul,
)
from lib.formal.receipt_primitives import (
    FormalEngine,
    MIN_BOUNDARY_REASON_LEN,
    StateGateMode,
    VerifiedMode,
    deep_freeze_json_value,
    normalize_engine,
    normalize_git_oid,
    normalize_optional_git_oid,
    normalize_verified_mode,
)
from lib.formal.receipt_provenance_types import AuthoringFileProvenance
from lib.formal.receipt_result_types import LastVerifiedFormalReceiptRecord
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
class CommitBoundaryEvidence:
    """Single-commit `parent(C_i)..C_i` `DegradedBoundary` check result."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    parent_sha: str | None
    has_test_delta: bool
    changed_test_files: tuple[str, ...] = ()
    red_green_verdict_bound: bool = False
    red_green_status: str = ""
    red_green_reject_reasons: tuple[str, ...] = ()
    single_commit_changed_files: tuple[str, ...] = ()
    missing_reason: str = ""
    is_root_commit: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "commit_sha",
            normalize_git_oid(self.commit_sha, label="commit_sha"))
        object.__setattr__(
            self, "parent_sha",
            normalize_optional_git_oid(self.parent_sha, label="parent_sha"))
        object.__setattr__(
            self, "has_test_delta",
            require_bool(self.has_test_delta, label="has_test_delta"))
        object.__setattr__(
            self, "changed_test_files",
            tuple(
                sorted({
                    normalize_relative_path(p, label="changed_test_files")
                    for p in self.changed_test_files
                })))
        object.__setattr__(
            self, "red_green_verdict_bound",
            require_bool(self.red_green_verdict_bound,
                         label="red_green_verdict_bound"))
        object.__setattr__(
            self, "red_green_status",
            validate_text_no_nul(self.red_green_status,
                                 label="red_green_status").strip())
        object.__setattr__(
            self, "red_green_reject_reasons",
            freeze_string_tuple(self.red_green_reject_reasons,
                                label="red_green_reject_reasons"))
        object.__setattr__(
            self, "single_commit_changed_files",
            tuple(
                sorted({
                    normalize_relative_path(
                        p, label="single_commit_changed_files")
                    for p in self.single_commit_changed_files
                })))
        object.__setattr__(
            self, "missing_reason",
            validate_text_no_nul(self.missing_reason,
                                 label="missing_reason").strip())
        object.__setattr__(
            self, "is_root_commit",
            require_bool(self.is_root_commit, label="is_root_commit"))

    @property
    def satisfies_boundary(self) -> bool:
        """True iff single-commit test delta or exact-SHA `RedGreenVerdict`."""
        return self.has_test_delta or self.red_green_verdict_bound


@dataclass(frozen=True)
class FileCoordinationRecord:
    """Deep-frozen outcome for one stateful or self-modified file."""

    __hash__ = None  # type: ignore[assignment]

    file_path: str
    resolution_path: ProofPathKind
    disposition: FileCoverageDisposition | None
    engine: FormalEngine = "none"
    attempts_used: int = 0
    stage2_audited: bool = False
    stage2_audit_kind: Stage2AuditKind | None = None
    stage2_audit_reason: str = ""
    solver_result: SolverDispatchResult | None = None
    has_counterexample: bool = False
    counterexample_summary: str = ""
    verifier_self_modification: bool = False
    authoring_provenance: AuthoringFileProvenance | None = None
    blocking_reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (self.disposition is not None
                and not isinstance(self.disposition, FileCoverageDisposition)):
            raise ValueError(
                "disposition must be FileCoverageDisposition or None.")
        if (self.solver_result is not None
                and not isinstance(self.solver_result, SolverDispatchResult)):
            raise ValueError(
                "solver_result must be SolverDispatchResult or None.")
        if (self.authoring_provenance is not None and not isinstance(
                self.authoring_provenance, AuthoringFileProvenance)):
            raise ValueError(
                "authoring_provenance must be AuthoringFileProvenance or None."
            )
        ak = (None if self.stage2_audit_kind is None else normalize_audit_kind(
            self.stage2_audit_kind, label="stage2_audit_kind"))
        object.__setattr__(
            self, "file_path",
            normalize_relative_path(self.file_path, label="file_path"))
        object.__setattr__(
            self, "resolution_path",
            normalize_proof_path_kind(self.resolution_path,
                                      label="resolution_path"))
        object.__setattr__(self, "engine",
                           normalize_engine(self.engine, label="engine"))
        object.__setattr__(
            self, "attempts_used",
            require_int(self.attempts_used, label="attempts_used", minimum=0))
        object.__setattr__(
            self, "stage2_audited",
            require_bool(self.stage2_audited, label="stage2_audited"))
        object.__setattr__(self, "stage2_audit_kind", ak)
        object.__setattr__(
            self, "stage2_audit_reason",
            validate_text_no_nul(self.stage2_audit_reason,
                                 label="stage2_audit_reason").strip())
        object.__setattr__(
            self, "has_counterexample",
            require_bool(self.has_counterexample, label="has_counterexample"))
        object.__setattr__(
            self, "counterexample_summary",
            validate_text_no_nul(self.counterexample_summary,
                                 label="counterexample_summary").strip())
        object.__setattr__(
            self, "verifier_self_modification",
            require_bool(self.verifier_self_modification,
                         label="verifier_self_modification"))
        object.__setattr__(
            self, "blocking_reasons",
            freeze_string_tuple(self.blocking_reasons,
                                label="blocking_reasons"))
        object.__setattr__(
            self, "warnings",
            freeze_string_tuple(self.warnings, label="warnings"))


@dataclass(frozen=True)
class FormalCoordinatorConfig:
    """Configuration controlling `GateV2FormalCoordinator`."""

    state_gate_mode: StateGateMode = "ENFORCE"
    can_mutate_remote: bool = False
    max_formal_attempts: int = MAX_FORMAL_ATTEMPTS
    timeouts: SolverTimeoutPolicy = field(default_factory=SolverTimeoutPolicy)
    allow_unverified_state_reason: str = ""
    verify_spec_hygiene: bool = True
    require_boundary_evidence: bool = True
    min_boundary_reason_len: int = MIN_BOUNDARY_REASON_LEN
    persist_receipt: bool = True
    persist_history: bool = True
    trust_cached_scope_audit: bool = False
    context_window_radius: int = DEFAULT_CONTEXT_WINDOW_RADIUS
    max_context_chars: int = MAX_ENCLOSING_CONTEXT_CHARS
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES
    engines_search_order: tuple[FormalEngine, ...] = DEFAULT_ENGINES_ORDER
    anchor_checker: StateAnchorChecker = field(
        default_factory=StateAnchorChecker)
    fsync: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.timeouts, SolverTimeoutPolicy):
            raise ValueError("timeouts must be a SolverTimeoutPolicy.")
        if not isinstance(self.anchor_checker, StateAnchorChecker):
            raise ValueError("anchor_checker must be a StateAnchorChecker.")
        engines = tuple(
            normalize_engine(e, label="engines_search_order")
            for e in self.engines_search_order)
        if not engines:
            raise ValueError("engines_search_order must be non-empty.")
        object.__setattr__(self, "state_gate_mode",
                           coerce_state_gate_mode(self.state_gate_mode))
        for flag in (
                "can_mutate_remote",
                "verify_spec_hygiene",
                "require_boundary_evidence",
                "persist_receipt",
                "persist_history",
                "trust_cached_scope_audit",
                "fsync",
        ):
            object.__setattr__(self, flag,
                               require_bool(getattr(self, flag), label=flag))
        object.__setattr__(
            self, "allow_unverified_state_reason",
            validate_text_no_nul(
                self.allow_unverified_state_reason,
                label="allow_unverified_state_reason").strip())
        for attr, minimum in (
            ("max_formal_attempts", 1),
            ("min_boundary_reason_len", 1),
            ("context_window_radius", 0),
            ("max_context_chars", 64),
            ("max_blob_bytes", 1),
        ):
            object.__setattr__(
                self, attr,
                require_int(getattr(self, attr), label=attr, minimum=minimum))
        object.__setattr__(self, "engines_search_order", engines)

    @property
    def expected_review_verdict_filename(self) -> str:
        """Verdict filename selected solely via `can_mutate_remote`."""
        return resolve_expected_review_verdict_filename(self.can_mutate_remote)


@dataclass(frozen=True)
class FormalCoordinatorResult:
    """Deep-frozen outcome produced by `GateV2FormalCoordinator`."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    parent_sha: str | None
    state_gate_mode: StateGateMode
    can_mutate_remote: bool
    expected_review_verdict_filename: str
    receipt: FormalProofReceipt
    passed: bool
    blocked: bool
    escalation_state: EscalationState
    verified_mode: VerifiedMode
    would_block_under_enforce: bool
    state_surface_verdict: StateSurfaceVerdict
    spec_hygiene_result: FormalSpecHygieneResult | None = None
    boundary_evidence: CommitBoundaryEvidence | None = None
    file_records: tuple[FileCoordinationRecord, ...] = ()
    banners: tuple[str, ...] = ()
    blocking_reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    receipt_path: str | None = None
    history_record: LastVerifiedFormalReceiptRecord | None = None
    stage_funnel: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.receipt, FormalProofReceipt):
            raise ValueError("receipt must be a FormalProofReceipt.")
        if not isinstance(self.state_surface_verdict, StateSurfaceVerdict):
            raise ValueError(
                "state_surface_verdict must be a StateSurfaceVerdict.")
        if (self.spec_hygiene_result is not None and not isinstance(
                self.spec_hygiene_result, FormalSpecHygieneResult)):
            raise ValueError(
                "spec_hygiene_result must be FormalSpecHygieneResult or None.")
        if (self.boundary_evidence is not None and not isinstance(
                self.boundary_evidence, CommitBoundaryEvidence)):
            raise ValueError(
                "boundary_evidence must be CommitBoundaryEvidence or None.")
        if (self.history_record is not None and not isinstance(
                self.history_record, LastVerifiedFormalReceiptRecord)):
            raise ValueError(
                "history_record must be LastVerifiedFormalReceiptRecord or "
                "None.")
        if self.receipt_path is not None:
            object.__setattr__(
                self, "receipt_path",
                validate_text_no_nul(self.receipt_path,
                                     label="receipt_path").strip() or None)
        if not isinstance(self.stage_funnel, Mapping):
            raise ValueError("stage_funnel must be a mapping.")
        object.__setattr__(
            self, "commit_sha",
            normalize_git_oid(self.commit_sha, label="commit_sha"))
        object.__setattr__(
            self, "parent_sha",
            normalize_optional_git_oid(self.parent_sha, label="parent_sha"))
        object.__setattr__(self, "state_gate_mode",
                           coerce_state_gate_mode(self.state_gate_mode))
        object.__setattr__(
            self, "verified_mode",
            normalize_verified_mode(self.verified_mode, label="verified_mode"))
        object.__setattr__(self, "escalation_state",
                           normalize_escalation_state(self.escalation_state))
        object.__setattr__(
            self, "expected_review_verdict_filename",
            require_nonempty_str(
                self.expected_review_verdict_filename,
                label="expected_review_verdict_filename").strip())
        for flag in (
                "can_mutate_remote",
                "passed",
                "blocked",
                "would_block_under_enforce",
        ):
            object.__setattr__(self, flag,
                               require_bool(getattr(self, flag), label=flag))
        if self.passed == self.blocked:
            raise ValueError(
                f"Inconsistent FormalCoordinatorResult: passed={self.passed!r} "
                f"and blocked={self.blocked!r} must be mutually exclusive.")
        if (isinstance(self.file_records, (str, bytes, bytearray, Mapping))
                or not isinstance(self.file_records, Iterable)):
            raise ValueError(
                "file_records must be a sequence of FileCoordinationRecord.")
        recs = tuple(self.file_records)
        for idx, rec in enumerate(recs):
            if not isinstance(rec, FileCoordinationRecord):
                raise ValueError(
                    f"file_records[{idx}] must be FileCoordinationRecord, "
                    f"got {type(rec).__name__}.")
        object.__setattr__(self, "file_records", recs)
        object.__setattr__(self, "banners",
                           freeze_string_tuple(self.banners, label="banners"))
        object.__setattr__(
            self, "blocking_reasons",
            freeze_string_tuple(self.blocking_reasons,
                                label="blocking_reasons"))
        object.__setattr__(
            self, "warnings",
            freeze_string_tuple(self.warnings, label="warnings"))
        object.__setattr__(
            self, "stage_funnel",
            deep_freeze_json_value(self.stage_funnel, label="stage_funnel"))


__all__ = [
    "CommitBoundaryEvidence",
    "FileCoordinationRecord",
    "FormalCoordinatorConfig",
    "FormalCoordinatorResult",
]
