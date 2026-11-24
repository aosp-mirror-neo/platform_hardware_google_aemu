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
"""Pure zero-I/O immutable validation violation and result containers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from types import MappingProxyType
from typing import Any, Final

from lib.formal.anchor_primitives import (
    FormalGateError,
    require_bool,
    require_int,
    require_nonempty_str,
    require_str,
)
from lib.formal.state_scan_primitives import (
    ReportSourceFormat,
    VALID_SOURCE_FORMATS,
    VALID_VIOLATION_SEVERITIES,
    ViolationSeverity,
    freeze_str_tuple,
    freeze_typed_tuple,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.receipt_schema",
    "lib.formal.receipt_store",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class StateScanViolation:
    """Actionable failure or warning emitted during `/state-scan` validation."""

    __hash__ = None  # type: ignore[assignment]

    code: str
    message: str
    remediation: str
    severity: ViolationSeverity = "error"
    file_path: str = ""
    package_id: str = ""
    entry_id: str = ""
    line: int | None = None
    details: Mapping[str,
                     Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "code",
            require_nonempty_str(self.code, label="code").strip())
        object.__setattr__(
            self, "message",
            require_nonempty_str(self.message, label="message").strip())
        object.__setattr__(
            self, "remediation",
            require_nonempty_str(self.remediation, label="remediation").strip())
        if (not isinstance(self.severity, str) or
                self.severity not in VALID_VIOLATION_SEVERITIES):
            raise ValueError(
                f"Invalid violation severity={self.severity!r}: expected "
                "'error' or 'warning'.")
        object.__setattr__(
            self, "file_path",
            require_str(self.file_path, label="file_path").strip())
        object.__setattr__(
            self, "package_id",
            require_str(self.package_id, label="package_id").strip())
        object.__setattr__(self, "entry_id",
                           require_str(self.entry_id, label="entry_id").strip())
        if self.line is not None:
            object.__setattr__(self, "line",
                               require_int(self.line, label="line", minimum=1))
        if not isinstance(self.details, Mapping):
            raise ValueError(f"Invalid details: expected mapping, got "
                             f"{type(self.details).__name__}.")
        object.__setattr__(self, "details",
                           MappingProxyType(dict(self.details)))

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable dictionary representation."""
        out: dict[str, Any] = {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "remediation": self.remediation,
        }
        if self.file_path:
            out["file_path"] = self.file_path
        if self.package_id:
            out["package_id"] = self.package_id
        if self.entry_id:
            out["entry_id"] = self.entry_id
        if self.line is not None:
            out["line"] = self.line
        if self.details:
            out["details"] = dict(self.details)
        return out


@dataclass(frozen=True)
class StateScanValidationResult:
    """Deep-frozen outcome returned by `/state-scan` verification helpers."""

    __hash__ = None  # type: ignore[assignment]

    passed: bool
    violations: tuple[StateScanViolation, ...] = ()
    checked_packages: tuple[str, ...] = ()
    checked_entries: tuple[str, ...] = ()
    checked_files: tuple[str, ...] = ()
    verified_anchors: int = 0
    confirmed_totals: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({
            "P0": 0,
            "P1": 0,
            "P2": 0,
            "total": 0,
        }))
    source_format: ReportSourceFormat = "report"

    def __post_init__(self) -> None:
        ok = require_bool(self.passed, label="passed")
        frozen_v = freeze_typed_tuple(self.violations,
                                      StateScanViolation,
                                      label="violations")
        err_count = sum(1 for v in frozen_v if v.severity == "error")
        if ok and err_count > 0:
            raise ValueError(
                f"Inconsistent StateScanValidationResult: passed=True with "
                f"{err_count} error violation(s).")
        if not ok and err_count == 0:
            raise ValueError(
                "Inconsistent StateScanValidationResult: passed=False requires "
                "at least one error-severity StateScanViolation.")
        if (not isinstance(self.source_format, str) or
                self.source_format not in VALID_SOURCE_FORMATS):
            raise ValueError(
                f"Invalid source_format={self.source_format!r}: expected one "
                f"of {sorted(VALID_SOURCE_FORMATS)}.")
        if not isinstance(self.confirmed_totals, Mapping):
            raise ValueError(f"Invalid confirmed_totals: expected mapping, got "
                             f"{type(self.confirmed_totals).__name__}.")
        bad_keys = [
            k for k in self.confirmed_totals
            if not isinstance(k, str) or k not in ("P0", "P1", "P2", "total")
        ]
        if bad_keys:
            raise ValueError(f"Unexpected confirmed_totals keys: "
                             f"{sorted(bad_keys, key=repr)}.")
        totals: dict[str, int] = {}
        for key in ("P0", "P1", "P2", "total"):
            totals[key] = require_int(self.confirmed_totals.get(key, 0),
                                      label=f"confirmed_totals[{key!r}]",
                                      minimum=0)
        object.__setattr__(self, "passed", ok)
        object.__setattr__(self, "violations", frozen_v)
        object.__setattr__(
            self, "checked_packages",
            freeze_str_tuple(self.checked_packages, label="checked_packages"))
        object.__setattr__(
            self, "checked_entries",
            freeze_str_tuple(self.checked_entries, label="checked_entries"))
        object.__setattr__(
            self, "checked_files",
            tuple(
                sorted(
                    set(
                        freeze_str_tuple(self.checked_files,
                                         label="checked_files")))))
        object.__setattr__(
            self, "verified_anchors",
            require_int(self.verified_anchors,
                        label="verified_anchors",
                        minimum=0))
        object.__setattr__(self, "confirmed_totals", MappingProxyType(totals))

    @property
    def errors(self) -> tuple[StateScanViolation, ...]:
        """Returns only error-severity violations."""
        return tuple(v for v in self.violations if v.severity == "error")

    @property
    def warnings(self) -> tuple[StateScanViolation, ...]:
        """Returns only warning-severity violations."""
        return tuple(v for v in self.violations if v.severity == "warning")

    def raise_for_violations(self) -> None:
        """Raises `FormalGateError` summarizing all error violations."""
        if self.passed:
            return
        errs = self.errors
        summary = "; ".join(f"{v.code}: {v.message}" for v in errs)
        fixes = tuple(dict.fromkeys(v.remediation for v in errs))
        raise FormalGateError(
            f"State-scan validation failed with {len(errs)} error(s): "
            f"{summary}",
            error_code="STATE_SCAN_VALIDATION_FAILED",
            remediation=" ".join(fixes),
            details={
                "source_format": self.source_format,
                "error_count": len(errs),
                "warning_count": len(self.warnings),
                "violation_codes": [v.code for v in errs],
            },
        )

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable summary of the validation result."""
        return {
            "passed": self.passed,
            "source_format": self.source_format,
            "verified_anchors": self.verified_anchors,
            "checked_packages": list(self.checked_packages),
            "checked_entries": list(self.checked_entries),
            "checked_files": list(self.checked_files),
            "confirmed_totals": dict(self.confirmed_totals),
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "violations": [v.to_dict() for v in self.violations],
        }

    def to_json(self, *, indent: int = 2) -> str:
        """Serializes this validation result as deterministic UTF-8 JSON."""
        indent_val = require_int(indent, label="indent", minimum=0)
        return json.dumps(
            self.to_dict(),
            indent=indent_val if indent_val > 0 else None,
            ensure_ascii=False,
            allow_nan=False,
        )


__all__ = [
    "StateScanValidationResult",
    "StateScanViolation",
]
