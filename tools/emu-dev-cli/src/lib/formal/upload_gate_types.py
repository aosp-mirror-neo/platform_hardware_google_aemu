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
"""Pure zero-I/O policies, constants, and protocols for the upload gate."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol, get_args, runtime_checkable

from lib.commit_provider_types import (
    CommitParentsInfo,
    DEFAULT_MAX_BLOB_BYTES,
    TreeDiffEntry,
)
from lib.dependency_graph import MAX_DEP_HOPS, MAX_PACKAGE_SIBLINGS
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import (
    normalize_path_map,
    require_bool,
    require_int,
    require_str,
)
from lib.formal.diff_token_normalizer import LanguageTokenNormalizer
from lib.formal.manifest import ProtectedPackageBoundary
from lib.formal.normalizer_types import (
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
)
from lib.formal.receipt_schema import (
    DEFAULT_RECEIPT_MAX_BYTES,
    MIN_BOUNDARY_REASON_LEN,
    StateGateMode,
    normalize_state_gate_mode,
)
from lib.formal.red_green_verdict import RedGreenVerdict

__PURE_ZERO_IO__: Final[bool] = True

B2PartitionKind = Literal[
    "origin_surface",
    "upstream_rebase",
    "unchecked_candidate",
    "same_parent_reverted",
]
B2FileStatus = Literal[
    "identical_oid",
    "normalized_equivalent",
    "alpha_rename_verified",
    "stateless_fast_skip",
    "non_state_code",
    "deleted_equivalent",
    "reverted_non_stateful",
    "rejected",
]
CommitUploadStatus = Literal[
    "cached_verified",
    "b2_carried_forward",
    "stateless_fast_skip",
    "advisory_skipped",
    "blocked",
]

VALID_B2_PARTITIONS: Final[frozenset[str]] = frozenset(
    get_args(B2PartitionKind))
VALID_B2_FILE_STATUSES: Final[frozenset[str]] = frozenset(
    get_args(B2FileStatus))
VALID_UPLOAD_STATUSES: Final[frozenset[str]] = frozenset(
    get_args(CommitUploadStatus))

# Cache filesystem security errors (symlink, path escape, special file) must
# propagate in every gate mode rather than being downgraded to ADVISORY/missing.
CACHE_SECURITY_ERROR_CODES: Final[frozenset[str]] = frozenset({
    "RECEIPT_SYMLINK_REJECTED",
    "RECEIPT_PATH_ESCAPE",
    "RECEIPT_NON_REGULAR_FILE",
    "INVALID_RECEIPT_PATH",
})

LinePair = tuple[int, int]
EMPTY_LINE_PAIRS_MAP: Final[Mapping[str, tuple[LinePair,
                                               ...]]] = (MappingProxyType({}))
EMPTY_DETAILS_MAP: Final[Mapping[str, Any]] = MappingProxyType({})


def freeze_line_pairs(
    pairs: Sequence[tuple[int, int]],
    *,
    label: str = "aligned_line_pairs",
) -> tuple[LinePair, ...]:
    """Validates and deep-freezes 1-based `(origin_line, cand_line)` pairs."""
    out: list[LinePair] = []
    for idx, item in enumerate(pairs):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError(
                f"Invalid {label}[{idx}]={item!r}: expected 2-tuple of ints.")
        o_ln = require_int(item[0], label=f"{label}[{idx}][0]", minimum=1)
        c_ln = require_int(item[1], label=f"{label}[{idx}][1]", minimum=1)
        out.append((o_ln, c_ln))
    return tuple(out)


def freeze_line_pairs_map(
    raw: Mapping[str, Sequence[tuple[int, int]]],
    *,
    label: str = "aligned_pairs_by_file",
) -> Mapping[str, tuple[LinePair, ...]]:
    """Deep-freezes a `{rel_path: ((o, c), ...)}` mapping."""
    if not raw:
        return EMPTY_LINE_PAIRS_MAP
    normalized = normalize_path_map(raw, label=label)
    return MappingProxyType({
        path: freeze_line_pairs(normalized[path], label=f"{label}[{path!r}]")
        for path in sorted(normalized)
    })


@dataclass(frozen=True)
class AlphaRenameVerdict:
    """Result returned by an optional Stage-2 alpha-rename verifier callback."""

    equivalent: bool
    reason: str = ""
    aligned_line_pairs: tuple[LinePair, ...] = ()

    def __post_init__(self) -> None:
        ok = require_bool(self.equivalent, label="equivalent")
        why = require_str(self.reason, label="reason").strip()
        pairs = freeze_line_pairs(self.aligned_line_pairs,
                                  label="aligned_line_pairs")
        if not ok and not why:
            raise ValueError(
                "AlphaRenameVerdict with equivalent=False needs a reason.")
        object.__setattr__(self, "equivalent", ok)
        object.__setattr__(self, "reason", why)
        object.__setattr__(self, "aligned_line_pairs", pairs)


@runtime_checkable
class AlphaRenameVerifier(Protocol):
    """Pluggable Stage-2 alpha-rename verifier for `B2InterdiffGate`."""

    def __call__(
        self,
        *,
        rel_path: str,
        origin_text: str,
        candidate_text: str,
        origin_commit_sha: str,
        candidate_commit_sha: str,
        fallback_reason: NormalizationFallbackReason | None,
    ) -> AlphaRenameVerdict:
        """Returns whether `(origin_text, candidate_text)` are alpha-equal."""


@runtime_checkable
class CommitDiffTextProvider(Protocol):
    """Optional caller-supplied raw unified diff text provider."""

    def __call__(self, base_sha: str | None, commit_sha: str) -> str | None:
        """Returns UTF-8 `-U0` unified diff for `base_sha..commit_sha`."""


@runtime_checkable
class CommitMessageProvider(Protocol):
    """Optional provider returning raw commit message for `commit_sha`."""

    def __call__(self, commit_sha: str) -> str | None:
        """Returns the commit message of `commit_sha`, or `None`."""


@runtime_checkable
class RedGreenEvidenceProvider(Protocol):
    """Optional provider returning a commit-bound `RedGreenVerdict`."""

    def __call__(self, commit_sha: str) -> RedGreenVerdict | None:
        """Returns a `RedGreenVerdict` tied to `commit_sha`, or `None`."""


@runtime_checkable
class ObjectFormatProvider(Protocol):
    """Optional provider exposing repository hash format (`sha1`/`sha256`)."""

    @property
    def object_format(self) -> str:
        """Returns `'sha1'` or `'sha256'`."""


@runtime_checkable
class CommitHistoryProvider(Protocol):
    """Provider seam exposing single-commit parent-chain metadata."""

    def get_commit_parents(self, commit_sha: str) -> CommitParentsInfo:
        """Returns `CommitParentsInfo` for `commit_sha`."""


@runtime_checkable
class CommitOidResolver(Protocol):
    """Optional fast-path seam resolving symbolic refs to canonical OIDs."""

    def resolve_commit_oid(self, ref: str) -> str:
        """Resolves `ref` to a 40/64-hex commit OID."""


@runtime_checkable
class ObjectExistenceProvider(Protocol):
    """Optional fast-path seam checking local Git object reachability."""

    def object_exists(self, object_ref: str) -> bool:
        """Returns True if `object_ref` exists locally."""


@runtime_checkable
class LinearParentChainProvider(Protocol):
    """Optional fast-path seam enumerating a linear commit parent chain."""

    def assert_linear_parent_chain(
        self,
        base_sha: str | None,
        tip_sha: str,
    ) -> tuple[str, ...]:
        """Enumerates `base_sha..tip_sha` rejecting merges and grafts."""


@runtime_checkable
class SingleBlobOidProvider(Protocol):
    """Optional fast-path seam looking up one blob OID without `ls-tree`."""

    def lookup_single_blob_oid(self, commit_oid: str,
                               norm_path: str) -> str | None:
        """Returns blob OID for `commit_oid:norm_path`, or `None`."""


@runtime_checkable
class BlobOidProvider(Protocol):
    """Optional seam returning an indexed blob OID for `(commit, path)`."""

    def get_blob_oid(self, commit_sha: str, rel_path: str) -> str | None:
        """Returns blob OID for `commit_sha:rel_path`, or `None`."""


@runtime_checkable
class CommitDiffProvider(Protocol):
    """Optional seam diffing a single commit (including root commits)."""

    def diff_commit(
        self,
        commit_sha: str,
        *,
        detect_renames: bool = True,
    ) -> tuple[TreeDiffEntry, ...]:
        """Returns `TreeDiffEntry` items for `commit_sha`."""


@dataclass(frozen=True)
class UploadGateCollaborators:
    """Optional callback and normalizer bundle for upload-gate checks."""

    commit_message_provider: CommitMessageProvider | None = None
    diff_text_provider: CommitDiffTextProvider | None = None
    red_green_provider: RedGreenEvidenceProvider | None = None
    alpha_rename_verifier: AlphaRenameVerifier | None = None
    normalizer: LanguageTokenNormalizer | None = None


@dataclass(frozen=True)
class UploadGatePolicy:
    """Deep-frozen policy configuration for upload receipt verification."""

    state_gate_mode: StateGateMode = "ENFORCE"
    max_tokenize_bytes: int = MAX_FULL_TOKENIZE_BYTES
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES
    max_receipt_bytes: int = DEFAULT_RECEIPT_MAX_BYTES
    max_hops: int = MAX_DEP_HOPS
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS
    min_boundary_reason_len: int = MIN_BOUNDARY_REASON_LEN
    check_origin_reachability: bool = True
    allow_write_through: bool = True
    write_stateless_markers: bool = True
    fsync: bool = False
    detect_renames: bool = True
    require_boundary_evidence_under_enforce: bool = True
    verify_cached_stateless_against_diff: bool = True
    anchor_checker: StateAnchorChecker = field(
        default_factory=StateAnchorChecker)
    boundary: ProtectedPackageBoundary | None = None

    def __post_init__(self) -> None:
        mode = normalize_state_gate_mode(self.state_gate_mode,
                                         label="state_gate_mode")
        object.__setattr__(self, "state_gate_mode", mode)
        for name, minimum in (
            ("max_tokenize_bytes", 1),
            ("max_blob_bytes", 1),
            ("max_receipt_bytes", 1),
            ("max_hops", 0),
            ("max_package_siblings", 1),
            ("min_boundary_reason_len", 1),
        ):
            val = require_int(getattr(self, name), label=name, minimum=minimum)
            object.__setattr__(self, name, val)
        if not isinstance(self.anchor_checker, StateAnchorChecker):
            raise ValueError(
                "Invalid anchor_checker: expected StateAnchorChecker.")
        if (self.boundary is not None and
                not isinstance(self.boundary, ProtectedPackageBoundary)):
            raise ValueError(
                "Invalid boundary: expected ProtectedPackageBoundary or None.")
        for name in (
                "check_origin_reachability",
                "allow_write_through",
                "write_stateless_markers",
                "fsync",
                "detect_renames",
                "require_boundary_evidence_under_enforce",
                "verify_cached_stateless_against_diff",
        ):
            object.__setattr__(self, name,
                               require_bool(getattr(self, name), label=name))


__all__ = [
    "AlphaRenameVerdict",
    "AlphaRenameVerifier",
    "B2FileStatus",
    "B2PartitionKind",
    "BlobOidProvider",
    "CACHE_SECURITY_ERROR_CODES",
    "CommitDiffProvider",
    "CommitDiffTextProvider",
    "CommitHistoryProvider",
    "CommitMessageProvider",
    "CommitOidResolver",
    "CommitUploadStatus",
    "EMPTY_DETAILS_MAP",
    "EMPTY_LINE_PAIRS_MAP",
    "LinePair",
    "LinearParentChainProvider",
    "ObjectExistenceProvider",
    "ObjectFormatProvider",
    "RedGreenEvidenceProvider",
    "SingleBlobOidProvider",
    "UploadGateCollaborators",
    "UploadGatePolicy",
    "VALID_B2_FILE_STATUSES",
    "VALID_B2_PARTITIONS",
    "VALID_UPLOAD_STATUSES",
    "freeze_line_pairs",
    "freeze_line_pairs_map",
]
