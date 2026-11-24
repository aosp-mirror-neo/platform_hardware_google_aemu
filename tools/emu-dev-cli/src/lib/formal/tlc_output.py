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
"""Pure zero-I/O TLC stdout/stderr parser, exit-code verifier, and coverage."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
import re
from typing import Final, NamedTuple

from lib.formal.tlc_disjuncts import ActionDisjunct

__PURE_ZERO_IO__: Final[bool] = True

TLC_EXIT_OK: Final[int] = 0
TLC_EXIT_DEADLOCK: Final[int] = 11
TLC_EXIT_SAFETY: Final[int] = 12
TLC_EXIT_LIVENESS: Final[int] = 13
TLC_EXIT_ASSERT_NEXT: Final[int] = 14
TLC_EXIT_ASSERT_INIT: Final[int] = 75
TLC_EXIT_ASSERT_INV: Final[int] = 76
TLC_ASSERT_EXIT_CODES: Final[frozenset[int]] = frozenset({
    TLC_EXIT_ASSERT_NEXT,
    TLC_EXIT_ASSERT_INIT,
    TLC_EXIT_ASSERT_INV,
})
TLC_VIOLATION_EXIT_CODES: Final[frozenset[int]] = frozenset({
    TLC_EXIT_DEADLOCK,
    TLC_EXIT_SAFETY,
    TLC_EXIT_LIVENESS,
    *TLC_ASSERT_EXIT_CODES,
})


class TlcViolationKind(str, Enum):
    """Structured violation categories parsed from TLC2 console output."""

    DEADLOCK = "deadlock"
    INVARIANT = "invariant"
    INVARIANT_INIT = "invariant_init"
    ACTION_PROPERTY = "action_property"
    TEMPORAL_PROPERTY = "temporal_property"
    ASSERT = "assert"
    PARSE_OR_RUNTIME_ERROR = "parse_or_runtime_error"


class DisjunctCoverage(NamedTuple):
    """Matched coverage count summary for one `ActionDisjunct`."""

    distinct_succs: int
    total_firings: int
    is_exact: bool


_STATES_RE: Final[re.Pattern[str]] = re.compile(
    r"([\d,]+)\s+states?\s+generated,\s*([\d,]+)\s+distinct\s+states?\s+found")
_DEPTH_RE: Final[re.Pattern[str]] = re.compile(
    r"The depth of the complete state graph search is\s+([\d,]+)\.")
# Allows `!` for INSTANCE-qualified actions (e.g. `<Sub!Step line ...>`).
_COVERAGE_HDR_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*<{1,2}(?:(?P<name>[A-Za-z0-9_!]+)\s+)?"
    r"line\s+(?P<sl>\d+),\s*col\s+(?P<sc>\d+)\s+to\s+"
    r"line\s+(?P<el>\d+),\s*col\s+(?P<ec>\d+)\s+"
    r"of\s+module\s+(?P<mod>[A-Za-z0-9_]+)"
    r"(?:\s*\((?P<ssl>\d+)\s+(?P<ssc>\d+)\s+(?P<sel>\d+)\s+(?P<sec>\d+)\))?"
    r">{1,2}:\s*(?P<dist>[\d,]+):(?P<tot>[\d,]+)\s*$")
_INV_INIT_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s+Invariant\s+([A-Za-z0-9_]+)\s+is\s+violated\s+by\s+the\s+"
    r"initial\s+state:")
_INV_STEP_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s+Invariant\s+([A-Za-z0-9_]+)\s+is\s+violated\b")
_EVAL_INV_FAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s+Evaluating\s+invariant\s+([A-Za-z0-9_]+)\s+failed\.")
_PROP_INIT_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s+Property\s+([A-Za-z0-9_]+)\s+is\s+violated\s+by\s+the\s+"
    r"initial\s+state:")
_ACT_PROP_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s+(?:Action\s+property|Property)\s+([A-Za-z0-9_]+)\s+"
    r"is\s+violated\b")
_TEMPORAL_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s+Temporal\s+properties\s+were\s+violated\.")
_DEADLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"Error:\s+Deadlock\s+reached\.")
_ASSERT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:Error:\s+)?The first argument of Assert evaluated to FALSE;"
    r"(?:\s*the second argument was:[ \t]*(?:\r?\n)?(?P<msg>[^\r\n]+))?")
_STATE_TRACE_RE: Final[re.Pattern[str]] = re.compile(r"^State\s+1:",
                                                     re.MULTILINE)


@dataclass(frozen=True)
class TlcActionCoverage:
    """Immutable action row parsed from TLC `-coverage 1` output."""

    action_name: str
    module_name: str
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    distinct_succs: int
    total_firings: int
    sub_span: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class TlcParsedOutput:
    """Deep-frozen parsed summary of one TLC invocation's output."""

    returncode: int
    timed_out: bool
    states_generated: int | None
    distinct_states: int | None
    depth: int | None
    violated_kind: TlcViolationKind | None
    violated_name: str | None
    assert_message: str | None
    has_counterexample_trace: bool
    initial_state_lines: tuple[str, ...]
    coverage: tuple[TlcActionCoverage, ...]
    error_lines: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "initial_state_lines",
                           tuple(self.initial_state_lines))
        object.__setattr__(self, "coverage", tuple(self.coverage))
        object.__setattr__(self, "error_lines", tuple(self.error_lines))


def _pint(raw: str) -> int:
    return int(raw.replace(",", ""))


def _sum_coverage(rows: Sequence[TlcActionCoverage]) -> tuple[int, int]:
    return (sum(r.distinct_succs for r in rows),
            sum(r.total_firings for r in rows))


def _parse_coverage_block(text: str) -> tuple[TlcActionCoverage, ...]:
    """Extracts the final TLC `-coverage` statistics block from output."""
    blocks: list[list[TlcActionCoverage]] = []
    cur: list[TlcActionCoverage] | None = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("The coverage statistics at "):
            cur = []
            continue
        if cur is not None and s == "End of statistics.":
            blocks.append(cur)
            cur = None
            continue
        m = _COVERAGE_HDR_RE.match(line)
        if m is None:
            continue
        span = (tuple(int(m.group(k)) for k in ("ssl", "ssc", "sel", "sec"))
                if m.group("ssl") is not None else None)
        entry = TlcActionCoverage(
            action_name=m.group("name") or "<anonymous>",
            module_name=m.group("mod"),
            start_line=int(m.group("sl")),
            start_col=int(m.group("sc")),
            end_line=int(m.group("el")),
            end_col=int(m.group("ec")),
            distinct_succs=_pint(m.group("dist")),
            total_firings=_pint(m.group("tot")),
            sub_span=span,
        )
        if cur is not None:
            cur.append(entry)
        else:
            if not blocks:
                blocks.append([])
            blocks[-1].append(entry)
    if cur:
        blocks.append(cur)
    return tuple(blocks[-1]) if blocks else ()


def _extract_initial_state_lines(text: str, start: int) -> tuple[str, ...]:
    lines: list[str] = []
    stops = ("Finished in ", "The coverage statistics", "Progress(", "Error:")
    for raw in text[start:].splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith(stops):
            break
        lines.append(s)
    return tuple(lines)


def parse_tlc_output(
    stdout: str,
    stderr: str = "",
    *,
    returncode: int = 0,
    timed_out: bool = False,
) -> TlcParsedOutput:
    """Parses metrics, violations, traces, and `-coverage 1` stats."""
    combined = stdout if not stderr else f"{stdout}\n{stderr}"
    states_gen: int | None = None
    distinct: int | None = None
    for m in _STATES_RE.finditer(combined):
        states_gen, distinct = _pint(m.group(1)), _pint(m.group(2))
    depth: int | None = None
    for m in _DEPTH_RE.finditer(combined):
        depth = _pint(m.group(1))
    kind: TlcViolationKind | None = None
    name: str | None = None
    assert_msg: str | None = None
    init_lines: tuple[str, ...] = ()
    if (m_a := _ASSERT_RE.search(combined)) is not None:
        kind = TlcViolationKind.ASSERT
        assert_msg = (m_a.group("msg") or "").strip()
        if (m_ev := _EVAL_INV_FAIL_RE.search(combined)) is not None:
            name = m_ev.group(1)
    elif _DEADLOCK_RE.search(combined) is not None:
        kind = TlcViolationKind.DEADLOCK
    elif (m_ii := _INV_INIT_RE.search(combined)) is not None:
        kind, name = TlcViolationKind.INVARIANT_INIT, m_ii.group(1)
        init_lines = _extract_initial_state_lines(combined, m_ii.end())
    elif (m_is := _INV_STEP_RE.search(combined)) is not None:
        kind, name = TlcViolationKind.INVARIANT, m_is.group(1)
    elif (m_pi := _PROP_INIT_RE.search(combined)) is not None:
        kind, name = TlcViolationKind.ACTION_PROPERTY, m_pi.group(1)
        init_lines = _extract_initial_state_lines(combined, m_pi.end())
    elif (m_ap := _ACT_PROP_RE.search(combined)) is not None:
        kind, name = TlcViolationKind.ACTION_PROPERTY, m_ap.group(1)
    elif _TEMPORAL_RE.search(combined) is not None:
        kind = TlcViolationKind.TEMPORAL_PROPERTY
    elif returncode != TLC_EXIT_OK:
        kind = TlcViolationKind.PARSE_OR_RUNTIME_ERROR
    err_lines = tuple(
        ln.strip()
        for ln in combined.splitlines()
        if ln.strip().startswith((
            "Error:",
            "***Parse Error***",
            "***Errors:",
            "Semantic errors:",
            "Lexical error",
        )))
    return TlcParsedOutput(
        returncode=returncode,
        timed_out=timed_out,
        states_generated=states_gen,
        distinct_states=distinct,
        depth=depth,
        violated_kind=kind,
        violated_name=name,
        assert_message=assert_msg,
        has_counterexample_trace=bool(_STATE_TRACE_RE.search(combined)) or
        bool(init_lines),
        initial_state_lines=init_lines,
        coverage=_parse_coverage_block(combined),
        error_lines=err_lines,
    )


def lookup_action_coverage(
    coverage: Sequence[TlcActionCoverage],
    action_name: str,
) -> tuple[int, int]:
    """Sums `(distinct_succs, total_firings)` for rows matching `action_name`."""
    return _sum_coverage([r for r in coverage if r.action_name == action_name])


def lookup_disjunct_coverage(
    coverage: Sequence[TlcActionCoverage],
    disjunct: ActionDisjunct,
    *,
    name_counts: Mapping[str, int] | None = None,
    tlc_action_counts: Mapping[str, int] | None = None,
) -> DisjunctCoverage:
    """Returns `DisjunctCoverage(distinct_succs, total_firings, is_exact)`.

    `is_exact` is `True` only when `len(matched_rows) == 1`, the disjunct is
    not nested inside an enclosing conjunction, and no sibling disjunct shares
    the same `action_name`/`tlc_action_name` — preventing live siblings from
    masking dead or stuttering ones without Phase-2 `_Progress_i` verification.
    """
    if disjunct.name is not None:
        rows = [r for r in coverage if r.action_name == disjunct.name]
        if rows:
            dist, tot = _sum_coverage(rows)
            unique = (name_counts is None or
                      name_counts.get(disjunct.name, 1) == 1)
            return DisjunctCoverage(
                dist, tot, unique and len(rows) == 1 and
                not disjunct.is_nested_in_conjunction)
    span_rows = [
        r for r in coverage if r.action_name == disjunct.tlc_action_name and
        r.sub_span is not None and r.sub_span[0] <= disjunct.end_line and
        r.sub_span[2] >= disjunct.start_line
    ]
    if span_rows:
        dist, tot = _sum_coverage(span_rows)
        unique_span = (len(span_rows) == 1 and
                       (tlc_action_counts is None or tlc_action_counts.get(
                           disjunct.tlc_action_name, 1) == 1))
        return DisjunctCoverage(
            dist, tot, unique_span and not disjunct.is_nested_in_conjunction)
    hdr_rows = [
        r for r in coverage
        if r.action_name == disjunct.tlc_action_name and r.sub_span is None and
        r.start_line <= disjunct.end_line and r.end_line >= disjunct.start_line
    ]
    if hdr_rows:
        dist, tot = _sum_coverage(hdr_rows)
        unique_hdr = (len(hdr_rows) == 1 and
                      (tlc_action_counts is None or
                       tlc_action_counts.get(disjunct.tlc_action_name, 1) == 1))
        return DisjunctCoverage(
            dist, tot, unique_hdr and not disjunct.is_nested_in_conjunction)
    fb = [
        r for r in coverage
        if r.action_name == disjunct.tlc_action_name and r.sub_span is None
    ]
    if fb:
        dist, tot = _sum_coverage(fb)
        unique_fb = (len(fb) == 1 and
                     (tlc_action_counts is None or
                      tlc_action_counts.get(disjunct.tlc_action_name, 1) == 1))
        return DisjunctCoverage(
            dist, tot, unique_fb and not disjunct.is_nested_in_conjunction)
    return DisjunctCoverage(0, 0, False)
