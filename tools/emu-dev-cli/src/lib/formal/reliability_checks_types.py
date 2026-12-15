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
"""Pure zero-I/O types, role constants, and validation for reliability checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

MAX_RELIABILITY_CHECK_CATALOG: Final[int] = 40
ROLE_COMMIT_BUG: Final[str] = "commit-and-bug-auditor"
ROLE_CONCURRENCY: Final[str] = "concurrency-and-safety-auditor"
ROLE_CONSTANTS: Final[str] = "constants-auditor"
ROLE_CONTROL_FLOW: Final[str] = "control-flow-auditor"
ROLE_DUPLICATION: Final[str] = "duplication-and-reuse-auditor"
ROLE_ERROR_STATUS: Final[str] = "error-messages-and-statusor-auditor"
ROLE_MODULARITY: Final[str] = "modularity-auditor"
ROLE_UNICODE: Final[str] = "unicode-and-platform-auditor"

VALID_TARGET_SPECIALISTS: Final[frozenset[str]] = frozenset({
    ROLE_COMMIT_BUG,
    ROLE_CONCURRENCY,
    ROLE_CONSTANTS,
    ROLE_CONTROL_FLOW,
    ROLE_DUPLICATION,
    ROLE_ERROR_STATUS,
    ROLE_MODULARITY,
    ROLE_UNICODE,
})
VALID_MATCH_TARGETS: Final[frozenset[str]] = frozenset({"diff", "commit_msg"})


def _coerce_str_sequence(
    raw: object,
    check_id: str,
    field_name: str,
) -> tuple[str, ...]:
    if (isinstance(raw, (str, bytes, bytearray, memoryview, Mapping))
            or not isinstance(raw, Sequence)):
        raise TypeError(
            f"{check_id}: {field_name} must be a sequence of str, "
            f"got {type(raw).__name__}.")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise TypeError(
                f"{check_id}: {field_name} elements must be str, "
                f"got {type(item).__name__}.")
        out.append(item)
    return tuple(out)


def _coerce_conjunctions(
    raw: object,
    check_id: str,
) -> tuple[tuple[str, ...], ...]:
    if (isinstance(raw, (str, bytes, bytearray, memoryview, Mapping))
            or not isinstance(raw, Sequence)):
        raise TypeError(
            f"{check_id}: conjunctions must be a sequence of sequences, "
            f"got {type(raw).__name__}.")
    groups: list[tuple[str, ...]] = []
    for idx, group in enumerate(raw):
        coerced = _coerce_str_sequence(group, check_id, f"conjunctions[{idx}]")
        if not coerced:
            raise ValueError(
                f"{check_id}: conjunctions[{idx}] must be non-empty.")
        groups.append(coerced)
    return tuple(groups)


@dataclass(frozen=True)
class ReliabilityCheckSpec:
    """One deterministic diff-triggered prompt check for a review specialist.

    Verified citations (`b/...`, `go/...`, repo doc path) live in
    `incident_ref`; non-link descriptive labels live in `topic_tag` so prompts
    never instruct reviewers to cite unverified `go/` links.
    """

    check_id: str
    target_specialist: str
    patterns: tuple[str, ...]
    question: str
    incident_ref: str = ""
    topic_tag: str = ""
    conjunctions: tuple[tuple[str, ...], ...] = ()
    file_extensions: tuple[str, ...] = ()
    category: str = "reliability"
    match_target: str = "diff"

    def __post_init__(self) -> None:
        if not isinstance(self.check_id, str) or not self.check_id.strip():
            raise ValueError(
                f"check_id must be a non-empty string, got {self.check_id!r}.")
        if self.target_specialist not in VALID_TARGET_SPECIALISTS:
            valid_roles = ", ".join(sorted(VALID_TARGET_SPECIALISTS))
            raise ValueError(
                f"Unknown target_specialist {self.target_specialist!r}; "
                f"expected one of: {valid_roles}.")
        if not isinstance(self.question, str) or not self.question.strip():
            raise ValueError(
                f"{self.check_id}: question must be a non-empty string, "
                f"got {self.question!r}.")
        if not isinstance(self.category, str) or not self.category.strip():
            raise ValueError(
                f"{self.check_id}: category must be a non-empty string, "
                f"got {self.category!r}.")
        if not isinstance(self.incident_ref, str):
            raise TypeError(
                f"{self.check_id}: incident_ref must be str, "
                f"got {type(self.incident_ref).__name__}.")
        if not isinstance(self.topic_tag, str):
            raise TypeError(
                f"{self.check_id}: topic_tag must be str, "
                f"got {type(self.topic_tag).__name__}.")
        patterns = _coerce_str_sequence(
            self.patterns, self.check_id, "patterns")
        conjunctions = _coerce_conjunctions(self.conjunctions, self.check_id)
        exts = _coerce_str_sequence(
            self.file_extensions, self.check_id, "file_extensions")
        if not (patterns or conjunctions):
            raise ValueError(
                f"{self.check_id}: patterns or conjunctions must be non-empty.")
        if not (self.incident_ref.strip() or self.topic_tag.strip()):
            raise ValueError(
                f"{self.check_id}: incident_ref or topic_tag must be set.")
        if self.topic_tag.strip().lower().startswith(("go/", "b/")):
            raise ValueError(
                f"{self.check_id}: unverified topic_tag must not mimic a "
                f"shortlink ({self.topic_tag!r}).")
        if self.match_target not in VALID_MATCH_TARGETS:
            valid_targets = ", ".join(sorted(VALID_MATCH_TARGETS))
            raise ValueError(
                f"{self.check_id}: invalid match_target "
                f"{self.match_target!r}; expected one of: {valid_targets}.")
        object.__setattr__(self, "patterns", patterns)
        object.__setattr__(self, "conjunctions", conjunctions)
        object.__setattr__(
            self, "file_extensions", tuple(e.lower() for e in exts))

    @property
    def reference_label(self) -> str:
        """Returns verified `incident_ref` when set, else `topic:<tag>`."""
        if self.incident_ref.strip():
            return f"ref `{self.incident_ref}`"
        return f"topic `{self.topic_tag}`"


__all__ = [
    "MAX_RELIABILITY_CHECK_CATALOG",
    "ROLE_COMMIT_BUG",
    "ROLE_CONCURRENCY",
    "ROLE_CONSTANTS",
    "ROLE_CONTROL_FLOW",
    "ROLE_DUPLICATION",
    "ROLE_ERROR_STATUS",
    "ROLE_MODULARITY",
    "ROLE_UNICODE",
    "ReliabilityCheckSpec",
    "VALID_MATCH_TARGETS",
    "VALID_TARGET_SPECIALISTS",
]
