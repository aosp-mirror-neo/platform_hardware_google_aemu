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
"""Pure zero-I/O cross-package path uniqueness and count parity validators."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from lib.formal.state_scan_primitives import (
    SLOPCHART_URL_RE,
    slugify_subsystem_label,
)
from lib.formal.state_scan_results import StateScanViolation
from lib.formal.state_scan_types import StateScanReport

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class MarkdownContractSummary:
    """Compact structural summary passed into contract validation."""

    parsed_violations: tuple[StateScanViolation, ...]
    radar_axis_labels: tuple[str, ...] | None
    radar_start_line: int | None
    findings_subsections: tuple[str, ...]
    has_findings_section: bool
    has_simplifications_section: bool
    simplification_diagrams: int
    missing_simplification_subsections: tuple[str, ...]
    has_slopchart_link: bool
    actual_package_count: int = 0
    actual_confirmed_count: int = 0
    summary_subsystem_count: int | None = None
    summary_defect_total: int | None = None


def check_package_paths_uniqueness(
    report: StateScanReport,
    *,
    allow_nested: bool,
    violations: list[StateScanViolation],
) -> None:
    """Checks duplicate and nested `package_paths` across packages."""
    owners: dict[str, str] = {}
    for pkg in report.packages:
        for norm in pkg.package_paths:
            prev = owners.get(norm)
            if prev is not None:
                violations.append(
                    StateScanViolation(
                        code="DUPLICATE_PACKAGE_PATH",
                        message=(f"Path {norm!r} claimed by both {prev!r} and "
                                 f"{pkg.package_id!r}."),
                        remediation="Assign each path to exactly one package.",
                        file_path=norm,
                        package_id=pkg.package_id,
                        details={"previous_package_id": prev},
                    ))
            else:
                owners[norm] = pkg.package_id
    if allow_nested:
        return
    # Ancestor-segment lookup avoids ASCII ordering traps (`'-'`/`'.'` < `'/'`).
    for child_p, child_pkg in sorted(owners.items()):
        parts = child_p.split("/")
        for depth in range(1, len(parts)):
            parent_p = "/".join(parts[:depth])
            parent_pkg = owners.get(parent_p)
            if parent_pkg is not None and parent_pkg != child_pkg:
                violations.append(
                    StateScanViolation(
                        code="OVERLAPPING_PACKAGE_PATH",
                        message=(f"Path {child_p!r} ({child_pkg!r}) nests "
                                 f"under {parent_p!r} ({parent_pkg!r})."),
                        remediation="Use mutually exclusive package paths.",
                        file_path=child_p,
                        package_id=child_pkg,
                        details={
                            "ancestor_path": parent_p,
                            "ancestor_package_id": parent_pkg,
                        },
                    ))


def check_package_count_parity(
    report: StateScanReport,
    by_pkg: dict[str, dict[str, int]],
    *,
    require_excluded_entry_parity: bool,
    violations: list[StateScanViolation],
) -> None:
    """Compares declared per-package counts against tallied entries."""
    for pkg in report.packages:
        c = by_pkg[pkg.package_id]
        for label, decl, actual in (
            ("p0_count", pkg.p0_count, c["P0"]),
            ("p1_count", pkg.p1_count, c["P1"]),
            ("p2_count", pkg.p2_count, c["P2"]),
        ):
            if decl != actual:
                violations.append(
                    StateScanViolation(
                        code="PACKAGE_COUNT_MISMATCH",
                        message=(f"Package {pkg.package_id!r} {label} ({decl})"
                                 f" != entry count ({actual})."),
                        remediation=f"Update {label} to {actual}.",
                        package_id=pkg.package_id,
                    ))
        for label, decl, actual in (
            ("excluded_count", pkg.excluded_count, c["excluded"]),
            ("deferred_count", pkg.deferred_count, c["deferred"]),
        ):
            if actual > decl or (require_excluded_entry_parity and
                                 decl != actual):
                violations.append(
                    StateScanViolation(
                        code="PACKAGE_COUNT_MISMATCH",
                        message=(f"Package {pkg.package_id!r} {label} ({decl})"
                                 f" != entry count ({actual})."),
                        remediation=f"Update {label} to {actual}.",
                        package_id=pkg.package_id,
                    ))


def check_declared_totals(
    report: StateScanReport,
    actual_counts: dict[str, int],
    violations: list[StateScanViolation],
) -> None:
    """Checks global `declared_totals` arithmetic and cross-sum parity."""
    tot = report.declared_totals
    if tot is None:
        return
    sum_sev = tot.p0_count + tot.p1_count + tot.p2_count
    if tot.total_confirmed != sum_sev:
        violations.append(
            StateScanViolation(
                code="TOTAL_COUNT_MISMATCH",
                message=(f"Declared total_confirmed ({tot.total_confirmed}) != "
                         f"P0+P1+P2 ({sum_sev})."),
                remediation="Align declared total with severity breakdown.",
            ))
    for sev, val in (("P0", tot.p0_count), ("P1", tot.p1_count),
                     ("P2", tot.p2_count), ("total", tot.total_confirmed)):
        if val != actual_counts[sev]:
            violations.append(
                StateScanViolation(
                    code="TOTAL_COUNT_MISMATCH",
                    message=(f"Declared {sev} total ({val}) != actual "
                             f"confirmed ({actual_counts[sev]})."),
                    remediation=f"Set {sev} total to {actual_counts[sev]}.",
                ))
    if (tot.subsystem_count is not None and
            tot.subsystem_count != len(report.packages)):
        violations.append(
            StateScanViolation(
                code="SUBSYSTEM_COUNT_MISMATCH",
                message=(f"Declared subsystem count ({tot.subsystem_count}) != "
                         f"packages ({len(report.packages)})."),
                remediation="Update subsystem count to match packages.",
            ))
    for attr, expected in (
        ("excluded_count", sum(p.excluded_count for p in report.packages)),
        ("deferred_count", sum(p.deferred_count for p in report.packages)),
        ("states_before", sum(p.states_before for p in report.packages)),
        ("states_after", sum(p.states_after for p in report.packages)),
    ):
        val = getattr(tot, attr)
        if val is not None and val != expected:
            violations.append(
                StateScanViolation(
                    code="TOTAL_COUNT_MISMATCH",
                    message=f"Declared {attr} ({val}) != sum ({expected}).",
                    remediation=f"Set declared {attr} to {expected}.",
                ))


def check_radar_parity(
    report: StateScanReport,
    known_pkgs: set[str],
    by_pkg: dict[str, dict[str, int]],
    violations: list[StateScanViolation],
    *,
    emit_axis_mismatch: bool = True,
) -> None:
    """Checks `radar_counts` axis ordering and per-severity count parity."""
    if not report.radar_counts:
        return
    pkg_ids = [p.package_id for p in report.packages]
    radar_keys = list(report.radar_counts.keys())
    if emit_axis_mismatch and radar_keys != pkg_ids:
        violations.append(
            StateScanViolation(
                code="RADAR_AXIS_MISMATCH",
                message=(f"radar_counts keys {radar_keys} do not match "
                         f"package order {pkg_ids}."),
                remediation="Align radar-beta axes with package order.",
            ))
    for pid in sorted(set(radar_keys) & known_pkgs):
        rc = report.radar_counts[pid]
        for sev in ("P0", "P1", "P2"):
            if sev not in rc:
                violations.append(
                    StateScanViolation(
                        code="RADAR_COUNT_MISMATCH",
                        message=(f"radar_counts[{pid!r}] is missing severity "
                                 f"key {sev!r}."),
                        remediation=f"Set radar {pid}:{sev} to "
                        f"{by_pkg[pid][sev]}.",
                        package_id=pid,
                    ))
            elif rc[sev] != by_pkg[pid][sev]:
                violations.append(
                    StateScanViolation(
                        code="RADAR_COUNT_MISMATCH",
                        message=(f"radar_counts[{pid!r}][{sev}] ({rc[sev]}) != "
                                 f"confirmed count ({by_pkg[pid][sev]})."),
                        remediation=f"Set radar {pid}:{sev} to "
                        f"{by_pkg[pid][sev]}.",
                        package_id=pid,
                    ))


def collect_markdown_contract_violations(
    summary: MarkdownContractSummary,
    *,
    require_radar_chart: bool,
    require_contract_sections: bool,
    require_slopchart: bool,
    label_norm_fn: Callable[[str], str] = slugify_subsystem_label,
) -> list[StateScanViolation]:
    """Assembles structural contract violations for a parsed Markdown report."""
    if not callable(label_norm_fn):
        raise ValueError("label_norm_fn must be callable.")
    out = list(summary.parsed_violations)
    if require_radar_chart and summary.radar_axis_labels is None:
        out.append(
            StateScanViolation(
                code="MISSING_RADAR_CHART",
                message="Missing top-level `radar-beta` Mermaid block.",
                remediation="Add a `radar-beta` chart section.",
            ))
    if summary.radar_axis_labels is not None and summary.findings_subsections:
        norm_axes = [label_norm_fn(x) for x in summary.radar_axis_labels]
        norm_subs = [label_norm_fn(x) for x in summary.findings_subsections]
        if norm_axes != norm_subs:
            out.append(
                StateScanViolation(
                    code="RADAR_AXIS_MISMATCH",
                    message=("radar-beta axis labels/order do not match "
                             "`###` subsections under Confirmed findings."),
                    remediation="Match axis labels/order to `###` headings.",
                    line=summary.radar_start_line,
                ))
    if (summary.summary_subsystem_count is not None and
            summary.summary_subsystem_count != summary.actual_package_count):
        out.append(
            StateScanViolation(
                code="SUBSYSTEM_COUNT_MISMATCH",
                message=(f"Executive summary claims "
                         f"{summary.summary_subsystem_count} subsystem(s), "
                         f"found {summary.actual_package_count}."),
                remediation="Update subsystem count to match packages.",
            ))
    if (summary.summary_defect_total is not None and
            summary.summary_defect_total != summary.actual_confirmed_count):
        out.append(
            StateScanViolation(
                code="TOTAL_COUNT_MISMATCH",
                message=(f"Executive summary claims "
                         f"{summary.summary_defect_total} defect(s), "
                         f"found {summary.actual_confirmed_count}."),
                remediation="Update defect count to match findings tables.",
            ))
    if require_contract_sections:
        if not summary.has_findings_section:
            out.append(
                StateScanViolation(
                    code="MISSING_FINDINGS_SECTION",
                    message="Missing `## Confirmed findings by subsystem`.",
                    remediation="Add `## Confirmed findings by subsystem`.",
                ))
        if (not summary.has_simplifications_section or
                summary.simplification_diagrams == 0):
            out.append(
                StateScanViolation(
                    code="MISSING_STATE_DIAGRAM",
                    message=("Missing `## Architectural simplifications` or "
                             "`stateDiagram-v2` diagram."),
                    remediation="Add a Before/After `stateDiagram-v2` block.",
                ))
        else:
            for sub in summary.missing_simplification_subsections:
                out.append(
                    StateScanViolation(
                        code="MISSING_STATE_DIAGRAM",
                        message=(f"Simplification subsection {sub!r} lacks a "
                                 "`stateDiagram-v2` block."),
                        remediation="Include a Before/After `stateDiagram-v2` "
                        "in each simplification subsection.",
                    ))
    if require_slopchart and not summary.has_slopchart_link:
        out.append(
            StateScanViolation(
                code="MISSING_SLOPCHART_LINK",
                message="Executive summary lacks a slopchart URL.",
                remediation="Link published `slopdoc/c/<id>` chart.",
            ))
    return out


def check_package_headers(
    report: StateScanReport,
    *,
    min_subsystems: int,
    max_subsystems: int,
    require_monotonic_reduction: bool,
    violations: list[StateScanViolation],
) -> set[str]:
    """Checks package count range, duplicate IDs, and state-count increases."""
    n_pkg = len(report.packages)
    if n_pkg < min_subsystems or n_pkg > max_subsystems:
        violations.append(
            StateScanViolation(
                code="SUBSYSTEM_COUNT_OUT_OF_RANGE",
                message=(f"Report declares {n_pkg} package(s); expected "
                         f"{min_subsystems}..{max_subsystems}."),
                remediation="Adjust subsystem count within bounds.",
            ))
    known_pkgs: set[str] = set()
    for pkg in report.packages:
        if pkg.package_id in known_pkgs:
            violations.append(
                StateScanViolation(
                    code="DUPLICATE_PACKAGE_ID",
                    message=f"Duplicate package_id {pkg.package_id!r}.",
                    remediation="Give every package a unique package_id.",
                    package_id=pkg.package_id,
                ))
        known_pkgs.add(pkg.package_id)
        inc_parts: list[str] = []
        if pkg.states_after > pkg.states_before:
            inc_parts.append(f"states {pkg.states_before}->{pkg.states_after}")
        if pkg.state_machines_after > pkg.state_machines_before:
            inc_parts.append(f"state_machines {pkg.state_machines_before}->"
                             f"{pkg.state_machines_after}")
        if inc_parts:
            sev = "error" if require_monotonic_reduction else "warning"
            violations.append(
                StateScanViolation(
                    code="STATE_COUNT_INCREASE",
                    message=(f"Package {pkg.package_id!r} increases "
                             f"{', '.join(inc_parts)}."),
                    remediation="Reduce state count or relax threshold.",
                    severity=sev,
                    package_id=pkg.package_id,
                ))
    return known_pkgs


def check_non_markdown_contract(
    report: StateScanReport,
    *,
    require_radar_chart: bool,
    require_slopchart: bool,
    violations: list[StateScanViolation],
) -> None:
    """Checks `require_radar_chart` and `require_slopchart` on non-MD inputs."""
    if require_radar_chart and not report.radar_counts:
        violations.append(
            StateScanViolation(
                code="MISSING_RADAR_CHART",
                message="Report is missing required `radar_counts`.",
                remediation="Populate `radar_counts` matching totals.",
            ))
    if require_slopchart and not SLOPCHART_URL_RE.fullmatch(
            report.slopchart_url):
        violations.append(
            StateScanViolation(
                code="MISSING_SLOPCHART_LINK",
                message=(f"Invalid or missing required slopchart_url "
                         f"{report.slopchart_url!r}."),
                remediation="Provide a published `slopdoc/c/<id>` URL.",
            ))


__all__ = [
    "MarkdownContractSummary",
    "check_declared_totals",
    "check_non_markdown_contract",
    "check_package_count_parity",
    "check_package_headers",
    "check_package_paths_uniqueness",
    "check_radar_parity",
    "collect_markdown_contract_violations",
]
