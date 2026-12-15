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
"""Pure zero-I/O fail-closed parser for `_BvCertEnvCheck.lean` stdout."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_bv_cert import is_heartbeat_exhaustion_text
from lib.formal.lean_runner_args import check_sequence_not_scalar
from lib.formal.lean_runner_types import (
    BV_CERT_FAIL_TAG,
    BV_CERT_INCONCLUSIVE_TAG,
    BV_CERT_OK_TAG,
    BV_CERT_SUMMARY_TAG,
    BvCertAxiomOutcome,
    BvCertCheckResult,
    BvCertStatus,
    LeanInvocationRecord,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_SUMMARY_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{BV_CERT_SUMMARY_TAG}\|checked=(\d+)\|verified=(\d+)\|"
    r"inconclusive=(\d+)\|failed=(\d+)$")
_OK_LINE_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{BV_CERT_OK_TAG}\|([^|\r\n]+)\|used=(\d+)$")
_INCONC_LINE_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{BV_CERT_INCONCLUSIVE_TAG}\|([^|\r\n]+)\|([^|\r\n]+)\|([^\r\n]*)$")
_FAIL_LINE_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{BV_CERT_FAIL_TAG}\|([^|\r\n]+)\|([^|\r\n]+)\|([^\r\n]*)$")
_STATUS_RANK: Final[dict[BvCertStatus, int]] = {
    BvCertStatus.NOT_REQUIRED: 0,
    BvCertStatus.VERIFIED: 1,
    BvCertStatus.INCONCLUSIVE_BOUNDARY: 2,
    BvCertStatus.FAILED: 3,
}


def _record_outcome(
    outcomes_by_name: dict[str, BvCertAxiomOutcome],
    item: BvCertAxiomOutcome,
) -> None:
    prev = outcomes_by_name.get(item.axiom_name)
    if prev is None or _STATUS_RANK[item.status] >= _STATUS_RANK[prev.status]:
        outcomes_by_name[item.axiom_name] = item


def _normalize_expected(expected_axioms: Sequence[str]) -> tuple[str, ...]:
    check_sequence_not_scalar(expected_axioms, field_name="expected_axioms")
    seen: set[str] = set()
    ordered: list[str] = []
    for idx, raw in enumerate(expected_axioms):
        name = str(raw).strip()
        if not name:
            raise FormalGateError(
                f"expected_axioms[{idx}] must be a non-empty axiom name.",
                remediation="Pass validated `bv_decide` axiom names only.",
                details={
                    "field": "expected_axioms",
                    "index": idx
                })
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    if not ordered:
        raise FormalGateError(
            "expected_axioms must contain at least one axiom name.",
            remediation="Invoke `parse_bv_cert_output` only when certifying "
            "one or more `bv_decide` axioms.",
            details={"field": "expected_axioms"})
    return tuple(ordered)


def parse_bv_cert_output(
    stdout: str,
    stderr: str,
    *,
    expected_axioms: Sequence[str],
    returncode: int,
    timed_out: bool,
    invocation: LeanInvocationRecord | None = None,
    source_script: str = "",
) -> BvCertCheckResult:
    """Parses `_BvCertEnvCheck.lean` output monotonically and fails closed."""
    expected = _normalize_expected(expected_axioms)
    expected_set = set(expected)
    by_name: dict[str, BvCertAxiomOutcome] = {}
    marker_counts: dict[str, int] = {}
    extra_failures: list[BvCertAxiomOutcome] = []
    stray_lines: list[str] = []
    summary_seen: tuple[int, int, int, int] | None = None
    dup_summary = False

    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        if (m := _OK_LINE_RE.match(line)) is not None:
            ax, used = m.group(1).strip(), int(m.group(2))
            marker_counts[ax] = marker_counts.get(ax, 0) + 1
            _record_outcome(
                by_name,
                BvCertAxiomOutcome(ax, BvCertStatus.VERIFIED, "verified", used,
                                   False))
        elif (m := _INCONC_LINE_RE.match(line)) is not None:
            ax, kind, msg = m.group(1).strip(), m.group(2), m.group(3)
            marker_counts[ax] = marker_counts.get(ax, 0) + 1
            detail = f"{kind}: {msg}".strip(": ")
            _record_outcome(
                by_name,
                BvCertAxiomOutcome(ax, BvCertStatus.INCONCLUSIVE_BOUNDARY,
                                   detail, 0, True))
        elif (m := _FAIL_LINE_RE.match(line)) is not None:
            ax, kind, msg = m.group(1).strip(), m.group(2), m.group(3)
            out = BvCertAxiomOutcome(ax, BvCertStatus.FAILED,
                                     f"{kind}: {msg}".strip(": "), 0, False)
            if ax in expected_set:
                marker_counts[ax] = marker_counts.get(ax, 0) + 1
                _record_outcome(by_name, out)
            else:
                extra_failures.append(out)
        elif (m := _SUMMARY_RE.match(line)) is not None:
            dup_summary = summary_seen is not None
            summary_seen = (int(m.group(1)), int(m.group(2)), int(m.group(3)),
                            int(m.group(4)))
        else:
            stray_lines.append(line)

    diag_text = "\n".join((*stray_lines, stderr))
    exhausted = (not timed_out) and is_heartbeat_exhaustion_text(diag_text)
    unterminated_exhaustion = (
        exhausted and (summary_seen is None) and (returncode != 0))
    outcomes: list[BvCertAxiomOutcome] = []
    inconc: list[str] = []
    failed: list[str] = []

    for ax in expected:
        item = by_name.get(ax)
        if item is None:
            if unterminated_exhaustion:
                item = BvCertAxiomOutcome(
                    ax, BvCertStatus.INCONCLUSIVE_BOUNDARY,
                    "kernel heartbeat/recursion limit exhausted", 0, True)
            else:
                why = "timed out" if timed_out else (
                    f"missing outcome line (rc={returncode})")
                item = BvCertAxiomOutcome(ax, BvCertStatus.FAILED, why, 0,
                                          False)
        elif marker_counts.get(ax, 0) > 1:
            detail = (f"duplicate outcome marker count={marker_counts[ax]} "
                      f"({item.detail})")
            item = BvCertAxiomOutcome(ax, BvCertStatus.FAILED, detail, 0, False)
        outcomes.append(item)
        if item.status == BvCertStatus.INCONCLUSIVE_BOUNDARY:
            inconc.append(ax)
        elif item.status == BvCertStatus.FAILED:
            failed.append(ax)

    for extra in extra_failures:
        outcomes.append(extra)
        failed.append(extra.axiom_name)
    for ax in sorted(set(by_name) - expected_set):
        unlisted = by_name[ax]
        outcomes.append(
            BvCertAxiomOutcome(
                ax, BvCertStatus.FAILED,
                f"unexpected outcome line ({unlisted.status.value})", 0, False))
        failed.append(ax)

    if stray_lines and not unterminated_exhaustion:
        failed.append("__unexpected_stdout__")
        outcomes.append(
            BvCertAxiomOutcome("__unexpected_stdout__", BvCertStatus.FAILED,
                               f"unparsed output: {stray_lines[0][:120]}", 0,
                               False))
    has_zero_fail_summary = summary_seen is not None and summary_seen[3] == 0
    if stderr.strip() and not unterminated_exhaustion and (
            returncode == 0 or has_zero_fail_summary):
        first_err = stderr.strip().splitlines()[0][:120]
        failed.append("__unexpected_stderr__")
        outcomes.append(
            BvCertAxiomOutcome("__unexpected_stderr__", BvCertStatus.FAILED,
                               f"stderr diagnostic: {first_err}", 0, False))

    if summary_seen is not None:
        st, so, si, sf = summary_seen
        act_o = sum(1 for ax in expected
                    if (o := by_name.get(ax)) is not None and
                    o.status == BvCertStatus.VERIFIED)
        act_i = sum(1 for ax in expected
                    if (o := by_name.get(ax)) is not None and
                    o.status == BvCertStatus.INCONCLUSIVE_BOUNDARY)
        act_f = (sum(1 for ax in expected if (o := by_name.get(ax)) is not None
                     and o.status == BvCertStatus.FAILED) + len(extra_failures))
        if (dup_summary or st != so + si + sf or so != act_o or si != act_i or
                sf != act_f):
            failed.append("__summary_mismatch__")
            outcomes.append(
                BvCertAxiomOutcome("__summary_mismatch__", BvCertStatus.FAILED,
                                   f"summary counts mismatch: {summary_seen}",
                                   0, False))
    elif not unterminated_exhaustion and not failed:
        failed.append("__missing_summary__")
        outcomes.append(
            BvCertAxiomOutcome("__missing_summary__", BvCertStatus.FAILED,
                               "missing BV_CERT_SUMMARY trailer line", 0,
                               False))

    if returncode != 0 and not unterminated_exhaustion and (
            not failed or has_zero_fail_summary):
        failed.append("__nonzero_exit__")
        outcomes.append(
            BvCertAxiomOutcome("__nonzero_exit__", BvCertStatus.FAILED,
                               f"lean exited with code {returncode}", 0, False))

    if timed_out or failed:
        status = BvCertStatus.FAILED
    elif inconc or unterminated_exhaustion:
        status = BvCertStatus.INCONCLUSIVE_BOUNDARY
    else:
        status = BvCertStatus.VERIFIED

    return BvCertCheckResult(
        status=status,
        checked_axioms=expected,
        outcomes=tuple(outcomes),
        inconclusive_axioms=tuple(dict.fromkeys(inconc)),
        failed_axioms=tuple(dict.fromkeys(failed)),
        invocation=invocation,
        source_script=source_script,
    )
