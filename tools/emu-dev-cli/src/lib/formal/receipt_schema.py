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
"""Pure zero-I/O public schema facade for formal verification receipts."""

from __future__ import annotations

from typing import Final

from lib.formal.anchor_primitives import (
    FormalGateError,
    PROOF_MODE_PRECEDENCE,
)
from lib.formal.coverage_map_types import (
    FileCoverageDisposition,
    ReceiptCoverageMap,
)
from lib.formal.receipt_anchor_codec import (
    approved_exemption_from_dict,
    approved_exemption_to_dict,
    coverage_map_from_dict,
    coverage_map_to_dict,
    disposition_from_dict,
    disposition_to_dict,
    stateful_hunk_from_dict,
    stateful_hunk_to_dict,
    symbol_anchor_from_dict,
    symbol_anchor_to_dict,
)
from lib.formal.receipt_codec import (
    authoring_receipt_from_dict,
    authoring_receipt_to_dict,
    compute_receipt_sha256,
    decode_authoring_receipt_json,
    decode_receipt_json,
    encode_authoring_receipt_json,
    encode_receipt_json,
    last_verified_record_from_dict,
    last_verified_record_to_dict,
    receipt_from_dict,
    receipt_to_dict,
)
from lib.formal.receipt_provenance_codec import (
    authoring_provenance_from_dict,
    authoring_provenance_to_dict,
    b2_decision_from_dict,
    b2_decision_to_dict,
    carried_forward_provenance_from_dict,
    carried_forward_provenance_to_dict,
    origin_baseline_from_dict,
    origin_baseline_to_dict,
)
from lib.formal.receipt_primitives import (
    AUTHORING_RECEIPT_SUBDIR,
    DEFAULT_RECEIPT_MAX_BYTES,
    DELETED_BLOB_SENTINEL,
    DISPOSITION_ALLOWED_MODES,
    EMPTY_COVERAGE_ALLOWED_MODES,
    ENFORCE_ACCEPTABLE_MODES,
    FORMAL_PROOF_RECEIPT_FILENAME,
    FormalEngine,
    HISTORY_SUBDIR,
    LAST_VERIFIED_RECEIPT_KEY,
    MAX_JSON_DEPTH,
    MAX_SAFE_TARGET_ID_LEN,
    MIN_BOUNDARY_REASON_LEN,
    RECEIPT_SCHEMA_VERSION,
    REVIEW_SWARM_SUBDIR,
    StateGateMode,
    VALID_FORMAL_ENGINES,
    VALID_STATE_GATE_MODES,
    VALID_VERIFIED_MODES,
    VerifiedMode,
    canonical_json_dumps,
    canonical_json_sha256,
    deep_freeze_json_value,
    normalize_dep_entry,
    normalize_dep_frozenset,
    normalize_dep_tuple,
    normalize_engine,
    normalize_git_oid,
    normalize_optional_git_oid,
    normalize_patch_id,
    normalize_path_frozenset,
    normalize_post_blob_or_deleted,
    normalize_sha256_hex,
    normalize_state_gate_mode,
    normalize_verified_mode,
    sanitize_target_id,
    strict_json_loads,
    strict_json_loads_object,
    thaw_json_value,
    validate_change_key_slug,
    validate_disposition_mode_pair,
)
from lib.formal.receipt_provenance_types import (
    AuthoringFileProvenance,
    B2CarryForwardDecision,
    CarriedForwardReceiptProvenance,
    ImmutableOriginBaseline,
    compute_provenance_sha256,
    compute_receipt_cache_filename,
)
from lib.formal.receipt_result_types import (
    LastVerifiedFormalReceiptRecord,
    ReceiptValidationIssue,
    ReceiptValidationResult,
)
from lib.formal.receipt_types import (
    AuthoringFileReceipt,
    FormalProofReceipt,
    derive_origin_baseline,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)

__all__ = [
    "AUTHORING_RECEIPT_SUBDIR",
    "AuthoringFileProvenance",
    "AuthoringFileReceipt",
    "B2CarryForwardDecision",
    "CarriedForwardReceiptProvenance",
    "DEFAULT_RECEIPT_MAX_BYTES",
    "DELETED_BLOB_SENTINEL",
    "DISPOSITION_ALLOWED_MODES",
    "EMPTY_COVERAGE_ALLOWED_MODES",
    "ENFORCE_ACCEPTABLE_MODES",
    "FORMAL_PROOF_RECEIPT_FILENAME",
    "FileCoverageDisposition",
    "FormalEngine",
    "FormalGateError",
    "FormalProofReceipt",
    "HISTORY_SUBDIR",
    "ImmutableOriginBaseline",
    "LAST_VERIFIED_RECEIPT_KEY",
    "LastVerifiedFormalReceiptRecord",
    "MAX_JSON_DEPTH",
    "MAX_SAFE_TARGET_ID_LEN",
    "MIN_BOUNDARY_REASON_LEN",
    "PROOF_MODE_PRECEDENCE",
    "RECEIPT_SCHEMA_VERSION",
    "REVIEW_SWARM_SUBDIR",
    "ReceiptCoverageMap",
    "ReceiptValidationIssue",
    "ReceiptValidationResult",
    "StateGateMode",
    "VALID_FORMAL_ENGINES",
    "VALID_STATE_GATE_MODES",
    "VALID_VERIFIED_MODES",
    "VerifiedMode",
    "approved_exemption_from_dict",
    "approved_exemption_to_dict",
    "authoring_provenance_from_dict",
    "authoring_provenance_to_dict",
    "authoring_receipt_from_dict",
    "authoring_receipt_to_dict",
    "b2_decision_from_dict",
    "b2_decision_to_dict",
    "canonical_json_dumps",
    "canonical_json_sha256",
    "carried_forward_provenance_from_dict",
    "carried_forward_provenance_to_dict",
    "compute_provenance_sha256",
    "compute_receipt_cache_filename",
    "compute_receipt_sha256",
    "coverage_map_from_dict",
    "coverage_map_to_dict",
    "decode_authoring_receipt_json",
    "decode_receipt_json",
    "deep_freeze_json_value",
    "derive_origin_baseline",
    "disposition_from_dict",
    "disposition_to_dict",
    "encode_authoring_receipt_json",
    "encode_receipt_json",
    "last_verified_record_from_dict",
    "last_verified_record_to_dict",
    "normalize_dep_entry",
    "normalize_dep_frozenset",
    "normalize_dep_tuple",
    "normalize_engine",
    "normalize_git_oid",
    "normalize_optional_git_oid",
    "normalize_patch_id",
    "normalize_path_frozenset",
    "normalize_post_blob_or_deleted",
    "normalize_sha256_hex",
    "normalize_state_gate_mode",
    "normalize_verified_mode",
    "origin_baseline_from_dict",
    "origin_baseline_to_dict",
    "receipt_from_dict",
    "receipt_to_dict",
    "sanitize_target_id",
    "stateful_hunk_from_dict",
    "stateful_hunk_to_dict",
    "strict_json_loads",
    "strict_json_loads_object",
    "symbol_anchor_from_dict",
    "symbol_anchor_to_dict",
    "thaw_json_value",
    "validate_change_key_slug",
    "validate_disposition_mode_pair",
]
