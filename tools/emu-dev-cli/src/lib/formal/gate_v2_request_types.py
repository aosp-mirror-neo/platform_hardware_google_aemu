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
"""Statically typed request and persistence option DTOs for Gate v2."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from lib.commit_provider_types import CommitFileProvider
from lib.formal.anchor_primitives import UNSET, UnsetType
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.gate_v2_coordinator_primitives import (
    freeze_string_tuple,
    validate_text_no_nul,
)
from lib.formal.gate_v2_coordinator_types import SpecialistFileProposal
from lib.formal.gate_v2_result_types import CommitBoundaryEvidence
from lib.formal.receipt_primitives import (
    normalize_git_oid,
    normalize_optional_git_oid,
)
from lib.formal.receipt_types import AuthoringFileReceipt
from lib.formal.spec_hygiene import FormalSpecHygieneResult
from lib.formal.state_surface_types import StateSurfaceVerdict

__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _validate_optional_path(val: object, *, label: str) -> Path | None:
    if val is None:
        return None
    if not isinstance(val, Path):
        raise ValueError(
            f"Invalid {label}: expected pathlib.Path or None, got "
            f"{type(val).__name__}.")
    return val


@dataclass(frozen=True)
class PersistenceOptions:
    """Cohesive cache/history persistence options for coordinator outputs."""

    swarm_cache_root: Path | None = None
    target_id: str | None = None
    revision_id: str = ""
    change_key: str = ""
    recorded_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "swarm_cache_root",
            _validate_optional_path(self.swarm_cache_root,
                                    label="swarm_cache_root"))
        if self.target_id is not None:
            object.__setattr__(
                self, "target_id",
                validate_text_no_nul(self.target_id,
                                     label="target_id").strip() or None)
        for attr in ("revision_id", "change_key", "recorded_at"):
            object.__setattr__(
                self, attr,
                validate_text_no_nul(getattr(self, attr), label=attr).strip())


@dataclass(frozen=True)
class CoordinateCommitRequest:
    """Typed request DTO shared by `coordinate` and `coordinate_sync`."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    diff_text: str
    commit_file_provider: CommitFileProvider
    parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET
    diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None
    formal_cache_root: Path | None = None
    swarm_cache_root: Path | None = None
    change_key: str = ""
    patch_id: str = ""
    revision_id: str = ""
    target_id: str | None = None
    red_green_verdict: object | None = None
    red_green_verdicts: Sequence[object] = ()
    pre_texts: Mapping[str, str | None] | None = None
    post_texts: Mapping[str, str | None] | None = None
    recorded_at: str = ""
    scratch_dir: Path | None = None
    state_surface_verdict: StateSurfaceVerdict | None = None
    metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "commit_sha",
            normalize_git_oid(self.commit_sha, label="commit_sha"))
        if not isinstance(self.parent_sha, UnsetType):
            object.__setattr__(
                self, "parent_sha",
                normalize_optional_git_oid(self.parent_sha,
                                           label="parent_sha"))
        object.__setattr__(
            self, "formal_cache_root",
            _validate_optional_path(self.formal_cache_root,
                                    label="formal_cache_root"))
        object.__setattr__(
            self, "swarm_cache_root",
            _validate_optional_path(self.swarm_cache_root,
                                    label="swarm_cache_root"))
        object.__setattr__(
            self, "scratch_dir",
            _validate_optional_path(self.scratch_dir, label="scratch_dir"))
        if self.target_id is not None:
            object.__setattr__(
                self, "target_id",
                validate_text_no_nul(self.target_id,
                                     label="target_id").strip() or None)
        for attr in ("change_key", "patch_id", "revision_id", "recorded_at"):
            object.__setattr__(
                self, attr,
                validate_text_no_nul(getattr(self, attr), label=attr).strip())
        if isinstance(self.red_green_verdicts,
                      (str, bytes, bytearray, Mapping)):
            raise ValueError("red_green_verdicts must be a sequence.")
        object.__setattr__(self, "red_green_verdicts",
                           tuple(self.red_green_verdicts))

    def to_persistence_options(self) -> PersistenceOptions:
        """Extracts persistence options for receipt and history storage."""
        return PersistenceOptions(
            swarm_cache_root=self.swarm_cache_root,
            target_id=self.target_id,
            revision_id=self.revision_id,
            change_key=self.change_key,
            recorded_at=self.recorded_at,
        )


@dataclass(frozen=True)
class AggregatePayloadsRequest:
    """Typed request DTO for synchronous CLI `--aggregate-from` composition."""

    __hash__ = None  # type: ignore[assignment]

    commit_sha: str
    parent_sha: str | None
    state_surface_verdict: StateSurfaceVerdict
    authoring_receipts: Sequence[AuthoringFileReceipt | Mapping[str, Any]] = ()
    proposals: Sequence[SpecialistFileProposal | Mapping[str, Any]] = ()
    exemption_payload: object | None = None
    boundary_evidence: CommitBoundaryEvidence | None = None
    spec_hygiene_result: FormalSpecHygieneResult | None = None
    swarm_cache_root: Path | None = None
    change_key: str = ""
    patch_id: str = ""
    revision_id: str = ""
    target_id: str | None = None
    recorded_at: str = ""
    formal_scratch_dir: str = ""
    stateful_deps: Sequence[str] = ()
    metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "commit_sha",
            normalize_git_oid(self.commit_sha, label="commit_sha"))
        object.__setattr__(
            self, "parent_sha",
            normalize_optional_git_oid(self.parent_sha, label="parent_sha"))
        if not isinstance(self.state_surface_verdict, StateSurfaceVerdict):
            raise ValueError(
                "state_surface_verdict must be a StateSurfaceVerdict.")
        object.__setattr__(
            self, "swarm_cache_root",
            _validate_optional_path(self.swarm_cache_root,
                                    label="swarm_cache_root"))
        if self.target_id is not None:
            object.__setattr__(
                self, "target_id",
                validate_text_no_nul(self.target_id,
                                     label="target_id").strip() or None)
        for attr in (
                "change_key",
                "patch_id",
                "revision_id",
                "recorded_at",
                "formal_scratch_dir",
        ):
            object.__setattr__(
                self, attr,
                validate_text_no_nul(getattr(self, attr), label=attr).strip())
        if isinstance(self.authoring_receipts,
                      (str, bytes, bytearray, Mapping)):
            raise ValueError("authoring_receipts must be a sequence.")
        if isinstance(self.proposals, (str, bytes, bytearray, Mapping)):
            raise ValueError("proposals must be a sequence.")
        object.__setattr__(self, "authoring_receipts",
                           tuple(self.authoring_receipts))
        object.__setattr__(self, "proposals", tuple(self.proposals))
        object.__setattr__(
            self, "stateful_deps",
            freeze_string_tuple(self.stateful_deps, label="stateful_deps"))

    def to_persistence_options(self) -> PersistenceOptions:
        """Extracts persistence options for receipt and history storage."""
        return PersistenceOptions(
            swarm_cache_root=self.swarm_cache_root,
            target_id=self.target_id,
            revision_id=self.revision_id,
            change_key=self.change_key,
            recorded_at=self.recorded_at,
        )


__all__ = [
    "AggregatePayloadsRequest",
    "CoordinateCommitRequest",
    "PersistenceOptions",
]
