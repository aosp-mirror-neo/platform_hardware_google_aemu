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
"""Pure zero-I/O specialist and Stage-2 verifier request/response types."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, runtime_checkable

from lib.formal.anchor_primitives import (
    ProofMode,
    normalize_relative_path,
    require_bool,
    require_int,
)
from lib.formal.anchor_types import ApprovedHunkExemption, SymbolAnchor
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.gate_v2_artifact_types import (
    LeanProofArtifact,
    SmtProofArtifact,
    SolverDispatchResult,
    TlcProofArtifact,
)
from lib.formal.gate_v2_coordinator_primitives import (
    MAX_FORMAL_ATTEMPTS,
    ProofPathKind,
    SpecialistProposalKind,
    Stage2AuditKind,
    Stage2DecisionVerdict,
    build_stage2_exemption_schema,
    coerce_state_gate_mode,
    freeze_string_tuple,
    normalize_audit_kind,
    normalize_proof_path_kind,
    normalize_proposal_kind,
    normalize_stage2_verdict,
    validate_text_no_nul,
)
from lib.formal.gate_v2_solver_protocols import EnclosingFileContext
from lib.formal.receipt_primitives import (
    FormalEngine,
    StateGateMode,
    deep_freeze_json_value,
    normalize_engine,
    normalize_git_oid,
    normalize_optional_git_oid,
    normalize_verified_mode,
)
from lib.formal.state_surface_types import StateSurfaceFileDecision

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class SpecialistFileRequest:
    """Async Stage-1 specialist request for a single stateful file."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    parent_sha: str | None
    file_decision: StateSurfaceFileDecision
    diff_span: FileDiffLineSpans | None
    enclosing_context: EnclosingFileContext
    attempt_index: int = 1
    max_attempts: int = MAX_FORMAL_ATTEMPTS
    previous_error: str = ""
    state_gate_mode: StateGateMode = "ENFORCE"

    def __post_init__(self) -> None:
        sha = normalize_git_oid(self.commit_sha, label="commit_sha")
        parent = normalize_optional_git_oid(self.parent_sha,
                                            label="parent_sha")
        att = require_int(self.attempt_index, label="attempt_index", minimum=1)
        mx = require_int(self.max_attempts, label="max_attempts", minimum=1)
        if att > mx:
            raise ValueError(
                f"attempt_index ({att}) cannot exceed max_attempts ({mx}).")
        prev = validate_text_no_nul(self.previous_error,
                                    label="previous_error").strip()
        mode = coerce_state_gate_mode(self.state_gate_mode)
        object.__setattr__(self, "commit_sha", sha)
        object.__setattr__(self, "parent_sha", parent)
        object.__setattr__(self, "attempt_index", att)
        object.__setattr__(self, "max_attempts", mx)
        object.__setattr__(self, "previous_error", prev)
        object.__setattr__(self, "state_gate_mode", mode)


@dataclass(frozen=True)
class SpecialistFileProposal:
    """Structured Stage-1 specialist output for one stateful file."""

    __hash__ = None  # type: ignore[assignment]

    file_path: str
    kind: SpecialistProposalKind
    proof_mode: ProofMode
    engine: FormalEngine = "none"
    old_path: str | None = None
    is_file_deletion: bool = False
    anchors: tuple[SymbolAnchor, ...] = ()
    exemptions: tuple[ApprovedHunkExemption, ...] = ()
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    boundary_reason: str = ""
    exemption_reason: str = ""
    counterexample_summary: str = ""
    tlc_artifact: TlcProofArtifact | None = None
    smt_artifact: SmtProofArtifact | None = None
    lean_artifact: LeanProofArtifact | None = None
    pre_verified_solver_result: SolverDispatchResult | None = None
    blocking_findings: tuple[str, ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        fp = normalize_relative_path(self.file_path, label="file_path")
        old = (normalize_relative_path(self.old_path, label="old_path")
               if self.old_path is not None else None)
        anchors = tuple(self.anchors)
        for idx, item in enumerate(anchors):
            if not isinstance(item, SymbolAnchor):
                raise ValueError(f"anchors[{idx}] must be SymbolAnchor.")
        exemptions = tuple(self.exemptions)
        for idx, item in enumerate(exemptions):
            if not isinstance(item, ApprovedHunkExemption):
                raise ValueError(
                    f"exemptions[{idx}] must be ApprovedHunkExemption.")
        object.__setattr__(self, "file_path", fp)
        object.__setattr__(self, "old_path", old)
        object.__setattr__(self, "kind",
                           normalize_proposal_kind(self.kind, label="kind"))
        object.__setattr__(
            self, "proof_mode",
            normalize_verified_mode(self.proof_mode, label="proof_mode"))
        object.__setattr__(self, "engine",
                           normalize_engine(self.engine, label="engine"))
        for flag in (
                "is_file_deletion",
                "is_constant_state_reset",
                "has_domain_restriction",
        ):
            object.__setattr__(self, flag,
                               require_bool(getattr(self, flag), label=flag))
        object.__setattr__(self, "anchors", anchors)
        object.__setattr__(self, "exemptions", exemptions)
        for text_field in (
                "boundary_reason",
                "exemption_reason",
                "counterexample_summary",
                "notes",
        ):
            val = validate_text_no_nul(getattr(self, text_field),
                                       label=text_field).strip()
            object.__setattr__(self, text_field, val)
        for attr, cls in (
            ("tlc_artifact", TlcProofArtifact),
            ("smt_artifact", SmtProofArtifact),
            ("lean_artifact", LeanProofArtifact),
            ("pre_verified_solver_result", SolverDispatchResult),
        ):
            val = getattr(self, attr)
            if val is not None and not isinstance(val, cls):
                raise ValueError(f"{attr} must be {cls.__name__} or None.")
        object.__setattr__(
            self, "blocking_findings",
            freeze_string_tuple(self.blocking_findings,
                                label="blocking_findings"))

    @property
    def requires_stage2_scope_audit(self) -> bool:
        """Returns True if constant reset or domain restriction is flagged."""
        return self.is_constant_state_reset or self.has_domain_restriction

    @property
    def proof_artifact_mismatch(self) -> str:
        """Returns why the attached proof artifact contradicts this claim.

        Empty when at most one artifact is attached and it proves `proof_mode`
        with the declared `engine` (an undeclared `'none'` engine matches any).
        """
        attached = [(engine, artifact) for engine, artifact in (
            ("tlc", self.tlc_artifact),
            ("smt", self.smt_artifact),
            ("lean", self.lean_artifact),
        ) if artifact is not None]
        if not attached:
            return ""
        if len(attached) > 1:
            names = ", ".join(f"{engine}_artifact" for engine, _ in attached)
            return (f"attaches {len(attached)} proof artifacts ({names}); "
                    "expected at most one.")
        engine, artifact = attached[0]
        if artifact.mode != self.proof_mode:
            return (f"{engine}_artifact proves {artifact.mode!r} but "
                    f"proof_mode is {self.proof_mode!r}.")
        if self.engine not in ("none", engine):
            return (f"engine {self.engine!r} does not match the attached "
                    f"{engine}_artifact.")
        return ""


@dataclass(frozen=True)
class Stage2AuditRequest:
    """Async Stage-2 `ExemptionVerifier` scope or Ring-2 audit request."""

    __hash__ = None  # type: ignore[assignment]

    file_path: str
    commit_sha: str
    audit_kind: Stage2AuditKind
    source_path: ProofPathKind
    file_decision: StateSurfaceFileDecision
    diff_span: FileDiffLineSpans | None
    enclosing_context: EnclosingFileContext
    proof_mode: ProofMode
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    claimed_reason: str = ""
    anchors: tuple[SymbolAnchor, ...] = ()
    verifier_self_modification: bool = False
    output_schema: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        kind = normalize_audit_kind(self.audit_kind, label="audit_kind")
        schema_obj = (dict(self.output_schema) if self.output_schema else
                      build_stage2_exemption_schema(audit_kind=kind))
        object.__setattr__(
            self, "file_path",
            normalize_relative_path(self.file_path, label="file_path"))
        object.__setattr__(
            self, "commit_sha",
            normalize_git_oid(self.commit_sha, label="commit_sha"))
        object.__setattr__(self, "audit_kind", kind)
        object.__setattr__(
            self, "source_path",
            normalize_proof_path_kind(self.source_path, label="source_path"))
        object.__setattr__(
            self, "proof_mode",
            normalize_verified_mode(self.proof_mode, label="proof_mode"))
        for flag in (
                "is_constant_state_reset",
                "has_domain_restriction",
                "verifier_self_modification",
        ):
            object.__setattr__(self, flag,
                               require_bool(getattr(self, flag), label=flag))
        object.__setattr__(
            self, "claimed_reason",
            validate_text_no_nul(self.claimed_reason,
                                 label="claimed_reason").strip())
        anchors = tuple(self.anchors)
        for idx, item in enumerate(anchors):
            if not isinstance(item, SymbolAnchor):
                raise ValueError(f"anchors[{idx}] must be SymbolAnchor.")
        object.__setattr__(self, "anchors", anchors)
        object.__setattr__(
            self, "output_schema",
            deep_freeze_json_value(schema_obj, label="output_schema"))


@dataclass(frozen=True)
class Stage2AuditVerdict:
    """Deep-frozen outcome returned from `ExemptionVerifier` (fail-closed)."""

    file_path: str
    verdict: Stage2DecisionVerdict
    reason: str
    approved: bool
    audit_kind: Stage2AuditKind = "ring2_exemption"
    fail_closed_reason: str = ""
    schema_valid: bool = True

    def __post_init__(self) -> None:
        fp = normalize_relative_path(self.file_path, label="file_path")
        v = normalize_stage2_verdict(self.verdict, label="verdict")
        ok = require_bool(self.approved, label="approved")
        expected = v == "approve_exemption"
        if ok != expected:
            raise ValueError(
                f"Inconsistent Stage2AuditVerdict: verdict={v!r} requires "
                f"approved={expected!r}.")
        reason = validate_text_no_nul(self.reason, label="reason").strip()
        if ok and not reason:
            raise ValueError(
                "approve_exemption requires a non-empty audit reason.")
        s_ok = require_bool(self.schema_valid, label="schema_valid")
        if ok and not s_ok:
            raise ValueError("approve_exemption requires schema_valid=True.")
        object.__setattr__(self, "file_path", fp)
        object.__setattr__(self, "verdict", v)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "approved", ok)
        object.__setattr__(
            self, "audit_kind",
            normalize_audit_kind(self.audit_kind, label="audit_kind"))
        object.__setattr__(
            self, "fail_closed_reason",
            validate_text_no_nul(self.fail_closed_reason,
                                 label="fail_closed_reason").strip())
        object.__setattr__(self, "schema_valid", s_ok)


@runtime_checkable
class SpecialistRunner(Protocol):
    """Async Stage-1 specialist callable producing per-file proof proposals."""

    async def run(
        self,
        request: SpecialistFileRequest,
    ) -> SpecialistFileProposal | Mapping[str, Any]:
        """Generates a formal proof or exemption claim for one file."""


@runtime_checkable
class ExemptionVerifier(Protocol):
    """Async Stage-2 verifier auditing Ring-2 exemptions and proof scope."""

    async def verify(
        self,
        request: Stage2AuditRequest,
    ) -> Stage2AuditVerdict | Mapping[str, Any]:
        """Returns `approve_exemption` or `reject_exemption` verdict."""


__all__ = [
    "ExemptionVerifier",
    "SpecialistFileProposal",
    "SpecialistFileRequest",
    "SpecialistRunner",
    "Stage2AuditRequest",
    "Stage2AuditVerdict",
]
