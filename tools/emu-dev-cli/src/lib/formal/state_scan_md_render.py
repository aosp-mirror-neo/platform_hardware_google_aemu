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
"""Pure zero-I/O Markdown renderer for `/state-scan` reduction census reports."""

from __future__ import annotations

import re
from typing import Final

from lib.formal.state_scan_primitives import SEVERITY_LABELS
from lib.formal.state_scan_types import (
    StateScanEntry,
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

_AXIS_UNSAFE_RE: Final[re.Pattern[str]] = re.compile(r'[\s,\[\]{}":\\%]+')
_EMPH_RE: Final[re.Pattern[str]] = re.compile(r"(\*\*|__|\*)")
_SEV_COUNT_FIRST_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\d+)\s+P0\b[^0-9\n]{1,30}\b(\d+)\s+P1\b[^0-9\n]{1,30}\b(\d+)\s+P2\b",
    re.IGNORECASE)
_SEV_LABEL_FIRST_RE: Final[re.Pattern[str]] = re.compile(
    r"\bP0\s*[:=]\s*(\d+)\b[^0-9\n]{1,30}\bP1\s*[:=]\s*(\d+)\b"
    r"[^0-9\n]{1,30}\bP2\s*[:=]\s*(\d+)\b", re.IGNORECASE)
_SUBSYS_TOTAL_RE: Final[re.Pattern[str]] = re.compile(
    r"\bacross\s+(\d+)\s+subsystems?\b", re.IGNORECASE)
_CONFIRMED_DEFECT_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\d+)\s+confirmed\s+(?:state-machine\s+)?(?:defects?|findings?|"
    r"issues?)\b", re.IGNORECASE)
_GENERIC_DEFECT_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\d+)\s+(?:state-machine\s+)?(?:defects?|findings?|total)\b",
    re.IGNORECASE)


def _pick_defect_total(text: str, before_pos: int | None) -> int | None:
    window = text if before_pos is None else text[:before_pos]
    confirmed = list(_CONFIRMED_DEFECT_RE.finditer(window))
    if confirmed:
        return int(confirmed[-1].group(1))
    generic = list(_GENERIC_DEFECT_RE.finditer(window))
    if generic:
        return int(generic[-1].group(1))
    return None


def extract_summary_claims(
    exec_lines: list[str],
    callout_lines: list[str],
) -> tuple[StateScanTotals | None, int | None, int | None]:
    """Parses executive summary breakdown and independent totals claims."""
    combined = _EMPH_RE.sub(
        "", " ".join(
            ln.strip() for ln in (*exec_lines, *callout_lines) if ln.strip()))
    sub_m = _SUBSYS_TOTAL_RE.search(combined)
    sub_count = int(sub_m.group(1)) if sub_m else None
    sm = (_SEV_COUNT_FIRST_RE.search(combined) or
          _SEV_LABEL_FIRST_RE.search(combined))
    if sm:
        p0, p1, p2 = int(sm.group(1)), int(sm.group(2)), int(sm.group(3))
        total_val = _pick_defect_total(combined, sm.start())
        totals = StateScanTotals(
            p0_count=p0,
            p1_count=p1,
            p2_count=p2,
            total_confirmed=total_val if total_val is not None else
            (p0 + p1 + p2),
            subsystem_count=sub_count,
        )
        return totals, None, None
    return None, sub_count, _pick_defect_total(combined, None)


def _sanitize_single_line(text: str) -> str:
    return (text.replace("\r\n", " ").replace("\n", " ").replace("\r",
                                                                 " ").strip())


def _escape_cell(text: str) -> str:
    return _sanitize_single_line(text).replace("|", "\\|")


def _safe_axis_ids(report: StateScanReport) -> list[str]:
    """Builds unique Mermaid-safe `radar-beta` axis IDs matching package order."""
    used: set[str] = set()
    ids: list[str] = []
    for idx, pkg in enumerate(report.packages, 1):
        base = _AXIS_UNSAFE_RE.sub("_",
                                   pkg.package_id).strip("_") or f"pkg_{idx}"
        cand = base
        suffix = 2
        while cand in used:
            cand = f"{base}_{suffix}"
            suffix += 1
        used.add(cand)
        ids.append(cand)
    return ids


def render_state_scan_markdown(
    report: StateScanReport,
    *,
    include_radar: bool = True,
    include_details_census: bool = True,
) -> str:
    """Renders `report` into a contract-compliant `/state-scan` Markdown doc."""
    if not isinstance(report, StateScanReport):
        raise ValueError(
            f"Expected StateScanReport, got {type(report).__name__}.")
    totals = report.compute_confirmed_totals()
    n_sub = len(report.packages)
    title_line = " ".join(report.title.splitlines()).strip()
    summary = (
        f"Across {n_sub} subsystem{'s' if n_sub != 1 else ''}, this scan "
        f"records {totals['total']} confirmed defects: {totals['P0']} P0, "
        f"{totals['P1']} P1, and {totals['P2']} P2.")
    if report.slopchart_url:
        summary += f" See the [full state machine]({report.slopchart_url})."
    callout = (report.executive_callout or
               "Reduce composite state complexity through pure transition "
               "kernels and explicit conditional writes.")
    callout_lines = [
        f"> {ln}" if ln.strip() else ">"
        for ln in callout.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ]
    out: list[str] = [
        f"# {title_line}",
        "",
        summary,
        "",
        "> [!IMPORTANT]",
        *callout_lines,
        "",
    ]
    if include_radar and report.packages:
        safe_ids = _safe_axis_ids(report)
        axes_str = ", ".join(
            f'{aid}["{_sanitize_single_line(p.display_name).replace(chr(34), chr(39))}"]'
            for aid, p in zip(safe_ids, report.packages))
        max_v = max(
            1,
            max((max(p.p0_count, p.p1_count, p.p2_count)
                 for p in report.packages),
                default=0))
        p0_s = ", ".join(
            f"{aid}: {p.p0_count}" for aid, p in zip(safe_ids, report.packages))
        p1_s = ", ".join(
            f"{aid}: {p.p1_count}" for aid, p in zip(safe_ids, report.packages))
        p2_s = ", ".join(
            f"{aid}: {p.p2_count}" for aid, p in zip(safe_ids, report.packages))
        out.extend([
            "## Severity profile across subsystems",
            "",
            "```mermaid",
            "radar-beta",
            "  title Severity distribution across subsystems",
            f"  axis {axes_str}",
            f'  curve p0["P0 Critical"]{{{p0_s}}}',
            f'  curve p1["P1 High"]{{{p1_s}}}',
            f'  curve p2["P2 Medium"]{{{p2_s}}}',
            "  showLegend true",
            f"  max {max_v}",
            "  graticule polygon",
            "```",
            "",
        ])
    out.extend(["## Confirmed findings by subsystem", ""])
    by_pkg: dict[str, list[StateScanEntry]] = {}
    for ent in report.entries:
        if ent.is_confirmed:
            by_pkg.setdefault(ent.package_id, []).append(ent)
    for pkg in report.packages:
        safe_label = _sanitize_single_line(pkg.display_name).replace('"', "'")
        desc = pkg.owner_summary or f"Lifecycle audit for {safe_label}."
        out.extend([f"### {safe_label}", "", desc, ""])
        rows = by_pkg.get(pkg.package_id, [])
        if not rows:
            out.extend([
                "All state transitions in this subsystem are guarded with "
                "zero confirmed defects.",
                "",
            ])
            continue
        out.extend([
            "| ID | Severity | Component | State carrier | "
            "Failure mode and impact | Structural fix |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for ent in rows:
            uniq_refs = dict.fromkeys(ref.format_ref() for ref in ent.anchors)
            comp = ", ".join(f"`{r}`" for r in uniq_refs)
            out.append(f"| {_escape_cell(ent.entry_id)} "
                       f"| {SEVERITY_LABELS[ent.severity]} "
                       f"| {comp} "
                       f"| {_escape_cell(ent.state_carrier)} "
                       f"| {_escape_cell(ent.failure_mode)} "
                       f"| {_escape_cell(ent.structural_fix)} |")
        out.append("")
    census_rows: list[tuple[str, str, int, int, str]] = []
    for pkg in report.packages:
        paths = pkg.package_paths or tuple(
            sorted({
                ref.file_path
                for ent in by_pkg.get(pkg.package_id, [])
                for ref in ent.anchors
            }))
        if not paths:
            continue
        comp = ", ".join(f"`{p}`" for p in paths)
        disp = (f"{pkg.confirmed_count} confirmed ({pkg.p0_count} P0, "
                f"{pkg.p1_count} P1, {pkg.p2_count} P2); "
                f"{pkg.excluded_count} excluded")
        label_cell = _escape_cell(pkg.display_name).replace('"', "'")
        census_rows.append(
            (label_cell, comp, pkg.states_before, pkg.states_after, disp))
    if include_details_census and census_rows:
        out.extend([
            "<details>",
            "",
            "<summary>State machine census and verified guards</summary>",
            "",
            "| Subsystem | Component | States before | States after | "
            "Audit disposition |",
            "| --- | --- | --- | --- | --- |",
        ])
        for name, comp, sb, sa, disp in census_rows:
            out.append(f"| {name} | {comp} | {sb} | {sa} | {disp} |")
        out.extend(["", "</details>", ""])
    return "\n".join(out)


__all__ = ["extract_summary_claims", "render_state_scan_markdown"]
