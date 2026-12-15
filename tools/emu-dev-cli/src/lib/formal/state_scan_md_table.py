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
"""Pure zero-I/O Markdown pipe-table parsing and report rendering helpers."""

from __future__ import annotations

import re
from typing import Final

from lib.formal.state_scan_component import parse_component_cell
from lib.formal.state_scan_md_render import render_state_scan_markdown
from lib.formal.state_scan_primitives import normalize_severity
from lib.formal.state_scan_results import StateScanViolation
from lib.formal.state_scan_types import StateScanEntry

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

_TABLE_SEP_RE: Final[re.Pattern[str]] = re.compile(r"^:?-{1,}:?$")


def _has_trailing_unescaped_pipe(text: str) -> bool:
    """Returns True if `text` ends with a `|` preceded by even backslashes."""
    if not text.endswith("|"):
        return False
    bs = 0
    pos = len(text) - 2
    while pos >= 0 and text[pos] == "\\":
        bs += 1
        pos -= 1
    return (bs % 2) == 0


def split_markdown_table_row(line: str) -> list[str]:
    """Splits a Markdown pipe table row, handling multi-backticks and `\\|`."""
    trimmed = line.strip()
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if _has_trailing_unescaped_pipe(trimmed):
        trimmed = trimmed[:-1]
    cells: list[str] = []
    buf: list[str] = []
    tick_fence = 0
    i = 0
    n = len(trimmed)
    while i < n:
        ch = trimmed[i]
        if ch == "\\" and i + 1 < n and trimmed[i + 1] in ("|", "\\"):
            if tick_fence == 0 and trimmed[i + 1] == "|":
                buf.append("|")
                i += 2
                continue
            buf.append(trimmed[i:i + 2])
            i += 2
            continue
        if ch == "`":
            run = 1
            while i + run < n and trimmed[i + run] == "`":
                run += 1
            buf.append("`" * run)
            if tick_fence == 0:
                tick_fence = run
            elif run == tick_fence:
                tick_fence = 0
            i += run
            continue
        if ch == "|" and tick_fence == 0:
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def is_table_separator_row(line: str) -> bool:
    """Returns True when `line` is a Markdown table header separator."""
    if "|" not in line:
        return False
    cells = split_markdown_table_row(line)
    return bool(cells) and all(
        _TABLE_SEP_RE.fullmatch(c.strip()) for c in cells)


def col_index(headers: list[str], *candidates: str) -> int | None:
    """Returns case-insensitive header index of first matching candidate."""
    lowered = [h.strip().lower() for h in headers]
    for cand in candidates:
        if cand in lowered:
            return lowered.index(cand)
    return None


def col_indices(headers: list[str], *candidates: str) -> tuple[int, ...]:
    """Returns all header column indices matching any candidate name."""
    target = set(candidates)
    return tuple(
        i for i, h in enumerate(headers) if h.strip().lower() in target)


def extract_table_block(
    lines: tuple[str, ...],
    start_idx: int,
) -> tuple[list[str], list[tuple[int, list[str]]], int,
           list[StateScanViolation]]:
    """Extracts `(header, rows, next_index, errors)` starting at `start_idx`."""
    header = split_markdown_table_row(lines[start_idx])
    expected = len(header)
    sep_cells = split_markdown_table_row(lines[start_idx + 1])
    errs: list[StateScanViolation] = []
    if len(sep_cells) != expected:
        errs.append(
            StateScanViolation(
                code="MALFORMED_TABLE_ROW",
                message=(f"Separator row has {len(sep_cells)} column(s), "
                         f"expected {expected}."),
                remediation="Match separator column count to header row.",
                line=start_idx + 2,
            ))
    rows: list[tuple[int, list[str]]] = []
    idx = start_idx + 2
    while idx < len(lines):
        raw = lines[idx].strip()
        if not raw or "|" not in raw:
            break
        cells = split_markdown_table_row(lines[idx])
        if len(cells) != expected:
            errs.append(
                StateScanViolation(
                    code="MALFORMED_TABLE_ROW",
                    message=(f"Row has {len(cells)} column(s), expected "
                             f"{expected}."),
                    remediation="Align row pipe columns with the table header.",
                    line=idx + 1,
                ))
        else:
            rows.append((idx + 1, cells))
        idx += 1
    return header, rows, idx, errs


def check_table_backticks(
    header: list[str],
    rows: list[tuple[int, list[str]]],
    header_line: int,
    violations: list[StateScanViolation],
) -> None:
    """Rejects inline backticks inside headers or non-`Component` cells."""
    for col in header:
        if "`" in col:
            violations.append(
                StateScanViolation(
                    code="INLINE_BACKTICK_IN_NON_COMPONENT_CELL",
                    message=f"Backtick in table header cell {col!r}.",
                    remediation="Remove inline backticks from table headers.",
                    line=header_line,
                ))
    norm_hdrs = [h.strip().lower() for h in header]
    for lineno, cells in rows:
        for hdr, val in zip(norm_hdrs, cells):
            if hdr not in ("component", "components") and "`" in val:
                violations.append(
                    StateScanViolation(
                        code="INLINE_BACKTICK_IN_NON_COMPONENT_CELL",
                        message=f"Inline backtick in {hdr!r} table cell.",
                        remediation="Move code spans out of narrative cells.",
                        line=lineno,
                    ))


def parse_findings_table(
    header: list[str],
    rows: list[tuple[int, list[str]]],
    header_line: int,
    package_id: str,
    entries_out: list[StateScanEntry],
    violations: list[StateScanViolation],
    *,
    next_row_num: int = 1,
) -> int:
    """Parses rows from one subsystem's confirmed-findings Markdown table."""
    sev_cols = col_indices(header, "severity")
    comp_cols = col_indices(header, "component", "components")
    id_i = col_index(header, "id")
    car_i = col_index(header, "state carrier", "carrier")
    fail_i = col_index(header, "failure mode and impact", "failure mode")
    fix_i = col_index(header, "structural fix", "fix")
    if not sev_cols:
        violations.append(
            StateScanViolation(
                code="INVALID_SEVERITY",
                message="Findings table is missing a `Severity` column.",
                remediation="Add a `Severity` header column.",
                package_id=package_id,
                line=header_line,
            ))
    elif len(sev_cols) > 1:
        violations.append(
            StateScanViolation(
                code="DUPLICATE_TABLE_COLUMN",
                message="Findings table declares duplicate `Severity` columns.",
                remediation="Keep a single `Severity` header column.",
                package_id=package_id,
                line=header_line,
            ))
    if not comp_cols:
        violations.append(
            StateScanViolation(
                code="MISSING_COMPONENT_PATH",
                message="Findings table is missing a `Component` column.",
                remediation="Add a `Component` header column.",
                package_id=package_id,
                line=header_line,
            ))
    elif len(comp_cols) > 1:
        violations.append(
            StateScanViolation(
                code="DUPLICATE_TABLE_COLUMN",
                message="Findings table declares duplicate `Component` columns.",
                remediation="Keep a single `Component` header column.",
                package_id=package_id,
                line=header_line,
            ))
    if not sev_cols or not comp_cols:
        return next_row_num
    sev_i = sev_cols[0]
    row_seq = next_row_num
    for lineno, cells in rows:
        has_id = id_i is not None and bool(cells[id_i].strip())
        eid = cells[id_i].strip() if has_id else f"{package_id}-{row_seq}"
        row_seq += 1
        raw_sev = cells[sev_i].strip()
        try:
            sev = normalize_severity(raw_sev, label="severity")
        except ValueError:
            violations.append(
                StateScanViolation(
                    code="INVALID_SEVERITY",
                    message=f"Unrecognized severity {raw_sev!r} for {eid!r}.",
                    remediation="Use P0/P0 Critical, P1/P1 High, or P2.",
                    package_id=package_id,
                    entry_id=eid,
                    line=lineno,
                ))
            continue
        merged_refs = []
        seen_keys: set[tuple[object, ...]] = set()
        for ci in comp_cols:
            refs, cell_errs = parse_component_cell(cells[ci],
                                                   line=lineno,
                                                   package_id=package_id,
                                                   entry_id=eid)
            violations.extend(cell_errs)
            for ref in refs:
                if ref.identity_key not in seen_keys:
                    seen_keys.add(ref.identity_key)
                    merged_refs.append(ref)
        carrier = (cells[car_i].strip() if car_i is not None and
                   cells[car_i].strip() else "state machine")
        entries_out.append(
            StateScanEntry(
                entry_id=eid,
                package_id=package_id,
                severity=sev,
                category="explicit_state_machine",
                state_carrier=carrier,
                failure_mode=cells[fail_i].strip()
                if fail_i is not None else "",
                structural_fix=cells[fix_i].strip()
                if fix_i is not None else "",
                anchors=tuple(merged_refs),
            ))
    return row_seq


__all__ = [
    "check_table_backticks",
    "col_index",
    "col_indices",
    "extract_table_block",
    "is_table_separator_row",
    "parse_findings_table",
    "render_state_scan_markdown",
    "split_markdown_table_row",
]
