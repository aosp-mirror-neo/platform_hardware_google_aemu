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
"""Pure zero-I/O deep-frozen `RedGreenVerdict` and strict RFC 8259 codec."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from typing import Any, Final

from core.errors import (FormalGateError, redact_command_args,
                         redact_sensitive_text)
from lib.formal.red_green_types import (
    COLLECTION_FAILURE_KINDS,
    EMPTY_METADATA,
    FailureKind,
    FlagViolation,
    RedGreenPhase,
    RedGreenStatus,
    RunnerKind,
    SCHEMA_VERSION,
    coerce_enum,
    ensure_utf8_scalar,
    freeze_metadata,
    gate_error,
    validate_bool_strict,
    validate_commit_sha,
    validate_duration_sec,
    validate_int_strict,
    validate_str_seq,
    validate_str_strict,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_RED_STATUSES: Final[frozenset[RedGreenStatus]] = frozenset({
    RedGreenStatus.RED_CONFIRMED, RedGreenStatus.UNEXPECTED_PASS,
    RedGreenStatus.COLLECTION_ERROR, RedGreenStatus.FLAKE_FLAG_REJECTED,
    RedGreenStatus.TIMEOUT, RedGreenStatus.INFRA_CRASH
})
_GREEN_STATUSES: Final[frozenset[RedGreenStatus]] = frozenset({
    RedGreenStatus.GREEN_CONFIRMED, RedGreenStatus.UNEXPECTED_FAIL,
    RedGreenStatus.COLLECTION_ERROR, RedGreenStatus.FLAKE_FLAG_REJECTED,
    RedGreenStatus.TIMEOUT, RedGreenStatus.INFRA_CRASH
})
_VERDICT_REQUIRED_KEYS: Final[tuple[str,
                                    ...]] = ("phase", "status", "passed",
                                             "runner_kind", "original_argv",
                                             "effective_argv")
_VERDICT_ALLOWED_KEYS: Final[frozenset[str]] = frozenset({
    "commit_sha", "duration_sec", "effective_argv", "evidence_lines",
    "failure_kind", "injected_flags", "matched_rule", "metadata",
    "original_argv", "passed", "phase", "rejected_flags", "remediation",
    "returncode", "runner_kind", "schema_version", "status", "stderr_excerpt",
    "stdout_excerpt", "summary", "timed_out", "violations"
})


def _expected_passed(phase: RedGreenPhase, status: RedGreenStatus) -> bool:
    return ((phase is RedGreenPhase.RED and
             status is RedGreenStatus.RED_CONFIRMED) or
            (phase is RedGreenPhase.GREEN and
             status is RedGreenStatus.GREEN_CONFIRMED))


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        ensure_utf8_scalar(key, "JSON key")
        if key in obj:
            raise gate_error(f"Duplicate JSON object key {key!r}.",
                             "Ensure serialized JSON contains unique keys.",
                             duplicate_key=key)
        obj[key] = val
    return obj


def _reject_json_constant(token: str) -> Any:
    raise gate_error(f"Disallowed non-standard JSON constant {token!r}.",
                     "Use only RFC 8259 finite JSON numbers.",
                     constant=token)


def decode_json_object(raw: object, label: str) -> Any:
    """Strictly decodes RFC 8259 JSON, rejecting duplicates and NaN/Infinity."""
    if not isinstance(raw, str):
        raise gate_error(f"Expected JSON string for {label}.from_json().",
                         "Pass UTF-8 JSON text.")
    ensure_utf8_scalar(raw, f"{label} JSON")
    try:
        return json.loads(raw,
                          object_pairs_hook=_no_duplicate_keys,
                          parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise FormalGateError(
            f"Invalid JSON for {label}: {exc}",
            remediation="Verify the serialized verdict JSON is well-formed.",
            cause=exc) from exc


def reject_unknown_keys(payload: Mapping[str, Any], allowed: frozenset[str],
                        label: str) -> None:
    """Raises `FormalGateError` if `payload` carries keys outside `allowed`."""
    unknown = sorted(set(payload.keys()) - allowed, key=str)
    if unknown:
        raise gate_error(
            f"Unknown {label} field(s): {unknown!r}.",
            f"Remove unrecognized keys from the {label} JSON payload.")


def _validate_nonempty_argv(raw: object, field_name: str) -> tuple[str, ...]:
    tokens = validate_str_seq(raw, field_name)
    if not tokens or any(tok == "" for tok in tokens) or not tokens[0].strip():
        raise gate_error(
            f"{field_name} must be non-empty with non-empty string tokens.",
            f"Provide a valid command argv sequence for {field_name}.",
            field=field_name)
    return redact_command_args(tokens)


def _validate_status_evidence(status: RedGreenStatus, rc: int | None,
                              timed_out: bool, fk: FailureKind | None,
                              violations: tuple[FlagViolation, ...],
                              rejected: frozenset[str]) -> None:
    has_flags = bool(violations or rejected)
    if status is RedGreenStatus.RED_CONFIRMED:
        if (rc in (None, 0) or timed_out or
                fk is not FailureKind.ASSERTION_FAILURE or has_flags):
            raise gate_error(
                "Inconsistent RED_CONFIRMED verdict evidence.",
                "Require non-zero rc, timed_out=False, assertion_failure, and "
                "no flag violations.")
    elif status in (RedGreenStatus.GREEN_CONFIRMED,
                    RedGreenStatus.UNEXPECTED_PASS):
        if rc != 0 or timed_out or fk is not FailureKind.PASSED or has_flags:
            raise gate_error(
                f"Inconsistent {status.name} verdict evidence.",
                "Require rc=0, timed_out=False, failure_kind='passed', and no "
                "flag violations.")
    elif status is RedGreenStatus.UNEXPECTED_FAIL:
        if (rc in (None, 0) or timed_out or
                fk not in (FailureKind.ASSERTION_FAILURE,
                           FailureKind.UNKNOWN_FAILURE) or has_flags):
            raise gate_error(
                "Inconsistent UNEXPECTED_FAIL verdict evidence.",
                "Require non-zero rc, timed_out=False, and failure_kind in "
                "assertion_failure/unknown_failure.")
    elif status is RedGreenStatus.FLAKE_FLAG_REJECTED:
        if (rc is not None or timed_out or fk is not None or not violations or
                not rejected):
            raise gate_error(
                "Inconsistent FLAKE_FLAG_REJECTED verdict evidence.",
                "Require rc=None, timed_out=False, failure_kind=None, >=1 "
                "violation, and non-empty rejected_flags.")
    elif status is RedGreenStatus.TIMEOUT:
        if not timed_out or fk is not FailureKind.TIMEOUT or has_flags:
            raise gate_error(
                "TIMEOUT verdict requires timed_out=True and timeout kind.",
                "Provide matching timeout evidence without flag violations.")
    elif status is RedGreenStatus.COLLECTION_ERROR:
        if timed_out or fk not in COLLECTION_FAILURE_KINDS or has_flags:
            raise gate_error(
                "COLLECTION_ERROR verdict requires a collection failure_kind.",
                "Provide a collection/missing/no-tests failure_kind.")
    elif status is RedGreenStatus.INFRA_CRASH:
        valid_fk = (FailureKind.INFRA_CRASH, FailureKind.BUILD_ERROR,
                    FailureKind.UNKNOWN_FAILURE)
        if timed_out or fk not in valid_fk or has_flags:
            raise gate_error(
                "INFRA_CRASH verdict requires infra/build/unknown kind.",
                "Provide matching non-timeout infra failure_kind.")


@dataclass(frozen=True)
class RedGreenVerdict:
    """Deep-frozen, JSON-serializable verdict for a RED or GREEN test check."""

    phase: RedGreenPhase
    status: RedGreenStatus
    passed: bool
    runner_kind: RunnerKind
    original_argv: tuple[str, ...]
    effective_argv: tuple[str, ...]
    injected_flags: tuple[str, ...] = ()
    rejected_flags: frozenset[str] = frozenset()
    violations: tuple[FlagViolation, ...] = ()
    returncode: int | None = None
    timed_out: bool = False
    duration_sec: float = 0.0
    failure_kind: FailureKind | None = None
    matched_rule: str = ""
    evidence_lines: tuple[str, ...] = ()
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    commit_sha: str | None = None
    remediation: str = ""
    summary: str = ""
    metadata: Mapping[str, str] = field(default_factory=lambda: EMPTY_METADATA)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        phase = coerce_enum(self.phase, RedGreenPhase, "phase")
        status = coerce_enum(self.status, RedGreenStatus, "status")
        allowed = (_RED_STATUSES
                   if phase is RedGreenPhase.RED else _GREEN_STATUSES)
        if status not in allowed:
            raise gate_error(
                f"Status {status.value!r} is invalid for phase {phase.value!r}.",
                "Use a status allowed for this verdict phase.")
        passed = validate_bool_strict(self.passed, "passed")
        expected = _expected_passed(phase, status)
        if passed != expected:
            raise gate_error(
                f"Inconsistent verdict: phase={phase.value!r}, "
                f"status={status.value!r} requires passed={expected!r}.",
                "Construct verdicts with matching phase/status/passed.")
        version = validate_int_strict(self.schema_version, "schema_version")
        if version != SCHEMA_VERSION:
            raise gate_error(
                f"Unsupported schema_version {version}; expected {SCHEMA_VERSION}.",
                f"Regenerate verdict using schema version {SCHEMA_VERSION}.")
        if isinstance(
                self.violations,
            (str, bytes, bytearray)) or not (isinstance(self.violations,
                                                        (list, tuple))):
            raise gate_error(
                "violations must be a list/tuple of FlagViolation instances.",
                "Deserialize violations via FlagViolation.from_dict.")
        v_tuple = tuple(self.violations)
        if any(not isinstance(item, FlagViolation) for item in v_tuple):
            raise gate_error(
                "violations entries must be FlagViolation instances.",
                "Deserialize violations via FlagViolation.from_dict.")
        orig = _validate_nonempty_argv(self.original_argv, "original_argv")
        eff = _validate_nonempty_argv(self.effective_argv, "effective_argv")
        inj = validate_str_seq(self.injected_flags, "injected_flags")
        rej = frozenset(
            redact_sensitive_text(flag)
            for flag in validate_str_seq(self.rejected_flags, "rejected_flags"))
        rc = (None if self.returncode is None else validate_int_strict(
            self.returncode, "returncode"))
        tout = validate_bool_strict(self.timed_out, "timed_out")
        fk = (None if self.failure_kind is None else coerce_enum(
            self.failure_kind, FailureKind, "failure_kind"))
        _validate_status_evidence(status, rc, tout, fk, v_tuple, rej)
        ev = tuple(
            redact_sensitive_text(ln)
            for ln in validate_str_seq(self.evidence_lines, "evidence_lines"))
        set_attr = object.__setattr__
        set_attr(self, "phase", phase)
        set_attr(self, "status", status)
        set_attr(self, "passed", passed)
        set_attr(self, "runner_kind",
                 coerce_enum(self.runner_kind, RunnerKind, "runner_kind"))
        set_attr(self, "original_argv", orig)
        set_attr(self, "effective_argv", eff)
        set_attr(self, "injected_flags", inj)
        set_attr(self, "rejected_flags", rej)
        set_attr(self, "violations", v_tuple)
        set_attr(self, "returncode", rc)
        set_attr(self, "timed_out", tout)
        set_attr(self, "duration_sec", validate_duration_sec(self.duration_sec))
        set_attr(self, "failure_kind", fk)
        set_attr(self, "matched_rule",
                 validate_str_strict(self.matched_rule, "matched_rule"))
        set_attr(self, "evidence_lines", ev)
        set_attr(
            self, "stdout_excerpt",
            redact_sensitive_text(
                validate_str_strict(self.stdout_excerpt, "stdout_excerpt")))
        set_attr(
            self, "stderr_excerpt",
            redact_sensitive_text(
                validate_str_strict(self.stderr_excerpt, "stderr_excerpt")))
        set_attr(self, "commit_sha", validate_commit_sha(self.commit_sha))
        set_attr(
            self, "remediation",
            redact_sensitive_text(
                validate_str_strict(self.remediation, "remediation")))
        set_attr(
            self, "summary",
            redact_sensitive_text(validate_str_strict(self.summary, "summary")))
        set_attr(self, "metadata", freeze_metadata(self.metadata))
        set_attr(self, "schema_version", version)

    def to_dict(self) -> dict[str, Any]:
        """Serializes the full verdict into a deterministic JSON dict."""
        fk = self.failure_kind.value if self.failure_kind is not None else None
        return {
            "commit_sha": self.commit_sha,
            "duration_sec": self.duration_sec,
            "effective_argv": list(self.effective_argv),
            "evidence_lines": list(self.evidence_lines),
            "failure_kind": fk,
            "injected_flags": list(self.injected_flags),
            "matched_rule": self.matched_rule,
            "metadata": dict(self.metadata),
            "original_argv": list(self.original_argv),
            "passed": self.passed,
            "phase": self.phase.value,
            "rejected_flags": sorted(self.rejected_flags),
            "remediation": self.remediation,
            "returncode": self.returncode,
            "runner_kind": self.runner_kind.value,
            "schema_version": self.schema_version,
            "status": self.status.value,
            "stderr_excerpt": self.stderr_excerpt,
            "stdout_excerpt": self.stdout_excerpt,
            "summary": self.summary,
            "timed_out": self.timed_out,
            "violations": [v.to_dict() for v in self.violations],
        }

    def to_summary_dict(self) -> dict[str, Any]:
        """Returns a compact, deterministic JSON summary omitting excerpts."""
        fk = self.failure_kind.value if self.failure_kind is not None else None
        return {
            "commit_sha": self.commit_sha,
            "duration_sec": round(self.duration_sec, 6),
            "effective_argv": list(self.effective_argv),
            "failure_kind": fk,
            "injected_flags": list(self.injected_flags),
            "matched_rule": self.matched_rule,
            "passed": self.passed,
            "phase": self.phase.value,
            "rejected_flags": sorted(self.rejected_flags),
            "remediation": self.remediation,
            "returncode": self.returncode,
            "runner_kind": self.runner_kind.value,
            "schema_version": self.schema_version,
            "status": self.status.value,
            "summary": self.summary,
            "timed_out": self.timed_out,
            "violation_count": len(self.violations),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Encodes `to_dict()` as canonical RFC 8259 UTF-8 JSON."""
        return json.dumps(self.to_dict(),
                          sort_keys=True,
                          ensure_ascii=False,
                          allow_nan=False,
                          indent=indent)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RedGreenVerdict:
        """Deserializes and strictly validates a `RedGreenVerdict` payload."""
        if not isinstance(payload, Mapping):
            raise gate_error("RedGreenVerdict payload must be a mapping.",
                             "Pass a JSON object decoded via json.loads().")
        reject_unknown_keys(payload, _VERDICT_ALLOWED_KEYS, "RedGreenVerdict")
        for key in _VERDICT_REQUIRED_KEYS:
            if key not in payload:
                raise gate_error(f"Missing required field {key!r}.",
                                 "Ensure the JSON verdict matches schema v1.")
        raw_v = payload["violations"] if "violations" in payload else ()
        if isinstance(
                raw_v,
            (str, bytes, bytearray)) or not isinstance(raw_v, (list, tuple)):
            raise gate_error(
                "Invalid violations field: expected a list.",
                "Provide a list of serialized FlagViolation dicts.")
        return cls(
            phase=payload["phase"],
            status=payload["status"],
            passed=payload["passed"],
            runner_kind=payload["runner_kind"],
            original_argv=payload["original_argv"],
            effective_argv=payload["effective_argv"],
            injected_flags=payload.get("injected_flags", ()),
            rejected_flags=payload.get("rejected_flags", frozenset()),
            violations=tuple(FlagViolation.from_dict(v) for v in raw_v),
            returncode=payload.get("returncode"),
            timed_out=payload.get("timed_out", False),
            duration_sec=payload.get("duration_sec", 0.0),
            failure_kind=payload.get("failure_kind"),
            matched_rule=payload.get("matched_rule", ""),
            evidence_lines=payload.get("evidence_lines", ()),
            stdout_excerpt=payload.get("stdout_excerpt", ""),
            stderr_excerpt=payload.get("stderr_excerpt", ""),
            commit_sha=payload.get("commit_sha"),
            remediation=payload.get("remediation", ""),
            summary=payload.get("summary", ""),
            metadata=payload["metadata"] if "metadata" in payload else {},
            schema_version=payload.get("schema_version", SCHEMA_VERSION))

    @classmethod
    def from_json(cls, raw: str) -> RedGreenVerdict:
        """Parses a strict RFC 8259 JSON string into `RedGreenVerdict`."""
        return cls.from_dict(decode_json_object(raw, "RedGreenVerdict"))
