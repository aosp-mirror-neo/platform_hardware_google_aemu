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
"""Pure zero-I/O receipt metadata DTO and Stage 0/A/B/2 funnel telemetry."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from lib.formal.gate_v2_coordinator_primitives import (
    freeze_string_tuple,
    resolve_expected_review_verdict_filename,
    validate_text_no_nul,
)
from lib.formal.gate_v2_result_types import (
    FileCoordinationRecord,
    FormalCoordinatorConfig,
)
from lib.formal.receipt_primitives import VerifiedMode
from lib.formal.spec_hygiene import FormalSpecHygieneResult
from lib.formal.state_surface_types import StateSurfaceVerdict

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

_B3_BUCKET_BY_KIND: Final[Mapping[str, str]] = MappingProxyType({
    "anchored_proof":
    "b3_proof_verified",
    "approved_ring2_exemption":
    "b3_exemption_approved",
    "degraded_boundary":
    "b3_degraded_boundary",
})
# Buckets whose Stage-2 audited records count toward `stage2_approved`.
_STAGE2_AUDITABLE_BUCKETS: Final[frozenset[str]] = frozenset({
    "b1_promoted",
    "b3_proof_verified",
    "b3_exemption_approved",
})


@dataclass(frozen=True)
class ReceiptBuildMetadata:
    """Optional provenance/tracking metadata attached to a commit receipt."""

    __hash__ = None  # type: ignore[assignment]

    patch_id: str = ""
    change_key: str = ""
    recorded_at: str = ""
    formal_scratch_dir: str = ""
    extra_warnings: tuple[str, ...] = ()
    extra_metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        for attr in (
                "patch_id",
                "change_key",
                "recorded_at",
                "formal_scratch_dir",
        ):
            object.__setattr__(
                self, attr,
                validate_text_no_nul(getattr(self, attr), label=attr).strip())
        object.__setattr__(
            self, "extra_warnings",
            freeze_string_tuple(self.extra_warnings, label="extra_warnings"))
        if (self.extra_metadata is not None
                and not isinstance(self.extra_metadata, Mapping)):
            raise ValueError("extra_metadata must be a mapping or None.")


def _funnel_bucket(rec: FileCoordinationRecord) -> str:
    """Classifies `rec` into exactly one per-file funnel counter."""
    if rec.has_counterexample:
        return "counterexample_blocks"
    if rec.disposition is None:
        return "unverified_files"
    if rec.resolution_path == "B1":
        return "b1_promoted"
    return _B3_BUCKET_BY_KIND[rec.disposition.disposition_kind]


def build_stage_funnel_metrics(
    *,
    verdict: StateSurfaceVerdict,
    file_records: Sequence[FileCoordinationRecord],
    spec_hygiene_result: FormalSpecHygieneResult | None,
    verified_mode: VerifiedMode,
    would_block_under_enforce: bool,
    config: FormalCoordinatorConfig,
) -> Mapping[str, Any]:
    """Builds deterministic Stage 0/A/B/2 funnel counts for telemetry."""
    counts: Counter[str] = Counter()
    for rec in file_records:
        bucket = _funnel_bucket(rec)
        counts[bucket] += 1
        if not rec.stage2_audited or bucket not in _STAGE2_AUDITABLE_BUCKETS:
            continue
        counts["stage2_approved"] += 1
        if bucket == "b1_promoted":
            counts["b1_scope_audited"] += 1
    return MappingProxyType({
        "b1_promoted":
        counts["b1_promoted"],
        "b1_scope_audited":
        counts["b1_scope_audited"],
        "b3_degraded_boundary":
        counts["b3_degraded_boundary"],
        "b3_exemption_approved":
        counts["b3_exemption_approved"],
        "b3_proof_verified":
        counts["b3_proof_verified"],
        "can_mutate_remote":
        config.can_mutate_remote,
        "counterexample_blocks":
        counts["counterexample_blocks"],
        "expected_review_verdict_filename":
        resolve_expected_review_verdict_filename(config.can_mutate_remote),
        "fast_skipped_files":
        len(verdict.fast_skipped_files),
        "non_state_code_files":
        len(verdict.non_state_code_files),
        "spec_hygiene_violations": (0 if spec_hygiene_result is None else len(
            spec_hygiene_result.violations)),
        "stage2_approved":
        counts["stage2_approved"],
        "state_gate_mode":
        config.state_gate_mode,
        "stateful_files":
        len(verdict.stateful_files),
        "total_files":
        len(verdict.file_decisions),
        "unverified_files":
        counts["unverified_files"],
        "verified_mode":
        verified_mode,
        "verifier_self_modified_files":
        len(verdict.verifier_self_modification_files),
        "would_block_under_enforce":
        would_block_under_enforce,
    })


__all__ = [
    "ReceiptBuildMetadata",
    "build_stage_funnel_metrics",
]
