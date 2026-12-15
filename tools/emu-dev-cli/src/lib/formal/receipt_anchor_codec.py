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
"""Pure zero-I/O JSON codec for `anchors` coverage-map objects."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from lib.formal.anchor_primitives import require_str
from lib.formal.anchor_types import (
    ApprovedHunkExemption,
    StatefulHunkSpan,
    SymbolAnchor,
)
from lib.formal.coverage_map_types import (
    FileCoverageDisposition,
    ReceiptCoverageMap,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)

_ANCHOR_KEYS: Final[frozenset[str]] = frozenset({
    "file_path",
    "symbol_name",
    "start_line",
    "end_line",
    "image_role",
    "formal_symbol",
    "enclosing_start_line",
    "enclosing_end_line",
    "anchor_id",
})
_HUNK_KEYS: Final[frozenset[str]] = frozenset({
    "file_path",
    "hunk_index",
    "ring",
    "old_path",
    "pre_removed_lines",
    "post_added_lines",
    "old_start",
    "old_count",
    "new_start",
    "new_count",
    "is_file_deletion",
    "enclosing_symbol",
    "description",
})
_EXEMPTION_KEYS: Final[frozenset[str]] = frozenset({
    "file_path",
    "hunk_index",
    "reason",
    "stage2_verified",
    "exemption_id",
    "ring",
})
_DISP_KEYS: Final[frozenset[str]] = frozenset({
    "file_path",
    "disposition_kind",
    "proof_mode",
    "old_path",
    "is_file_deletion",
    "stateful_hunks",
    "anchors",
    "exemptions",
    "is_constant_state_reset",
    "has_domain_restriction",
    "boundary_reason",
})


def require_mapping_keys(
    raw: object,
    *,
    required: frozenset[str],
    allowed: frozenset[str],
    label: str,
) -> Mapping[str, Any]:
    """Asserts `raw` is a JSON object matching closed `required`/`allowed` keys."""
    if not isinstance(raw, Mapping):
        raise ValueError(
            f"Invalid {label}: expected JSON object, got {type(raw).__name__}.")
    bad_keys = sorted(k for k in raw if not isinstance(k, str))
    if bad_keys:
        raise ValueError(f"Invalid {label}: non-string keys {bad_keys!r}.")
    keys = set(raw.keys())
    missing = sorted(required - keys)
    if missing:
        raise ValueError(
            f"Invalid {label}: missing required field(s): {missing}.")
    unknown = sorted(keys - allowed)
    if unknown:
        raise ValueError(f"Invalid {label}: unknown field(s): {unknown}.")
    return raw


def require_json_list(raw: object, *, label: str) -> list[Any]:
    """Asserts `raw` is a `list` (never `tuple`/`str`/`dict`)."""
    if not isinstance(raw, list):
        raise ValueError(
            f"Invalid {label}: expected JSON array, got {type(raw).__name__}.")
    return raw


def symbol_anchor_to_dict(anchor: SymbolAnchor) -> dict[str, Any]:
    """Encodes a `SymbolAnchor` to a canonical JSON-serializable dict."""
    return {
        "anchor_id": anchor.anchor_id,
        "enclosing_end_line": anchor.enclosing_end_line,
        "enclosing_start_line": anchor.enclosing_start_line,
        "end_line": anchor.end_line,
        "file_path": anchor.file_path,
        "formal_symbol": anchor.formal_symbol,
        "image_role": anchor.image_role,
        "start_line": anchor.start_line,
        "symbol_name": anchor.symbol_name,
    }


def symbol_anchor_from_dict(raw: object) -> SymbolAnchor:
    """Decodes and validates a `SymbolAnchor` JSON dict."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({
            "file_path",
            "symbol_name",
            "start_line",
            "end_line",
        }),
        allowed=_ANCHOR_KEYS,
        label="SymbolAnchor",
    )
    return SymbolAnchor(
        file_path=obj["file_path"],
        symbol_name=obj["symbol_name"],
        start_line=obj["start_line"],
        end_line=obj["end_line"],
        image_role=require_str(obj.get("image_role", "post"),
                               label="image_role"),  # type: ignore[arg-type]
        formal_symbol=obj.get("formal_symbol", ""),
        enclosing_start_line=obj.get("enclosing_start_line"),
        enclosing_end_line=obj.get("enclosing_end_line"),
        anchor_id=obj.get("anchor_id", ""),
    )


def stateful_hunk_to_dict(hunk: StatefulHunkSpan) -> dict[str, Any]:
    """Encodes a `StatefulHunkSpan` to a canonical JSON-serializable dict."""
    return {
        "description": hunk.description,
        "enclosing_symbol": hunk.enclosing_symbol,
        "file_path": hunk.file_path,
        "hunk_index": hunk.hunk_index,
        "is_file_deletion": hunk.is_file_deletion,
        "new_count": hunk.new_count,
        "new_start": hunk.new_start,
        "old_count": hunk.old_count,
        "old_path": hunk.old_path,
        "old_start": hunk.old_start,
        "post_added_lines": list(hunk.post_added_lines),
        "pre_removed_lines": list(hunk.pre_removed_lines),
        "ring": hunk.ring,
    }


def stateful_hunk_from_dict(raw: object) -> StatefulHunkSpan:
    """Decodes and validates a `StatefulHunkSpan` JSON dict."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({"file_path", "hunk_index"}),
        allowed=_HUNK_KEYS,
        label="StatefulHunkSpan",
    )
    pre_raw = obj.get("pre_removed_lines", [])
    post_raw = obj.get("post_added_lines", [])
    return StatefulHunkSpan(
        file_path=obj["file_path"],
        hunk_index=obj["hunk_index"],
        ring=require_str(obj.get("ring", "ring1"),
                         label="ring"),  # type: ignore[arg-type]
        old_path=obj.get("old_path"),
        pre_removed_lines=tuple(
            require_json_list(pre_raw, label="pre_removed_lines")),
        post_added_lines=tuple(
            require_json_list(post_raw, label="post_added_lines")),
        old_start=obj.get("old_start", 0),
        old_count=obj.get("old_count", 0),
        new_start=obj.get("new_start", 0),
        new_count=obj.get("new_count", 0),
        is_file_deletion=obj.get("is_file_deletion", False),
        enclosing_symbol=obj.get("enclosing_symbol", ""),
        description=obj.get("description", ""),
    )


def approved_exemption_to_dict(ex: ApprovedHunkExemption) -> dict[str, Any]:
    """Encodes an `ApprovedHunkExemption` to a JSON-serializable dict."""
    return {
        "exemption_id": ex.exemption_id,
        "file_path": ex.file_path,
        "hunk_index": ex.hunk_index,
        "reason": ex.reason,
        "ring": ex.ring,
        "stage2_verified": ex.stage2_verified,
    }


def approved_exemption_from_dict(raw: object) -> ApprovedHunkExemption:
    """Decodes and validates an `ApprovedHunkExemption` JSON dict."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({"file_path", "hunk_index", "reason"}),
        allowed=_EXEMPTION_KEYS,
        label="ApprovedHunkExemption",
    )
    return ApprovedHunkExemption(
        file_path=obj["file_path"],
        hunk_index=obj["hunk_index"],
        reason=obj["reason"],
        stage2_verified=obj.get("stage2_verified", False),
        exemption_id=obj.get("exemption_id", ""),
        ring=require_str(obj.get("ring", "ring2"),
                         label="ring"),  # type: ignore[arg-type]
    )


def disposition_to_dict(disp: FileCoverageDisposition) -> dict[str, Any]:
    """Encodes a `FileCoverageDisposition` to a canonical JSON dict."""
    return {
        "anchors": [symbol_anchor_to_dict(a) for a in disp.anchors],
        "boundary_reason":
            disp.boundary_reason,
        "disposition_kind":
            disp.disposition_kind,
        "exemptions": [approved_exemption_to_dict(e) for e in disp.exemptions],
        "file_path":
            disp.file_path,
        "has_domain_restriction":
            disp.has_domain_restriction,
        "is_constant_state_reset":
            disp.is_constant_state_reset,
        "is_file_deletion":
            disp.is_file_deletion,
        "old_path":
            disp.old_path,
        "proof_mode":
            disp.proof_mode,
        "stateful_hunks": [
            stateful_hunk_to_dict(h) for h in disp.stateful_hunks
        ],
    }


def disposition_from_dict(raw: object) -> FileCoverageDisposition:
    """Decodes and validates a `FileCoverageDisposition` JSON dict."""
    obj = require_mapping_keys(
        raw,
        required=frozenset({
            "file_path",
            "disposition_kind",
            "proof_mode",
        }),
        allowed=_DISP_KEYS,
        label="FileCoverageDisposition",
    )
    hunks_raw = require_json_list(obj.get("stateful_hunks", []),
                                  label="stateful_hunks")
    anchors_raw = require_json_list(obj.get("anchors", []), label="anchors")
    exempts_raw = require_json_list(obj.get("exemptions", []),
                                    label="exemptions")
    return FileCoverageDisposition(
        file_path=obj["file_path"],
        disposition_kind=require_str(
            obj["disposition_kind"],
            label="disposition_kind"),  # type: ignore[arg-type]
        proof_mode=require_str(obj["proof_mode"],
                               label="proof_mode"),  # type: ignore[arg-type]
        old_path=obj.get("old_path"),
        is_file_deletion=obj.get("is_file_deletion", False),
        stateful_hunks=tuple(stateful_hunk_from_dict(h) for h in hunks_raw),
        anchors=tuple(symbol_anchor_from_dict(a) for a in anchors_raw),
        exemptions=tuple(approved_exemption_from_dict(e) for e in exempts_raw),
        is_constant_state_reset=obj.get("is_constant_state_reset", False),
        has_domain_restriction=obj.get("has_domain_restriction", False),
        boundary_reason=obj.get("boundary_reason", ""),
    )


def coverage_map_to_dict(cov: ReceiptCoverageMap) -> dict[str, Any]:
    """Encodes `ReceiptCoverageMap` in sorted key order."""
    return {
        path: disposition_to_dict(cov.dispositions[path])
        for path in sorted(cov.dispositions)
    }


def coverage_map_from_dict(raw: object) -> ReceiptCoverageMap:
    """Decodes and validates a `ReceiptCoverageMap` JSON mapping."""
    if not isinstance(raw, Mapping):
        raise ValueError("Invalid coverage_map: expected JSON object, "
                         f"got {type(raw).__name__}.")
    dispositions: dict[str, FileCoverageDisposition] = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            raise ValueError(f"Invalid coverage_map key {key!r}: expected str.")
        dispositions[key] = disposition_from_dict(val)
    return ReceiptCoverageMap(dispositions=dispositions)


__all__ = [
    "approved_exemption_from_dict",
    "approved_exemption_to_dict",
    "coverage_map_from_dict",
    "coverage_map_to_dict",
    "disposition_from_dict",
    "disposition_to_dict",
    "require_json_list",
    "require_mapping_keys",
    "stateful_hunk_from_dict",
    "stateful_hunk_to_dict",
    "symbol_anchor_from_dict",
    "symbol_anchor_to_dict",
]
