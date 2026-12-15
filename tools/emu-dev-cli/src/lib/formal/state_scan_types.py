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
"""Pure zero-I/O immutable report dataclasses for `/state-scan` censuses."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from lib.formal.anchor_primitives import (
    AnchorImageRole,
    VALID_IMAGE_ROLES,
    require_int,
    require_nonempty_str,
    require_str,
)
from lib.formal.anchor_types import SymbolAnchor
from lib.formal.state_scan_primitives import (
    SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    ScanDisposition,
    StateCarrierCategory,
    StateScanSeverity,
    VALID_CARRIER_CATEGORIES,
    VALID_SCAN_DISPOSITIONS,
    freeze_radar_counts,
    freeze_str_metadata,
    freeze_str_tuple,
    freeze_typed_tuple,
    normalize_package_paths,
    normalize_severity,
    normalize_strict_posix_path,
    require_optional_sha256,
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
class StateScanAnchorRef:
    """Immutable production anchor reference attached to a census entry."""

    file_path: str
    start_line: int | None = None
    end_line: int | None = None
    symbol_name: str = ""
    formal_symbol: str = ""
    enclosing_start_line: int | None = None
    enclosing_end_line: int | None = None
    image_role: AnchorImageRole = "post"
    expected_file_sha256: str = ""
    expected_span_sha256: str = ""
    expected_snippet: str = ""

    def __post_init__(self) -> None:
        clean_path = normalize_strict_posix_path(self.file_path,
                                                 label="file_path")
        if (not isinstance(self.image_role, str) or
                self.image_role not in VALID_IMAGE_ROLES):
            raise ValueError(
                f"Invalid image_role={self.image_role!r}: expected 'pre' or "
                "'post'.")
        if (self.start_line is None) != (self.end_line is None):
            raise ValueError(
                f"Invalid anchor line span ({self.start_line!r}, "
                f"{self.end_line!r}) on {clean_path!r}: provide both bounds "
                "or neither.")
        start_val: int | None = None
        end_val: int | None = None
        if self.start_line is not None and self.end_line is not None:
            start_val = require_int(self.start_line,
                                    label="start_line",
                                    minimum=1)
            end_val = require_int(self.end_line, label="end_line", minimum=1)
            if end_val < start_val:
                raise ValueError(
                    f"Invalid anchor span [{start_val}, {end_val}] on "
                    f"{clean_path!r}: end_line must be >= start_line.")
        enc_s, enc_e = self.enclosing_start_line, self.enclosing_end_line
        if (enc_s is None) != (enc_e is None):
            raise ValueError(
                f"Invalid enclosing span ({enc_s!r}, {enc_e!r}) on "
                f"{clean_path!r}: provide both bounds or neither.")
        if enc_s is not None and enc_e is not None:
            if start_val is None or end_val is None:
                raise ValueError(
                    f"enclosing span on {clean_path!r} requires start_line "
                    "and end_line.")
            lo = require_int(enc_s, label="enclosing_start_line", minimum=1)
            hi = require_int(enc_e, label="enclosing_end_line", minimum=1)
            if lo > start_val or hi < end_val:
                raise ValueError(
                    f"Invalid enclosing span [{lo}, {hi}] on {clean_path!r}: "
                    f"must contain [{start_val}, {end_val}].")
            object.__setattr__(self, "enclosing_start_line", lo)
            object.__setattr__(self, "enclosing_end_line", hi)
        file_sha = require_optional_sha256(self.expected_file_sha256,
                                           label="expected_file_sha256")
        span_sha = require_optional_sha256(self.expected_span_sha256,
                                           label="expected_span_sha256")
        if span_sha and start_val is None:
            raise ValueError(
                f"expected_span_sha256 on {clean_path!r} requires start_line "
                "and end_line.")
        object.__setattr__(self, "file_path", clean_path)
        object.__setattr__(self, "start_line", start_val)
        object.__setattr__(self, "end_line", end_val)
        object.__setattr__(
            self, "symbol_name",
            require_str(self.symbol_name, label="symbol_name").strip())
        object.__setattr__(
            self, "formal_symbol",
            require_str(self.formal_symbol, label="formal_symbol").strip())
        object.__setattr__(self, "expected_file_sha256", file_sha)
        object.__setattr__(self, "expected_span_sha256", span_sha)
        object.__setattr__(
            self, "expected_snippet",
            require_str(self.expected_snippet,
                        label="expected_snippet").replace("\r\n", "\n"))

    @property
    def identity_key(
        self,) -> tuple[str, AnchorImageRole, int | None, int | None, str]:
        """Returns normalized deduplication key for this anchor reference."""
        return (self.file_path, self.image_role, self.start_line, self.end_line,
                self.symbol_name)

    def format_ref(self) -> str:
        """Formats anchor as `path`, `path:line`, or `path:start-end`."""
        if self.start_line is None or self.end_line is None:
            return self.file_path
        if self.start_line == self.end_line:
            return f"{self.file_path}:{self.start_line}"
        return f"{self.file_path}:{self.start_line}-{self.end_line}"

    def to_symbol_anchor(
        self,
        *,
        fallback_symbol: str | None = None,
        anchor_id: str = "",
    ) -> SymbolAnchor:
        """Converts line-bound ref to `lib.formal.anchors.SymbolAnchor`."""
        if self.start_line is None or self.end_line is None:
            raise ValueError(
                f"Cannot build SymbolAnchor for file-only ref "
                f"{self.file_path!r}: start_line and end_line are required.")
        sym = self.symbol_name
        if not sym:
            if fallback_symbol is None or not fallback_symbol.strip():
                raise ValueError(
                    f"Cannot build SymbolAnchor for {self.format_ref()!r}: "
                    "symbol_name is empty and no fallback_symbol was provided.")
            sym = fallback_symbol.strip()
        return SymbolAnchor(
            file_path=self.file_path,
            symbol_name=sym,
            start_line=self.start_line,
            end_line=self.end_line,
            image_role=self.image_role,
            formal_symbol=self.formal_symbol,
            enclosing_start_line=self.enclosing_start_line,
            enclosing_end_line=self.enclosing_end_line,
            anchor_id=anchor_id,
        )


@dataclass(frozen=True)
class StateScanEntry:
    """Immutable defect or guarded-helper record in a `/state-scan` census."""

    entry_id: str
    package_id: str
    severity: StateScanSeverity
    category: StateCarrierCategory
    state_carrier: str
    disposition: ScanDisposition = "confirmed"
    trigger_event: str = ""
    failure_mode: str = ""
    structural_fix: str = ""
    direct_callers: tuple[str, ...] = ()
    downstream_targets: tuple[str, ...] = ()
    anchors: tuple[StateScanAnchorRef, ...] = ()
    states_before: int = 0
    states_after: int = 0
    guard_note: str = ""

    def __post_init__(self) -> None:
        eid = require_nonempty_str(self.entry_id, label="entry_id").strip()
        pid = require_nonempty_str(self.package_id, label="package_id").strip()
        sev = normalize_severity(self.severity, label="severity")
        if (not isinstance(self.category, str) or
                self.category not in VALID_CARRIER_CATEGORIES):
            raise ValueError(
                f"Invalid category={self.category!r}: expected one of "
                f"{sorted(VALID_CARRIER_CATEGORIES)}.")
        if (not isinstance(self.disposition, str) or
                self.disposition not in VALID_SCAN_DISPOSITIONS):
            raise ValueError(
                f"Invalid disposition={self.disposition!r}: expected one of "
                f"{sorted(VALID_SCAN_DISPOSITIONS)}.")
        carrier = require_nonempty_str(self.state_carrier,
                                       label="state_carrier").strip()
        anchors = freeze_typed_tuple(self.anchors,
                                     StateScanAnchorRef,
                                     label="anchors")
        seen: set[tuple[str, AnchorImageRole, int | None, int | None,
                        str]] = (set())
        for ref in anchors:
            if ref.identity_key in seen:
                raise ValueError(
                    f"Duplicate normalized anchor {ref.format_ref()!r} "
                    f"in entry {eid!r}.")
            seen.add(ref.identity_key)
        object.__setattr__(self, "entry_id", eid)
        object.__setattr__(self, "package_id", pid)
        object.__setattr__(self, "severity", sev)
        object.__setattr__(self, "state_carrier", carrier)
        object.__setattr__(
            self, "trigger_event",
            require_str(self.trigger_event, label="trigger_event").strip())
        object.__setattr__(
            self, "failure_mode",
            require_str(self.failure_mode, label="failure_mode").strip())
        object.__setattr__(
            self, "structural_fix",
            require_str(self.structural_fix, label="structural_fix").strip())
        object.__setattr__(
            self, "direct_callers",
            freeze_str_tuple(self.direct_callers, label="direct_callers"))
        object.__setattr__(
            self, "downstream_targets",
            freeze_str_tuple(self.downstream_targets,
                             label="downstream_targets"))
        object.__setattr__(self, "anchors", anchors)
        object.__setattr__(
            self, "states_before",
            require_int(self.states_before, label="states_before", minimum=0))
        object.__setattr__(
            self, "states_after",
            require_int(self.states_after, label="states_after", minimum=0))
        object.__setattr__(
            self, "guard_note",
            require_str(self.guard_note, label="guard_note").strip())

    @property
    def is_confirmed(self) -> bool:
        """Returns True iff this entry counts toward confirmed totals."""
        return self.disposition == "confirmed"

    @property
    def file_paths(self) -> frozenset[str]:
        """Returns the normalized set of unique anchored file paths."""
        return frozenset(ref.file_path for ref in self.anchors)

    @property
    def state_reduction(self) -> int:
        """Returns `states_before - states_after` (positive means reduced)."""
        return self.states_before - self.states_after


@dataclass(frozen=True)
class StateScanPackageSummary:
    """Immutable per-package / per-subsystem reduction census summary."""

    package_id: str
    display_name: str
    package_paths: tuple[str, ...] = ()
    state_machines_before: int = 0
    state_machines_after: int = 0
    states_before: int = 0
    states_after: int = 0
    p0_count: int = 0
    p1_count: int = 0
    p2_count: int = 0
    excluded_count: int = 0
    deferred_count: int = 0
    owner_summary: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "package_id",
            require_nonempty_str(self.package_id, label="package_id").strip())
        object.__setattr__(
            self, "display_name",
            require_nonempty_str(self.display_name,
                                 label="display_name").strip())
        object.__setattr__(
            self, "package_paths",
            normalize_package_paths(self.package_paths, label="package_paths"))
        for attr in ("state_machines_before", "state_machines_after",
                     "states_before", "states_after", "p0_count", "p1_count",
                     "p2_count", "excluded_count", "deferred_count"):
            object.__setattr__(
                self, attr,
                require_int(getattr(self, attr), label=attr, minimum=0))
        object.__setattr__(
            self, "owner_summary",
            require_str(self.owner_summary, label="owner_summary").strip())

    @property
    def confirmed_count(self) -> int:
        """Returns `p0_count + p1_count + p2_count`."""
        return self.p0_count + self.p1_count + self.p2_count

    @property
    def total_entries(self) -> int:
        """Returns `confirmed_count + excluded_count + deferred_count`."""
        return self.confirmed_count + self.excluded_count + self.deferred_count

    @property
    def reduction_delta(self) -> int:
        """Returns `states_before - states_after`."""
        return self.states_before - self.states_after


@dataclass(frozen=True)
class StateScanTotals:
    """Declared report-level severity and census counts checked for parity."""

    p0_count: int
    p1_count: int
    p2_count: int
    total_confirmed: int
    excluded_count: int | None = None
    deferred_count: int | None = None
    subsystem_count: int | None = None
    states_before: int | None = None
    states_after: int | None = None

    def __post_init__(self) -> None:
        for attr in ("p0_count", "p1_count", "p2_count", "total_confirmed"):
            object.__setattr__(
                self, attr,
                require_int(getattr(self, attr), label=attr, minimum=0))
        for attr in ("excluded_count", "deferred_count", "subsystem_count",
                     "states_before", "states_after"):
            val = getattr(self, attr)
            if val is not None:
                object.__setattr__(self, attr,
                                   require_int(val, label=attr, minimum=0))


@dataclass(frozen=True)
class StateScanReport:
    """Deep-frozen multi-package `/state-scan` reduction census report."""

    __hash__ = None  # type: ignore[assignment]

    title: str
    packages: tuple[StateScanPackageSummary, ...] = ()
    entries: tuple[StateScanEntry, ...] = ()
    schema_version: str = SCHEMA_VERSION
    commit_sha: str = ""
    declared_totals: StateScanTotals | None = None
    radar_counts: Mapping[str, Mapping[str, int]] = field(
        default_factory=lambda: MappingProxyType({}))
    simplification_titles: tuple[str, ...] = ()
    slopchart_url: str = ""
    executive_callout: str = ""
    metadata: Mapping[str,
                      str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "title",
            require_nonempty_str(self.title, label="title").strip())
        ver = require_nonempty_str(self.schema_version,
                                   label="schema_version").strip()
        if ver not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(
                f"Unsupported schema_version={ver!r}: expected one of "
                f"{sorted(SUPPORTED_SCHEMA_VERSIONS)}.")
        object.__setattr__(self, "schema_version", ver)
        object.__setattr__(
            self, "packages",
            freeze_typed_tuple(self.packages,
                               StateScanPackageSummary,
                               label="packages"))
        object.__setattr__(
            self, "entries",
            freeze_typed_tuple(self.entries, StateScanEntry, label="entries"))
        object.__setattr__(
            self, "commit_sha",
            require_str(self.commit_sha, label="commit_sha").strip())
        if (self.declared_totals is not None and
                not isinstance(self.declared_totals, StateScanTotals)):
            raise ValueError(
                f"Invalid declared_totals: expected StateScanTotals or None, "
                f"got {type(self.declared_totals).__name__}.")
        object.__setattr__(self, "radar_counts",
                           freeze_radar_counts(self.radar_counts))
        object.__setattr__(
            self, "simplification_titles",
            freeze_str_tuple(self.simplification_titles,
                             label="simplification_titles"))
        object.__setattr__(
            self, "slopchart_url",
            require_str(self.slopchart_url, label="slopchart_url").strip())
        object.__setattr__(
            self, "executive_callout",
            require_str(self.executive_callout,
                        label="executive_callout").strip())
        object.__setattr__(self, "metadata",
                           freeze_str_metadata(self.metadata, label="metadata"))

    def compute_confirmed_totals(self) -> dict[str, int]:
        """Returns actual confirmed defect totals `P0`/`P1`/`P2`/`total`."""
        counts = {"P0": 0, "P1": 0, "P2": 0}
        for entry in self.entries:
            if entry.is_confirmed:
                counts[entry.severity] += 1
        counts["total"] = counts["P0"] + counts["P1"] + counts["P2"]
        return counts


__all__ = [
    "StateScanAnchorRef",
    "StateScanEntry",
    "StateScanPackageSummary",
    "StateScanReport",
    "StateScanTotals",
]
