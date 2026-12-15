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
"""Pure zero-I/O Markdown scanner for `/state-scan` executive audit reports."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Final

from lib.formal.anchor_primitives import require_str, split_blob_lines
from lib.formal.state_scan_component import parse_component_cell
from lib.formal.state_scan_diagram import validate_state_diagram_block
from lib.formal.state_scan_md_render import extract_summary_claims
from lib.formal.state_scan_md_table import (
    check_table_backticks,
    col_indices,
    extract_table_block,
    is_table_separator_row,
    parse_findings_table,
)
from lib.formal.state_scan_primitives import (
    SLOPCHART_URL_RE,
    iter_mermaid_body_lines,
    slugify_subsystem_label,
    strip_mermaid_comment,
)
from lib.formal.state_scan_radar import RadarBetaChart, parse_radar_beta
from lib.formal.state_scan_results import StateScanViolation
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

_FENCE_OPEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s{0,3}([`]{3,}|[~]{3,})(.*)$")
_FENCE_CLOSE_RE: Final[re.Pattern[str]] = re.compile(
    r"^ {0,3}([`]{3,}|[~]{3,})[ \t]*$")
_HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_ALERT_RE: Final[re.Pattern[str]] = re.compile(
    r"^>\s*\[!(IMPORTANT|NOTE|TIP|WARNING|CAUTION)\](.*)$", re.IGNORECASE)
_DETAILS_OPEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^<details(?:\s+[^>]*)?>$", re.IGNORECASE)
_DETAILS_CLOSE_RE: Final[re.Pattern[str]] = re.compile(r"^</details>$",
                                                       re.IGNORECASE)
_DETAILS_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"<(?:details(?:\s+[^>]*)?|/details)>", re.IGNORECASE)
_SUMMARY_RE: Final[re.Pattern[str]] = re.compile(
    r"^<summary(?:\s+[^>]*)?>(.*)</summary>\s*$", re.IGNORECASE)
_HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[A-Za-z/][^>]*>")
_BANNED_DIAGRAM_PREFIXES: Final[tuple[str, ...]] = (
    "flowchart",
    "graph ",
    "graph\t",
    "architecture-beta",
)


@dataclass(frozen=True)
class ParsedMarkdownReport:
    """Immutable snapshot extracted by `parse_state_scan_markdown`."""

    __hash__ = None  # type: ignore[assignment]

    report: StateScanReport | None
    violations: tuple[StateScanViolation, ...]
    radar_chart: RadarBetaChart | None = None
    findings_subsections: tuple[str, ...] = ()
    has_findings_section: bool = False
    has_simplifications_section: bool = False
    simplification_diagrams: int = 0
    missing_simplification_subsections: tuple[str, ...] = ()
    has_slopchart_link: bool = False
    census_anchors: tuple[StateScanAnchorRef, ...] = ()
    summary_subsystem_count: int | None = None
    summary_defect_total: int | None = None


def _v(code: str, msg: str, fix: str, line: int | None) -> StateScanViolation:
    return StateScanViolation(code=code,
                              message=msg,
                              remediation=fix,
                              line=line)


def _mermaid_header_line(body_lines: tuple[str, ...]) -> str:
    """Returns first active Mermaid keyword line skipping comments/YAML."""
    active = iter_mermaid_body_lines(body_lines, start_line=1)
    if not active:
        return ""
    return strip_mermaid_comment(active[0][1]).strip()


@dataclass
class _MarkdownScanState:
    """Mutable line-scanner accumulator localized to `parse_state_scan_markdown`."""

    check_backtick_hygiene: bool
    violations: list[StateScanViolation] = field(default_factory=list)
    title: str = ""
    exec_lines: list[str] = field(default_factory=list)
    callout_lines: list[str] = field(default_factory=list)
    slopchart_url: str = ""
    section: str = "preamble"
    current_subsys: str = ""
    current_simp_idx: int | None = None
    findings_subs: list[str] = field(default_factory=list)
    simp_titles: list[str] = field(default_factory=list)
    simp_diag_counts: list[int] = field(default_factory=list)
    has_findings: bool = False
    has_simp: bool = False
    simp_diagrams: int = 0
    radar_charts: list[RadarBetaChart] = field(default_factory=list)
    entries: list[StateScanEntry] = field(default_factory=list)
    pkg_row_seq: dict[str, int] = field(default_factory=dict)
    census_anchors: list[StateScanAnchorRef] = field(default_factory=list)
    details_stack: list[int] = field(default_factory=list)
    in_fence: bool = False
    f_char: str = ""
    f_len: int = 0
    f_lang: str = ""
    f_start: int = 0
    f_body: list[str] = field(default_factory=list)

    @property
    def in_details(self) -> bool:
        return bool(self.details_stack)

    def handle_mermaid_fence(self, body: tuple[str, ...], start: int) -> None:
        if self.in_details:
            return
        header = _mermaid_header_line(body)
        if not header:
            return
        if header == "graph" or header.startswith(_BANNED_DIAGRAM_PREFIXES):
            self.violations.append(
                _v("BANNED_OVERVIEW_DIAGRAM",
                   f"Banned top-level diagram {header.split()[0]!r}.",
                   "Use radar-beta and Before/After stateDiagram-v2.", start))
            return
        if header == "radar-beta":
            chart, errs = parse_radar_beta(body, start_line=start)
            self.violations.extend(errs)
            if chart is not None:
                self.radar_charts.append(chart)
            return
        if header == "stateDiagram-v2":
            self.violations.extend(
                validate_state_diagram_block(body, start_line=start))
            if self.section == "simplifications":
                self.simp_diagrams += 1
                if self.current_simp_idx is not None:
                    self.simp_diag_counts[self.current_simp_idx] += 1

    def handle_table(self, lines: tuple[str, ...], start_idx: int) -> int:
        hdr, rows, nxt, t_errs = extract_table_block(lines, start_idx)
        self.violations.extend(t_errs)
        if self.check_backtick_hygiene:
            check_table_backticks(hdr, rows, start_idx + 1, self.violations)
        if self.in_details:
            comp_cols = col_indices(hdr, "component", "components")
            if len(comp_cols) > 1:
                self.violations.append(
                    _v("DUPLICATE_TABLE_COLUMN",
                       "Census table declares duplicate `Component` columns.",
                       "Keep a single `Component` header column.",
                       start_idx + 1))
            for ci in comp_cols:
                for rl, cells in rows:
                    refs, errs = parse_component_cell(cells[ci], line=rl)
                    self.violations.extend(errs)
                    self.census_anchors.extend(refs)
        elif self.section == "findings" and self.current_subsys:
            seq = self.pkg_row_seq.get(self.current_subsys, 1)
            new_seq = parse_findings_table(hdr,
                                           rows,
                                           start_idx + 1,
                                           self.current_subsys,
                                           self.entries,
                                           self.violations,
                                           next_row_num=seq)
            self.pkg_row_seq[self.current_subsys] = new_seq
        return nxt

    def handle_heading(self, level: int, htext: str, lineno: int) -> None:
        if self.check_backtick_hygiene and "`" in htext:
            self.violations.append(
                _v("INLINE_BACKTICK_IN_PROSE",
                   f"Inline backtick in heading {htext!r}.",
                   "Remove inline backticks from headings.", lineno))
        low = htext.lower()
        if level in (1, 2) and low.startswith("appendix"):
            self.violations.append(
                _v("UNCOLLAPSED_APPENDIX",
                   f"Top-level appendix heading {htext!r} found.",
                   "Wrap appendix inside <details>...</details>.", lineno))
            if level == 2:
                self.section = "other"
                self.current_subsys = ""
                self.current_simp_idx = None
        elif level == 1 and not self.title:
            self.title = htext
        elif level == 2:
            self.current_subsys = ""
            self.current_simp_idx = None
            if "confirmed findings" in low:
                self.section, self.has_findings = "findings", True
            elif "simplification" in low:
                self.section, self.has_simp = "simplifications", True
            else:
                self.section = "other"
        elif level == 3 and self.section == "findings":
            self.current_subsys = htext
            self.findings_subs.append(htext)
        elif level == 3 and self.section == "simplifications":
            self.current_simp_idx = len(self.simp_titles)
            self.simp_titles.append(htext)
            self.simp_diag_counts.append(0)


def _build_report_object(
    state: _MarkdownScanState,
    radar: RadarBetaChart | None,
    declared_totals: StateScanTotals | None,
) -> StateScanReport:
    label_to_id: dict[str, str] = {}
    if radar is not None:
        for axis in radar.axes:
            label_to_id[slugify_subsystem_label(axis.label)] = axis.axis_id
    counts_by_pkg: dict[str, dict[str, int]] = {}
    remapped: list[StateScanEntry] = []
    for ent in state.entries:
        pid = label_to_id.get(slugify_subsystem_label(ent.package_id),
                              ent.package_id)
        remapped.append(replace(ent, package_id=pid))
        b = counts_by_pkg.setdefault(pid, {"P0": 0, "P1": 0, "P2": 0})
        b[ent.severity] += 1
    pkgs = []
    for sub in state.findings_subs:
        pid = label_to_id.get(slugify_subsystem_label(sub), sub)
        c = counts_by_pkg.get(pid, {"P0": 0, "P1": 0, "P2": 0})
        pkgs.append(
            StateScanPackageSummary(
                package_id=pid,
                display_name=sub,
                p0_count=c["P0"],
                p1_count=c["P1"],
                p2_count=c["P2"],
            ))
    return StateScanReport(
        title=state.title,
        packages=tuple(pkgs),
        entries=tuple(remapped),
        declared_totals=declared_totals,
        radar_counts=radar.curves if radar is not None else {},
        simplification_titles=tuple(state.simp_titles),
        slopchart_url=state.slopchart_url,
        executive_callout=" ".join(state.callout_lines).strip(),
    )


def parse_state_scan_markdown(
    markdown_text: str,
    *,
    check_backtick_hygiene: bool = True,
) -> ParsedMarkdownReport:
    """Parses a `/state-scan` Markdown report and emits structural findings."""
    text = require_str(markdown_text, label="markdown_text")
    lines = split_blob_lines(text)
    if not text.strip():
        return ParsedMarkdownReport(
            report=None,
            violations=(_v(
                "MISSING_TITLE", "State-scan Markdown report is empty.",
                "Provide a Markdown report starting with `# Title`.", 1),),
        )
    st = _MarkdownScanState(check_backtick_hygiene=check_backtick_hygiene)
    for i, raw in enumerate(lines, 1):
        if "\u2014" in raw:
            st.violations.append(
                _v("EM_DASH", "Literal U+2014 em-dash character found.",
                   "Replace em-dash with a comma or semicolon.", i))
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        lineno = idx + 1
        s = raw.strip()
        if st.in_fence:
            cm = _FENCE_CLOSE_RE.match(raw)
            if (cm and cm.group(1)[0] == st.f_char and
                    len(cm.group(1)) >= st.f_len):
                if st.f_lang == "mermaid":
                    st.handle_mermaid_fence(tuple(st.f_body), st.f_start + 1)
                st.in_fence, st.f_body = False, []
            else:
                st.f_body.append(raw)
            idx += 1
            continue
        fm = _FENCE_OPEN_RE.match(raw)
        if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):
            marker = fm.group(1)
            info = fm.group(2).strip()
            st.in_fence = True
            st.f_char, st.f_len, st.f_start = marker[0], len(marker), lineno
            st.f_lang = info.split()[0].lower() if info else ""
            st.f_body = []
            idx += 1
            continue
        if _DETAILS_OPEN_RE.match(s):
            st.details_stack.append(lineno)
            idx += 1
            continue
        if _DETAILS_CLOSE_RE.match(s):
            if not st.details_stack:
                st.violations.append(
                    _v("UNCLOSED_DETAILS",
                       "Stray </details> without opening <details>.",
                       "Remove unmatched </details> tag.", lineno))
            else:
                st.details_stack.pop()
            idx += 1
            continue
        details_tags = list(_DETAILS_TAG_RE.finditer(s))
        if details_tags:
            st.violations.append(
                _v("SINGLE_LINE_DETAILS_TAG",
                   "<details> or </details> shares a line with other text.",
                   "Place <details> and </details> on own lines.", lineno))
            for tag in details_tags:
                if tag.group(0).startswith("</"):
                    if not st.details_stack:
                        st.violations.append(
                            _v("UNCLOSED_DETAILS",
                               "Stray </details> without opening <details>.",
                               "Remove unmatched </details> tag.", lineno))
                    else:
                        st.details_stack.pop()
                else:
                    st.details_stack.append(lineno)
            idx += 1
            continue
        sm = _SUMMARY_RE.match(s)
        if sm:
            inner = sm.group(1).strip()
            if (not inner or "`" in inner or "**" in inner or "__" in inner or
                    _HTML_TAG_RE.search(inner)):
                st.violations.append(
                    _v("INVALID_SUMMARY_FORMAT",
                       f"Invalid <summary> text {inner!r}.",
                       "Use plain text with no HTML/backticks.", lineno))
            idx += 1
            continue
        if (idx + 1 < len(lines) and "|" in raw and
                is_table_separator_row(lines[idx + 1])):
            idx = st.handle_table(lines, idx)
            continue
        hm = _HEADING_RE.match(s)
        if hm and not st.in_details:
            st.handle_heading(len(hm.group(1)), hm.group(2).strip(), lineno)
            idx += 1
            continue
        am = _ALERT_RE.match(s)
        if am:
            nxt_ln = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
            if am.group(2).strip() or not nxt_ln.startswith(">"):
                st.violations.append(
                    _v(
                        "ALERT_INLINE_BODY",
                        "Alert [!TYPE] must sit alone on line 1 with body on "
                        "line 2.", "Move alert text onto next `> ` line.",
                        lineno))
            idx += 1
            continue
        if check_backtick_hygiene and "`" in raw:
            st.violations.append(
                _v("INLINE_BACKTICK_IN_PROSE",
                   "Inline backtick outside a Component table cell.",
                   "Replace inline code font with plain prose.", lineno))
        if st.section == "preamble" and st.title and not st.in_details:
            if s.startswith(">"):
                st.callout_lines.append(s.lstrip(">").strip())
            else:
                st.exec_lines.append(raw)
            um = SLOPCHART_URL_RE.search(raw)
            if um and not st.slopchart_url:
                st.slopchart_url = um.group(0)
        idx += 1
    if st.in_fence:
        st.violations.append(
            _v("UNCLOSED_CODE_FENCE",
               f"Unclosed code fence opened at line {st.f_start}.",
               "Close the fenced code block before EOF.", st.f_start))
    for open_line in st.details_stack:
        st.violations.append(
            _v("UNCLOSED_DETAILS",
               f"Unclosed <details> block opened at line {open_line}.",
               "Add a matching `</details>` closing tag.", open_line))
    if not st.title:
        st.violations.append(
            _v("MISSING_TITLE", "Missing top-level `# <Title>` heading.",
               "Add a `# <Title>` heading at top of report.", 1))
    if len(st.radar_charts) > 1:
        st.violations.append(
            _v(
                "DUPLICATE_RADAR_CHART",
                f"Found {len(st.radar_charts)} `radar-beta` blocks; expected 1.",
                "Keep a single top-level `radar-beta` chart.",
                st.radar_charts[1].start_line))
    radar = st.radar_charts[0] if st.radar_charts else None
    declared_tot, sub_claim, def_claim = extract_summary_claims(
        st.exec_lines, st.callout_lines)
    report_obj = (_build_report_object(st, radar, declared_tot)
                  if st.title else None)
    missing_subs = tuple(
        title for title, count in zip(st.simp_titles, st.simp_diag_counts)
        if count == 0)
    return ParsedMarkdownReport(
        report=report_obj,
        violations=tuple(st.violations),
        radar_chart=radar,
        findings_subsections=tuple(st.findings_subs),
        has_findings_section=st.has_findings,
        has_simplifications_section=st.has_simp,
        simplification_diagrams=st.simp_diagrams,
        missing_simplification_subsections=missing_subs,
        has_slopchart_link=bool(st.slopchart_url),
        census_anchors=tuple(st.census_anchors),
        summary_subsystem_count=sub_claim,
        summary_defect_total=def_claim,
    )


__all__ = ["ParsedMarkdownReport", "parse_state_scan_markdown"]
