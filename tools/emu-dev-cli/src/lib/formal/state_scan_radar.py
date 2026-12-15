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
"""Pure zero-I/O parser for Mermaid `radar-beta` severity charts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Final

from lib.formal.state_scan_primitives import (
    iter_mermaid_body_lines,
    strip_mermaid_comment,
)
from lib.formal.state_scan_results import StateScanViolation

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

_AXIS_ITEM_RE: Final[re.Pattern[str]] = re.compile(
    r'([^\s,\[\]"]+)(?:\[\s*"([^"]*)"\s*\])?')
_DIRECTIVE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(title|axis|curve)\s+(.*)$")
_CURVE_RE: Final[re.Pattern[str]] = re.compile(
    r'^curve\s+([^\s\[\]{}"]+)(?:\[\s*"([^"]*)"\s*\])?\s*\{([^}]*)\}\s*$')
_CURVE_SEV_RE: Final[re.Pattern[str]] = re.compile(r"^(p[012])(?=$|[^a-z0-9])",
                                                   re.IGNORECASE)
_INT_RE: Final[re.Pattern[str]] = re.compile(r"^-?\d+$")


@dataclass(frozen=True)
class RadarAxis:
    """Single declared axis inside a Mermaid `radar-beta` chart."""

    axis_id: str
    label: str


@dataclass(frozen=True)
class RadarBetaChart:
    """Parsed `radar-beta` severity distribution chart."""

    __hash__ = None  # type: ignore[assignment]

    title: str
    axes: tuple[RadarAxis, ...]
    curves: Mapping[str, Mapping[str, int]]
    start_line: int

    def __post_init__(self) -> None:
        frozen = {k: MappingProxyType(dict(v)) for k, v in self.curves.items()}
        object.__setattr__(self, "axes", tuple(self.axes))
        object.__setattr__(self, "curves", MappingProxyType(frozen))


def _split_csv_quoted(raw: str) -> list[str]:
    """Splits comma-separated items while keeping quoted commas intact."""
    out: list[str] = []
    buf: list[str] = []
    in_quotes = False
    for ch in raw:
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
        elif ch == "," and not in_quotes:
            out.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf or raw.endswith(","):
        out.append("".join(buf).strip())
    return out


def _classify_curve_severity(curve_id: str, label: str) -> str | None:
    """Maps `curve_id`/`label` to P0/P1/P2, failing closed on conflict."""

    def _tag(raw: str) -> str | None:
        m = _CURVE_SEV_RE.match(raw.strip())
        return m.group(1).upper() if m else None

    lbl_sev = _tag(label)
    id_sev = _tag(curve_id)
    if lbl_sev and id_sev and lbl_sev != id_sev:
        return None
    return lbl_sev or id_sev


def _v(code: str, msg: str, fix: str, line: int) -> StateScanViolation:
    return StateScanViolation(code=code,
                              message=msg,
                              remediation=fix,
                              line=line)


def _parse_curve_payload(
    sev: str,
    payload: str,
    axis_order: list[str],
    axis_set: set[str],
    lineno: int,
    violations: list[StateScanViolation],
) -> dict[str, int]:
    stripped = payload.strip()
    parts = [p.strip() for p in stripped.split(",")] if stripped else []
    row: dict[str, int] = {}
    if any(":" in p for p in parts):
        for p in parts:
            if not p:
                violations.append(
                    _v("RADAR_COUNT_MISMATCH",
                       f"Empty comma-separated slot in {sev} curve.",
                       "Remove empty slot or trailing comma.", lineno))
                continue
            if ":" not in p:
                violations.append(
                    _v("RADAR_COUNT_MISMATCH",
                       f"Mixed entry {p!r} in {sev} curve.",
                       "Use keyed `axis: count` entries consistently.", lineno))
                continue
            k_raw, v_raw = (seg.strip() for seg in p.split(":", 1))
            if k_raw not in axis_set:
                violations.append(
                    _v("RADAR_AXIS_MISMATCH",
                       f"Unknown axis key {k_raw!r} in {sev} curve.",
                       "Match curve keys to declared axes.", lineno))
                continue
            if k_raw in row:
                violations.append(
                    _v("RADAR_AXIS_MISMATCH",
                       f"Duplicate axis key {k_raw!r} in {sev} curve.",
                       "Specify each axis key once per curve.", lineno))
                continue
            if not _INT_RE.fullmatch(v_raw) or int(v_raw) < 0:
                violations.append(
                    _v("RADAR_COUNT_MISMATCH",
                       f"Invalid count {v_raw!r} for {k_raw!r} in {sev}.",
                       "Use non-negative integer counts.", lineno))
                continue
            row[k_raw] = int(v_raw)
        missing = [a for a in axis_order if a not in row]
        if missing:
            violations.append(
                _v("RADAR_AXIS_MISMATCH",
                   f"Curve {sev} missing axis key(s): {missing}.",
                   "Include a count for every declared axis.", lineno))
        return row
    if any(not p for p in parts):
        violations.append(
            _v("RADAR_COUNT_MISMATCH", f"Empty slot in positional curve {sev}.",
               "Supply a non-negative integer for every axis slot.", lineno))
        return row
    if len(parts) != len(axis_order):
        violations.append(
            _v(
                "RADAR_AXIS_MISMATCH",
                f"Curve {sev} has {len(parts)} value(s), expected "
                f"{len(axis_order)}.", "Supply one integer count per axis.",
                lineno))
        return row
    for aid, v_raw in zip(axis_order, parts):
        if not _INT_RE.fullmatch(v_raw) or int(v_raw) < 0:
            violations.append(
                _v("RADAR_COUNT_MISMATCH",
                   f"Invalid count {v_raw!r} in positional curve {sev}.",
                   "Use non-negative integer counts.", lineno))
            continue
        row[aid] = int(v_raw)
    return row


def parse_radar_beta(
    body_lines: tuple[str, ...],
    *,
    start_line: int,
) -> tuple[RadarBetaChart | None, tuple[StateScanViolation, ...]]:
    """Parses and validates a Mermaid `radar-beta` block body."""
    title = ""
    axes: list[RadarAxis] = []
    axis_ids: set[str] = set()
    pending: list[tuple[int, str, str, str]] = []
    violations: list[StateScanViolation] = []
    for lineno, raw_s in iter_mermaid_body_lines(body_lines, start_line):
        s = strip_mermaid_comment(raw_s).strip()
        if not s or s == "radar-beta":
            continue
        dm = _DIRECTIVE_RE.match(s)
        if not dm:
            continue
        kw, rest = dm.group(1), dm.group(2).strip()
        if kw == "title":
            title = rest
        elif kw == "axis":
            for item in _split_csv_quoted(rest):
                m = _AXIS_ITEM_RE.fullmatch(item)
                if not m:
                    violations.append(
                        _v("RADAR_AXIS_MISMATCH",
                           f"Malformed radar-beta axis token {item!r}.",
                           'Use `axis id["Label"], ...` syntax.', lineno))
                    continue
                aid = m.group(1)
                lbl = (m.group(2) if m.group(2) is not None else aid).strip()
                if aid in axis_ids:
                    violations.append(
                        _v("RADAR_AXIS_MISMATCH",
                           f"Duplicate radar-beta axis ID {aid!r}.",
                           "Make each radar-beta axis ID unique.", lineno))
                    continue
                axis_ids.add(aid)
                axes.append(RadarAxis(axis_id=aid, label=lbl or aid))
        elif kw == "curve":
            cm = _CURVE_RE.match(s)
            if not cm:
                violations.append(
                    _v("INVALID_SEVERITY",
                       f"Malformed radar-beta curve line {s!r}.",
                       "Use single-line `curve p0[...]{...}`.", lineno))
            else:
                pending.append((lineno, cm.group(1), cm.group(2) or
                                "", cm.group(3)))
    axis_order = [a.axis_id for a in axes]
    curves: dict[str, dict[str, int]] = {}
    for lineno, cid, clabel, payload in pending:
        sev = _classify_curve_severity(cid, clabel)
        if sev is None:
            violations.append(
                _v("INVALID_SEVERITY",
                   f"Unrecognized radar-beta curve {cid!r} ({clabel!r}).",
                   "Use matching P0, P1, or P2 curve ID and label.", lineno))
        elif sev in curves:
            violations.append(
                _v("INVALID_SEVERITY",
                   f"Duplicate radar-beta curve for severity {sev}.",
                   f"Keep exactly one curve for {sev}.", lineno))
        else:
            curves[sev] = _parse_curve_payload(sev, payload, axis_order,
                                               axis_ids, lineno, violations)
    missing_sevs = [k for k in ("P0", "P1", "P2") if k not in curves]
    if missing_sevs:
        violations.append(
            _v("INVALID_SEVERITY",
               f"radar-beta missing curve(s): {missing_sevs}.",
               "Define P0, P1, and P2 curves in radar-beta.", start_line))
    if not axes:
        violations.append(
            _v("RADAR_AXIS_MISMATCH", "radar-beta declares zero axes.",
               "Declare subsystem axes matching findings order.", start_line))
        return None, tuple(violations)
    by_axis: dict[str, dict[str, int]] = {a.axis_id: {} for a in axes}
    for sev, mapping in curves.items():
        for aid, count in mapping.items():
            by_axis[aid][sev] = count
    return RadarBetaChart(title=title,
                          axes=tuple(axes),
                          curves=by_axis,
                          start_line=start_line), tuple(violations)


__all__ = ["RadarAxis", "RadarBetaChart", "parse_radar_beta"]
