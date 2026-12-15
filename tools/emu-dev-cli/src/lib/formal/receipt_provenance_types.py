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
"""Pure zero-I/O provenance, baseline, and `B2` carry-forward records."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.anchor_primitives import (
    normalize_relative_path,
    require_bool,
    require_int,
    require_str,
)
from lib.formal.receipt_primitives import (
    DELETED_BLOB_SENTINEL,
    FormalEngine,
    RECEIPT_SCHEMA_VERSION,
    canonical_json_sha256,
    normalize_dep_frozenset,
    normalize_dep_tuple,
    normalize_engine,
    normalize_git_oid,
    normalize_optional_git_oid,
    normalize_patch_id,
    normalize_path_frozenset,
    normalize_post_blob_or_deleted,
    normalize_sha256_hex,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class AuthoringFileProvenance:
    """Canonical per-file provenance tuple keying `B1` authoring receipts."""

    rel_path: str
    pre_blob_sha: str | None
    post_blob_sha_or_deleted: str
    dependency_tree_digest: str
    engine: FormalEngine
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    old_path: str | None = None

    def __post_init__(self) -> None:
        clean_path = normalize_relative_path(self.rel_path, label="rel_path")
        clean_old = (normalize_relative_path(self.old_path, label="old_path")
                     if self.old_path is not None else None)
        pre_oid = normalize_optional_git_oid(self.pre_blob_sha,
                                             label="pre_blob_sha")
        post_or_del = normalize_post_blob_or_deleted(
            self.post_blob_sha_or_deleted, label="post_blob_sha_or_deleted")
        if pre_oid is None and post_or_del == DELETED_BLOB_SENTINEL:
            raise ValueError(
                f"Invalid AuthoringFileProvenance for {clean_path!r}: "
                "deleted file requires non-None pre_blob_sha.")
        dep_digest = normalize_sha256_hex(self.dependency_tree_digest,
                                          label="dependency_tree_digest")
        eng = normalize_engine(self.engine, label="engine")
        is_reset = require_bool(self.is_constant_state_reset,
                                label="is_constant_state_reset")
        has_dom = require_bool(self.has_domain_restriction,
                               label="has_domain_restriction")
        object.__setattr__(self, "rel_path", clean_path)
        object.__setattr__(self, "old_path", clean_old)
        object.__setattr__(self, "pre_blob_sha", pre_oid)
        object.__setattr__(self, "post_blob_sha_or_deleted", post_or_del)
        object.__setattr__(self, "dependency_tree_digest", dep_digest)
        object.__setattr__(self, "engine", eng)
        object.__setattr__(self, "is_constant_state_reset", is_reset)
        object.__setattr__(self, "has_domain_restriction", has_dom)

    @property
    def is_deleted(self) -> bool:
        """Returns True iff this provenance captures a whole-file deletion."""
        return self.post_blob_sha_or_deleted == DELETED_BLOB_SENTINEL

    @property
    def requires_stage2_scope_audit(self) -> bool:
        """Returns True when constant reset or domain restriction applies."""
        return self.is_constant_state_reset or self.has_domain_restriction

    @property
    def provenance_sha256(self) -> str:
        """Deterministic 64-hex SHA-256 over canonical provenance fields."""
        return compute_provenance_sha256(self)

    @property
    def cache_filename(self) -> str:
        """Returns `<provenance_sha256>_<engine>.json` cache key filename."""
        return compute_receipt_cache_filename(self)


def compute_provenance_sha256(provenance: AuthoringFileProvenance) -> str:
    """Computes deterministic SHA-256 hex digest for provenance tuple."""
    if not isinstance(provenance, AuthoringFileProvenance):
        raise ValueError("Expected AuthoringFileProvenance, got "
                         f"{type(provenance).__name__}.")
    payload = {
        "dependency_tree_digest": provenance.dependency_tree_digest,
        "engine": provenance.engine,
        "has_domain_restriction": provenance.has_domain_restriction,
        "is_constant_state_reset": provenance.is_constant_state_reset,
        "old_path": provenance.old_path,
        "post_blob_sha_or_deleted": provenance.post_blob_sha_or_deleted,
        "pre_blob_sha": provenance.pre_blob_sha,
        "rel_path": provenance.rel_path,
        "schema_version": RECEIPT_SCHEMA_VERSION,
    }
    return canonical_json_sha256(payload)


def compute_receipt_cache_filename(provenance: AuthoringFileProvenance) -> str:
    """Returns canonical `<provenance_sha256>_<engine>.json` cache key name."""
    digest = compute_provenance_sha256(provenance)
    return f"{digest}_{provenance.engine}.json"


@dataclass(frozen=True)
class ImmutableOriginBaseline:
    """Immutable baseline snapshot recorded on direct `B1`/`B3` proof runs.

    `origin_patch_id` is stored strictly for UI/history display correlation and
    must NEVER be used as an authoritative `B2` carry-forward bypass.
    """

    origin_commit_sha: str
    origin_parent_sha: str | None = None
    origin_patch_id: str = ""
    origin_stateful_files: frozenset[str] = frozenset()
    origin_stateful_deps: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        commit = normalize_git_oid(self.origin_commit_sha,
                                   label="origin_commit_sha")
        parent = normalize_optional_git_oid(self.origin_parent_sha,
                                            label="origin_parent_sha")
        if parent is not None and parent == commit:
            raise ValueError(
                f"Invalid ImmutableOriginBaseline: origin_parent_sha "
                f"{parent!r} cannot equal origin_commit_sha.")
        patch_id = normalize_patch_id(self.origin_patch_id,
                                      label="origin_patch_id")
        files = normalize_path_frozenset(self.origin_stateful_files,
                                         label="origin_stateful_files")
        deps = normalize_dep_frozenset(self.origin_stateful_deps,
                                       label="origin_stateful_deps")
        object.__setattr__(self, "origin_commit_sha", commit)
        object.__setattr__(self, "origin_parent_sha", parent)
        object.__setattr__(self, "origin_patch_id", patch_id)
        object.__setattr__(self, "origin_stateful_files", files)
        object.__setattr__(self, "origin_stateful_deps", deps)

    @property
    def is_root_commit(self) -> bool:
        """Returns True if the origin commit has no parent."""
        return self.origin_parent_sha is None

    @property
    def has_dep_cap_exceeded(self) -> bool:
        """Returns True if dependency resolution hit `MAX_PACKAGE_SIBLINGS`."""
        return DEP_CAP_EXCEEDED in self.origin_stateful_deps

    def sensitivity_closure(
            self,
            candidate_changed_files: Iterable[str] = (),
            candidate_deps: Iterable[str] = (),
    ) -> frozenset[str]:
        """Returns concrete repo paths in the `B2` rebase sensitivity set."""
        cand_files = normalize_path_frozenset(candidate_changed_files,
                                              label="candidate_changed_files")
        cand_dep_set = normalize_dep_frozenset(candidate_deps,
                                               label="candidate_deps")
        return ((self.origin_stateful_files | self.origin_stateful_deps |
                 cand_files | cand_dep_set) - {DEP_CAP_EXCEEDED})


@dataclass(frozen=True)
class B2CarryForwardDecision:
    """Deep-frozen diagnostic record of a `B2` carry-forward evaluation."""

    allowed: bool
    invalidation_reason: str = ""
    conflicting_dependency_paths: tuple[str, ...] = ()
    origin_parent_sha: str | None = None
    candidate_parent_sha: str | None = None
    hop_count: int = 1

    def __post_init__(self) -> None:
        ok = require_bool(self.allowed, label="allowed")
        reason = require_str(self.invalidation_reason,
                             label="invalidation_reason").strip()
        conflicts = normalize_dep_tuple(self.conflicting_dependency_paths,
                                        label="conflicting_dependency_paths")
        orig_parent = normalize_optional_git_oid(self.origin_parent_sha,
                                                 label="origin_parent_sha")
        cand_parent = normalize_optional_git_oid(self.candidate_parent_sha,
                                                 label="candidate_parent_sha")
        hops = require_int(self.hop_count, label="hop_count", minimum=1)
        if not ok and not reason:
            raise ValueError(
                "Invalid B2CarryForwardDecision: allowed=False requires a "
                "non-empty invalidation_reason.")
        if ok and (reason or conflicts):
            raise ValueError(
                "Invalid B2CarryForwardDecision: allowed=True must have empty "
                "invalidation_reason and conflicting_dependency_paths.")
        object.__setattr__(self, "allowed", ok)
        object.__setattr__(self, "invalidation_reason", reason)
        object.__setattr__(self, "conflicting_dependency_paths", conflicts)
        object.__setattr__(self, "origin_parent_sha", orig_parent)
        object.__setattr__(self, "candidate_parent_sha", cand_parent)
        object.__setattr__(self, "hop_count", hops)

    @property
    def is_rebase(self) -> bool:
        """Returns True iff `candidate_parent_sha != origin_parent_sha`."""
        return self.origin_parent_sha != self.candidate_parent_sha


@dataclass(frozen=True)
class CarriedForwardReceiptProvenance:
    """Deep-frozen `B2` provenance linking a candidate receipt to its origin."""

    origin_baseline: ImmutableOriginBaseline
    origin_receipt_sha256: str
    carry_decision: B2CarryForwardDecision

    def __post_init__(self) -> None:
        if not isinstance(self.origin_baseline, ImmutableOriginBaseline):
            raise ValueError(
                "Invalid origin_baseline: expected ImmutableOriginBaseline, "
                f"got {type(self.origin_baseline).__name__}.")
        if not isinstance(self.carry_decision, B2CarryForwardDecision):
            raise ValueError(
                "Invalid carry_decision: expected B2CarryForwardDecision, "
                f"got {type(self.carry_decision).__name__}.")
        digest = normalize_sha256_hex(self.origin_receipt_sha256,
                                      label="origin_receipt_sha256")
        if (self.carry_decision.origin_parent_sha
                != self.origin_baseline.origin_parent_sha):
            raise ValueError("Inconsistent CarriedForwardReceiptProvenance: "
                             "carry_decision.origin_parent_sha="
                             f"{self.carry_decision.origin_parent_sha!r} != "
                             "origin_baseline.origin_parent_sha="
                             f"{self.origin_baseline.origin_parent_sha!r}.")
        object.__setattr__(self, "origin_receipt_sha256", digest)

    def advance_hop(
        self,
        *,
        candidate_parent_sha: str | None,
        allowed: bool = True,
        invalidation_reason: str = "",
        conflicting_dependency_paths: Iterable[str] = (),
    ) -> CarriedForwardReceiptProvenance:
        """Creates the next `PS2 -> PS3` hop keeping `origin_baseline` intact."""
        next_decision = B2CarryForwardDecision(
            allowed=allowed,
            invalidation_reason=invalidation_reason,
            conflicting_dependency_paths=tuple(conflicting_dependency_paths),
            origin_parent_sha=self.origin_baseline.origin_parent_sha,
            candidate_parent_sha=candidate_parent_sha,
            hop_count=self.carry_decision.hop_count + 1,
        )
        return CarriedForwardReceiptProvenance(
            origin_baseline=self.origin_baseline,
            origin_receipt_sha256=self.origin_receipt_sha256,
            carry_decision=next_decision,
        )


__all__ = [
    "AuthoringFileProvenance",
    "B2CarryForwardDecision",
    "CarriedForwardReceiptProvenance",
    "ImmutableOriginBaseline",
    "compute_provenance_sha256",
    "compute_receipt_cache_filename",
]
