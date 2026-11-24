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
"""Pure zero-I/O enums, scalar validators, and leaf DTOs for `red_green`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import math
import re
from types import MappingProxyType
from typing import Any, Final, TypeVar

from core.errors import (FormalGateError, redact_sensitive_text,
                         sanitize_details)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

SCHEMA_VERSION: Final[int] = 1
DEFAULT_RED_GREEN_TIMEOUT_SEC: Final[float] = 300.0
DEFAULT_EXCERPT_MAX_CHARS: Final[int] = 2000
COMMIT_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}\Z")
EMPTY_METADATA: Final[Mapping[str, str]] = MappingProxyType({})
_SURROGATE_RE: Final[re.Pattern[str]] = re.compile(r"[\ud800-\udfff]")
_FLAG_VIOLATION_KEYS: Final[frozenset[str]] = frozenset(
    {"flag", "token_index", "reason", "remediation"})
_EnumT = TypeVar("_EnumT", bound=Enum)


class RedGreenPhase(str, Enum):
    """TDD verification step being checked."""

    RED = "red"
    GREEN = "green"


class RedGreenStatus(str, Enum):
    """Closed verdict status enum for anti-flake RED/GREEN checks."""

    RED_CONFIRMED = "red_confirmed"
    GREEN_CONFIRMED = "green_confirmed"
    INFRA_CRASH = "infra_crash"
    COLLECTION_ERROR = "collection_error"
    FLAKE_FLAG_REJECTED = "flake_flag_rejected"
    TIMEOUT = "timeout"
    UNEXPECTED_PASS = "unexpected_pass"
    UNEXPECTED_FAIL = "unexpected_fail"


class RunnerKind(str, Enum):
    """Recognized test runner categories for argv and exit-code semantics."""

    BAZEL = "bazel"
    PYTEST = "pytest"
    UNITTEST = "unittest"
    VITEST = "vitest"
    JEST = "jest"
    CARGO = "cargo"
    GO_TEST = "go_test"
    GTEST = "gtest"
    GRADLE = "gradle"
    MAVEN = "maven"
    SHELL = "shell"
    GENERIC = "generic"


class FailureKind(str, Enum):
    """Fine-grained failure classification emitted by output inspection."""

    PASSED = "passed"
    ASSERTION_FAILURE = "assertion_failure"
    COLLECTION_ERROR = "collection_error"
    IMPORT_ERROR = "import_error"
    SYNTAX_ERROR = "syntax_error"
    BUILD_ERROR = "build_error"
    MISSING_TARGET = "missing_target"
    NO_TESTS_FOUND = "no_tests_found"
    TIMEOUT = "timeout"
    INFRA_CRASH = "infra_crash"
    UNKNOWN_FAILURE = "unknown_failure"


COLLECTION_FAILURE_KINDS: Final[frozenset[FailureKind]] = frozenset({
    FailureKind.COLLECTION_ERROR, FailureKind.IMPORT_ERROR,
    FailureKind.SYNTAX_ERROR, FailureKind.MISSING_TARGET,
    FailureKind.NO_TESTS_FOUND
})


def gate_error(message: str, remediation: str,
               **details: Any) -> FormalGateError:
    """Constructs a `FormalGateError` with actionable remediation text."""
    return FormalGateError(message,
                           remediation=remediation,
                           details=details or None)


def ensure_utf8_scalar(text: str, field_name: str) -> str:
    """Rejects lone UTF-16 surrogates so `encode('utf-8')` cannot fail."""
    try:
        text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise gate_error(
            f"Invalid {field_name}: contains lone UTF-16 surrogate code point.",
            f"Remove unpaired surrogate characters from {field_name}.",
            field=field_name) from exc
    return text


def sanitize_output_text(text: str) -> str:
    """Replaces raw NUL bytes and lone surrogates in untrusted runner output."""
    return _SURROGATE_RE.sub("\ufffd", text).replace("\x00", "\\x00")


def validate_str_strict(value: object,
                        field_name: str,
                        *,
                        allow_empty: bool = True) -> str:
    """Validates a UTF-8 scalar `str` free of NUL bytes and lone surrogates."""
    if not isinstance(value, str):
        raise gate_error(f"Invalid {field_name}: expected str.",
                         f"Provide a plain UTF-8 string for {field_name}.",
                         field=field_name)
    if "\x00" in value:
        raise gate_error(f"Invalid {field_name}: NUL byte is disallowed.",
                         f"Remove NUL bytes from {field_name}.",
                         field=field_name)
    ensure_utf8_scalar(value, field_name)
    if not allow_empty and not value.strip():
        raise gate_error(f"Invalid {field_name}: cannot be empty or blank.",
                         f"Provide a non-empty string for {field_name}.",
                         field=field_name)
    return value


def coerce_enum(value: object, enum_cls: type[_EnumT],
                field_name: str) -> _EnumT:
    """Validates an enum instance or string value without cross-enum coercion."""
    if isinstance(value, enum_cls):
        return value
    # Guard before `isinstance(value, str)` because `(str, Enum)` subclasses are
    # `str` instances and must never silently coerce across enum types.
    if isinstance(value, str) and not isinstance(value, Enum):
        try:
            return enum_cls(value)
        except ValueError:
            pass
    valid = ", ".join(m.value for m in enum_cls)
    raise gate_error(
        f"Invalid {field_name}: {value!r} (expected one of: {valid}).",
        f"Supply a valid {enum_cls.__name__} value ({valid}).",
        field=field_name,
        value=repr(value))


def validate_commit_sha(commit_sha: object) -> str | None:
    """Validates an optional exact lowercase 40-hex Git commit SHA-1."""
    if commit_sha is None:
        return None
    if not isinstance(commit_sha, str) or not COMMIT_SHA_RE.match(commit_sha):
        raise gate_error(
            f"Invalid commit_sha {commit_sha!r}: must be exactly 40 lowercase "
            "hexadecimal characters.",
            "Provide a full 40-char lowercase SHA from `git rev-parse HEAD`.",
            commit_sha=repr(commit_sha))
    return commit_sha


def _to_finite_float(value: object, field_name: str, *,
                     positive_only: bool) -> float:
    req = "> 0" if positive_only else ">= 0"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise gate_error(
            f"Invalid {field_name} {value!r}: must be finite and {req}.",
            f"Pass a finite number {req} for {field_name}.",
            field=field_name)
    try:
        num = float(value)
    except OverflowError as exc:
        raise gate_error(f"Invalid {field_name}: value overflows IEEE float.",
                         f"Pass a finite number {req} for {field_name}.",
                         field=field_name) from exc
    if not math.isfinite(num) or (num <= 0.0 if positive_only else num < 0.0):
        raise gate_error(
            f"Invalid {field_name} {value!r}: must be finite and {req}.",
            f"Pass a finite number {req} for {field_name}.",
            field=field_name)
    return num


def validate_timeout_sec(timeout_sec: object) -> float:
    """Validates that `timeout_sec` is a finite, positive, non-bool number."""
    return _to_finite_float(timeout_sec, "timeout_sec", positive_only=True)


def validate_duration_sec(value: object) -> float:
    """Validates a non-negative, finite, non-bool duration in seconds."""
    return _to_finite_float(value, "duration_sec", positive_only=False)


def validate_max_excerpt_chars(max_chars: object) -> int:
    """Validates that `max_chars` is a non-negative non-bool integer."""
    if isinstance(max_chars,
                  bool) or not isinstance(max_chars, int) or max_chars < 0:
        raise gate_error(
            f"Invalid max_excerpt_chars {max_chars!r}: must be an int >= 0.",
            "Pass a non-negative integer for max_excerpt_chars.",
            max_excerpt_chars=repr(max_chars))
    return max_chars


def validate_int_strict(value: object, field_name: str) -> int:
    """Validates an integer strictly, rejecting `bool`."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise gate_error(f"Invalid {field_name} {value!r}: expected int.",
                         f"Provide an integer value for {field_name}.",
                         field=field_name)
    return value


def validate_bool_strict(value: object, field_name: str) -> bool:
    """Validates a strict `bool` value."""
    if not isinstance(value, bool):
        raise gate_error(f"Invalid {field_name} {value!r}: expected bool.",
                         f"Provide a boolean value for {field_name}.",
                         field=field_name)
    return value


def validate_str_seq(value: object, field_name: str) -> tuple[str, ...]:
    """Normalizes a list/tuple/set of valid UTF-8 strings to `tuple[str, ...]`."""
    if isinstance(value,
                  (str, bytes,
                   bytearray)) or not isinstance(value,
                                                 (list, tuple, set, frozenset)):
        raise gate_error(
            f"Invalid {field_name}: expected a list or tuple of strings.",
            f"Provide a sequence of strings for {field_name}.",
            field=field_name)
    return tuple(
        validate_str_strict(item, f"{field_name} item") for item in value)


def freeze_metadata(raw: object) -> Mapping[str, str]:
    """Deep-freezes a string-to-string mapping into `MappingProxyType`."""
    if not isinstance(raw, Mapping):
        raise gate_error("Invalid metadata: expected a string mapping.",
                         "Pass a dict mapping str keys to str values.")
    validated = {
        validate_str_strict(key, "metadata key"):
            validate_str_strict(val, "metadata value")
        for key, val in raw.items()
    }
    redacted = sanitize_details(validated)
    return MappingProxyType({k: redacted[k] for k in sorted(redacted)})


def make_bounded_excerpt(text: str,
                         *,
                         max_chars: int = DEFAULT_EXCERPT_MAX_CHARS) -> str:
    """Sanitizes NUL/surrogates, redacts secrets, and bounds to `max_chars`."""
    if not isinstance(text, str):
        raise gate_error(
            f"Expected str for excerpt text, got {type(text).__name__}.",
            "Pass decoded UTF-8 string output.")
    limit = validate_max_excerpt_chars(max_chars)
    if limit == 0:
        return ""
    cleaned = redact_sensitive_text(sanitize_output_text(text)).strip()
    if len(cleaned) <= limit:
        return cleaned
    # Compute probe width from `len(cleaned)` (>= `omitted`) so the emitted
    # marker is guaranteed <= `probe`, mathematically keeping len(result) <= limit.
    probe = f"\n... [truncated {len(cleaned)} chars] ...\n"
    if limit <= len(probe) + 8:
        return cleaned[:limit]
    budget = limit - len(probe)
    head = budget // 3
    tail = budget - head
    omitted = len(cleaned) - (head + tail)
    marker = f"\n... [truncated {omitted} chars] ...\n"
    return f"{cleaned[:head]}{marker}{cleaned[-tail:] if tail else ''}"


@dataclass(frozen=True)
class FlagViolation:
    """Immutable record describing one rejected flake-masking/cache flag."""

    flag: str
    token_index: int
    reason: str
    remediation: str

    def __post_init__(self) -> None:
        flag = validate_str_strict(self.flag, "flag", allow_empty=False)
        idx = validate_int_strict(self.token_index, "token_index")
        if idx < 0:
            raise gate_error(f"FlagViolation.token_index must be >= 0 ({idx}).",
                             "Use the 0-based argv token index.")
        reason = validate_str_strict(self.reason, "reason")
        fix = validate_str_strict(self.remediation, "remediation")
        object.__setattr__(self, "flag", redact_sensitive_text(flag))
        object.__setattr__(self, "reason", redact_sensitive_text(reason))
        object.__setattr__(self, "remediation", redact_sensitive_text(fix))

    def to_dict(self) -> dict[str, Any]:
        return {
            "flag": self.flag,
            "reason": self.reason,
            "remediation": self.remediation,
            "token_index": self.token_index,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> FlagViolation:
        if not isinstance(payload, Mapping):
            raise gate_error("FlagViolation payload must be a JSON object.",
                             "Supply a dict representing FlagViolation.")
        unknown = sorted(set(payload.keys()) - _FLAG_VIOLATION_KEYS, key=str)
        if unknown:
            raise gate_error(
                f"Unknown FlagViolation field(s): {unknown!r}.",
                "Remove unrecognized keys from violation payload.")
        for req in ("flag", "token_index", "reason", "remediation"):
            if req not in payload:
                raise gate_error(
                    f"Missing required FlagViolation field {req!r}.",
                    "Include flag, token_index, reason, remediation.")
        return cls(flag=payload["flag"],
                   token_index=payload["token_index"],
                   reason=payload["reason"],
                   remediation=payload["remediation"])


@dataclass(frozen=True)
class PreparedCommand:
    """Deep-frozen outcome of validating and normalizing a test argv."""

    original_argv: tuple[str, ...]
    effective_argv: tuple[str, ...]
    runner_kind: RunnerKind
    injected_flags: tuple[str, ...] = ()
    test_args_index: int | None = None
    violations: tuple[FlagViolation, ...] = ()

    def __post_init__(self) -> None:
        orig = validate_str_seq(self.original_argv, "original_argv")
        eff = validate_str_seq(self.effective_argv, "effective_argv")
        inj = validate_str_seq(self.injected_flags, "injected_flags")
        if self.test_args_index is not None:
            idx = validate_int_strict(self.test_args_index, "test_args_index")
            if idx < 0:
                raise gate_error(
                    f"test_args_index must be >= 0, got {idx}.",
                    "Provide None or a valid token index for '--'.")
        if isinstance(
                self.violations,
            (str, bytes, bytearray)) or not (isinstance(self.violations,
                                                        (list, tuple))):
            raise gate_error(
                "violations must be a list/tuple of FlagViolation.",
                "Provide FlagViolation instances.")
        v_tup = tuple(self.violations)
        if any(not isinstance(v, FlagViolation) for v in v_tup):
            raise gate_error("violations entries must be FlagViolation.",
                             "Provide FlagViolation instances.")
        object.__setattr__(self, "original_argv", orig)
        object.__setattr__(self, "effective_argv", eff)
        object.__setattr__(
            self, "runner_kind",
            coerce_enum(self.runner_kind, RunnerKind, "runner_kind"))
        object.__setattr__(self, "injected_flags", inj)
        object.__setattr__(self, "violations", v_tup)

    @property
    def is_clean(self) -> bool:
        """Returns True when zero flake-masking flag violations exist."""
        return not self.violations


@dataclass(frozen=True)
class FailureClassification:
    """Deep-frozen output classification produced by `classify_test_failure`."""

    kind: FailureKind
    is_valid_red: bool
    returncode: int
    timed_out: bool
    runner_kind: RunnerKind
    matched_rule: str
    evidence_lines: tuple[str, ...] = ()
    summary: str = ""

    def __post_init__(self) -> None:
        rule = validate_str_strict(self.matched_rule, "matched_rule")
        summary = validate_str_strict(self.summary, "summary")
        ev = tuple(
            redact_sensitive_text(ln)
            for ln in validate_str_seq(self.evidence_lines, "evidence_lines"))
        object.__setattr__(self, "kind",
                           coerce_enum(self.kind, FailureKind, "kind"))
        object.__setattr__(
            self, "is_valid_red",
            validate_bool_strict(self.is_valid_red, "is_valid_red"))
        object.__setattr__(self, "returncode",
                           validate_int_strict(self.returncode, "returncode"))
        object.__setattr__(self, "timed_out",
                           validate_bool_strict(self.timed_out, "timed_out"))
        object.__setattr__(
            self, "runner_kind",
            coerce_enum(self.runner_kind, RunnerKind, "runner_kind"))
        object.__setattr__(self, "evidence_lines", ev)
        object.__setattr__(self, "matched_rule", rule)
        object.__setattr__(self, "summary", redact_sensitive_text(summary))

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_lines": list(self.evidence_lines),
            "is_valid_red": self.is_valid_red,
            "kind": self.kind.value,
            "matched_rule": self.matched_rule,
            "returncode": self.returncode,
            "runner_kind": self.runner_kind.value,
            "summary": self.summary,
            "timed_out": self.timed_out,
        }
