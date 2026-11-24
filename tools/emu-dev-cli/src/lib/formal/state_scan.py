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
"""Pure zero-I/O facade for `/state-scan` reduction census validation."""

from __future__ import annotations

from typing import Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.state_scan_component import parse_component_cell
from lib.formal.state_scan_diagram import validate_state_diagram_block
from lib.formal.state_scan_json import (
    anchor_from_dict,
    anchor_to_dict,
    entry_from_dict,
    entry_to_dict,
    package_summary_from_dict,
    package_summary_to_dict,
    parse_state_scan_json,
    report_from_dict,
    report_to_dict,
    serialize_state_scan_json,
    totals_from_dict,
    totals_to_dict,
)
from lib.formal.state_scan_markdown import (
    ParsedMarkdownReport,
    parse_state_scan_markdown,
)
from lib.formal.state_scan_md_render import render_state_scan_markdown
from lib.formal.state_scan_md_table import split_markdown_table_row
from lib.formal.state_scan_primitives import (
    CONTRACT_MIN_SUBSYSTEMS,
    DEFAULT_MAX_SUBSYSTEMS,
    DEFAULT_MIN_SUBSYSTEMS,
    ReportSourceFormat,
    SCHEMA_VERSION,
    SEVERITY_LABELS,
    SLOPCHART_URL_RE,
    SUPPORTED_SCHEMA_VERSIONS,
    ScanDisposition,
    StateCarrierCategory,
    StateScanSeverity,
    VALID_CARRIER_CATEGORIES,
    VALID_SCAN_DISPOSITIONS,
    VALID_SEVERITIES,
    VALID_SOURCE_FORMATS,
    VALID_VIOLATION_SEVERITIES,
    ViolationSeverity,
    compute_span_sha256,
    compute_text_sha256,
    normalize_severity,
    normalize_strict_posix_path,
    require_optional_sha256,
)
from lib.formal.state_scan_radar import (
    RadarAxis,
    RadarBetaChart,
    parse_radar_beta,
)
from lib.formal.state_scan_results import (
    StateScanValidationResult,
    StateScanViolation,
)
from lib.formal.state_scan_types import (
    StateScanAnchorRef,
    StateScanEntry,
    StateScanPackageSummary,
    StateScanReport,
    StateScanTotals,
)
from lib.formal.state_scan_validator import (
    StateScanValidator,
    validate_state_scan_json,
    validate_state_scan_markdown,
    validate_state_scan_report,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)

__all__ = [
    "CONTRACT_MIN_SUBSYSTEMS",
    "DEFAULT_MAX_SUBSYSTEMS",
    "DEFAULT_MIN_SUBSYSTEMS",
    "FormalGateError",
    "ParsedMarkdownReport",
    "RadarAxis",
    "RadarBetaChart",
    "ReportSourceFormat",
    "SCHEMA_VERSION",
    "SEVERITY_LABELS",
    "SLOPCHART_URL_RE",
    "SUPPORTED_SCHEMA_VERSIONS",
    "ScanDisposition",
    "StateCarrierCategory",
    "StateScanAnchorRef",
    "StateScanEntry",
    "StateScanPackageSummary",
    "StateScanReport",
    "StateScanSeverity",
    "StateScanTotals",
    "StateScanValidationResult",
    "StateScanValidator",
    "StateScanViolation",
    "VALID_CARRIER_CATEGORIES",
    "VALID_SCAN_DISPOSITIONS",
    "VALID_SEVERITIES",
    "VALID_SOURCE_FORMATS",
    "VALID_VIOLATION_SEVERITIES",
    "ViolationSeverity",
    "anchor_from_dict",
    "anchor_to_dict",
    "compute_span_sha256",
    "compute_text_sha256",
    "entry_from_dict",
    "entry_to_dict",
    "normalize_severity",
    "normalize_strict_posix_path",
    "package_summary_from_dict",
    "package_summary_to_dict",
    "parse_component_cell",
    "parse_radar_beta",
    "parse_state_scan_json",
    "parse_state_scan_markdown",
    "render_state_scan_markdown",
    "report_from_dict",
    "report_to_dict",
    "require_optional_sha256",
    "serialize_state_scan_json",
    "split_markdown_table_row",
    "totals_from_dict",
    "totals_to_dict",
    "validate_state_diagram_block",
    "validate_state_scan_json",
    "validate_state_scan_markdown",
    "validate_state_scan_report",
]
