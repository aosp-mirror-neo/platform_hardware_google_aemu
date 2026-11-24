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
"""Pure zero-I/O immutable coverage map, violation, and check-result types."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from lib.formal.anchor_primitives import (
    AnchorImageRole,
    DispositionKind,
    FormalGateError,
    PROOF_MODE_PRECEDENCE,
    ProofMode,
    VALID_DISPOSITION_KINDS,
    VALID_IMAGE_ROLES,
    normalize_path_map,
    normalize_relative_path,
    require_bool,
    require_int,
    require_nonempty_str,
    require_str,
)
from lib.formal.anchor_types import (
    ApprovedHunkExemption,
    StatefulHunkSpan,
    SymbolAnchor,
)

__PURE_ZERO_IO__: Final[bool] = True


def _freeze_typed_tuple(items: object, expected_type: type[Any],
                        label: str) -> tuple[Any, ...]:
    frozen = tuple(items)  # type: ignore[arg-type]
    for idx, elem in enumerate(frozen):
        if not isinstance(elem, expected_type):
            raise ValueError(
                f"Invalid {label}[{idx}]={elem!r}: expected "
                f"{expected_type.__name__}, got {type(elem).__name__}.")
    return frozen


@dataclass(frozen=True)
class FileCoverageDisposition:
    """Deep-frozen per-file disposition inside `ReceiptCoverageMap`."""

    file_path: str
    disposition_kind: DispositionKind
    proof_mode: ProofMode
    old_path: str | None = None
    is_file_deletion: bool = False
    stateful_hunks: tuple[StatefulHunkSpan, ...] = ()
    anchors: tuple[SymbolAnchor, ...] = ()
    exemptions: tuple[ApprovedHunkExemption, ...] = ()
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    boundary_reason: str = ""

    def __post_init__(self) -> None:
        clean_file = normalize_relative_path(self.file_path, label="file_path")
        clean_old = (normalize_relative_path(self.old_path, label="old_path")
                     if self.old_path is not None else None)
        if self.disposition_kind not in VALID_DISPOSITION_KINDS:
            raise ValueError(
                f"Invalid disposition_kind={self.disposition_kind!r}: expected "
                f"one of {sorted(VALID_DISPOSITION_KINDS)}.")
        if self.proof_mode not in PROOF_MODE_PRECEDENCE:
            raise ValueError(
                f"Invalid proof_mode={self.proof_mode!r}: expected one of "
                f"{sorted(PROOF_MODE_PRECEDENCE)}.")
        is_del = require_bool(self.is_file_deletion, label="is_file_deletion")
        is_reset = require_bool(self.is_constant_state_reset,
                                label="is_constant_state_reset")
        restricted = require_bool(self.has_domain_restriction,
                                  label="has_domain_restriction")
        hunks = _freeze_typed_tuple(self.stateful_hunks, StatefulHunkSpan,
                                    "stateful_hunks")
        anchors = _freeze_typed_tuple(self.anchors, SymbolAnchor, "anchors")
        exemptions = _freeze_typed_tuple(self.exemptions, ApprovedHunkExemption,
                                         "exemptions")
        reason = require_str(self.boundary_reason,
                             label="boundary_reason").strip()
        object.__setattr__(self, "file_path", clean_file)
        object.__setattr__(self, "old_path", clean_old)
        object.__setattr__(self, "is_file_deletion", is_del)
        object.__setattr__(self, "stateful_hunks", hunks)
        object.__setattr__(self, "anchors", anchors)
        object.__setattr__(self, "exemptions", exemptions)
        object.__setattr__(self, "is_constant_state_reset", is_reset)
        object.__setattr__(self, "has_domain_restriction", restricted)
        object.__setattr__(self, "boundary_reason", reason)

    @property
    def requires_stage2_scope_audit(self) -> bool:
        """Returns True if reset or domain restriction needs Stage-2 audit."""
        return self.is_constant_state_reset or self.has_domain_restriction

    @property
    def pre_anchors(self) -> tuple[SymbolAnchor, ...]:
        """Returns anchors targeting `<commit>~1:<old_path>`."""
        return tuple(a for a in self.anchors if a.image_role == "pre")

    @property
    def post_anchors(self) -> tuple[SymbolAnchor, ...]:
        """Returns anchors targeting `<commit>:<new_path>`."""
        return tuple(a for a in self.anchors if a.image_role == "post")


@dataclass(frozen=True)
class ReceiptCoverageMap:
    """Deep-frozen map of `stateful_file_path -> FileCoverageDisposition`."""

    dispositions: Mapping[str, FileCoverageDisposition] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        normalized = normalize_path_map(self.dispositions,
                                        label="ReceiptCoverageMap")
        frozen: dict[str, FileCoverageDisposition] = {}
        for norm_key in sorted(normalized):
            disp = normalized[norm_key]
            if not isinstance(disp, FileCoverageDisposition):
                raise ValueError(
                    f"Invalid disposition for {norm_key!r}: expected "
                    f"FileCoverageDisposition, got {type(disp).__name__}.")
            if norm_key != disp.file_path:
                raise ValueError(
                    f"ReceiptCoverageMap key {norm_key!r} does not match "
                    f"disposition file_path {disp.file_path!r}.")
            frozen[norm_key] = disp
        object.__setattr__(self, "dispositions", MappingProxyType(frozen))

    def __hash__(self) -> int:
        return hash(tuple(sorted(self.dispositions.items())))

    def __len__(self) -> int:
        return len(self.dispositions)

    def __contains__(self, file_path: object) -> bool:
        if not isinstance(file_path, str):
            return False
        try:
            norm = normalize_relative_path(file_path, label="file_path")
        except ValueError:
            return False
        return norm in self.dispositions

    def __iter__(self) -> Iterator[str]:
        return iter(self.dispositions)

    def get(self, file_path: str) -> FileCoverageDisposition | None:
        """Returns the `FileCoverageDisposition` for normalized `file_path`."""
        if not isinstance(file_path, str):
            return None
        try:
            norm = normalize_relative_path(file_path, label="file_path")
        except ValueError:
            return None
        return self.dispositions.get(norm)

    @property
    def files(self) -> tuple[str, ...]:
        """Returns sorted tuple of covered repository-relative file paths."""
        return tuple(sorted(self.dispositions.keys()))

    @property
    def requires_stage2_scope_audit(self) -> bool:
        """Returns True if any disposition requires Stage-2 scope auditing."""
        return any(
            d.requires_stage2_scope_audit for d in self.dispositions.values())

    def aggregate_mode(self) -> ProofMode:
        """Computes strict lattice-meet `ProofMode` across all dispositions."""
        if not self.dispositions:
            return "stateless_fast_skip"
        modes = [d.proof_mode for d in self.dispositions.values()]
        return max(modes, key=lambda m: PROOF_MODE_PRECEDENCE[m])


@dataclass(frozen=True)
class AnchorViolation:
    """Actionable failure record emitted by `StateAnchorChecker`."""

    __hash__ = None  # type: ignore[assignment]

    code: str
    file_path: str
    message: str
    remediation: str
    hunk_index: int | None = None
    image_role: AnchorImageRole | None = None
    symbol_name: str = ""
    details: Mapping[str,
                     Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        code = require_nonempty_str(self.code, label="code")
        path = normalize_relative_path(self.file_path, label="file_path")
        msg = require_nonempty_str(self.message, label="message")
        fix = require_nonempty_str(self.remediation, label="remediation")
        sym = require_str(self.symbol_name, label="symbol_name")
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "file_path", path)
        object.__setattr__(self, "message", msg)
        object.__setattr__(self, "remediation", fix)
        if self.hunk_index is not None:
            idx = require_int(self.hunk_index, label="hunk_index", minimum=0)
            object.__setattr__(self, "hunk_index", idx)
        if (self.image_role is not None and
                self.image_role not in VALID_IMAGE_ROLES):
            raise ValueError(
                f"Invalid violation image_role={self.image_role!r}: expected "
                "'pre' or 'post'.")
        object.__setattr__(self, "symbol_name", sym)
        object.__setattr__(self, "details",
                           MappingProxyType(dict(self.details)))


@dataclass(frozen=True)
class AnchorCheckResult:
    """Deep-frozen outcome returned by `StateAnchorChecker`."""

    __hash__ = None  # type: ignore[assignment]

    passed: bool
    violations: tuple[AnchorViolation, ...] = ()
    covered_hunks: Mapping[tuple[str, int], str] = field(
        default_factory=lambda: MappingProxyType({}))
    checked_files: tuple[str, ...] = ()
    aggregate_mode: ProofMode = "stateless_fast_skip"

    def __post_init__(self) -> None:
        frozen_v = _freeze_typed_tuple(self.violations, AnchorViolation,
                                       "violations")
        ok = require_bool(self.passed, label="passed")
        if ok and frozen_v:
            raise ValueError(
                f"Inconsistent AnchorCheckResult: passed=True with "
                f"{len(frozen_v)} violation(s).")
        if not ok and not frozen_v:
            raise ValueError(
                "Inconsistent AnchorCheckResult: passed=False requires at "
                "least one AnchorViolation.")
        if self.aggregate_mode not in PROOF_MODE_PRECEDENCE:
            raise ValueError(f"Invalid aggregate_mode={self.aggregate_mode!r}.")
        norm_checked = tuple(
            sorted({
                normalize_relative_path(fp, label="checked_files")
                for fp in self.checked_files
            }))
        object.__setattr__(self, "passed", ok)
        object.__setattr__(self, "violations", frozen_v)
        object.__setattr__(self, "covered_hunks",
                           MappingProxyType(dict(self.covered_hunks)))
        object.__setattr__(self, "checked_files", norm_checked)

    def raise_for_violations(self) -> None:
        """Raises `FormalGateError` summarizing all violations when failing."""
        if self.passed:
            return
        lines = []
        for v in self.violations:
            tag = "" if v.hunk_index is None else f" hunk #{v.hunk_index}"
            lines.append(f"{v.code} ({v.file_path}{tag}): {v.message}")
        fixes = tuple(dict.fromkeys(v.remediation for v in self.violations))
        raise FormalGateError(
            f"State anchor verification failed with {len(self.violations)} "
            f"violation(s): {'; '.join(lines)}",
            error_code="ANCHOR_VERIFICATION_FAILED",
            remediation=" ".join(fixes),
            details={
                "checked_files": list(self.checked_files),
                "violation_codes": [v.code for v in self.violations],
                "violation_count": len(self.violations),
            },
        )


__all__ = [
    "AnchorCheckResult",
    "AnchorViolation",
    "FileCoverageDisposition",
    "ReceiptCoverageMap",
]
