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
"""Pure zero-I/O verification manifest parsing and monotonic merge."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from types import MappingProxyType
from typing import Any, Final

from lib.formal.anchor_primitives import (
    PROOF_MODE_PRECEDENCE,
    require_bool,
    require_nonempty_str,
)
from lib.formal.anchors import FormalGateError, normalize_relative_path

__PURE_ZERO_IO__: Final[bool] = True

VERIFICATION_MANIFEST_PATH: Final[str] = (
    "docs/verification/verification_manifest.json")
FORMAL_SPEC_EXTENSIONS: Final[tuple[str, ...]] = (
    ".tla",
    ".cfg",
    ".lean",
    ".smt2",
)
FORMAL_SPEC_FILENAMES: Final[frozenset[str]] = frozenset({"lakefile.toml"})

_DEFAULT_SEVERITY: Final[str] = "blocking"
_DEFAULT_MODE: Final[str] = "state_transition_proof"

_SEVERITY_RANK: Final[Mapping[str, int]] = MappingProxyType({
    "advisory": 0,
    "info": 0,
    "warning": 1,
    "blocking": 2,
    "enforce": 2,
    "error": 2,
})

# Verification-strength order (distinct from `PROOF_MODE_PRECEDENCE`,
# where `advisory_unverified` has highest failure precedence).
_MODE_STRENGTH_RANK: Final[Mapping[str, int]] = MappingProxyType({
    "advisory_unverified":
    0,
    "inconclusive_boundary":
    1,
    "stateless_fast_skip":
    2 + PROOF_MODE_PRECEDENCE["stateless_fast_skip"],
    "not_state_mutating":
    2 + PROOF_MODE_PRECEDENCE["not_state_mutating"],
    "equivalence_proof":
    2 + PROOF_MODE_PRECEDENCE["equivalence_proof"],
    "state_transition_proof":
    2 + PROOF_MODE_PRECEDENCE["state_transition_proof"],
})

_REGISTERED_PATH_KEYS: Final[tuple[str, ...]] = (
    "spec_path",
    "cfg_path",
    "config_path",
)
_REGISTERED_PATH_SEQ_KEYS: Final[tuple[str, ...]] = (
    "files",
    "spec_paths",
)
_IMMUTABLE_KEYS: Final[tuple[str, ...]] = (
    "engine",
    *_REGISTERED_PATH_KEYS,
)
_SUPERSET_FIELDS: Final[tuple[str, ...]] = (
    "invariants",
    "properties",
    "targets",
    "checks",
    *_REGISTERED_PATH_SEQ_KEYS,
)


def normalize_manifest_path(raw_path: str) -> str:
    """Normalizes a repo path and strips superproject/subrepo prefixes."""
    require_nonempty_str(raw_path, label="manifest_path")
    norm = normalize_relative_path(raw_path, label="manifest_path")
    for prefix in ("hardware/google/aemu/", "tools/emu-dev-cli/"):
        if norm.startswith(prefix) and len(norm) > len(prefix):
            norm = norm[len(prefix):]
    return norm


def _reject_duplicate_json_keys(
        pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """`json.loads` `object_pairs_hook` failing closed on duplicate keys."""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON object key {key!r}.")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    """Rejects non-standard JSON tokens (`NaN`, `Infinity`, `-Infinity`)."""
    raise ValueError(
        f"Non-standard JSON numeric constant {token!r} is forbidden.")


def parse_manifest_json(
    raw_text: str | None,
    label: str,
) -> Mapping[str, Any] | None:
    """Parses strict RFC 8259 manifest JSON, failing on duplicates or NaN."""
    if raw_text is None:
        return None
    if not raw_text.strip():
        raise FormalGateError(f"{label} verification manifest is empty.")
    try:
        parsed = json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise FormalGateError(
            f"{label} verification manifest is invalid JSON: {exc}.") from exc
    if not isinstance(parsed, Mapping):
        raise FormalGateError(
            f"{label} verification manifest must be a JSON object, "
            f"got {type(parsed).__name__}.")
    return parsed


def _require_optional_bool(
    ob: Mapping[str, Any],
    key: str,
    *,
    oid: str,
    default: bool = True,
) -> bool:
    if key not in ob:
        return default
    try:
        return require_bool(ob[key], label=f"obligation {oid!r}.{key}")
    except ValueError as exc:
        raise FormalGateError(str(exc)) from exc


def _require_optional_ranked_str(
    ob: Mapping[str, Any],
    key: str,
    *,
    oid: str,
    default_val: str,
    ranks: Mapping[str, int],
) -> int:
    if key not in ob:
        return ranks[default_val]
    raw_val = ob[key]
    if not isinstance(raw_val, str) or not raw_val.strip():
        raise FormalGateError(
            f"Obligation {oid!r} field {key!r} must be a non-empty string, "
            f"got {type(raw_val).__name__}.")
    norm_val = raw_val.strip().lower()
    if norm_val not in ranks:
        raise FormalGateError(
            f"Obligation {oid!r} has unsupported {key} {raw_val!r}; "
            f"expected one of {sorted(ranks)}.")
    return ranks[norm_val]


def _normalize_registered_entry(
    raw_val: object,
    *,
    oid: str,
    field: str,
) -> str:
    if not isinstance(raw_val, str) or not raw_val.strip():
        raise FormalGateError(
            f"Obligation {oid!r} field {field!r} must be a non-empty path "
            f"string, got {raw_val!r}.")
    try:
        return normalize_manifest_path(raw_val)
    except ValueError as exc:
        raise FormalGateError(str(exc)) from exc


def _collect_registered_path_entries(
    oid: str,
    ob: Mapping[str, Any],
    paths: set[str],
) -> None:
    for key in _REGISTERED_PATH_KEYS:
        val = ob.get(key)
        if val is not None:
            paths.add(_normalize_registered_entry(val, oid=oid, field=key))
    for key in _REGISTERED_PATH_SEQ_KEYS:
        seq = ob.get(key)
        if seq is None:
            continue
        if (not isinstance(seq, Sequence)
                or isinstance(seq, (str, bytes, bytearray))):
            raise FormalGateError(
                f"Obligation {oid!r} field {key!r} must be a list of path "
                f"strings, got {type(seq).__name__}.")
        for item in seq:
            paths.add(_normalize_registered_entry(item, oid=oid, field=key))


def _validate_obligation_fields(oid: str, ob: Mapping[str, Any]) -> None:
    _require_optional_bool(ob, "required", oid=oid, default=True)
    _require_optional_bool(ob, "enabled", oid=oid, default=True)
    _require_optional_ranked_str(
        ob,
        "severity",
        oid=oid,
        default_val=_DEFAULT_SEVERITY,
        ranks=_SEVERITY_RANK,
    )
    _require_optional_ranked_str(
        ob,
        "mode",
        oid=oid,
        default_val=_DEFAULT_MODE,
        ranks=_MODE_STRENGTH_RANK,
    )
    _collect_registered_path_entries(oid, ob, set())


def extract_obligations_map(
    manifest: Mapping[str, Any],
    *,
    label: str,
) -> dict[str, dict[str, Any]]:
    """Extracts and validates `{obligation_id: obligation_dict}`."""
    if not isinstance(manifest, Mapping):
        raise FormalGateError(
            f"{label} must be a JSON object, got {type(manifest).__name__}.")
    raw = manifest.get("obligations")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, Mapping):
        for oid, val in raw.items():
            if not isinstance(oid, str) or not oid.strip():
                raise FormalGateError(
                    f"{label} has invalid obligation_id key {oid!r}.")
            if not isinstance(val, Mapping):
                raise FormalGateError(
                    f"{label} obligation {oid!r} must be a JSON object, "
                    f"got {type(val).__name__}.")
            if "obligation_id" in val and val["obligation_id"] != oid:
                raise FormalGateError(
                    f"{label} map entry {oid!r} has mismatched "
                    f"'obligation_id' {val['obligation_id']!r}.")
            entry = dict(val)
            entry.setdefault("obligation_id", oid)
            _validate_obligation_fields(oid, entry)
            out[oid] = entry
        return out
    if not isinstance(raw, Sequence) or isinstance(raw,
                                                   (str, bytes, bytearray)):
        raise FormalGateError(f"{label} 'obligations' must be a list or map, "
                              f"got {type(raw).__name__}.")
    for item in raw:
        if not isinstance(item, Mapping):
            raise FormalGateError(
                f"{label} obligation entry must be an object, "
                f"got {type(item).__name__}.")
        oid = item.get("obligation_id")
        if not isinstance(oid, str) or not oid.strip():
            raise FormalGateError(
                f"{label} obligation entry missing non-empty 'obligation_id'.")
        if oid in out:
            raise FormalGateError(f"{label} duplicate obligation_id {oid!r}.")
        entry = dict(item)
        _validate_obligation_fields(oid, entry)
        out[oid] = entry
    return out


def _canonical_seq_items(
    seq: object,
    *,
    error_msg: str,
    oid: str,
    field: str,
) -> set[str]:
    if not isinstance(seq, Sequence) or isinstance(seq,
                                                   (str, bytes, bytearray)):
        raise FormalGateError(error_msg)
    try:
        return {json.dumps(item, sort_keys=True) for item in seq}
    except TypeError as exc:
        raise FormalGateError(
            f"Obligation {oid!r} field {field!r} contains unserializable "
            f"entry: {exc}.") from exc


def _assert_obligation_not_weakened(
    oid: str,
    base_ob: Mapping[str, Any],
    commit_ob: Mapping[str, Any],
) -> None:
    if (_require_optional_bool(base_ob, "required", oid=oid, default=True)
            and not _require_optional_bool(
                commit_ob, "required", oid=oid, default=True)):
        raise FormalGateError(f"Obligation {oid!r} weakened 'required' flag.")
    if (_require_optional_bool(base_ob, "enabled", oid=oid, default=True)
            and not _require_optional_bool(
                commit_ob, "enabled", oid=oid, default=True)):
        raise FormalGateError(f"Obligation {oid!r} disabled.")
    b_sev = _require_optional_ranked_str(
        base_ob,
        "severity",
        oid=oid,
        default_val=_DEFAULT_SEVERITY,
        ranks=_SEVERITY_RANK,
    )
    c_sev = _require_optional_ranked_str(
        commit_ob,
        "severity",
        oid=oid,
        default_val=_DEFAULT_SEVERITY,
        ranks=_SEVERITY_RANK,
    )
    if c_sev < b_sev:
        raise FormalGateError(
            f"Obligation {oid!r} weakened severity: "
            f"{base_ob.get('severity', _DEFAULT_SEVERITY)!r}->"
            f"{commit_ob.get('severity', _DEFAULT_SEVERITY)!r}.")
    b_mode = _require_optional_ranked_str(
        base_ob,
        "mode",
        oid=oid,
        default_val=_DEFAULT_MODE,
        ranks=_MODE_STRENGTH_RANK,
    )
    c_mode = _require_optional_ranked_str(
        commit_ob,
        "mode",
        oid=oid,
        default_val=_DEFAULT_MODE,
        ranks=_MODE_STRENGTH_RANK,
    )
    if c_mode < b_mode:
        raise FormalGateError(f"Obligation {oid!r} weakened mode: "
                              f"{base_ob.get('mode', _DEFAULT_MODE)!r}->"
                              f"{commit_ob.get('mode', _DEFAULT_MODE)!r}.")
    for key in _IMMUTABLE_KEYS:
        b_val, c_val = base_ob.get(key), commit_ob.get(key)
        if b_val and c_val != b_val:
            raise FormalGateError(
                f"Obligation {oid!r} mutated {key}: {b_val!r}->{c_val!r}.")
    for field in _SUPERSET_FIELDS:
        b_seq = base_ob.get(field)
        if b_seq is None:
            continue
        b_norm = _canonical_seq_items(
            b_seq,
            error_msg=(
                f"Base obligation {oid!r} field {field!r} must be a list, "
                f"got {type(b_seq).__name__}."),
            oid=oid,
            field=field,
        )
        if field not in commit_ob:
            raise FormalGateError(
                f"Obligation {oid!r} removed collection field {field!r}.")
        c_raw = commit_ob[field]
        c_norm = _canonical_seq_items(
            c_raw,
            error_msg=(f"Obligation {oid!r} field {field!r} must be a list, "
                       f"got {type(c_raw).__name__}."),
            oid=oid,
            field=field,
        )
        if not b_norm.issubset(c_norm):
            dropped = sorted(b_norm - c_norm)
            raise FormalGateError(
                f"Obligation {oid!r} dropped entries from {field!r}: "
                f"{dropped}.")


def merge_monotonic_manifests(
    base_manifest: Mapping[str, Any] | None,
    commit_manifest: Mapping[str, Any] | None,
    *,
    manifest_path: str = VERIFICATION_MANIFEST_PATH,
) -> dict[str, Any]:
    """Merges manifests keyed by `obligation_id`, rejecting drops/weakenings."""
    if base_manifest is not None and commit_manifest is None:
        raise FormalGateError(
            "Verification manifest cannot be deleted once introduced.",
            error_code="MANIFEST_DELETED",
            remediation=(
                f"Restore {manifest_path!r}; once introduced, the verification "
                "manifest cannot be deleted."),
        )
    if commit_manifest is None:
        return {"schema_version": 1, "obligations": []}
    commit_obs = extract_obligations_map(commit_manifest,
                                         label="commit_manifest")
    if base_manifest is not None:
        base_obs = extract_obligations_map(base_manifest,
                                           label="base_manifest")
        for oid, base_ob in sorted(base_obs.items()):
            if oid not in commit_obs:
                raise FormalGateError(
                    f"Base manifest obligation {oid!r} was dropped.",
                    error_code="MANIFEST_OBLIGATION_DROPPED",
                    remediation=(
                        f"Restore the dropped obligation in {manifest_path!r}; "
                        "manifest obligations cannot be removed."),
                )
            _assert_obligation_not_weakened(oid, base_ob, commit_obs[oid])
    merged = {k: v for k, v in commit_manifest.items() if k != "obligations"}
    merged.setdefault("schema_version", 1)
    merged["obligations"] = [commit_obs[oid] for oid in sorted(commit_obs)]
    return merged


def manifest_registered_paths(manifest: Mapping[str, Any]) -> set[str]:
    """Collects and strictly validates registered spec/config paths."""
    paths: set[str] = set()
    for oid, ob in extract_obligations_map(manifest, label="manifest").items():
        _collect_registered_path_entries(oid, ob, paths)
    return paths


__all__ = [
    "FORMAL_SPEC_EXTENSIONS",
    "FORMAL_SPEC_FILENAMES",
    "VERIFICATION_MANIFEST_PATH",
    "extract_obligations_map",
    "manifest_registered_paths",
    "merge_monotonic_manifests",
    "normalize_manifest_path",
    "parse_manifest_json",
]
