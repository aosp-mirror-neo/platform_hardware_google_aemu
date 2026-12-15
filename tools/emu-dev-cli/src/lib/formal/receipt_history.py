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
"""History helpers managing `last_verified_formal_receipt` per change key."""

from __future__ import annotations

from collections.abc import Iterable
import json
from pathlib import Path
from typing import Any, Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.receipt_cache_io import (
    atomic_write_utf8_no_symlink,
    read_bounded_utf8_no_symlink,
    resolve_history_path,
)
from lib.formal.receipt_codec import (
    compute_receipt_sha256,
    last_verified_record_from_dict,
    last_verified_record_to_dict,
)
from lib.formal.receipt_primitives import (
    DEFAULT_RECEIPT_MAX_BYTES,
    LAST_VERIFIED_RECEIPT_KEY,
    normalize_git_oid,
    strict_json_loads_object,
    validate_change_key_slug,
)
from lib.formal.receipt_result_types import LastVerifiedFormalReceiptRecord
from lib.formal.receipt_types import (
    FormalProofReceipt,
    derive_origin_baseline,
)

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


def _read_history_document(
    swarm_cache_root: Path,
    change_key: str,
    *,
    max_bytes: int,
    strict: bool,
) -> tuple[Path, dict[str, Any] | None]:
    slug = validate_change_key_slug(change_key)
    history_path = resolve_history_path(swarm_cache_root, slug)
    try:
        raw = read_bounded_utf8_no_symlink(
            swarm_cache_root,
            history_path,
            max_bytes=max_bytes,
            label="formal history",
            strict_utf8=strict,
        )
    except FormalGateError as exc:
        if exc.error_code == "INVALID_RECEIPT_JSON":
            raise FormalGateError(
                f"Malformed history UTF-8 at {history_path}: {exc}",
                error_code="INVALID_HISTORY_JSON",
                remediation="Inspect or delete corrupted history JSON file.",
                cause=exc,
            ) from exc
        raise
    if raw is None:
        return history_path, None
    try:
        parsed = strict_json_loads_object(raw, label="formal history JSON")
    except ValueError as exc:
        if strict:
            raise FormalGateError(
                f"Malformed history JSON at {history_path}: {exc}",
                error_code="INVALID_HISTORY_JSON",
                remediation="Inspect or delete corrupted history JSON file.",
                cause=exc,
            ) from exc
        return history_path, None
    return history_path, parsed


def _write_history_document(
    swarm_cache_root: Path,
    history_path: Path,
    doc: dict[str, Any],
    *,
    fsync: bool = False,
) -> Path:
    text = (json.dumps(
        doc,
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
    ) + "\n")
    return atomic_write_utf8_no_symlink(
        swarm_cache_root,
        history_path,
        text,
        fsync=fsync,
        label="formal history",
    )


def load_last_verified_formal_receipt(
    change_key: str,
    swarm_cache_root: Path,
    *,
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES,
    strict: bool = False,
) -> LastVerifiedFormalReceiptRecord | None:
    """Loads top-level `last_verified_formal_receipt` for `change_key`."""
    history_path, doc = _read_history_document(
        swarm_cache_root,
        change_key,
        max_bytes=max_bytes,
        strict=strict,
    )
    if doc is None or LAST_VERIFIED_RECEIPT_KEY not in doc:
        return None
    raw_entry = doc[LAST_VERIFIED_RECEIPT_KEY]
    if raw_entry is None:
        return None
    try:
        return last_verified_record_from_dict(raw_entry)
    except ValueError as exc:
        if strict:
            raise FormalGateError(
                f"Invalid {LAST_VERIFIED_RECEIPT_KEY!r} in {history_path}: "
                f"{exc}",
                error_code="INVALID_HISTORY_RECEIPT",
                remediation="Re-run direct formal verification for this CL.",
                cause=exc,
            ) from exc
        return None


def save_last_verified_formal_receipt(
    change_key: str,
    swarm_cache_root: Path,
    record: LastVerifiedFormalReceiptRecord,
    *,
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES,
    fsync: bool = False,
) -> Path:
    """Persists `last_verified_formal_receipt` in a dedicated bounded file."""
    if not isinstance(record, LastVerifiedFormalReceiptRecord):
        raise ValueError("Expected LastVerifiedFormalReceiptRecord, got "
                         f"{type(record).__name__}.")
    slug = validate_change_key_slug(change_key)
    history_path, existing = _read_history_document(
        swarm_cache_root,
        slug,
        max_bytes=max_bytes,
        strict=True,
    )
    doc = dict(existing) if existing is not None else {}
    doc["change_key"] = slug
    doc[LAST_VERIFIED_RECEIPT_KEY] = last_verified_record_to_dict(record)
    return _write_history_document(
        swarm_cache_root,
        history_path,
        doc,
        fsync=fsync,
    )


def record_direct_verified_receipt(
    change_key: str,
    swarm_cache_root: Path,
    receipt: FormalProofReceipt,
    stateful_deps: Iterable[str] = (),
    *,
    formal_scratch_dir: str | None = None,
    recorded_at: str | None = None,
    fsync: bool = False,
) -> LastVerifiedFormalReceiptRecord:
    """Anchors a freshly verified direct `B1`/`B3` receipt as the baseline."""
    if receipt.verified_mode == "advisory_unverified":
        raise FormalGateError(
            "Cannot anchor an 'advisory_unverified' receipt as "
            "last_verified_formal_receipt.",
            error_code="ADVISORY_UNVERIFIED_REJECTED",
            remediation="Complete formal verification before storing history.",
        )
    if receipt.b2_carry_forward is not None:
        raise FormalGateError(
            "record_direct_verified_receipt requires a direct (non-B2) "
            "receipt; use advance_carried_forward_receipt for B2 hops.",
            error_code="CARRIED_RECEIPT_NOT_ORIGIN",
            remediation="Use advance_carried_forward_receipt to keep "
            "origin_baseline immutable.",
        )
    if receipt.would_block_under_enforce or receipt.blocking_finding_count > 0:
        raise FormalGateError(
            "Cannot anchor a blocking receipt (would_block_under_enforce="
            f"{receipt.would_block_under_enforce}, blocking_finding_count="
            f"{receipt.blocking_finding_count}) as "
            "last_verified_formal_receipt.",
            error_code="BLOCKING_RECEIPT_REJECTED",
            remediation="Resolve blocking findings before anchoring history.",
        )
    if receipt.unaudited_scope_audit_files:
        raise FormalGateError(
            "Cannot anchor receipt with unaudited Stage-2 scope audit "
            f"file(s): {list(receipt.unaudited_scope_audit_files)}.",
            error_code="UNAUDITED_STAGE2_SCOPE_REQUIRED",
            remediation="Complete Stage-2 scope audit before storing history.",
        )
    baseline = derive_origin_baseline(receipt, stateful_deps)
    origin_digest = compute_receipt_sha256(receipt)
    record = LastVerifiedFormalReceiptRecord(
        receipt_mode=receipt.verified_mode,
        origin_baseline=baseline,
        origin_receipt_sha256=origin_digest,
        latest_carried_commit_sha=receipt.commit_sha,
        formal_scratch_dir=(receipt.formal_scratch_dir if formal_scratch_dir
                            is None else formal_scratch_dir),
        recorded_at=(receipt.recorded_at
                     if recorded_at is None else recorded_at),
        carry_hop_count=0,
    )
    save_last_verified_formal_receipt(
        change_key,
        swarm_cache_root,
        record,
        fsync=fsync,
    )
    return record


def advance_carried_forward_receipt(
    change_key: str,
    swarm_cache_root: Path,
    candidate_sha: str,
    *,
    expected_origin_commit_sha: str | None = None,
    recorded_at: str | None = None,
    formal_scratch_dir: str | None = None,
    fsync: bool = False,
) -> LastVerifiedFormalReceiptRecord:
    """Updates `latest_carried_commit_sha` keeping `origin_baseline` immutable."""
    existing = load_last_verified_formal_receipt(
        change_key,
        swarm_cache_root,
        strict=True,
    )
    if existing is None:
        raise FormalGateError(
            f"No existing {LAST_VERIFIED_RECEIPT_KEY!r} baseline found for "
            f"change_key={change_key!r}.",
            error_code="MISSING_ORIGIN_HISTORY",
            remediation="Anchor a direct receipt first with "
            "record_direct_verified_receipt.",
        )
    if expected_origin_commit_sha is not None:
        exp = normalize_git_oid(
            expected_origin_commit_sha,
            label="expected_origin_commit_sha",
        )
        if existing.origin_baseline.origin_commit_sha != exp:
            raise FormalGateError(
                f"History origin_commit_sha mismatch for {change_key!r}: "
                f"found {existing.origin_baseline.origin_commit_sha!r}, "
                f"expected {exp!r}.",
                error_code="ORIGIN_BASELINE_MISMATCH",
                remediation="Re-run verification from the expected baseline.",
            )
    updated = existing.with_carried_commit(
        candidate_sha,
        recorded_at=recorded_at,
        formal_scratch_dir=formal_scratch_dir,
    )
    save_last_verified_formal_receipt(
        change_key,
        swarm_cache_root,
        updated,
        fsync=fsync,
    )
    return updated


def clear_last_verified_formal_receipt(
    change_key: str,
    swarm_cache_root: Path,
    *,
    max_bytes: int = DEFAULT_RECEIPT_MAX_BYTES,
    fsync: bool = False,
) -> bool:
    """Removes `last_verified_formal_receipt` from the receipt history file."""
    slug = validate_change_key_slug(change_key)
    history_path, doc = _read_history_document(
        swarm_cache_root,
        slug,
        max_bytes=max_bytes,
        strict=True,
    )
    if doc is None or LAST_VERIFIED_RECEIPT_KEY not in doc:
        return False
    updated = dict(doc)
    del updated[LAST_VERIFIED_RECEIPT_KEY]
    _write_history_document(
        swarm_cache_root,
        history_path,
        updated,
        fsync=fsync,
    )
    return True


__all__ = [
    "advance_carried_forward_receipt",
    "clear_last_verified_formal_receipt",
    "load_last_verified_formal_receipt",
    "record_direct_verified_receipt",
    "save_last_verified_formal_receipt",
]
