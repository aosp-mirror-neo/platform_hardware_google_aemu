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
"""Pure zero-I/O verdict types, validators, and stdout parser for `SmtRunner`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.smt_lexer import parse_smtlib2
from lib.formal.smt_queries import DEFAULT_AUXILIARY_LOGIC
from lib.formal.smt_sexpr import render_sexpr, symbol_name
from lib.formal.smt_types import (
    SmtDifferentialPairVerdict,
    SmtEnvironmentDigest,
    SmtSyntaxVerdict,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

DEFAULT_SMT_TIMEOUT_SEC: Final[float] = 10.0
MAX_UINT32_PARAM: Final[int] = 0xFFFFFFFF
SOLVER_OUTPUT_PREVIEW_CHARS: Final[int] = 240
ALLOWED_SMT_VERDICTS: Final[frozenset[str]] = frozenset({
    "sat",
    "unknown",
    "unsat",
})

STATUS_VERIFIED: Final[str] = "verified"
STATUS_COUNTEREXAMPLE: Final[str] = "failed_counterexample"
STATUS_INCONCLUSIVE: Final[str] = "inconclusive_boundary"
STATUS_REJECTED: Final[str] = "rejected"

_ERROR_SEXPR_RE: Final[re.Pattern[str]] = re.compile(r"\(\s*error\b",
                                                     re.IGNORECASE)
_UNSUPPORTED_RE: Final[re.Pattern[str]] = re.compile(r"\bunsupported\b",
                                                     re.IGNORECASE)


def _freeze_outcomes(
        raw: Mapping[str, SmtQueryOutcome]) -> Mapping[str, SmtQueryOutcome]:
    return MappingProxyType({str(k): v for k, v in raw.items()})


def validate_timeout_sec(
    value: object,
    *,
    name: str = "timeout_sec",
    label: str = "<smt>",
) -> float:
    """Validates `value` is a finite, positive non-bool float in seconds."""
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not math.isfinite(value) or value <= 0):
        raise FormalGateError(
            f"{name} must be a finite positive number, got {value!r}.",
            remediation=(
                f"Pass a finite positive {name} in seconds (e.g. 10.0)."),
            details={
                "label": label,
                "name": name
            },
        )
    return float(value)


def validate_optional_uint_limit(
    value: object,
    *,
    name: str,
    label: str = "<smt>",
) -> int | None:
    """Validates an optional positive integer solver cap (`1..0xFFFFFFFF`)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise FormalGateError(
            f"{name} must be a positive integer or None, got {value!r}.",
            remediation=f"Pass a positive integer for {name} (or None).",
            details={
                "label": label,
                "name": name
            },
        )
    if value > MAX_UINT32_PARAM:
        raise FormalGateError(
            f"{name} exceeds uint32 maximum ({MAX_UINT32_PARAM}): {value}.",
            remediation=f"Pass a {name} <= {MAX_UINT32_PARAM}.",
            details={
                "label": label,
                "name": name
            },
        )
    return value


def encode_smt_utf8(script_text: str, *, label: str = "<smt>") -> bytes:
    """Validates and UTF-8 encodes `script_text`, rejecting NUL/surrogates."""
    if "\x00" in script_text:
        raise FormalGateError(
            f"SMT-LIB2 script {label} contains a NUL byte.",
            remediation="Remove NUL bytes from the SMT-LIB2 script.",
            details={"label": label},
        )
    try:
        return script_text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise FormalGateError(
            f"SMT-LIB2 script {label} contains invalid UTF-8/surrogate text: "
            f"{exc}.",
            remediation="Replace lone UTF-16 surrogates with valid UTF-8.",
            details={"label": label},
            cause=exc,
        ) from exc


@dataclass(frozen=True)
class SmtQueryOutcome:
    """Deep-frozen outcome of a single Z3 solver invocation."""

    label: str
    backend: str
    verdicts: tuple[str, ...]
    returncode: int
    timed_out: bool
    stdout: str
    stderr: str
    duration_sec: float
    error_codes: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "verdicts", tuple(self.verdicts))
        object.__setattr__(self, "error_codes", tuple(self.error_codes))


@dataclass(frozen=True)
class SmtDifferentialRunVerdict:
    """Deep-frozen verdict for a differential `Buggy`/`Fixed` SMT proof."""

    status: str
    passed: bool
    backend: str
    syntax_verdict: SmtDifferentialPairVerdict
    environment_digest: SmtEnvironmentDigest
    buggy_outcome: SmtQueryOutcome
    fixed_outcome: SmtQueryOutcome | None
    sensitivity_outcomes: Mapping[str, SmtQueryOutcome]
    cardinality_outcomes: Mapping[str, SmtQueryOutcome]
    progress_outcome: SmtQueryOutcome | None
    is_constant_state_reset: bool
    has_domain_restriction: bool
    reason: str = ""
    buggy_sensitivity_outcome: SmtQueryOutcome | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "sensitivity_outcomes",
                           _freeze_outcomes(self.sensitivity_outcomes))
        object.__setattr__(self, "cardinality_outcomes",
                           _freeze_outcomes(self.cardinality_outcomes))


@dataclass(frozen=True)
class SmtEquivalenceRunVerdict:
    """Deep-frozen verdict for an `equivalence_proof` SMT run."""

    status: str
    passed: bool
    backend: str
    syntax_verdict: SmtSyntaxVerdict
    main_outcome: SmtQueryOutcome
    sensitivity_outcomes: Mapping[str, SmtQueryOutcome]
    cardinality_outcomes: Mapping[str, SmtQueryOutcome]
    has_domain_restriction: bool
    reason: str = ""
    progress_outcome: SmtQueryOutcome | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "sensitivity_outcomes",
                           _freeze_outcomes(self.sensitivity_outcomes))
        object.__setattr__(self, "cardinality_outcomes",
                           _freeze_outcomes(self.cardinality_outcomes))


def format_solver_preview(
    *chunks: str,
    limit: int = SOLVER_OUTPUT_PREVIEW_CHARS,
) -> str:
    """Returns the first non-empty stripped solver output bounded to `limit`."""
    for chunk in chunks:
        stripped = chunk.strip()
        if stripped:
            return stripped[:limit]
    return ""


def scan_raw_solver_errors(raw_stdout: str, raw_stderr: str, *,
                           label: str) -> None:
    """Fails closed on raw `(error` / `unsupported` BEFORE stripping `;`."""
    combined = f"{raw_stdout}\n{raw_stderr}"
    preview = format_solver_preview(combined)
    suffix = f": {preview}" if preview else ""
    if _ERROR_SEXPR_RE.search(combined):
        raise FormalGateError(
            f"SMT solver emitted error for {label}{suffix}",
            remediation="Inspect the SMT-LIB2 script syntax, types, and logic.",
            details={
                "label": label,
                "status": STATUS_REJECTED
            })
    if _UNSUPPORTED_RE.search(combined):
        raise FormalGateError(
            f"SMT solver reported 'unsupported' for {label}{suffix}; use "
            "(set-logic ALL) for cross-version compatibility.",
            remediation=(
                "Replace unsupported logic/options with (set-logic ALL) "
                "and verify commands stay in ALLOWED_SMT_TOP_COMMANDS."),
            details={
                "label": label,
                "status": STATUS_REJECTED
            })


def has_timeout_stdout_token(raw_stdout: str) -> bool:
    """Returns True when trimmed non-comment `stdout` includes bare `timeout`."""
    for raw_line in raw_stdout.replace("\r\n", "\n").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line == "timeout":
            return True
    return False


def parse_smt_verdict_lines(
    raw_stdout: str,
    raw_stderr: str,
    *,
    expected_count: int,
    label: str = "<smt>",
) -> tuple[str, ...]:
    """Parses raw solver output with exact verdict cardinality checking."""
    scan_raw_solver_errors(raw_stdout, raw_stderr, label=label)
    verdicts: list[str] = []
    for raw_line in raw_stdout.replace("\r\n", "\n").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line not in ALLOWED_SMT_VERDICTS:
            raise FormalGateError(
                f"Malformed SMT stdout line {line!r} for {label}; expected "
                f"one of {sorted(ALLOWED_SMT_VERDICTS)}.",
                remediation="Remove any output-emitting command or option.",
                details={
                    "label": label,
                    "line": line
                })
        verdicts.append(line)
    if len(verdicts) != expected_count:
        raise FormalGateError(
            f"SMT solver emitted {len(verdicts)} verdict line(s) for "
            f"{label}, expected exact count {expected_count}: {verdicts!r}.",
            remediation=(
                f"Confirm the script performs exactly {expected_count} "
                "(check-sat) call(s)."),
            details={
                "label": label,
                "expected": expected_count,
                "actual": len(verdicts),
                "verdicts": list(verdicts),
            })
    return tuple(verdicts)


def normalize_logic_for_cross_version(script_text: str) -> str:
    """Rewrites top-level `(set-logic ...)` to `(set-logic ALL)` via AST."""
    cmds = parse_smtlib2(script_text, label="<normalize>")
    lines: list[str] = []
    replaced = False
    for cmd in cmds:
        if symbol_name(cmd.items[0]) == "set-logic":
            if not replaced:
                lines.append(f"(set-logic {DEFAULT_AUXILIARY_LOGIC})")
                replaced = True
        else:
            lines.append(render_sexpr(cmd))
    if not replaced:
        lines.insert(0, f"(set-logic {DEFAULT_AUXILIARY_LOGIC})")
    return "\n".join(lines)
