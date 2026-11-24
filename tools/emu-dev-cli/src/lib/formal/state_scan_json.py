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
"""Pure zero-I/O strict JSON codec for `/state-scan` reduction census reports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields as dataclass_fields
import json
from typing import Any, Final

from lib.formal.anchor_primitives import FormalGateError, require_int
from lib.formal.state_scan_primitives import SCHEMA_VERSION
from lib.formal.state_scan_types import (
    StateScanAnchorRef,
    StateScanEntry,
    StateScanPackageSummary,
    StateScanReport,
    StateScanTotals,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

_REPORT_KEYS: Final[frozenset[str]] = frozenset(
    f.name for f in dataclass_fields(StateScanReport))
_PACKAGE_KEYS: Final[frozenset[str]] = frozenset(
    f.name for f in dataclass_fields(StateScanPackageSummary))
_ENTRY_KEYS: Final[frozenset[str]] = frozenset(
    f.name for f in dataclass_fields(StateScanEntry))
_ANCHOR_KEYS: Final[frozenset[str]] = frozenset(
    f.name for f in dataclass_fields(StateScanAnchorRef))
_TOTALS_KEYS: Final[frozenset[str]] = frozenset(
    f.name for f in dataclass_fields(StateScanTotals))


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """`json.loads` `object_pairs_hook` that fails closed on duplicate keys."""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON object key {key!r}.")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    """Rejects non-standard JSON tokens (`NaN`, `Infinity`, `-Infinity`)."""
    raise ValueError(f"Non-standard JSON numeric constant {token!r} is "
                     "forbidden.")


def _check_mapping_keys(
    raw: object,
    *,
    allowed: frozenset[str],
    required: frozenset[str],
    label: str,
) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"Invalid {label}: expected JSON object, got "
                         f"{type(raw).__name__}.")
    non_str = [k for k in raw.keys() if not isinstance(k, str)]
    if non_str:
        raise ValueError(
            f"Non-string key(s) in {label}: {sorted(non_str, key=repr)}.")
    keys = set(raw.keys())
    unknown = sorted(k for k in keys if k not in allowed)
    if unknown:
        raise ValueError(f"Unknown key(s) in {label}: {unknown}.")
    missing = sorted(k for k in required if k not in keys)
    if missing:
        raise ValueError(f"Missing required key(s) in {label}: {missing}.")
    return raw


def _require_json_list(raw: object, *, label: str) -> list[Any]:
    if not isinstance(raw, list):
        raise ValueError(f"Invalid {label}: expected JSON array, got "
                         f"{type(raw).__name__}.")
    return raw


def anchor_to_dict(ref: StateScanAnchorRef) -> dict[str, Any]:
    """Serializes `StateScanAnchorRef` to a deterministic JSON dictionary."""
    out: dict[str, Any] = {"file_path": ref.file_path}
    if ref.start_line is not None and ref.end_line is not None:
        out["start_line"] = ref.start_line
        out["end_line"] = ref.end_line
    if ref.symbol_name:
        out["symbol_name"] = ref.symbol_name
    if ref.formal_symbol:
        out["formal_symbol"] = ref.formal_symbol
    if (ref.enclosing_start_line is not None and
            ref.enclosing_end_line is not None):
        out["enclosing_start_line"] = ref.enclosing_start_line
        out["enclosing_end_line"] = ref.enclosing_end_line
    if ref.image_role != "post":
        out["image_role"] = ref.image_role
    if ref.expected_file_sha256:
        out["expected_file_sha256"] = ref.expected_file_sha256
    if ref.expected_span_sha256:
        out["expected_span_sha256"] = ref.expected_span_sha256
    if ref.expected_snippet:
        out["expected_snippet"] = ref.expected_snippet
    return out


def anchor_from_dict(raw: object, *, label: str) -> StateScanAnchorRef:
    """Deserializes one `StateScanAnchorRef` strictly from a mapping."""
    obj = _check_mapping_keys(raw,
                              allowed=_ANCHOR_KEYS,
                              required=frozenset({"file_path"}),
                              label=label)
    return StateScanAnchorRef(
        file_path=obj["file_path"],
        start_line=obj.get("start_line"),
        end_line=obj.get("end_line"),
        symbol_name=obj.get("symbol_name", ""),
        formal_symbol=obj.get("formal_symbol", ""),
        enclosing_start_line=obj.get("enclosing_start_line"),
        enclosing_end_line=obj.get("enclosing_end_line"),
        image_role=obj.get("image_role", "post"),
        expected_file_sha256=obj.get("expected_file_sha256", ""),
        expected_span_sha256=obj.get("expected_span_sha256", ""),
        expected_snippet=obj.get("expected_snippet", ""),
    )


def entry_to_dict(entry: StateScanEntry) -> dict[str, Any]:
    """Serializes `StateScanEntry` to a deterministic JSON dictionary."""
    return {
        "entry_id": entry.entry_id,
        "package_id": entry.package_id,
        "severity": entry.severity,
        "category": entry.category,
        "disposition": entry.disposition,
        "state_carrier": entry.state_carrier,
        "trigger_event": entry.trigger_event,
        "failure_mode": entry.failure_mode,
        "structural_fix": entry.structural_fix,
        "direct_callers": list(entry.direct_callers),
        "downstream_targets": list(entry.downstream_targets),
        "anchors": [anchor_to_dict(ref) for ref in entry.anchors],
        "states_before": entry.states_before,
        "states_after": entry.states_after,
        "guard_note": entry.guard_note,
    }


def entry_from_dict(raw: object, *, label: str) -> StateScanEntry:
    """Deserializes one `StateScanEntry` strictly from a mapping."""
    req = frozenset(
        {"entry_id", "package_id", "severity", "category", "state_carrier"})
    obj = _check_mapping_keys(raw,
                              allowed=_ENTRY_KEYS,
                              required=req,
                              label=label)
    raw_anchors = _require_json_list(obj.get("anchors", []),
                                     label=f"{label}.anchors")
    anchors = tuple(
        anchor_from_dict(item, label=f"{label}.anchors[{i}]")
        for i, item in enumerate(raw_anchors))
    callers = _require_json_list(obj.get("direct_callers", []),
                                 label=f"{label}.direct_callers")
    targets = _require_json_list(obj.get("downstream_targets", []),
                                 label=f"{label}.downstream_targets")
    return StateScanEntry(
        entry_id=obj["entry_id"],
        package_id=obj["package_id"],
        severity=obj["severity"],
        category=obj["category"],
        disposition=obj.get("disposition", "confirmed"),
        state_carrier=obj["state_carrier"],
        trigger_event=obj.get("trigger_event", ""),
        failure_mode=obj.get("failure_mode", ""),
        structural_fix=obj.get("structural_fix", ""),
        direct_callers=tuple(callers),
        downstream_targets=tuple(targets),
        anchors=anchors,
        states_before=obj.get("states_before", 0),
        states_after=obj.get("states_after", 0),
        guard_note=obj.get("guard_note", ""),
    )


def package_summary_to_dict(pkg: StateScanPackageSummary) -> dict[str, Any]:
    """Serializes `StateScanPackageSummary` to a JSON dictionary."""
    return {
        "package_id": pkg.package_id,
        "display_name": pkg.display_name,
        "package_paths": list(pkg.package_paths),
        "state_machines_before": pkg.state_machines_before,
        "state_machines_after": pkg.state_machines_after,
        "states_before": pkg.states_before,
        "states_after": pkg.states_after,
        "p0_count": pkg.p0_count,
        "p1_count": pkg.p1_count,
        "p2_count": pkg.p2_count,
        "excluded_count": pkg.excluded_count,
        "deferred_count": pkg.deferred_count,
        "owner_summary": pkg.owner_summary,
    }


def package_summary_from_dict(raw: object, *,
                              label: str) -> StateScanPackageSummary:
    """Deserializes one `StateScanPackageSummary` strictly from a mapping."""
    obj = _check_mapping_keys(raw,
                              allowed=_PACKAGE_KEYS,
                              required=frozenset({"package_id",
                                                  "display_name"}),
                              label=label)
    raw_paths = _require_json_list(obj.get("package_paths", []),
                                   label=f"{label}.package_paths")
    return StateScanPackageSummary(
        package_id=obj["package_id"],
        display_name=obj["display_name"],
        package_paths=tuple(raw_paths),
        state_machines_before=obj.get("state_machines_before", 0),
        state_machines_after=obj.get("state_machines_after", 0),
        states_before=obj.get("states_before", 0),
        states_after=obj.get("states_after", 0),
        p0_count=obj.get("p0_count", 0),
        p1_count=obj.get("p1_count", 0),
        p2_count=obj.get("p2_count", 0),
        excluded_count=obj.get("excluded_count", 0),
        deferred_count=obj.get("deferred_count", 0),
        owner_summary=obj.get("owner_summary", ""),
    )


def totals_to_dict(totals: StateScanTotals) -> dict[str, Any]:
    """Serializes `StateScanTotals` to a JSON dictionary."""
    out: dict[str, Any] = {
        "p0_count": totals.p0_count,
        "p1_count": totals.p1_count,
        "p2_count": totals.p2_count,
        "total_confirmed": totals.total_confirmed,
    }
    for attr in ("excluded_count", "deferred_count", "subsystem_count",
                 "states_before", "states_after"):
        val = getattr(totals, attr)
        if val is not None:
            out[attr] = val
    return out


def totals_from_dict(raw: object, *, label: str) -> StateScanTotals:
    """Deserializes `StateScanTotals` strictly from a mapping."""
    req = frozenset({"p0_count", "p1_count", "p2_count", "total_confirmed"})
    obj = _check_mapping_keys(raw,
                              allowed=_TOTALS_KEYS,
                              required=req,
                              label=label)
    return StateScanTotals(
        p0_count=obj["p0_count"],
        p1_count=obj["p1_count"],
        p2_count=obj["p2_count"],
        total_confirmed=obj["total_confirmed"],
        excluded_count=obj.get("excluded_count"),
        deferred_count=obj.get("deferred_count"),
        subsystem_count=obj.get("subsystem_count"),
        states_before=obj.get("states_before"),
        states_after=obj.get("states_after"),
    )


def report_to_dict(report: StateScanReport) -> dict[str, Any]:
    """Serializes `StateScanReport` to a deterministic JSON dictionary."""
    if not isinstance(report, StateScanReport):
        raise ValueError(
            f"Expected StateScanReport, got {type(report).__name__}.")
    out: dict[str, Any] = {
        "schema_version": report.schema_version,
        "title": report.title,
        "commit_sha": report.commit_sha,
        "packages": [package_summary_to_dict(p) for p in report.packages],
        "entries": [entry_to_dict(e) for e in report.entries],
        "radar_counts": {
            k: dict(v) for k, v in report.radar_counts.items()
        },
        "simplification_titles": list(report.simplification_titles),
        "slopchart_url": report.slopchart_url,
        "executive_callout": report.executive_callout,
        "metadata": dict(report.metadata),
    }
    if report.declared_totals is not None:
        out["declared_totals"] = totals_to_dict(report.declared_totals)
    return out


def report_from_dict(raw: object) -> StateScanReport:
    """Deserializes a `StateScanReport` strictly from a mapping."""
    obj = _check_mapping_keys(raw,
                              allowed=_REPORT_KEYS,
                              required=frozenset({"title", "packages"}),
                              label="report")
    raw_pkgs = _require_json_list(obj["packages"], label="report.packages")
    raw_entries = _require_json_list(obj.get("entries", []),
                                     label="report.entries")
    raw_simp = _require_json_list(obj.get("simplification_titles", []),
                                  label="report.simplification_titles")
    raw_totals = obj.get("declared_totals")
    totals = (totals_from_dict(raw_totals, label="report.declared_totals")
              if raw_totals is not None else None)
    return StateScanReport(
        schema_version=obj.get("schema_version", SCHEMA_VERSION),
        title=obj["title"],
        commit_sha=obj.get("commit_sha", ""),
        packages=tuple(
            package_summary_from_dict(p, label=f"report.packages[{i}]")
            for i, p in enumerate(raw_pkgs)),
        entries=tuple(
            entry_from_dict(e, label=f"report.entries[{i}]")
            for i, e in enumerate(raw_entries)),
        declared_totals=totals,
        radar_counts=obj.get("radar_counts", {}),
        simplification_titles=tuple(raw_simp),
        slopchart_url=obj.get("slopchart_url", ""),
        executive_callout=obj.get("executive_callout", ""),
        metadata=obj.get("metadata", {}),
    )


def serialize_state_scan_json(
    report: StateScanReport,
    *,
    indent: int = 2,
) -> str:
    """Serializes `report` to deterministic UTF-8 JSON (`allow_nan=False`)."""
    indent_val = require_int(indent, label="indent", minimum=0)
    return json.dumps(
        report_to_dict(report),
        indent=indent_val if indent_val > 0 else None,
        ensure_ascii=False,
        allow_nan=False,
    )


def parse_state_scan_json(raw_json: str) -> StateScanReport:
    """Parses strict UTF-8 JSON into a `StateScanReport`, failing closed."""
    if not isinstance(raw_json, str):
        raise FormalGateError(
            f"State-scan JSON input must be str, got {type(raw_json).__name__}.",
            error_code="INVALID_STATE_SCAN_JSON",
            remediation="Pass UTF-8 JSON text as a str.",
        )
    if not raw_json.strip():
        raise FormalGateError(
            "State-scan JSON payload is empty.",
            error_code="INVALID_STATE_SCAN_JSON",
            remediation="Provide a non-empty JSON report object.",
        )
    try:
        parsed = json.loads(
            raw_json,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
        return report_from_dict(parsed)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise FormalGateError(
            f"Malformed state-scan JSON report: {exc}",
            error_code="INVALID_STATE_SCAN_JSON",
            remediation="Fix the JSON syntax, types, or duplicate keys.",
            cause=exc,
        ) from exc


__all__ = [
    "anchor_from_dict",
    "anchor_to_dict",
    "entry_from_dict",
    "entry_to_dict",
    "package_summary_from_dict",
    "package_summary_to_dict",
    "parse_state_scan_json",
    "report_from_dict",
    "report_to_dict",
    "serialize_state_scan_json",
    "totals_from_dict",
    "totals_to_dict",
]
