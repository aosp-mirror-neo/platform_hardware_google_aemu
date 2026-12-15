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
"""Pure zero-I/O `last_verified_formal_receipt` and validation result types."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from lib.formal.anchor_primitives import (
    FormalGateError,
    normalize_relative_path,
    require_bool,
    require_int,
    require_nonempty_str,
    require_str,
)
from lib.formal.coverage_map_types import AnchorCheckResult
from lib.formal.receipt_primitives import (
    VerifiedMode,
    deep_freeze_json_value,
    normalize_git_oid,
    normalize_sha256_hex,
    normalize_verified_mode,
)
from lib.formal.receipt_provenance_types import (
    B2CarryForwardDecision,
    ImmutableOriginBaseline,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


@dataclass(frozen=True)
class LastVerifiedFormalReceiptRecord:
    """Top-level `last_verified_formal_receipt` history record per CL."""

    receipt_mode: VerifiedMode
    origin_baseline: ImmutableOriginBaseline
    origin_receipt_sha256: str
    latest_carried_commit_sha: str
    formal_scratch_dir: str = ""
    recorded_at: str = ""
    carry_hop_count: int = 0

    def __post_init__(self) -> None:
        mode = normalize_verified_mode(self.receipt_mode, label="receipt_mode")
        if mode == "advisory_unverified":
            raise ValueError("last_verified_formal_receipt cannot store "
                             "'advisory_unverified' receipts.")
        if not isinstance(self.origin_baseline, ImmutableOriginBaseline):
            raise ValueError("Invalid origin_baseline: expected "
                             "ImmutableOriginBaseline.")
        digest = normalize_sha256_hex(self.origin_receipt_sha256,
                                      label="origin_receipt_sha256")
        latest = normalize_git_oid(self.latest_carried_commit_sha,
                                   label="latest_carried_commit_sha")
        scratch = require_str(self.formal_scratch_dir,
                              label="formal_scratch_dir").strip()
        recorded = require_str(self.recorded_at, label="recorded_at").strip()
        hops = require_int(self.carry_hop_count,
                           label="carry_hop_count",
                           minimum=0)
        if hops == 0 and latest != self.origin_baseline.origin_commit_sha:
            raise ValueError(
                "carry_hop_count=0 requires latest_carried_commit_sha == "
                "origin_baseline.origin_commit_sha.")
        object.__setattr__(self, "receipt_mode", mode)
        object.__setattr__(self, "origin_receipt_sha256", digest)
        object.__setattr__(self, "latest_carried_commit_sha", latest)
        object.__setattr__(self, "formal_scratch_dir", scratch)
        object.__setattr__(self, "recorded_at", recorded)
        object.__setattr__(self, "carry_hop_count", hops)

    def with_carried_commit(
        self,
        candidate_sha: str,
        *,
        recorded_at: str | None = None,
        formal_scratch_dir: str | None = None,
    ) -> LastVerifiedFormalReceiptRecord:
        """Advances `latest_carried_commit_sha` preserving `origin_baseline`."""
        next_sha = normalize_git_oid(candidate_sha, label="candidate_sha")
        return LastVerifiedFormalReceiptRecord(
            receipt_mode=self.receipt_mode,
            origin_baseline=self.origin_baseline,
            origin_receipt_sha256=self.origin_receipt_sha256,
            latest_carried_commit_sha=next_sha,
            formal_scratch_dir=(self.formal_scratch_dir if formal_scratch_dir
                                is None else formal_scratch_dir),
            recorded_at=(self.recorded_at
                         if recorded_at is None else recorded_at),
            carry_hop_count=self.carry_hop_count + 1,
        )


@dataclass(frozen=True)
class ReceiptValidationIssue:
    """Structured diagnostic failure raised by `ReceiptSoundnessValidator`."""

    __hash__ = None  # type: ignore[assignment]

    code: str
    message: str
    remediation: str
    file_path: str = ""
    details: Mapping[str,
                     Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        code = require_nonempty_str(self.code, label="code").strip()
        msg = require_nonempty_str(self.message, label="message").strip()
        fix = require_nonempty_str(self.remediation,
                                   label="remediation").strip()
        fp = (normalize_relative_path(self.file_path, label="file_path")
              if self.file_path else "")
        if not isinstance(self.details, Mapping):
            raise ValueError("Invalid details: expected mapping.")
        frozen_details = deep_freeze_json_value(self.details, label="details")
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "message", msg)
        object.__setattr__(self, "remediation", fix)
        object.__setattr__(self, "file_path", fp)
        object.__setattr__(self, "details", frozen_details)


@dataclass(frozen=True)
class ReceiptValidationResult:
    """Deep-frozen outcome returned by `ReceiptSoundnessValidator`."""

    __hash__ = None  # type: ignore[assignment]

    valid: bool
    verified_mode: VerifiedMode
    enforce_allowed: bool
    issues: tuple[ReceiptValidationIssue, ...] = ()
    anchor_result: AnchorCheckResult | None = None
    b2_decision: B2CarryForwardDecision | None = None
    requires_stage2_scope_audit: bool = False
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        ok = require_bool(self.valid, label="valid")
        mode = normalize_verified_mode(self.verified_mode,
                                       label="verified_mode")
        enf = require_bool(self.enforce_allowed, label="enforce_allowed")
        frozen_issues = tuple(self.issues)
        for idx, issue in enumerate(frozen_issues):
            if not isinstance(issue, ReceiptValidationIssue):
                raise ValueError(
                    f"Invalid issues[{idx}]: expected ReceiptValidationIssue.")
        if enf and frozen_issues:
            raise ValueError(
                "Inconsistent ReceiptValidationResult: enforce_allowed=True "
                f"with {len(frozen_issues)} issue(s).")
        if enf and not ok:
            raise ValueError(
                "Inconsistent ReceiptValidationResult: enforce_allowed=True "
                "requires valid=True.")
        if (self.anchor_result is not None and
                not isinstance(self.anchor_result, AnchorCheckResult)):
            raise ValueError(
                "Invalid anchor_result: expected AnchorCheckResult or None.")
        if (self.b2_decision is not None and
                not isinstance(self.b2_decision, B2CarryForwardDecision)):
            raise ValueError(
                "Invalid b2_decision: expected B2CarryForwardDecision or None.")
        req_s2 = require_bool(self.requires_stage2_scope_audit,
                              label="requires_stage2_scope_audit")
        digest = ("" if self.receipt_sha256 == "" else normalize_sha256_hex(
            self.receipt_sha256, label="receipt_sha256"))
        object.__setattr__(self, "valid", ok)
        object.__setattr__(self, "verified_mode", mode)
        object.__setattr__(self, "enforce_allowed", enf)
        object.__setattr__(self, "issues", frozen_issues)
        object.__setattr__(self, "requires_stage2_scope_audit", req_s2)
        object.__setattr__(self, "receipt_sha256", digest)

    def raise_for_issues(self) -> None:
        """Raises `FormalGateError` when `not self.valid`."""
        if self.valid:
            return
        summary = "; ".join(f"{i.code}: {i.message}" for i in self.issues)
        fixes = tuple(dict.fromkeys(i.remediation for i in self.issues))
        raise FormalGateError(
            f"Formal proof receipt validation failed: {summary or 'invalid'}",
            error_code="RECEIPT_VALIDATION_FAILED",
            remediation=" ".join(fixes) or "Re-run formal verification.",
            details={
                "issue_codes": [i.code for i in self.issues],
                "issue_count": len(self.issues),
                "verified_mode": self.verified_mode,
            },
        )


__all__ = [
    "LastVerifiedFormalReceiptRecord",
    "ReceiptValidationIssue",
    "ReceiptValidationResult",
]
