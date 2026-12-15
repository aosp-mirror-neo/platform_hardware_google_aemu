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
"""`CommitFileProvider`-backed formal receipt store and validator facade."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Final, Literal

from lib.commit_provider_types import CommitFileProvider
from lib.formal.anchor_primitives import UNSET, UnsetType
from lib.formal.anchor_types import StatefulHunkSpan
from lib.formal.diff_span_types import FileDiffLineSpans

from lib.formal.receipt_b1_b2 import (
    build_carried_forward_receipt,
    compose_b1_coverage_map,
    compute_authoring_file_provenance,
    remap_receipt_coverage_map_for_b2,
)
from lib.formal.receipt_cache_io import (
    DEFAULT_FILE_MODE,
    atomic_write_utf8_no_symlink,
    ensure_contained_dir,
    load_authoring_receipt,
    load_commit_receipt,
    read_bounded_utf8_no_symlink,
    resolve_authoring_receipt_path,
    resolve_commit_receipt_path,
    resolve_history_path,
    save_authoring_receipt,
    save_commit_receipt,
)
from lib.formal.receipt_history import (
    advance_carried_forward_receipt,
    clear_last_verified_formal_receipt,
    load_last_verified_formal_receipt,
    record_direct_verified_receipt,
    save_last_verified_formal_receipt,
)
from lib.formal.receipt_schema import (
    AUTHORING_RECEIPT_SUBDIR,
    AuthoringFileProvenance,
    AuthoringFileReceipt,
    B2CarryForwardDecision,
    CarriedForwardReceiptProvenance,
    DEFAULT_RECEIPT_MAX_BYTES,
    DELETED_BLOB_SENTINEL,
    DISPOSITION_ALLOWED_MODES,
    EMPTY_COVERAGE_ALLOWED_MODES,
    ENFORCE_ACCEPTABLE_MODES,
    FORMAL_PROOF_RECEIPT_FILENAME,
    FileCoverageDisposition,
    FormalEngine,
    FormalGateError,
    FormalProofReceipt,
    HISTORY_SUBDIR,
    ImmutableOriginBaseline,
    LAST_VERIFIED_RECEIPT_KEY,
    LastVerifiedFormalReceiptRecord,
    MAX_JSON_DEPTH,
    MAX_SAFE_TARGET_ID_LEN,
    MIN_BOUNDARY_REASON_LEN,
    PROOF_MODE_PRECEDENCE,
    RECEIPT_SCHEMA_VERSION,
    REVIEW_SWARM_SUBDIR,
    ReceiptCoverageMap,
    ReceiptValidationIssue,
    ReceiptValidationResult,
    StateGateMode,
    VALID_FORMAL_ENGINES,
    VALID_STATE_GATE_MODES,
    VALID_VERIFIED_MODES,
    VerifiedMode,
    approved_exemption_from_dict,
    approved_exemption_to_dict,
    authoring_provenance_from_dict,
    authoring_provenance_to_dict,
    authoring_receipt_from_dict,
    authoring_receipt_to_dict,
    b2_decision_from_dict,
    b2_decision_to_dict,
    canonical_json_dumps,
    canonical_json_sha256,
    carried_forward_provenance_from_dict,
    carried_forward_provenance_to_dict,
    compute_provenance_sha256,
    compute_receipt_cache_filename,
    compute_receipt_sha256,
    coverage_map_from_dict,
    coverage_map_to_dict,
    decode_authoring_receipt_json,
    decode_receipt_json,
    deep_freeze_json_value,
    derive_origin_baseline,
    disposition_from_dict,
    disposition_to_dict,
    encode_authoring_receipt_json,
    encode_receipt_json,
    last_verified_record_from_dict,
    last_verified_record_to_dict,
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
    origin_baseline_from_dict,
    origin_baseline_to_dict,
    receipt_from_dict,
    receipt_to_dict,
    sanitize_target_id,
    stateful_hunk_from_dict,
    stateful_hunk_to_dict,
    strict_json_loads,
    strict_json_loads_object,
    symbol_anchor_from_dict,
    symbol_anchor_to_dict,
    thaw_json_value,
    validate_change_key_slug,
    validate_disposition_mode_pair,
)
from lib.formal.receipt_validator import (
    ENFORCE_ONLY_ISSUE_CODES,
    ReceiptSoundnessValidator,
)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


def load_verified_upload_receipt(
    swarm_cache_root: Path,
    commit_sha: str,
    *,
    validator: ReceiptSoundnessValidator | None = None,
    expected_parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET,
    state_gate_mode: StateGateMode = "ENFORCE",
    required_stateful_files: Iterable[str] | None = None,
    hunks_by_file: Mapping[str, Sequence[StatefulHunkSpan]] | None = None,
    diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
    commit_provider: CommitFileProvider | None = None,
    origin_receipt: FormalProofReceipt | None = None,
    origin_diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
    revision_id: str = "",
    target_id: str | None = None,
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES,
) -> tuple[FormalProofReceipt | None, ReceiptValidationResult | None]:
    """Loads `formal_proof_receipt.json` and runs soundness validation."""
    gate_mode = normalize_state_gate_mode(state_gate_mode)
    if gate_mode == "ENFORCE" and commit_provider is None:
        raise FormalGateError(
            "load_verified_upload_receipt requires a live commit_provider "
            "when state_gate_mode='ENFORCE'.",
            error_code="COMMIT_PROVIDER_REQUIRED",
            remediation="Pass a CommitFileProvider or use "
            "state_gate_mode='ADVISORY' for offline structural checks.",
        )
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    loaded = load_commit_receipt(
        swarm_cache_root,
        clean_sha if target_id is None else target_id,
        revision_id=revision_id,
        max_bytes=max_bytes,
        strict=True,
    )
    if loaded is None:
        return None, None
    eff_origin = origin_receipt
    if eff_origin is None and loaded.b2_carry_forward is not None:
        eff_origin = load_commit_receipt(
            swarm_cache_root,
            loaded.b2_carry_forward.origin_baseline.origin_commit_sha,
            max_bytes=max_bytes,
            strict=True,
        )
    active = validator or ReceiptSoundnessValidator()
    result = active.validate_receipt(
        loaded,
        expected_commit_sha=clean_sha,
        expected_parent_sha=expected_parent_sha,
        state_gate_mode=gate_mode,
        required_stateful_files=required_stateful_files,
        hunks_by_file=hunks_by_file,
        diffs_by_file=diffs_by_file,
        commit_provider=commit_provider,
        origin_receipt=eff_origin,
        origin_diffs_by_file=origin_diffs_by_file,
    )
    return loaded, result


__all__ = [
    "AUTHORING_RECEIPT_SUBDIR",
    "AuthoringFileProvenance",
    "AuthoringFileReceipt",
    "B2CarryForwardDecision",
    "CarriedForwardReceiptProvenance",
    "DEFAULT_FILE_MODE",
    "DEFAULT_RECEIPT_MAX_BYTES",
    "DELETED_BLOB_SENTINEL",
    "DISPOSITION_ALLOWED_MODES",
    "EMPTY_COVERAGE_ALLOWED_MODES",
    "ENFORCE_ACCEPTABLE_MODES",
    "ENFORCE_ONLY_ISSUE_CODES",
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
    "ReceiptSoundnessValidator",
    "ReceiptValidationIssue",
    "ReceiptValidationResult",
    "StateGateMode",
    "VALID_FORMAL_ENGINES",
    "VALID_STATE_GATE_MODES",
    "VALID_VERIFIED_MODES",
    "VerifiedMode",
    "advance_carried_forward_receipt",
    "approved_exemption_from_dict",
    "approved_exemption_to_dict",
    "atomic_write_utf8_no_symlink",
    "authoring_provenance_from_dict",
    "authoring_provenance_to_dict",
    "authoring_receipt_from_dict",
    "authoring_receipt_to_dict",
    "b2_decision_from_dict",
    "b2_decision_to_dict",
    "build_carried_forward_receipt",
    "canonical_json_dumps",
    "canonical_json_sha256",
    "carried_forward_provenance_from_dict",
    "carried_forward_provenance_to_dict",
    "clear_last_verified_formal_receipt",
    "compose_b1_coverage_map",
    "compute_authoring_file_provenance",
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
    "ensure_contained_dir",
    "last_verified_record_from_dict",
    "last_verified_record_to_dict",
    "load_authoring_receipt",
    "load_commit_receipt",
    "load_last_verified_formal_receipt",
    "load_verified_upload_receipt",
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
    "read_bounded_utf8_no_symlink",
    "receipt_from_dict",
    "receipt_to_dict",
    "record_direct_verified_receipt",
    "remap_receipt_coverage_map_for_b2",
    "resolve_authoring_receipt_path",
    "resolve_commit_receipt_path",
    "resolve_history_path",
    "sanitize_target_id",
    "save_authoring_receipt",
    "save_commit_receipt",
    "save_last_verified_formal_receipt",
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
