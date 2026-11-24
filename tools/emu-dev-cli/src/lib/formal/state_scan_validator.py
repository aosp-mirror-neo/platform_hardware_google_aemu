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
"""Pure zero-I/O validator orchestrating `/state-scan` census verification."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from lib.commit_provider_types import (
    CommitFileProvider,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import (
    FormalGateError,
    require_bool,
    require_int,
)
from lib.formal.state_scan_anchors import SnapshotTextLoader
from lib.formal.state_scan_entries import tally_and_verify_entries
from lib.formal.state_scan_json import parse_state_scan_json
from lib.formal.state_scan_markdown import parse_state_scan_markdown
from lib.formal.state_scan_parity import (
    MarkdownContractSummary,
    check_declared_totals,
    check_non_markdown_contract,
    check_package_count_parity,
    check_package_headers,
    check_package_paths_uniqueness,
    check_radar_parity,
    collect_markdown_contract_violations,
)
from lib.formal.state_scan_primitives import (
    DEFAULT_MAX_SUBSYSTEMS,
    DEFAULT_MIN_SUBSYSTEMS,
    ReportSourceFormat,
)
from lib.formal.state_scan_results import (
    StateScanValidationResult,
    StateScanViolation,
)
from lib.formal.state_scan_types import StateScanAnchorRef, StateScanReport

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class StateScanValidator:
    """Configurable validator backing `check-state-scan` and direct reports.

    Note: `require_radar_chart` and `require_slopchart` apply uniformly across
    `report`, `json`, and `markdown` inputs. `check_backtick_hygiene` and
    `require_contract_sections` apply specifically to `validate_markdown`.
    """

    min_subsystems: int = DEFAULT_MIN_SUBSYSTEMS
    max_subsystems: int = DEFAULT_MAX_SUBSYSTEMS
    verify_symbol_tokens: bool = True
    require_anchor_text_source: bool = False
    fail_on_unverified_checksum: bool = True
    require_entry_anchors: bool = True
    require_excluded_entry_parity: bool = True
    require_monotonic_reduction: bool = False
    allow_nested_package_paths: bool = False
    reject_duplicate_entry_anchors: bool = False
    check_backtick_hygiene: bool = True
    require_radar_chart: bool = False
    require_contract_sections: bool = False
    require_slopchart: bool = False
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES

    def __post_init__(self) -> None:
        lo = require_int(self.min_subsystems, label="min_subsystems", minimum=0)
        hi = require_int(self.max_subsystems, label="max_subsystems", minimum=1)
        if hi < lo:
            raise ValueError(
                f"max_subsystems ({hi}) must be >= min_subsystems ({lo}).")
        object.__setattr__(self, "min_subsystems", lo)
        object.__setattr__(self, "max_subsystems", hi)
        for attr in ("verify_symbol_tokens", "require_anchor_text_source",
                     "fail_on_unverified_checksum", "require_entry_anchors",
                     "require_excluded_entry_parity",
                     "require_monotonic_reduction",
                     "allow_nested_package_paths",
                     "reject_duplicate_entry_anchors", "check_backtick_hygiene",
                     "require_radar_chart", "require_contract_sections",
                     "require_slopchart"):
            object.__setattr__(self, attr,
                               require_bool(getattr(self, attr), label=attr))
        object.__setattr__(
            self, "max_blob_bytes",
            require_int(self.max_blob_bytes, label="max_blob_bytes", minimum=1))

    def validate_report(
        self,
        report: StateScanReport,
        *,
        file_texts: Mapping[str, str | None] | None = None,
        pre_texts: Mapping[str, str | None] | None = None,
        commit_provider: CommitFileProvider | None = None,
        commit_sha: str | None = None,
        source_format: ReportSourceFormat = "report",
        extra_violations: tuple[StateScanViolation, ...] = (),
        extra_anchors: tuple[StateScanAnchorRef, ...] = (),
    ) -> StateScanValidationResult:
        """Validates `report` structure, arithmetic parity, and live anchors."""
        if not isinstance(report, StateScanReport):
            raise ValueError(
                f"Expected StateScanReport, got {type(report).__name__}.")
        eff_sha = (commit_sha if commit_sha is not None else
                   (report.commit_sha or None))
        loader = SnapshotTextLoader(
            file_texts=file_texts,
            pre_texts=pre_texts,
            commit_provider=commit_provider,
            commit_sha=eff_sha,
            max_blob_bytes=self.max_blob_bytes,
        )
        sym_checker = StateAnchorChecker(verify_symbol_tokens=True,
                                         max_blob_bytes=self.max_blob_bytes)
        bounds_checker = StateAnchorChecker(verify_symbol_tokens=False,
                                            max_blob_bytes=self.max_blob_bytes)
        violations: list[StateScanViolation] = list(extra_violations)
        known_pkgs = check_package_headers(
            report,
            min_subsystems=self.min_subsystems,
            max_subsystems=self.max_subsystems,
            require_monotonic_reduction=self.require_monotonic_reduction,
            violations=violations,
        )
        check_package_paths_uniqueness(
            report,
            allow_nested=self.allow_nested_package_paths,
            violations=violations,
        )
        by_pkg, checked_files, verified = tally_and_verify_entries(
            report,
            known_pkgs=known_pkgs,
            extra_violations=extra_violations,
            extra_anchors=extra_anchors,
            loader=loader,
            verify_symbol_tokens=self.verify_symbol_tokens,
            require_anchor_text_source=self.require_anchor_text_source,
            fail_on_unverified_checksum=self.fail_on_unverified_checksum,
            require_entry_anchors=self.require_entry_anchors,
            reject_duplicate_entry_anchors=self.reject_duplicate_entry_anchors,
            max_blob_bytes=self.max_blob_bytes,
            sym_checker=sym_checker,
            bounds_checker=bounds_checker,
            violations=violations,
        )
        check_package_count_parity(
            report,
            by_pkg,
            require_excluded_entry_parity=self.require_excluded_entry_parity,
            violations=violations,
        )
        totals = report.compute_confirmed_totals()
        check_declared_totals(report, totals, violations)
        has_axis_err = any(
            v.code == "RADAR_AXIS_MISMATCH" for v in extra_violations)
        check_radar_parity(report,
                           known_pkgs,
                           by_pkg,
                           violations,
                           emit_axis_mismatch=not has_axis_err)
        if source_format != "markdown":
            check_non_markdown_contract(
                report,
                require_radar_chart=self.require_radar_chart,
                require_slopchart=self.require_slopchart,
                violations=violations,
            )
        has_err = any(v.severity == "error" for v in violations)
        return StateScanValidationResult(
            passed=not has_err,
            violations=tuple(violations),
            checked_packages=tuple(p.package_id for p in report.packages),
            checked_entries=tuple(e.entry_id for e in report.entries),
            checked_files=tuple(sorted(checked_files)),
            verified_anchors=verified,
            confirmed_totals=totals,
            source_format=source_format,
        )

    def validate_json(
        self,
        raw_json: str,
        *,
        file_texts: Mapping[str, str | None] | None = None,
        pre_texts: Mapping[str, str | None] | None = None,
        commit_provider: CommitFileProvider | None = None,
        commit_sha: str | None = None,
    ) -> StateScanValidationResult:
        """Parses and validates a UTF-8 JSON `/state-scan` report fail-closed."""
        try:
            report = parse_state_scan_json(raw_json)
        except FormalGateError as exc:
            msg = exc.remediation or "Supply a valid state-scan JSON report."
            return StateScanValidationResult(
                passed=False,
                violations=(StateScanViolation(
                    code=exc.error_code,
                    message=exc.message,
                    remediation=msg,
                ),),
                source_format="json",
            )
        return self.validate_report(
            report,
            file_texts=file_texts,
            pre_texts=pre_texts,
            commit_provider=commit_provider,
            commit_sha=commit_sha,
            source_format="json",
        )

    def validate_markdown(
        self,
        markdown_text: str,
        *,
        file_texts: Mapping[str, str | None] | None = None,
        pre_texts: Mapping[str, str | None] | None = None,
        commit_provider: CommitFileProvider | None = None,
        commit_sha: str | None = None,
    ) -> StateScanValidationResult:
        """Parses and validates a `/state-scan` Markdown report fail-closed."""
        if not isinstance(markdown_text, str):
            return StateScanValidationResult(
                passed=False,
                violations=(StateScanViolation(
                    code="INVALID_MARKDOWN_INPUT",
                    message=(f"Markdown report must be str, got "
                             f"{type(markdown_text).__name__}."),
                    remediation="Pass UTF-8 Markdown text as a str.",
                ),),
                source_format="markdown",
            )
        parsed = parse_state_scan_markdown(
            markdown_text, check_backtick_hygiene=self.check_backtick_hygiene)
        rep = parsed.report
        summary = MarkdownContractSummary(
            parsed_violations=parsed.violations,
            radar_axis_labels=(tuple(a.label for a in parsed.radar_chart.axes)
                               if parsed.radar_chart is not None else None),
            radar_start_line=(parsed.radar_chart.start_line
                              if parsed.radar_chart is not None else None),
            findings_subsections=parsed.findings_subsections,
            has_findings_section=parsed.has_findings_section,
            has_simplifications_section=parsed.has_simplifications_section,
            simplification_diagrams=parsed.simplification_diagrams,
            missing_simplification_subsections=(
                parsed.missing_simplification_subsections),
            has_slopchart_link=parsed.has_slopchart_link,
            actual_package_count=len(rep.packages) if rep is not None else 0,
            actual_confirmed_count=(rep.compute_confirmed_totals()["total"]
                                    if rep is not None else 0),
            summary_subsystem_count=parsed.summary_subsystem_count,
            summary_defect_total=parsed.summary_defect_total,
        )
        extra = collect_markdown_contract_violations(
            summary,
            require_radar_chart=self.require_radar_chart,
            require_contract_sections=self.require_contract_sections,
            require_slopchart=self.require_slopchart,
        )
        if rep is None:
            return StateScanValidationResult(
                passed=False,
                violations=tuple(extra),
                source_format="markdown",
            )
        return self.validate_report(
            rep,
            file_texts=file_texts,
            pre_texts=pre_texts,
            commit_provider=commit_provider,
            commit_sha=commit_sha,
            source_format="markdown",
            extra_violations=tuple(extra),
            extra_anchors=parsed.census_anchors,
        )


def validate_state_scan_report(
    report: StateScanReport,
    *,
    file_texts: Mapping[str, str | None] | None = None,
    pre_texts: Mapping[str, str | None] | None = None,
    commit_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    validator: StateScanValidator | None = None,
) -> StateScanValidationResult:
    """Validates a `StateScanReport` with the default or given validator."""
    return (validator or StateScanValidator()).validate_report(
        report,
        file_texts=file_texts,
        pre_texts=pre_texts,
        commit_provider=commit_provider,
        commit_sha=commit_sha,
    )


def validate_state_scan_json(
    raw_json: str,
    *,
    file_texts: Mapping[str, str | None] | None = None,
    pre_texts: Mapping[str, str | None] | None = None,
    commit_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    validator: StateScanValidator | None = None,
) -> StateScanValidationResult:
    """Parses and validates a UTF-8 JSON `/state-scan` report."""
    return (validator or StateScanValidator()).validate_json(
        raw_json,
        file_texts=file_texts,
        pre_texts=pre_texts,
        commit_provider=commit_provider,
        commit_sha=commit_sha,
    )


def validate_state_scan_markdown(
    markdown_text: str,
    *,
    file_texts: Mapping[str, str | None] | None = None,
    pre_texts: Mapping[str, str | None] | None = None,
    commit_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    validator: StateScanValidator | None = None,
) -> StateScanValidationResult:
    """Parses and validates a UTF-8 Markdown `/state-scan` report."""
    return (validator or StateScanValidator()).validate_markdown(
        markdown_text,
        file_texts=file_texts,
        pre_texts=pre_texts,
        commit_provider=commit_provider,
        commit_sha=commit_sha,
    )


__all__ = [
    "StateScanValidator",
    "validate_state_scan_json",
    "validate_state_scan_markdown",
    "validate_state_scan_report",
]
