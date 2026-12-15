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
"""Pure zero-I/O entry tallying and anchor verification helper."""

from __future__ import annotations

from typing import Final

from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.state_scan_anchors import SnapshotTextLoader, verify_anchor_ref
from lib.formal.state_scan_results import StateScanViolation
from lib.formal.state_scan_types import StateScanAnchorRef, StateScanReport

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

_COMPONENT_PARSE_ERR_CODES: Final[frozenset[str]] = frozenset({
    "INVALID_LINE_RANGE",
    "MISSING_COMPONENT_PATH",
    "PATH_TRAVERSAL_IN_COMPONENT",
})


def tally_and_verify_entries(
    report: StateScanReport,
    *,
    known_pkgs: set[str],
    extra_violations: tuple[StateScanViolation, ...],
    extra_anchors: tuple[StateScanAnchorRef, ...],
    loader: SnapshotTextLoader,
    verify_symbol_tokens: bool,
    require_anchor_text_source: bool,
    fail_on_unverified_checksum: bool,
    require_entry_anchors: bool,
    reject_duplicate_entry_anchors: bool,
    max_blob_bytes: int,
    sym_checker: StateAnchorChecker,
    bounds_checker: StateAnchorChecker,
    violations: list[StateScanViolation],
) -> tuple[dict[str, dict[str, int]], set[str], int]:
    """Tallies entry counts per package and verifies entry + extra anchors."""
    prior_bad_entries = {
        v.entry_id for v in extra_violations if v.entry_id and
        v.severity == "error" and v.code in _COMPONENT_PARSE_ERR_CODES
    }
    seen_ids: set[str] = set()
    seen_anchors: dict[tuple[object, ...], str] = {}
    by_pkg: dict[str, dict[str, int]] = {
        pid: {
            "P0": 0,
            "P1": 0,
            "P2": 0,
            "excluded": 0,
            "deferred": 0,
        } for pid in known_pkgs
    }
    checked_files: set[str] = set()
    verified = 0
    for ent in report.entries:
        if ent.entry_id in seen_ids:
            violations.append(
                StateScanViolation(
                    code="DUPLICATE_ENTRY_ID",
                    message=f"Duplicate entry_id {ent.entry_id!r}.",
                    remediation="Use a unique ID for each entry.",
                    package_id=ent.package_id,
                    entry_id=ent.entry_id,
                ))
        seen_ids.add(ent.entry_id)
        if ent.package_id not in known_pkgs:
            violations.append(
                StateScanViolation(
                    code="UNKNOWN_PACKAGE_ID",
                    message=(f"Entry {ent.entry_id!r} references unknown "
                             f"package {ent.package_id!r}."),
                    remediation="Add package summary or fix package_id.",
                    package_id=ent.package_id,
                    entry_id=ent.entry_id,
                ))
        elif ent.disposition == "confirmed":
            by_pkg[ent.package_id][ent.severity] += 1
        elif ent.disposition == "excluded_guarded":
            by_pkg[ent.package_id]["excluded"] += 1
            if not ent.guard_note:
                violations.append(
                    StateScanViolation(
                        code="MISSING_GUARD_NOTE",
                        message=f"Excluded {ent.entry_id!r} lacks note.",
                        remediation="Document verified guard_note.",
                        severity="warning",
                        package_id=ent.package_id,
                        entry_id=ent.entry_id,
                    ))
        else:
            by_pkg[ent.package_id]["deferred"] += 1
        if (require_entry_anchors and not ent.anchors and
                ent.entry_id not in prior_bad_entries):
            violations.append(
                StateScanViolation(
                    code="MISSING_COMPONENT_PATH",
                    message=f"Entry {ent.entry_id!r} has zero anchors.",
                    remediation="Attach at least one production anchor.",
                    package_id=ent.package_id,
                    entry_id=ent.entry_id,
                ))
        for ref in ent.anchors:
            prev = seen_anchors.get(ref.identity_key)
            if prev is not None and reject_duplicate_entry_anchors:
                violations.append(
                    StateScanViolation(
                        code="DUPLICATE_ANCHOR_REF",
                        message=(f"Anchor {ref.format_ref()!r} shared by "
                                 f"{prev!r} and {ent.entry_id!r}."),
                        remediation="Deduplicate or narrow anchor spans.",
                        file_path=ref.file_path,
                        package_id=ent.package_id,
                        entry_id=ent.entry_id,
                        line=ref.start_line,
                    ))
            else:
                seen_anchors.setdefault(ref.identity_key, ent.entry_id)
            verified += verify_anchor_ref(
                ref,
                loader=loader,
                entry_id=ent.entry_id,
                package_id=ent.package_id,
                verify_symbol_tokens=verify_symbol_tokens,
                require_anchor_text_source=require_anchor_text_source,
                fail_on_unverified_checksum=fail_on_unverified_checksum,
                max_blob_bytes=max_blob_bytes,
                violations=violations,
                checked_files=checked_files,
                symbol_checker=sym_checker,
                bounds_checker=bounds_checker,
            )
    for ref in extra_anchors:
        verified += verify_anchor_ref(
            ref,
            loader=loader,
            entry_id="",
            package_id="",
            verify_symbol_tokens=verify_symbol_tokens,
            require_anchor_text_source=require_anchor_text_source,
            fail_on_unverified_checksum=fail_on_unverified_checksum,
            max_blob_bytes=max_blob_bytes,
            violations=violations,
            checked_files=checked_files,
            symbol_checker=sym_checker,
            bounds_checker=bounds_checker,
        )
    return by_pkg, checked_files, verified


__all__ = ["tally_and_verify_entries"]
