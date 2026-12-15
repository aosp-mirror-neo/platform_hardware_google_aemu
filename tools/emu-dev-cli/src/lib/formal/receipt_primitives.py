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
"""Pure zero-I/O receipt constants, validators, and strict JSON primitives."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence, Set as AbstractSet
import hashlib
import json
import math
import re
from types import MappingProxyType
from typing import Any, Final, Literal, get_args

from lib.commit_tree_index import is_null_oid
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.anchor_primitives import (
    DispositionKind,
    ProofMode,
    normalize_relative_path,
    require_str,
)
from lib.git_primitives import is_commit_oid

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)

RECEIPT_SCHEMA_VERSION: Final[int] = 1
MAX_SAFE_TARGET_ID_LEN: Final[int] = 24
FORMAL_PROOF_RECEIPT_FILENAME: Final[str] = "formal_proof_receipt.json"
AUTHORING_RECEIPT_SUBDIR: Final[str] = "receipts"
HISTORY_SUBDIR: Final[str] = "history"
REVIEW_SWARM_SUBDIR: Final[str] = "review-swarm"
LAST_VERIFIED_RECEIPT_KEY: Final[str] = "last_verified_formal_receipt"
DELETED_BLOB_SENTINEL: Final[str] = "DELETED"
DEFAULT_RECEIPT_MAX_BYTES: Final[int] = 2 * 1024 * 1024
MAX_JSON_DEPTH: Final[int] = 64
MIN_BOUNDARY_REASON_LEN: Final[int] = 25

# Closed 6-value `verified_mode` enum mirroring `ProofMode`.
VerifiedMode = Literal["state_transition_proof", "equivalence_proof",
                       "not_state_mutating", "inconclusive_boundary",
                       "stateless_fast_skip", "advisory_unverified"]
StateGateMode = Literal["ADVISORY", "ENFORCE"]
FormalEngine = Literal["tlc", "lean", "smt", "stage2_exemption", "boundary",
                       "none"]
VALID_VERIFIED_MODES: Final[frozenset[str]] = frozenset(get_args(VerifiedMode))
ENFORCE_ACCEPTABLE_MODES: Final[frozenset[str]] = frozenset(
    VALID_VERIFIED_MODES - {"advisory_unverified"})
EMPTY_COVERAGE_ALLOWED_MODES: Final[frozenset[str]] = frozenset({
    "stateless_fast_skip", "advisory_unverified", "inconclusive_boundary"})
VALID_STATE_GATE_MODES: Final[frozenset[str]] = frozenset(get_args(StateGateMode))
VALID_FORMAL_ENGINES: Final[frozenset[str]] = frozenset(get_args(FormalEngine))

DISPOSITION_ALLOWED_MODES: Final[Mapping[str, frozenset[str]]] = MappingProxyType({
    "anchored_proof": frozenset({"state_transition_proof", "equivalence_proof"}),
    "approved_ring2_exemption": frozenset({"not_state_mutating"}),
    "degraded_boundary": frozenset({"inconclusive_boundary"}),
})

_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-fA-F]{64}")
_CHANGE_KEY_UNSAFE_CHARS: Final[frozenset[str]] = frozenset(
    '\\/:<>"|?*\x00\r\n')


def sanitize_target_id(target_id: str) -> str:
    """Normalizes a target SHA or CL ID into a filesystem-safe directory slug.

    Preserves exact compatibility with legacy `review_targets.sanitize_target_id`
    semantics across `harness` commands and sidecar bundle discovery.
    """
    cleaned = "".join(
        c for c in (target_id or "") if c.isalnum() or c in ("-", "_"))
    return cleaned[:MAX_SAFE_TARGET_ID_LEN] or "head"


def validate_change_key_slug(change_key: str) -> str:
    """Validates a single history filename slug without traversal sequences."""
    raw = require_str(change_key, label="change_key").strip()
    if not raw or raw in (".", "..") or ".." in raw:
        raise ValueError(
            f"Invalid change_key={change_key!r}: must be a non-empty "
            "single-segment identifier without '..'.")
    if any(ch in _CHANGE_KEY_UNSAFE_CHARS or ord(ch) < 0x20 for ch in raw):
        raise ValueError(
            f"Invalid change_key={change_key!r}: path separators, Windows-"
            "reserved characters, and control characters are forbidden.")
    return raw


def normalize_git_oid(value: object, *, label: str) -> str:
    """Validates a non-null 40-hex SHA-1 or 64-hex SHA-256 Git OID."""
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid {label}={value!r}: expected 40- or 64-hex Git OID str, "
            f"got {type(value).__name__}.")
    if value != value.strip() or not is_commit_oid(value):
        raise ValueError(
            f"Invalid {label}={value!r}: expected an exact 40-hex SHA-1 or "
            "64-hex SHA-256 Git OID without leading/trailing whitespace.")
    lowered = value.lower()
    if is_null_oid(lowered):
        raise ValueError(
            f"Invalid {label}={value!r}: all-zero Git null OID is forbidden.")
    return lowered


def normalize_optional_git_oid(value: object, *, label: str) -> str | None:
    """Validates an optional Git OID (`None` permitted for root/added)."""
    if value is None:
        return None
    return normalize_git_oid(value, label=label)


def normalize_post_blob_or_deleted(value: object, *, label: str) -> str:
    """Validates a post-image blob OID or the exact `'DELETED'` sentinel."""
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid {label}={value!r}: expected Git blob OID or "
            f"{DELETED_BLOB_SENTINEL!r}, got {type(value).__name__}.")
    if value == DELETED_BLOB_SENTINEL:
        return DELETED_BLOB_SENTINEL
    return normalize_git_oid(value, label=label)


def normalize_sha256_hex(value: object, *, label: str) -> str:
    """Validates a lowercase-normalized 64-hex SHA-256 digest."""
    if not isinstance(value, str) or not _SHA256_HEX_RE.fullmatch(value):
        raise ValueError(
            f"Invalid {label}={value!r}: expected a 64-hex SHA-256 digest.")
    return value.lower()


def normalize_patch_id(value: object, *, label: str = "patch_id") -> str:
    """Validates an optional Git patch-id (empty string or 40/64-hex OID)."""
    text = require_str(value, label=label)
    if text == "":
        return ""
    return normalize_git_oid(text, label=label)


def normalize_engine(value: object, *, label: str = "engine") -> FormalEngine:
    """Validates that `value` is in the closed `FormalEngine` allowlist."""
    if not isinstance(value, str) or value not in VALID_FORMAL_ENGINES:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_FORMAL_ENGINES)}.")
    return value  # type: ignore[return-value]


def normalize_verified_mode(
    value: object,
    *,
    label: str = "verified_mode",
) -> VerifiedMode:
    """Validates membership in the closed 6-value `VerifiedMode` enum."""
    if not isinstance(value, str) or value not in VALID_VERIFIED_MODES:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_VERIFIED_MODES)}.")
    return value  # type: ignore[return-value]


def normalize_state_gate_mode(
    value: object,
    *,
    label: str = "state_gate_mode",
) -> StateGateMode:
    """Validates membership in `{'ADVISORY', 'ENFORCE'}`."""
    if not isinstance(value, str) or value not in VALID_STATE_GATE_MODES:
        raise ValueError(
            f"Invalid {label}={value!r}: expected 'ADVISORY' or 'ENFORCE'.")
    return value  # type: ignore[return-value]


def validate_disposition_mode_pair(
    disposition_kind: DispositionKind,
    proof_mode: ProofMode,
    *,
    file_path: str,
) -> None:
    """Ensures `disposition_kind` matches its legal `proof_mode` family."""
    allowed = DISPOSITION_ALLOWED_MODES.get(disposition_kind)
    if allowed is None or proof_mode not in allowed:
        raise ValueError(
            f"Incompatible disposition for {file_path!r}: "
            f"disposition_kind={disposition_kind!r} does not allow "
            f"proof_mode={proof_mode!r} "
            f"(expected {sorted(allowed or ())}).")


def _require_iterable_not_str(items: object, *, label: str) -> Iterable[Any]:
    if isinstance(items, (str, bytes, bytearray)):
        raise ValueError(
            f"Invalid {label}={items!r}: expected iterable of strings, "
            f"not scalar {type(items).__name__}.")
    if not isinstance(items, Iterable):
        raise ValueError(
            f"Invalid {label}={items!r}: expected iterable of strings, "
            f"got {type(items).__name__}.")
    return items


def normalize_path_frozenset(items: object, *, label: str) -> frozenset[str]:
    """Normalizes an iterable of repo-relative paths into a `frozenset`."""
    seq = _require_iterable_not_str(items, label=label)
    return frozenset(normalize_relative_path(raw, label=label) for raw in seq)


def normalize_dep_entry(raw: object, *, label: str) -> str:
    """Normalizes a dependency path or exact `DEP_CAP_EXCEEDED` sentinel."""
    if raw == DEP_CAP_EXCEEDED:
        return DEP_CAP_EXCEEDED
    if not isinstance(raw, str):
        raise ValueError(f"Invalid {label}={raw!r}: expected path str or "
                         f"{DEP_CAP_EXCEEDED!r}, got {type(raw).__name__}.")
    return normalize_relative_path(raw, label=label)


def normalize_dep_frozenset(items: object, *, label: str) -> frozenset[str]:
    """Normalizes dependency paths (preserving `DEP_CAP_EXCEEDED` marker)."""
    seq = _require_iterable_not_str(items, label=label)
    return frozenset(normalize_dep_entry(raw, label=label) for raw in seq)


def normalize_dep_tuple(items: object, *, label: str) -> tuple[str, ...]:
    """Normalizes dependency paths to a sorted unique `tuple[str, ...]`."""
    return tuple(sorted(normalize_dep_frozenset(items, label=label)))


class _FreezePathError(Exception):
    """Internal error recording path segments lazily during deep freeze."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.segments: list[str] = []


def _check_utf8_scalar(text: str, *, label: str) -> None:
    try:
        text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"Invalid {label}: lone UTF-16 surrogate is forbidden.") from exc


def _freeze_child(val: Any, seg: str, depth: int, max_depth: int) -> Any:
    try:
        return _deep_freeze(val, depth, max_depth)
    except _FreezePathError as exc:
        exc.segments.append(seg)
        raise


def _freeze_mapping(
    value: Mapping[Any, Any],
    depth: int,
    max_depth: int,
) -> Mapping[str, Any]:
    frozen: dict[str, Any] = {}
    for k, v in value.items():
        if not isinstance(k, str):
            raise _FreezePathError(
                f"key {k!r}: expected str, got {type(k).__name__}.")
        _deep_freeze(k, depth + 1, max_depth)
        frozen[k] = _freeze_child(v, f"[{k!r}]", depth + 1, max_depth)
    return MappingProxyType(frozen)


def _deep_freeze(value: Any, depth: int, max_depth: int) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        try:
            value.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise _FreezePathError(
                "lone UTF-16 surrogate is forbidden.") from exc
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _FreezePathError(f"non-finite float {value!r} is forbidden.")
        return value
    if depth >= max_depth and isinstance(value, (Mapping, list, tuple)):
        raise _FreezePathError(
            f"JSON nesting depth exceeds maximum of {max_depth}.")
    if isinstance(value, Mapping):
        return _freeze_mapping(value, depth, max_depth)
    if isinstance(value, (list, tuple)):
        return tuple(
            _freeze_child(item, f"[{idx}]", depth + 1, max_depth)
            for idx, item in enumerate(value))
    if isinstance(value, (set, frozenset, AbstractSet)):
        raise _FreezePathError(
            "unordered set is not JSON-deterministic; use list/tuple.")
    raise _FreezePathError(
        f"unsupported non-JSON type {type(value).__name__}.")


def deep_freeze_json_value(
    value: Any,
    *,
    label: str = "value",
    max_depth: int = MAX_JSON_DEPTH,
) -> Any:
    """Deep-freezes JSON-compatible values with bounded depth & UTF-8 checks."""
    try:
        return _deep_freeze(value, 0, max_depth)
    except _FreezePathError as exc:
        path = "".join(reversed(exc.segments))
        raise ValueError(f"Invalid {label}{path}: {exc.message}") from exc


def thaw_json_value(value: Any, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """Converts deep-frozen `MappingProxyType`/`tuple` back to JSON containers."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        _check_utf8_scalar(value, label="JSON string")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float {value!r} cannot be serialized.")
        return value
    if max_depth <= 0 and isinstance(value, (Mapping, list, tuple)):
        raise ValueError("JSON nesting depth exceeds thaw limit.")
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            _check_utf8_scalar(str(k), label="JSON key")
            out[k] = thaw_json_value(v, max_depth=max_depth - 1)
        return out
    if isinstance(value, (list, tuple)):
        return [thaw_json_value(item, max_depth=max_depth - 1) for item in value]
    raise ValueError(
        f"Unsupported non-JSON value of type {type(value).__name__}.")


def _validate_decoded_json_tree(
    root: Any,
    *,
    label: str,
    max_depth: int,
) -> None:
    """Iteratively verifies nesting depth and UTF-8 scalars (no lone surrogates)."""
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, str):
            _check_utf8_scalar(node, label=label)
            continue
        if not isinstance(node, (dict, list)):
            continue
        if depth >= max_depth:
            raise ValueError(
                f"Invalid {label}: JSON nesting depth exceeds {max_depth}.")
        if isinstance(node, dict):
            stack.extend((k, depth + 1) for k in node)
            stack.extend((v, depth + 1) for v in node.values())
            continue
        stack.extend((item, depth + 1) for item in node)


def canonical_json_dumps(payload: Any) -> str:
    """Encodes a JSON-compatible value deterministically (`allow_nan=False`)."""
    plain = thaw_json_value(payload)
    return json.dumps(
        plain,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_json_sha256(payload: Any) -> str:
    """Returns lowercase 64-hex SHA-256 of canonical UTF-8 JSON encoding."""
    return hashlib.sha256(
        canonical_json_dumps(payload).encode("utf-8")).hexdigest()


def _reject_duplicate_json_keys(
    pairs: Sequence[tuple[str, Any]],) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON object key {key!r} is forbidden.")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ValueError(
        f"Non-standard JSON constant {token!r} (NaN/Infinity) is forbidden.")


def _parse_finite_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ValueError(
            f"Non-finite JSON float literal {token!r} is forbidden.")
    return val


def strict_json_loads(
    raw_text: str,
    *,
    label: str = "JSON payload",
    max_depth: int = MAX_JSON_DEPTH,
) -> Any:
    """Parses JSON strictly, rejecting duplicates, surrogates, and deep trees."""
    if not isinstance(raw_text, str):
        raise ValueError(
            f"Invalid {label}: expected str, got {type(raw_text).__name__}.")
    _check_utf8_scalar(raw_text, label=label)
    if not raw_text.strip():
        raise ValueError(f"Invalid {label}: empty JSON payload.")
    try:
        parsed = json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except RecursionError as exc:
        raise ValueError(
            f"Invalid {label}: JSON nesting exceeds recursion limit.") from exc
    _validate_decoded_json_tree(parsed, label=label, max_depth=max_depth)
    return parsed


def strict_json_loads_object(
    raw_text: str,
    *,
    label: str = "JSON object",
) -> dict[str, Any]:
    """Parses JSON strictly and verifies the root value is a JSON object."""
    parsed = strict_json_loads(raw_text, label=label)
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid {label}: expected top-level JSON object, "
                         f"got {type(parsed).__name__}.")
    return parsed


__all__ = (
    "AUTHORING_RECEIPT_SUBDIR DEFAULT_RECEIPT_MAX_BYTES DELETED_BLOB_SENTINEL "
    "DISPOSITION_ALLOWED_MODES EMPTY_COVERAGE_ALLOWED_MODES "
    "ENFORCE_ACCEPTABLE_MODES FORMAL_PROOF_RECEIPT_FILENAME FormalEngine "
    "HISTORY_SUBDIR LAST_VERIFIED_RECEIPT_KEY MAX_JSON_DEPTH "
    "MAX_SAFE_TARGET_ID_LEN MIN_BOUNDARY_REASON_LEN RECEIPT_SCHEMA_VERSION "
    "REVIEW_SWARM_SUBDIR StateGateMode VALID_FORMAL_ENGINES "
    "VALID_STATE_GATE_MODES VALID_VERIFIED_MODES VerifiedMode "
    "canonical_json_dumps canonical_json_sha256 deep_freeze_json_value "
    "normalize_dep_entry normalize_dep_frozenset normalize_dep_tuple "
    "normalize_engine normalize_git_oid normalize_optional_git_oid "
    "normalize_patch_id normalize_path_frozenset "
    "normalize_post_blob_or_deleted normalize_sha256_hex "
    "normalize_state_gate_mode normalize_verified_mode sanitize_target_id "
    "strict_json_loads strict_json_loads_object thaw_json_value "
    "validate_change_key_slug validate_disposition_mode_pair").split()
