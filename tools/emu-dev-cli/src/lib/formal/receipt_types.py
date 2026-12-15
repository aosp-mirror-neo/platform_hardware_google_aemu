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
"""Pure zero-I/O `AuthoringFileReceipt` and `FormalProofReceipt` dataclasses."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from lib.formal.anchor_primitives import (
    normalize_path_map,
    require_bool,
    require_int,
    require_nonempty_str,
    require_str,
)
from lib.formal.coverage_map_types import (
    FileCoverageDisposition,
    ReceiptCoverageMap,
)
from lib.formal.receipt_primitives import (
    EMPTY_COVERAGE_ALLOWED_MODES,
    RECEIPT_SCHEMA_VERSION,
    VerifiedMode,
    deep_freeze_json_value,
    normalize_dep_frozenset,
    normalize_git_oid,
    normalize_optional_git_oid,
    normalize_patch_id,
    normalize_path_frozenset,
    normalize_verified_mode,
    validate_disposition_mode_pair,
)
from lib.formal.receipt_provenance_types import (
    AuthoringFileProvenance,
    CarriedForwardReceiptProvenance,
    ImmutableOriginBaseline,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class AuthoringFileReceipt:
    """Cached per-file `B1` authoring-time proof or boundary receipt."""

    __hash__ = None  # type: ignore[assignment]

    provenance: AuthoringFileProvenance
    disposition: FileCoverageDisposition
    stage2_scope_audit_verified: bool = False
    stage2_scope_audit_reason: str = ""
    artifact_refs: tuple[str, ...] = ()
    created_at: str = ""
    schema_version: int = RECEIPT_SCHEMA_VERSION
    metadata: Mapping[str,
                      Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.provenance, AuthoringFileProvenance):
            raise ValueError("Invalid provenance: expected "
                             "AuthoringFileProvenance.")
        if not isinstance(self.disposition, FileCoverageDisposition):
            raise ValueError("Invalid disposition: expected "
                             "FileCoverageDisposition.")
        ver = require_int(self.schema_version,
                          label="schema_version",
                          minimum=1)
        if ver != RECEIPT_SCHEMA_VERSION:
            raise ValueError(f"Unsupported schema_version={ver}: expected "
                             f"{RECEIPT_SCHEMA_VERSION}.")
        prov = self.provenance
        disp = self.disposition
        validate_disposition_mode_pair(disp.disposition_kind,
                                       disp.proof_mode,
                                       file_path=disp.file_path)
        if prov.rel_path != disp.file_path:
            raise ValueError(
                f"Provenance rel_path {prov.rel_path!r} does not match "
                f"disposition file_path {disp.file_path!r}.")
        if prov.old_path != disp.old_path:
            raise ValueError(
                f"Provenance old_path {prov.old_path!r} does not match "
                f"disposition old_path {disp.old_path!r}.")
        if prov.is_deleted != disp.is_file_deletion:
            raise ValueError(
                f"Provenance is_deleted={prov.is_deleted} disagrees with "
                f"disposition is_file_deletion={disp.is_file_deletion}.")
        if prov.is_constant_state_reset != disp.is_constant_state_reset:
            raise ValueError(
                "Provenance is_constant_state_reset disagrees with "
                "disposition is_constant_state_reset.")
        if prov.has_domain_restriction != disp.has_domain_restriction:
            raise ValueError("Provenance has_domain_restriction disagrees with "
                             "disposition has_domain_restriction.")
        audited = require_bool(self.stage2_scope_audit_verified,
                               label="stage2_scope_audit_verified")
        audit_reason = require_str(self.stage2_scope_audit_reason,
                                   label="stage2_scope_audit_reason").strip()
        if audited and not audit_reason:
            raise ValueError(
                "stage2_scope_audit_verified=True requires a non-empty "
                "stage2_scope_audit_reason.")
        if isinstance(self.artifact_refs, (str, bytes)):
            raise ValueError("artifact_refs must be a sequence of strings.")
        refs = tuple(
            require_nonempty_str(r, label="artifact_refs").strip()
            for r in self.artifact_refs)
        created = require_str(self.created_at, label="created_at").strip()
        if not isinstance(self.metadata, Mapping):
            raise ValueError(f"Invalid metadata: expected mapping, got "
                             f"{type(self.metadata).__name__}.")
        frozen_meta = deep_freeze_json_value(self.metadata, label="metadata")
        object.__setattr__(self, "schema_version", ver)
        object.__setattr__(self, "stage2_scope_audit_verified", audited)
        object.__setattr__(self, "stage2_scope_audit_reason", audit_reason)
        object.__setattr__(self, "artifact_refs", refs)
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "metadata", frozen_meta)

    @property
    def requires_stage2_scope_audit(self) -> bool:
        """Returns True iff constant reset or domain restriction needs audit."""
        return (self.provenance.requires_stage2_scope_audit or
                self.disposition.requires_stage2_scope_audit)

    @property
    def eligible_for_silent_b1_promotion(self) -> bool:
        """Returns True iff silent `< 5 ms` `B1` auto-promotion is allowed."""
        return (self.disposition.disposition_kind == "anchored_proof" and
                not self.requires_stage2_scope_audit)

    @property
    def cache_filename(self) -> str:
        """Returns `<provenance_sha256>_<engine>.json` for this receipt."""
        return self.provenance.cache_filename


def _validate_receipt_mode_lattice(
    mode: VerifiedMode,
    coverage_map: ReceiptCoverageMap,
) -> None:
    if len(coverage_map) == 0:
        if mode not in EMPTY_COVERAGE_ALLOWED_MODES:
            raise ValueError(
                f"Invalid verified_mode={mode!r} with empty coverage_map: "
                f"expected one of {sorted(EMPTY_COVERAGE_ALLOWED_MODES)}.")
        return
    if mode == "advisory_unverified":
        return
    expected = coverage_map.aggregate_mode()
    if mode != expected:
        raise ValueError(f"Lattice-meet mismatch: verified_mode={mode!r} != "
                         f"coverage_map.aggregate_mode()={expected!r}.")


def _freeze_authoring_provenance(
    raw: Mapping[str, AuthoringFileProvenance],
    coverage_map: ReceiptCoverageMap,
) -> Mapping[str, AuthoringFileProvenance]:
    if not isinstance(raw, Mapping):
        raise ValueError("Invalid authoring_provenance: expected Mapping[str, "
                         "AuthoringFileProvenance].")
    normalized = normalize_path_map(raw, label="authoring_provenance")
    out: dict[str, AuthoringFileProvenance] = {}
    for key in sorted(normalized):
        prov = normalized[key]
        if not isinstance(prov, AuthoringFileProvenance):
            raise ValueError(
                f"Invalid authoring_provenance[{key!r}]: expected "
                f"AuthoringFileProvenance, got {type(prov).__name__}.")
        if prov.rel_path != key:
            raise ValueError(f"authoring_provenance key {key!r} != rel_path "
                             f"{prov.rel_path!r}.")
        out[key] = prov
        disp = coverage_map.get(key)
        if disp is None:
            continue
        if prov.old_path != disp.old_path:
            raise ValueError(f"old_path mismatch for {key!r} between "
                             "authoring_provenance and coverage_map.")
        if prov.is_deleted != disp.is_file_deletion:
            raise ValueError(f"is_deleted mismatch for {key!r} between "
                             "authoring_provenance and coverage_map.")
        if prov.is_constant_state_reset != disp.is_constant_state_reset:
            raise ValueError(
                f"is_constant_state_reset mismatch for {key!r} between "
                "authoring_provenance and coverage_map.")
        if prov.has_domain_restriction != disp.has_domain_restriction:
            raise ValueError(
                f"has_domain_restriction mismatch for {key!r} between "
                "authoring_provenance and coverage_map.")
    return MappingProxyType(out)


def _validate_b2_field(
    raw: CarriedForwardReceiptProvenance | None,
    mode: VerifiedMode,
    commit_sha: str,
    parent_sha: str | None,
) -> CarriedForwardReceiptProvenance | None:
    if raw is None:
        return None
    if not isinstance(raw, CarriedForwardReceiptProvenance):
        raise ValueError("Invalid b2_carry_forward: expected "
                         "CarriedForwardReceiptProvenance or None.")
    if raw.origin_baseline.origin_commit_sha == commit_sha:
        raise ValueError(
            "Invalid b2_carry_forward: origin_commit_sha cannot equal "
            f"candidate commit_sha {commit_sha!r}.")
    if mode != "advisory_unverified" and not raw.carry_decision.allowed:
        raise ValueError(
            f"Invalid FormalProofReceipt: disallowed b2_carry_forward "
            f"requires verified_mode='advisory_unverified', got {mode!r}.")
    if raw.carry_decision.candidate_parent_sha != parent_sha:
        raise ValueError("Inconsistent FormalProofReceipt: "
                         "b2_carry_forward.carry_decision.candidate_parent_sha="
                         f"{raw.carry_decision.candidate_parent_sha!r} != "
                         f"parent_sha={parent_sha!r}.")
    return raw


@dataclass(frozen=True)
class FormalProofReceipt:
    """Deep-frozen commit-scoped formal verification receipt (`6`-mode)."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    verified_mode: VerifiedMode
    would_block_under_enforce: bool
    parent_sha: str | None = None
    coverage_map: ReceiptCoverageMap = field(default_factory=ReceiptCoverageMap)
    authoring_provenance: Mapping[str, AuthoringFileProvenance] = field(
        default_factory=lambda: MappingProxyType({}))
    b2_carry_forward: CarriedForwardReceiptProvenance | None = None
    blocking_finding_count: int = 0
    boundary_reason: str = ""
    boundary_evidence_commit_sha: str | None = None
    has_commit_boundary_test_delta: bool = False
    verifier_self_modified_files: frozenset[str] = frozenset()
    stage2_scope_audited_files: frozenset[str] = frozenset()
    patch_id: str = ""
    change_key: str = ""
    recorded_at: str = ""
    formal_scratch_dir: str = ""
    schema_version: int = RECEIPT_SCHEMA_VERSION
    metadata: Mapping[str,
                      Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        ver = require_int(self.schema_version,
                          label="schema_version",
                          minimum=1)
        if ver != RECEIPT_SCHEMA_VERSION:
            raise ValueError(f"Unsupported schema_version={ver}: expected "
                             f"{RECEIPT_SCHEMA_VERSION}.")
        commit = normalize_git_oid(self.commit_sha, label="commit_sha")
        parent = normalize_optional_git_oid(self.parent_sha, label="parent_sha")
        if parent is not None and parent == commit:
            raise ValueError(
                f"Invalid FormalProofReceipt: parent_sha {parent!r} cannot "
                "equal commit_sha.")
        mode = normalize_verified_mode(self.verified_mode,
                                       label="verified_mode")
        would_block = require_bool(self.would_block_under_enforce,
                                   label="would_block_under_enforce")
        if not isinstance(self.coverage_map, ReceiptCoverageMap):
            raise ValueError("Invalid coverage_map: expected "
                             "ReceiptCoverageMap.")
        for path, disp in self.coverage_map.dispositions.items():
            validate_disposition_mode_pair(disp.disposition_kind,
                                           disp.proof_mode,
                                           file_path=path)
        _validate_receipt_mode_lattice(mode, self.coverage_map)
        prov_map = _freeze_authoring_provenance(self.authoring_provenance,
                                                self.coverage_map)
        b2 = _validate_b2_field(self.b2_carry_forward, mode, commit, parent)
        block_cnt = require_int(self.blocking_finding_count,
                                label="blocking_finding_count",
                                minimum=0)
        reason = require_str(self.boundary_reason,
                             label="boundary_reason").strip()
        ev_sha = normalize_optional_git_oid(
            self.boundary_evidence_commit_sha,
            label="boundary_evidence_commit_sha")
        if ev_sha is not None and ev_sha != commit:
            raise ValueError(
                f"boundary_evidence_commit_sha {ev_sha!r} must equal exact "
                f"commit_sha {commit!r}.")
        has_delta = require_bool(self.has_commit_boundary_test_delta,
                                 label="has_commit_boundary_test_delta")
        vsm_files = normalize_path_frozenset(
            self.verifier_self_modified_files,
            label="verifier_self_modified_files")
        audited_files = normalize_path_frozenset(
            self.stage2_scope_audited_files, label="stage2_scope_audited_files")
        patch_id = normalize_patch_id(self.patch_id, label="patch_id")
        change_key = require_str(self.change_key, label="change_key").strip()
        recorded = require_str(self.recorded_at, label="recorded_at").strip()
        scratch = require_str(self.formal_scratch_dir,
                              label="formal_scratch_dir").strip()
        if not isinstance(self.metadata, Mapping):
            raise ValueError("Invalid metadata: expected mapping.")
        frozen_meta = deep_freeze_json_value(self.metadata, label="metadata")
        object.__setattr__(self, "schema_version", ver)
        object.__setattr__(self, "commit_sha", commit)
        object.__setattr__(self, "parent_sha", parent)
        object.__setattr__(self, "verified_mode", mode)
        object.__setattr__(self, "would_block_under_enforce", would_block)
        object.__setattr__(self, "authoring_provenance", prov_map)
        object.__setattr__(self, "b2_carry_forward", b2)
        object.__setattr__(self, "blocking_finding_count", block_cnt)
        object.__setattr__(self, "boundary_reason", reason)
        object.__setattr__(self, "boundary_evidence_commit_sha", ev_sha)
        object.__setattr__(self, "has_commit_boundary_test_delta", has_delta)
        object.__setattr__(self, "verifier_self_modified_files", vsm_files)
        object.__setattr__(self, "stage2_scope_audited_files", audited_files)
        object.__setattr__(self, "patch_id", patch_id)
        object.__setattr__(self, "change_key", change_key)
        object.__setattr__(self, "recorded_at", recorded)
        object.__setattr__(self, "formal_scratch_dir", scratch)
        object.__setattr__(self, "metadata", frozen_meta)

    @property
    def scope_audit_required_files(self) -> frozenset[str]:
        """Files needing Stage-2 `ExemptionVerifier` scope audit."""
        needed = {
            path for path, disp in self.coverage_map.dispositions.items()
            if disp.requires_stage2_scope_audit
        }
        for path, prov in self.authoring_provenance.items():
            if prov.requires_stage2_scope_audit:
                needed.add(path)
        return frozenset(needed)

    @property
    def requires_stage2_scope_audit(self) -> bool:
        """Returns True if any disposition or provenance needs Stage-2 audit."""
        return bool(self.scope_audit_required_files)

    @property
    def unaudited_scope_audit_files(self) -> tuple[str, ...]:
        """Sorted paths still missing Stage-2 scope audit sign-off."""
        return tuple(
            sorted(self.scope_audit_required_files -
                   self.stage2_scope_audited_files))

    @property
    def is_carried_forward(self) -> bool:
        """Returns True if receipt was carried forward via `B2`."""
        return self.b2_carry_forward is not None

    @property
    def origin_commit_sha(self) -> str:
        """Returns the immutable origin commit SHA (`PS1` on `B2` chains)."""
        if self.b2_carry_forward is not None:
            return self.b2_carry_forward.origin_baseline.origin_commit_sha
        return self.commit_sha

    @property
    def is_degraded(self) -> bool:
        """Returns True when commit is stamped `inconclusive_boundary`."""
        return self.verified_mode == "inconclusive_boundary"

    @property
    def degraded_banner(self) -> str | None:
        """Returns visible `[Formal State Gate: DEGRADED]` banner."""
        if not self.is_degraded:
            return None
        why = self.boundary_reason or "unspecified boundary"
        return f"[Formal State Gate: DEGRADED — {why}]"

    @property
    def verifier_self_modified_banner(self) -> str | None:
        """Returns disclosure banner when verifier-protected paths changed."""
        if not self.verifier_self_modified_files:
            return None
        joined = ", ".join(sorted(self.verifier_self_modified_files))
        return f"[Verifier Surface Modified: {joined}]"


def derive_origin_baseline(
        receipt: FormalProofReceipt,
        stateful_deps: Iterable[str] = (),
) -> ImmutableOriginBaseline:
    """Returns immutable `ImmutableOriginBaseline` for `receipt`."""
    if receipt.b2_carry_forward is not None:
        return receipt.b2_carry_forward.origin_baseline
    return ImmutableOriginBaseline(
        origin_commit_sha=receipt.commit_sha,
        origin_parent_sha=receipt.parent_sha,
        origin_patch_id=receipt.patch_id,
        origin_stateful_files=frozenset(receipt.coverage_map.files),
        origin_stateful_deps=normalize_dep_frozenset(stateful_deps,
                                                     label="stateful_deps"),
    )


__all__ = [
    "AuthoringFileReceipt",
    "FormalProofReceipt",
    "derive_origin_baseline",
]
