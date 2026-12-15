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
"""Pure zero-I/O JSON codec for provenance, baseline, and `B2` records."""

from __future__ import annotations

from typing import Any, Final

from lib.formal.receipt_anchor_codec import (
    require_json_list,
    require_mapping_keys,
)
from lib.formal.receipt_primitives import (
    normalize_dep_frozenset,
    normalize_path_frozenset,
)
from lib.formal.receipt_provenance_types import (
    AuthoringFileProvenance,
    B2CarryForwardDecision,
    CarriedForwardReceiptProvenance,
    ImmutableOriginBaseline,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)

_PROV_KEYS: Final[frozenset[str]] = frozenset({
    "rel_path",
    "old_path",
    "pre_blob_sha",
    "post_blob_sha_or_deleted",
    "dependency_tree_digest",
    "engine",
    "is_constant_state_reset",
    "has_domain_restriction",
})
_BASELINE_KEYS: Final[frozenset[str]] = frozenset({
    "origin_commit_sha",
    "origin_parent_sha",
    "origin_patch_id",
    "origin_stateful_files",
    "origin_stateful_deps",
})
_B2_DECISION_KEYS: Final[frozenset[str]] = frozenset({
    "allowed",
    "invalidation_reason",
    "conflicting_dependency_paths",
    "origin_parent_sha",
    "candidate_parent_sha",
    "hop_count",
})
_CARRIED_KEYS: Final[frozenset[str]] = frozenset({
    "origin_baseline",
    "origin_receipt_sha256",
    "carry_decision",
})


def authoring_provenance_to_dict(
    prov: AuthoringFileProvenance,) -> dict[str, Any]:
    """Encodes `AuthoringFileProvenance` to a canonical JSON dict."""
    return {
        "dependency_tree_digest": prov.dependency_tree_digest,
        "engine": prov.engine,
        "has_domain_restriction": prov.has_domain_restriction,
        "is_constant_state_reset": prov.is_constant_state_reset,
        "old_path": prov.old_path,
        "post_blob_sha_or_deleted": prov.post_blob_sha_or_deleted,
        "pre_blob_sha": prov.pre_blob_sha,
        "rel_path": prov.rel_path,
    }


def authoring_provenance_from_dict(raw: object) -> AuthoringFileProvenance:
    """Decodes and validates `AuthoringFileProvenance`."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({
            "rel_path",
            "pre_blob_sha",
            "post_blob_sha_or_deleted",
            "dependency_tree_digest",
            "engine",
        }),
        allowed=_PROV_KEYS,
        label="AuthoringFileProvenance",
    )
    return AuthoringFileProvenance(
        rel_path=obj["rel_path"],
        pre_blob_sha=obj["pre_blob_sha"],
        post_blob_sha_or_deleted=obj["post_blob_sha_or_deleted"],
        dependency_tree_digest=obj["dependency_tree_digest"],
        engine=obj["engine"],
        is_constant_state_reset=obj.get("is_constant_state_reset", False),
        has_domain_restriction=obj.get("has_domain_restriction", False),
        old_path=obj.get("old_path"),
    )


def origin_baseline_to_dict(
    baseline: ImmutableOriginBaseline,) -> dict[str, Any]:
    """Encodes `ImmutableOriginBaseline` to a canonical JSON dict."""
    return {
        "origin_commit_sha": baseline.origin_commit_sha,
        "origin_parent_sha": baseline.origin_parent_sha,
        "origin_patch_id": baseline.origin_patch_id,
        "origin_stateful_deps": sorted(baseline.origin_stateful_deps),
        "origin_stateful_files": sorted(baseline.origin_stateful_files),
    }


def origin_baseline_from_dict(raw: object) -> ImmutableOriginBaseline:
    """Decodes and validates `ImmutableOriginBaseline`."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({
            "origin_commit_sha",
            "origin_stateful_files",
            "origin_stateful_deps",
        }),
        allowed=_BASELINE_KEYS,
        label="ImmutableOriginBaseline",
    )
    files_raw = require_json_list(obj["origin_stateful_files"],
                                  label="origin_stateful_files")
    deps_raw = require_json_list(obj["origin_stateful_deps"],
                                 label="origin_stateful_deps")
    return ImmutableOriginBaseline(
        origin_commit_sha=obj["origin_commit_sha"],
        origin_parent_sha=obj.get("origin_parent_sha"),
        origin_patch_id=obj.get("origin_patch_id", ""),
        origin_stateful_files=normalize_path_frozenset(
            files_raw, label="origin_stateful_files"),
        origin_stateful_deps=normalize_dep_frozenset(
            deps_raw, label="origin_stateful_deps"),
    )


def b2_decision_to_dict(decision: B2CarryForwardDecision) -> dict[str, Any]:
    """Encodes `B2CarryForwardDecision` to a canonical JSON dict."""
    return {
        "allowed":
            decision.allowed,
        "candidate_parent_sha":
            decision.candidate_parent_sha,
        "conflicting_dependency_paths":
            list(decision.conflicting_dependency_paths),
        "hop_count":
            decision.hop_count,
        "invalidation_reason":
            decision.invalidation_reason,
        "origin_parent_sha":
            decision.origin_parent_sha,
    }


def b2_decision_from_dict(raw: object) -> B2CarryForwardDecision:
    """Decodes and validates `B2CarryForwardDecision`."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({"allowed"}),
        allowed=_B2_DECISION_KEYS,
        label="B2CarryForwardDecision",
    )
    paths_raw = require_json_list(obj.get("conflicting_dependency_paths", []),
                                  label="conflicting_dependency_paths")
    return B2CarryForwardDecision(
        allowed=obj["allowed"],
        invalidation_reason=obj.get("invalidation_reason", ""),
        conflicting_dependency_paths=tuple(paths_raw),
        origin_parent_sha=obj.get("origin_parent_sha"),
        candidate_parent_sha=obj.get("candidate_parent_sha"),
        hop_count=obj.get("hop_count", 1),
    )


def carried_forward_provenance_to_dict(
    prov: CarriedForwardReceiptProvenance,) -> dict[str, Any]:
    """Encodes `CarriedForwardReceiptProvenance` to a canonical JSON dict."""
    return {
        "carry_decision": b2_decision_to_dict(prov.carry_decision),
        "origin_baseline": origin_baseline_to_dict(prov.origin_baseline),
        "origin_receipt_sha256": prov.origin_receipt_sha256,
    }


def carried_forward_provenance_from_dict(
    raw: object,) -> CarriedForwardReceiptProvenance:
    """Decodes and validates `CarriedForwardReceiptProvenance`."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({
            "origin_baseline",
            "origin_receipt_sha256",
            "carry_decision",
        }),
        allowed=_CARRIED_KEYS,
        label="CarriedForwardReceiptProvenance",
    )
    return CarriedForwardReceiptProvenance(
        origin_baseline=origin_baseline_from_dict(obj["origin_baseline"]),
        origin_receipt_sha256=obj["origin_receipt_sha256"],
        carry_decision=b2_decision_from_dict(obj["carry_decision"]),
    )


__all__ = [
    "authoring_provenance_from_dict",
    "authoring_provenance_to_dict",
    "b2_decision_from_dict",
    "b2_decision_to_dict",
    "carried_forward_provenance_from_dict",
    "carried_forward_provenance_to_dict",
    "origin_baseline_from_dict",
    "origin_baseline_to_dict",
]
