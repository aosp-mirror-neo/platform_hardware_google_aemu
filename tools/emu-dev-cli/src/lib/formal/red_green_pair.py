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
"""Pure zero-I/O deep-frozen `RedGreenPairVerdict` DTO and JSON codec."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from typing import Any, Final

from lib.formal.red_green_types import (
    EMPTY_METADATA,
    RedGreenPhase,
    SCHEMA_VERSION,
    freeze_metadata,
    gate_error,
    validate_bool_strict,
    validate_commit_sha,
    validate_int_strict,
)
from lib.formal.red_green_verdict import (
    RedGreenVerdict,
    decode_json_object,
    reject_unknown_keys,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_PAIR_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {"commit_sha", "green", "metadata", "passed", "red", "schema_version"})


@dataclass(frozen=True)
class RedGreenPairVerdict:
    """Deep-frozen paired verdict tying RED (buggy) and GREEN (fixed) runs."""

    red: RedGreenVerdict
    green: RedGreenVerdict | None
    passed: bool
    commit_sha: str | None = None
    metadata: Mapping[str, str] = field(default_factory=lambda: EMPTY_METADATA)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if (not isinstance(self.red, RedGreenVerdict) or
                self.red.phase is not RedGreenPhase.RED):
            raise gate_error(
                "RedGreenPairVerdict.red must be a phase='red' verdict.",
                "Run verify_red_step first and pass its verdict.")
        if self.green is not None and (
                not isinstance(self.green, RedGreenVerdict) or
                self.green.phase is not RedGreenPhase.GREEN):
            raise gate_error(
                "RedGreenPairVerdict.green must be phase='green' or None.",
                "Run verify_green_step and pass its verdict.")
        passed = validate_bool_strict(self.passed, "passed")
        expected = self.red.passed and (self.green is not None and
                                        self.green.passed)
        if passed != expected:
            raise gate_error(
                f"Inconsistent pair verdict: passed={passed!r}, expected "
                f"{expected!r}.",
                "Use RedGreenPairVerdict.from_verdicts() to build pairs.")
        ver = validate_int_strict(self.schema_version, "schema_version")
        if ver != SCHEMA_VERSION:
            raise gate_error(
                f"Unsupported schema_version {ver}; expected {SCHEMA_VERSION}.",
                f"Regenerate verdict using schema version {SCHEMA_VERSION}.")
        object.__setattr__(self, "commit_sha",
                           validate_commit_sha(self.commit_sha))
        object.__setattr__(self, "metadata", freeze_metadata(self.metadata))
        object.__setattr__(self, "schema_version", ver)

    @classmethod
    def from_verdicts(
            cls,
            red: RedGreenVerdict,
            green: RedGreenVerdict | None = None,
            *,
            commit_sha: str | None = None,
            metadata: Mapping[str, str] | None = None) -> RedGreenPairVerdict:
        """Builds a pair verdict deriving `passed` from `red` and `green`."""
        red_ok = isinstance(red, RedGreenVerdict)
        green_ok = isinstance(green, RedGreenVerdict)
        eff_sha = commit_sha
        if eff_sha is None:
            if green_ok and green.commit_sha:
                eff_sha = green.commit_sha
            elif red_ok:
                eff_sha = red.commit_sha
        is_ok = bool(red_ok and red.passed and green_ok and green.passed)
        return cls(red=red,
                   green=green,
                   passed=is_ok,
                   commit_sha=eff_sha,
                   metadata=EMPTY_METADATA if metadata is None else metadata)

    def to_dict(self) -> dict[str, Any]:
        """Serializes the paired verdict into a deterministic JSON dict."""
        return {
            "commit_sha": self.commit_sha,
            "green": self.green.to_dict() if self.green is not None else None,
            "metadata": dict(self.metadata),
            "passed": self.passed,
            "red": self.red.to_dict(),
            "schema_version": self.schema_version,
        }

    def to_summary_dict(self) -> dict[str, Any]:
        """Returns a compact deterministic JSON summary for both steps."""
        return {
            "commit_sha": self.commit_sha,
            "green": (
                self.green.to_summary_dict() if self.green is not None else None
            ),
            "passed": self.passed,
            "red": self.red.to_summary_dict(),
            "schema_version": self.schema_version,
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Encodes the paired verdict into canonical RFC 8259 UTF-8 JSON."""
        return json.dumps(self.to_dict(),
                          sort_keys=True,
                          ensure_ascii=False,
                          allow_nan=False,
                          indent=indent)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RedGreenPairVerdict:
        """Deserializes and validates a `RedGreenPairVerdict` payload."""
        if not isinstance(payload, Mapping):
            raise gate_error("RedGreenPairVerdict payload must be a mapping.",
                             "Pass a JSON object decoded via json.loads().")
        reject_unknown_keys(payload, _PAIR_ALLOWED_KEYS, "RedGreenPairVerdict")
        if "red" not in payload or "passed" not in payload:
            raise gate_error(
                "Missing required RedGreenPairVerdict fields ('red', 'passed').",
                "Provide a serialized pair verdict with 'red' and 'passed'.")
        red = RedGreenVerdict.from_dict(payload["red"])
        raw_g = payload.get("green")
        green = None if raw_g is None else RedGreenVerdict.from_dict(raw_g)
        return cls(
            red=red,
            green=green,
            passed=payload["passed"],
            commit_sha=payload.get("commit_sha"),
            metadata=payload["metadata"] if "metadata" in payload else {},
            schema_version=payload.get("schema_version", SCHEMA_VERSION))

    @classmethod
    def from_json(cls, raw: str) -> RedGreenPairVerdict:
        """Parses a strict RFC 8259 JSON string into `RedGreenPairVerdict`."""
        return cls.from_dict(decode_json_object(raw, "RedGreenPairVerdict"))
