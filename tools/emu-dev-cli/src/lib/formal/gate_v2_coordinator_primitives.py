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
"""Pure zero-I/O constants, enums, schema builders, and validators."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math
from typing import Any, Final, Literal, get_args

from core.actor_policy import StateGateMode as ActorStateGateMode
from lib.formal.anchor_primitives import require_bool, require_str
from lib.formal.receipt_primitives import (
    FormalEngine,
    StateGateMode,
    normalize_state_gate_mode,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

COORDINATOR_SCHEMA_VERSION: Final[int] = 1
MAX_FORMAL_ATTEMPTS: Final[int] = 2

# Default 8.0s per-file bounded solver timeout matching the Gate v2 spec.
DEFAULT_SOLVER_TIMEOUT_SEC: Final[float] = 8.0
DEFAULT_Z3_TIMEOUT_SEC: Final[float] = 8.0
DEFAULT_LEAN_TIMEOUT_SEC: Final[float] = 8.0
DEFAULT_TLC_TIMEOUT_SEC: Final[float] = 8.0
DEFAULT_PROVIDER_TIMEOUT_SEC: Final[float] = 8.0
DEFAULT_SPECIALIST_TIMEOUT_SEC: Final[float] = 60.0
DEFAULT_EXEMPTION_TIMEOUT_SEC: Final[float] = 30.0

# Unattended Marina capsule upper solver ceilings (10s Z3, 25s Lean, 30s TLC).
CAPSULE_Z3_TIMEOUT_SEC: Final[float] = 10.0
CAPSULE_LEAN_TIMEOUT_SEC: Final[float] = 25.0
CAPSULE_TLC_TIMEOUT_SEC: Final[float] = 30.0

DEFAULT_CONTEXT_WINDOW_RADIUS: Final[int] = 45
MAX_ENCLOSING_CONTEXT_CHARS: Final[int] = 12_000
MAX_COMPANION_HEADER_LINES: Final[int] = 120
DEFAULT_ENGINES_ORDER: Final[tuple[FormalEngine, ...]] = (
    "tlc",
    "lean",
    "smt",
)
# Engines able to discharge an `anchored_proof`; `boundary`,
# `stage2_exemption`, and `none` never prove a state transition.
PROOF_SOLVER_ENGINES: Final[frozenset[str]] = frozenset(DEFAULT_ENGINES_ORDER)

DEGRADED_BANNER_PREFIX: Final[str] = "[Formal State Gate: DEGRADED"
VERIFIER_MODIFIED_BANNER_PREFIX: Final[str] = "[Verifier Surface Modified:"
LOCAL_REVIEW_VERDICT_FILENAME: Final[str] = "local_review_verdict.json"
GERRIT_REVIEW_VERDICT_FILENAME: Final[str] = "gerrit_review_payload.json"
JSON_SCHEMA_DRAFT_2020_12: Final[str] = (
    "https://json-schema.org/draft/2020-12/schema")

ProofPathKind = Literal["B1", "B3", "fast_skip", "advisory"]
Stage2AuditKind = Literal["ring2_exemption", "scope_audit"]
Stage2DecisionVerdict = Literal["approve_exemption", "reject_exemption"]
SpecialistProposalKind = Literal[
    "anchored_proof",
    "exemption_claim",
    "degraded_boundary",
    "failed_counterexample",
]
SolverStatus = Literal[
    "verified",
    "failed_counterexample",
    "inconclusive_boundary",
    "rejected",
]
EscalationState = Literal["NONE", "STUCK", "WAITING_HUMAN"]
ActiveProofMode = Literal["state_transition_proof", "equivalence_proof"]

STAGE2_EXEMPTION_VERDICTS: Final[tuple[str, ...]] = (
    "approve_exemption",
    "reject_exemption",
)
VALID_PROOF_PATH_KINDS: Final[frozenset[str]] = frozenset(
    get_args(ProofPathKind))
VALID_AUDIT_KINDS: Final[frozenset[str]] = frozenset(get_args(Stage2AuditKind))
VALID_STAGE2_VERDICTS: Final[frozenset[str]] = frozenset(
    get_args(Stage2DecisionVerdict))
VALID_PROPOSAL_KINDS: Final[frozenset[str]] = frozenset(
    get_args(SpecialistProposalKind))
VALID_SOLVER_STATUSES: Final[frozenset[str]] = frozenset(
    get_args(SolverStatus))
VALID_ESCALATION_STATES: Final[frozenset[str]] = frozenset(
    get_args(EscalationState))
VALID_ACTIVE_PROOF_MODES: Final[frozenset[str]] = frozenset(
    get_args(ActiveProofMode))


def validate_positive_timeout(value: object, *, label: str) -> float:
    """Validates a finite strictly positive non-bool timeout in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"Invalid {label}={value!r}: expected finite float > 0.")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(
            f"Invalid {label}={value!r}: expected finite float > 0.")
    return num


def validate_non_negative_duration(value: object, *, label: str) -> float:
    """Validates a finite non-negative non-bool duration in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"Invalid {label}={value!r}: expected finite float >= 0.")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(
            f"Invalid {label}={value!r}: expected finite float >= 0.")
    return num


def validate_text_no_nul(value: object, *, label: str) -> str:
    """Validates a strict `str` free of NUL bytes and lone surrogates."""
    text = require_str(value, label=label)
    if "\x00" in text:
        raise ValueError(f"Invalid {label}: NUL byte is disallowed.")
    try:
        text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"Invalid {label}: contains unpaired UTF-16 surrogate.") from exc
    return text


def normalize_proof_path_kind(
    value: object,
    *,
    label: str = "resolution_path",
) -> ProofPathKind:
    """Validates membership in `ProofPathKind`."""
    if not isinstance(value, str) or value not in VALID_PROOF_PATH_KINDS:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_PROOF_PATH_KINDS)}.")
    return value  # type: ignore[return-value]


def normalize_audit_kind(
    value: object,
    *,
    label: str = "audit_kind",
) -> Stage2AuditKind:
    """Validates membership in `Stage2AuditKind`."""
    if not isinstance(value, str) or value not in VALID_AUDIT_KINDS:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_AUDIT_KINDS)}.")
    return value  # type: ignore[return-value]


def normalize_stage2_verdict(
    value: object,
    *,
    label: str = "verdict",
) -> Stage2DecisionVerdict:
    """Validates membership in `Stage2DecisionVerdict`."""
    if not isinstance(value, str) or value not in VALID_STAGE2_VERDICTS:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_STAGE2_VERDICTS)}.")
    return value  # type: ignore[return-value]


def normalize_proposal_kind(
    value: object,
    *,
    label: str = "kind",
) -> SpecialistProposalKind:
    """Validates membership in `SpecialistProposalKind`."""
    if not isinstance(value, str) or value not in VALID_PROPOSAL_KINDS:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_PROPOSAL_KINDS)}.")
    return value  # type: ignore[return-value]


def normalize_solver_status(
    value: object,
    *,
    label: str = "status",
) -> SolverStatus:
    """Validates membership in `SolverStatus`."""
    if not isinstance(value, str) or value not in VALID_SOLVER_STATUSES:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_SOLVER_STATUSES)}.")
    return value  # type: ignore[return-value]


def normalize_escalation_state(
    value: object,
    *,
    label: str = "escalation_state",
) -> EscalationState:
    """Validates membership in `EscalationState`."""
    if not isinstance(value, str) or value not in VALID_ESCALATION_STATES:
        raise ValueError(f"Invalid {label}={value!r}: expected one of "
                         f"{sorted(VALID_ESCALATION_STATES)}.")
    return value  # type: ignore[return-value]


def coerce_state_gate_mode(
    raw: ActorStateGateMode | str,
    *,
    label: str = "state_gate_mode",
) -> StateGateMode:
    """Normalizes an `ActorPolicy` `StateGateMode` or string literal."""
    if isinstance(raw, ActorStateGateMode):
        return normalize_state_gate_mode(raw.value, label=label)
    return normalize_state_gate_mode(raw, label=label)


def resolve_expected_review_verdict_filename(can_mutate_remote: bool) -> str:
    """Selects verdict artifact solely from orthogonal `can_mutate_remote`."""
    mutate = require_bool(can_mutate_remote, label="can_mutate_remote")
    return (GERRIT_REVIEW_VERDICT_FILENAME
            if mutate else LOCAL_REVIEW_VERDICT_FILENAME)


def build_stage2_exemption_schema(
    *,
    audit_kind: Stage2AuditKind = "ring2_exemption",
) -> dict[str, Any]:
    """Builds a lowercase Draft 2020-12 JSON Schema for Stage 2 audit output."""
    kind = normalize_audit_kind(audit_kind, label="audit_kind")
    desc = ("Approve or reject a non-Ring-1 `not_state_mutating` claim."
            if kind == "ring2_exemption" else
            "Approve or reject an `is_constant_state_reset` or "
            "`has_domain_restriction` proof scope audit.")
    item_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "file": {
                "type": "string",
                "minLength": 1
            },
            "verdict": {
                "type": "string",
                "enum": list(STAGE2_EXEMPTION_VERDICTS),
            },
            "reason": {
                "type": "string",
                "minLength": 1
            },
        },
        "required": ["file", "verdict", "reason"],
    }
    return {
        "$schema": JSON_SCHEMA_DRAFT_2020_12,
        "type": "object",
        "description": desc,
        "additionalProperties": False,
        "properties": {
            "exemption_decisions": {
                "type": "array",
                "items": item_schema,
            },
        },
        "required": ["exemption_decisions"],
    }


def format_coordinator_banners(
    *,
    verifier_self_modified_files: tuple[str, ...] | frozenset[str] = (),
    is_degraded: bool = False,
    boundary_reason: str = "",
) -> tuple[str, ...]:
    """Formats ordered disclosure banners for reports and review payloads."""
    banners: list[str] = []
    if verifier_self_modified_files:
        joined = ", ".join(sorted(verifier_self_modified_files))
        banners.append(f"{VERIFIER_MODIFIED_BANNER_PREFIX} {joined}]")
    if is_degraded:
        why = boundary_reason.strip() or "unspecified boundary"
        banners.append(f"{DEGRADED_BANNER_PREFIX} — {why}]")
    return tuple(banners)


def freeze_string_tuple(items: object, *, label: str) -> tuple[str, ...]:
    """Normalizes a sequence of non-NUL strings to an immutable tuple."""
    if (isinstance(items, (str, bytes, bytearray, Mapping))
            or not isinstance(items, Iterable)):
        raise ValueError(f"Invalid {label}: expected sequence of strings, not "
                         f"{type(items).__name__}.")
    return tuple(validate_text_no_nul(item, label=label) for item in items)


__all__ = [
    "ActiveProofMode",
    "CAPSULE_LEAN_TIMEOUT_SEC",
    "CAPSULE_TLC_TIMEOUT_SEC",
    "CAPSULE_Z3_TIMEOUT_SEC",
    "COORDINATOR_SCHEMA_VERSION",
    "DEFAULT_CONTEXT_WINDOW_RADIUS",
    "DEFAULT_ENGINES_ORDER",
    "DEFAULT_EXEMPTION_TIMEOUT_SEC",
    "DEFAULT_LEAN_TIMEOUT_SEC",
    "DEFAULT_PROVIDER_TIMEOUT_SEC",
    "DEFAULT_SOLVER_TIMEOUT_SEC",
    "DEFAULT_SPECIALIST_TIMEOUT_SEC",
    "DEFAULT_TLC_TIMEOUT_SEC",
    "DEFAULT_Z3_TIMEOUT_SEC",
    "DEGRADED_BANNER_PREFIX",
    "EscalationState",
    "GERRIT_REVIEW_VERDICT_FILENAME",
    "JSON_SCHEMA_DRAFT_2020_12",
    "LOCAL_REVIEW_VERDICT_FILENAME",
    "MAX_COMPANION_HEADER_LINES",
    "MAX_ENCLOSING_CONTEXT_CHARS",
    "MAX_FORMAL_ATTEMPTS",
    "PROOF_SOLVER_ENGINES",
    "ProofPathKind",
    "STAGE2_EXEMPTION_VERDICTS",
    "SolverStatus",
    "SpecialistProposalKind",
    "Stage2AuditKind",
    "Stage2DecisionVerdict",
    "VALID_ACTIVE_PROOF_MODES",
    "VALID_AUDIT_KINDS",
    "VALID_ESCALATION_STATES",
    "VALID_PROOF_PATH_KINDS",
    "VALID_PROPOSAL_KINDS",
    "VALID_SOLVER_STATUSES",
    "VALID_STAGE2_VERDICTS",
    "VERIFIER_MODIFIED_BANNER_PREFIX",
    "build_stage2_exemption_schema",
    "coerce_state_gate_mode",
    "format_coordinator_banners",
    "freeze_string_tuple",
    "normalize_audit_kind",
    "normalize_escalation_state",
    "normalize_proof_path_kind",
    "normalize_proposal_kind",
    "normalize_solver_status",
    "normalize_stage2_verdict",
    "resolve_expected_review_verdict_filename",
    "validate_non_negative_duration",
    "validate_positive_timeout",
    "validate_text_no_nul",
]
