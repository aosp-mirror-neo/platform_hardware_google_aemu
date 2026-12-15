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
"""Pure zero-I/O canonical JSON codec for formal receipt and history records."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from lib.formal.receipt_anchor_codec import (
    coverage_map_from_dict,
    coverage_map_to_dict,
    disposition_from_dict,
    disposition_to_dict,
    require_json_list,
    require_mapping_keys,
)
from lib.formal.receipt_primitives import (
    RECEIPT_SCHEMA_VERSION,
    canonical_json_dumps,
    canonical_json_sha256,
    normalize_path_frozenset,
    strict_json_loads_object,
    thaw_json_value,
)
from lib.formal.receipt_provenance_codec import (
    authoring_provenance_from_dict,
    authoring_provenance_to_dict,
    carried_forward_provenance_from_dict,
    carried_forward_provenance_to_dict,
    origin_baseline_from_dict,
    origin_baseline_to_dict,
)
from lib.formal.receipt_result_types import LastVerifiedFormalReceiptRecord
from lib.formal.receipt_types import AuthoringFileReceipt, FormalProofReceipt

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)

_AUTHORING_RECEIPT_KEYS: Final[frozenset[str]] = frozenset({
    "schema_version",
    "provenance",
    "disposition",
    "stage2_scope_audit_verified",
    "stage2_scope_audit_reason",
    "artifact_refs",
    "created_at",
    "metadata",
})
_RECEIPT_KEYS: Final[frozenset[str]] = frozenset({
    "schema_version",
    "commit_sha",
    "parent_sha",
    "verified_mode",
    "would_block_under_enforce",
    "coverage_map",
    "authoring_provenance",
    "b2_carry_forward",
    "blocking_finding_count",
    "boundary_reason",
    "boundary_evidence_commit_sha",
    "has_commit_boundary_test_delta",
    "verifier_self_modified_files",
    "stage2_scope_audited_files",
    "patch_id",
    "change_key",
    "recorded_at",
    "formal_scratch_dir",
    "metadata",
})
_LAST_VERIFIED_KEYS: Final[frozenset[str]] = frozenset({
    "receipt_mode",
    "origin_baseline",
    "origin_receipt_sha256",
    "latest_carried_commit_sha",
    "formal_scratch_dir",
    "recorded_at",
    "carry_hop_count",
})


def authoring_receipt_to_dict(receipt: AuthoringFileReceipt) -> dict[str, Any]:
    """Encodes `AuthoringFileReceipt` to a canonical JSON dict."""
    return {
        "artifact_refs": list(receipt.artifact_refs),
        "created_at": receipt.created_at,
        "disposition": disposition_to_dict(receipt.disposition),
        "metadata": thaw_json_value(receipt.metadata),
        "provenance": authoring_provenance_to_dict(receipt.provenance),
        "schema_version": receipt.schema_version,
        "stage2_scope_audit_reason": receipt.stage2_scope_audit_reason,
        "stage2_scope_audit_verified": receipt.stage2_scope_audit_verified,
    }


def authoring_receipt_from_dict(raw: object) -> AuthoringFileReceipt:
    """Decodes and validates `AuthoringFileReceipt`."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({"schema_version", "provenance", "disposition"}),
        allowed=_AUTHORING_RECEIPT_KEYS,
        label="AuthoringFileReceipt",
    )
    refs_raw = require_json_list(obj.get("artifact_refs", []),
                                 label="artifact_refs")
    meta_raw = obj.get("metadata", {})
    if not isinstance(meta_raw, Mapping):
        raise ValueError(
            "Invalid AuthoringFileReceipt metadata: expected JSON object.")
    return AuthoringFileReceipt(
        schema_version=obj["schema_version"],
        provenance=authoring_provenance_from_dict(obj["provenance"]),
        disposition=disposition_from_dict(obj["disposition"]),
        stage2_scope_audit_verified=obj.get("stage2_scope_audit_verified",
                                            False),
        stage2_scope_audit_reason=obj.get("stage2_scope_audit_reason", ""),
        artifact_refs=tuple(refs_raw),
        created_at=obj.get("created_at", ""),
        metadata=meta_raw,
    )


def encode_authoring_receipt_json(receipt: AuthoringFileReceipt) -> str:
    """Serializes `AuthoringFileReceipt` to deterministic canonical JSON."""
    return canonical_json_dumps(authoring_receipt_to_dict(receipt)) + "\n"


def decode_authoring_receipt_json(raw_text: str) -> AuthoringFileReceipt:
    """Parses and validates `AuthoringFileReceipt` from strict JSON text."""
    return authoring_receipt_from_dict(
        strict_json_loads_object(raw_text, label="AuthoringFileReceipt JSON"))


def receipt_to_dict(receipt: FormalProofReceipt) -> dict[str, Any]:
    """Encodes `FormalProofReceipt` to a canonical JSON-serializable dict."""
    prov_out = {
        path: authoring_provenance_to_dict(receipt.authoring_provenance[path])
        for path in sorted(receipt.authoring_provenance)
    }
    b2_out = (carried_forward_provenance_to_dict(receipt.b2_carry_forward)
              if receipt.b2_carry_forward is not None else None)
    return {
        "authoring_provenance":
            prov_out,
        "b2_carry_forward":
            b2_out,
        "blocking_finding_count":
            receipt.blocking_finding_count,
        "boundary_evidence_commit_sha":
            receipt.boundary_evidence_commit_sha,
        "boundary_reason":
            receipt.boundary_reason,
        "change_key":
            receipt.change_key,
        "commit_sha":
            receipt.commit_sha,
        "coverage_map":
            coverage_map_to_dict(receipt.coverage_map),
        "formal_scratch_dir":
            receipt.formal_scratch_dir,
        "has_commit_boundary_test_delta":
            receipt.has_commit_boundary_test_delta,
        "metadata":
            thaw_json_value(receipt.metadata),
        "parent_sha":
            receipt.parent_sha,
        "patch_id":
            receipt.patch_id,
        "recorded_at":
            receipt.recorded_at,
        "schema_version":
            receipt.schema_version,
        "stage2_scope_audited_files":
            sorted(receipt.stage2_scope_audited_files),
        "verified_mode":
            receipt.verified_mode,
        "verifier_self_modified_files":
            sorted(receipt.verifier_self_modified_files),
        "would_block_under_enforce":
            receipt.would_block_under_enforce,
    }


def receipt_from_dict(raw: object) -> FormalProofReceipt:
    """Decodes and validates `FormalProofReceipt` from a strict JSON dict."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({
            "schema_version",
            "commit_sha",
            "verified_mode",
            "would_block_under_enforce",
        }),
        allowed=_RECEIPT_KEYS,
        label="FormalProofReceipt",
    )
    cov_map = coverage_map_from_dict(obj.get("coverage_map", {}))
    prov_raw = obj.get("authoring_provenance", {})
    if not isinstance(prov_raw, Mapping):
        raise ValueError("Invalid authoring_provenance: expected JSON object.")
    prov_map = {
        key: authoring_provenance_from_dict(val)
        for key, val in prov_raw.items()
    }
    b2_raw = obj.get("b2_carry_forward")
    b2 = (carried_forward_provenance_from_dict(b2_raw)
          if b2_raw is not None else None)
    vsm_raw = require_json_list(obj.get("verifier_self_modified_files", []),
                                label="verifier_self_modified_files")
    audited_raw = require_json_list(obj.get("stage2_scope_audited_files", []),
                                    label="stage2_scope_audited_files")
    meta_raw = obj.get("metadata", {})
    if not isinstance(meta_raw, Mapping):
        raise ValueError(
            "Invalid FormalProofReceipt metadata: expected JSON object.")
    return FormalProofReceipt(
        schema_version=obj.get("schema_version", RECEIPT_SCHEMA_VERSION),
        commit_sha=obj["commit_sha"],
        parent_sha=obj.get("parent_sha"),
        verified_mode=obj["verified_mode"],
        would_block_under_enforce=obj["would_block_under_enforce"],
        coverage_map=cov_map,
        authoring_provenance=prov_map,
        b2_carry_forward=b2,
        blocking_finding_count=obj.get("blocking_finding_count", 0),
        boundary_reason=obj.get("boundary_reason", ""),
        boundary_evidence_commit_sha=obj.get("boundary_evidence_commit_sha"),
        has_commit_boundary_test_delta=obj.get("has_commit_boundary_test_delta",
                                               False),
        verifier_self_modified_files=normalize_path_frozenset(
            vsm_raw, label="verifier_self_modified_files"),
        stage2_scope_audited_files=normalize_path_frozenset(
            audited_raw, label="stage2_scope_audited_files"),
        patch_id=obj.get("patch_id", ""),
        change_key=obj.get("change_key", ""),
        recorded_at=obj.get("recorded_at", ""),
        formal_scratch_dir=obj.get("formal_scratch_dir", ""),
        metadata=meta_raw,
    )


def encode_receipt_json(receipt: FormalProofReceipt) -> str:
    """Serializes `FormalProofReceipt` to deterministic canonical JSON text."""
    return canonical_json_dumps(receipt_to_dict(receipt)) + "\n"


def decode_receipt_json(raw_text: str) -> FormalProofReceipt:
    """Parses and validates `FormalProofReceipt` from strict JSON text."""
    return receipt_from_dict(
        strict_json_loads_object(raw_text, label="FormalProofReceipt JSON"))


def compute_receipt_sha256(receipt: FormalProofReceipt) -> str:
    """Returns canonical 64-hex SHA-256 digest of `FormalProofReceipt`."""
    if not isinstance(receipt, FormalProofReceipt):
        raise ValueError(
            f"Expected FormalProofReceipt, got {type(receipt).__name__}.")
    return canonical_json_sha256(receipt_to_dict(receipt))


def last_verified_record_to_dict(
    record: LastVerifiedFormalReceiptRecord,) -> dict[str, Any]:
    """Encodes `LastVerifiedFormalReceiptRecord` to a canonical JSON dict."""
    return {
        "carry_hop_count": record.carry_hop_count,
        "formal_scratch_dir": record.formal_scratch_dir,
        "latest_carried_commit_sha": record.latest_carried_commit_sha,
        "origin_baseline": origin_baseline_to_dict(record.origin_baseline),
        "origin_receipt_sha256": record.origin_receipt_sha256,
        "receipt_mode": record.receipt_mode,
        "recorded_at": record.recorded_at,
    }


def last_verified_record_from_dict(
    raw: object,) -> LastVerifiedFormalReceiptRecord:
    """Decodes and validates `LastVerifiedFormalReceiptRecord`."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({
            "receipt_mode",
            "origin_baseline",
            "origin_receipt_sha256",
            "latest_carried_commit_sha",
        }),
        allowed=_LAST_VERIFIED_KEYS,
        label="LastVerifiedFormalReceiptRecord",
    )
    return LastVerifiedFormalReceiptRecord(
        receipt_mode=obj["receipt_mode"],
        origin_baseline=origin_baseline_from_dict(obj["origin_baseline"]),
        origin_receipt_sha256=obj["origin_receipt_sha256"],
        latest_carried_commit_sha=obj["latest_carried_commit_sha"],
        formal_scratch_dir=obj.get("formal_scratch_dir", ""),
        recorded_at=obj.get("recorded_at", ""),
        carry_hop_count=obj.get("carry_hop_count", 0),
    )


__all__ = [
    "authoring_receipt_from_dict",
    "authoring_receipt_to_dict",
    "compute_receipt_sha256",
    "decode_authoring_receipt_json",
    "decode_receipt_json",
    "encode_authoring_receipt_json",
    "encode_receipt_json",
    "last_verified_record_from_dict",
    "last_verified_record_to_dict",
    "receipt_from_dict",
    "receipt_to_dict",
]
