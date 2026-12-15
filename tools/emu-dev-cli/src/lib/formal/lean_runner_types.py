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
"""Pure zero-I/O result DTOs, enums, and constants for `LeanRunner`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Final

from lib.formal.lean_syntax_oracle import (
    LeanAxiomCheckResult,
    LeanSyntaxVerdict,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

SPEC_CANDIDATE_MODULE: Final[str] = "SpecCandidate"
ORACLE_HARNESS_MODULE: Final[str] = "_OracleHarness"
BV_CERT_MODULE: Final[str] = "_BvCertEnvCheck"
KERNEL_BRIDGE_NAMESPACE: Final[str] = "_KernelBridgeOracle"

BV_CERT_OK_TAG: Final[str] = "BV_CERT_OK"
BV_CERT_INCONCLUSIVE_TAG: Final[str] = "BV_CERT_INCONCLUSIVE"
BV_CERT_FAIL_TAG: Final[str] = "BV_CERT_FAIL"
BV_CERT_SUMMARY_TAG: Final[str] = "BV_CERT_SUMMARY"

DEFAULT_LEAN_TIMEOUT_SEC: Final[float] = 60.0
DEFAULT_BV_CERT_TIMEOUT_SEC: Final[float] = 120.0
DEFAULT_MAX_HEARTBEATS: Final[int] = 200_000
DEFAULT_BV_CERT_MAX_HEARTBEATS: Final[int] = 400_000
DEFAULT_BV_CERT_MAX_REC_DEPTH: Final[int] = 1024
DEFAULT_MAX_SPEC_BYTES: Final[int] = 2 * 1024 * 1024
MAX_DIAGNOSTIC_CHARS: Final[int] = 2000
MAX_DIAGNOSTIC_LINES: Final[int] = 16


def freeze_attr(obj: object, attr: str, value: object) -> None:
    """Assigns a normalized attribute on a frozen dataclass during init."""
    object.__setattr__(obj, attr, value)


def _empty_str_map() -> MappingProxyType[str, str]:
    return MappingProxyType({})


def _empty_axiom_map() -> MappingProxyType[str, LeanAxiomCheckResult]:
    return MappingProxyType({})


class LeanVerdictStatus(str, Enum):
    """Terminal classification emitted by `LeanRunner` verification.

    `LeanRunner` raises `FormalGateError` on hard verification failures, so
    `run_*` returns `PASSED` or `INCONCLUSIVE_BOUNDARY` directly. `FAILED` is
    retained for structured summary wrappers catching `FormalGateError`.
    """

    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE_BOUNDARY = "inconclusive_boundary"


class BvCertStatus(str, Enum):
    """Status of `_BvCertEnvCheck` `bv_decide` axiom/certificate checking."""

    NOT_REQUIRED = "not_required"
    VERIFIED = "verified"
    FAILED = "failed"
    INCONCLUSIVE_BOUNDARY = "inconclusive_boundary"


class SensitivityTactic(str, Enum):
    """Allowed tactic for closing synthesized ground witness theorems."""

    DECIDE = "decide"
    BV_DECIDE = "bv_decide"


@dataclass(frozen=True)
class LeanInvocationRecord:
    """Immutable audit record capturing one `lean` CLI subprocess run."""

    stage: str
    command: tuple[str, ...]
    returncode: int
    timed_out: bool
    duration_sec: float
    stdout: str
    stderr: str
    lean_path: str
    error_lines: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        freeze_attr(self, "command", tuple(str(a) for a in self.command))
        freeze_attr(self, "error_lines",
                    tuple(str(e) for e in self.error_lines))


@dataclass(frozen=True)
class BvCertAxiomOutcome:
    """Verification outcome for a single `._native.bv_decide.ax_*` axiom."""

    axiom_name: str
    status: BvCertStatus
    detail: str = ""
    used_constant_count: int = 0
    heartbeat_exhausted: bool = False


@dataclass(frozen=True)
class BvCertCheckResult:
    """Aggregate `_BvCertEnvCheck.lean` check result for `bv_decide` axioms."""

    status: BvCertStatus
    checked_axioms: tuple[str, ...] = ()
    outcomes: tuple[BvCertAxiomOutcome, ...] = ()
    inconclusive_axioms: tuple[str, ...] = ()
    failed_axioms: tuple[str, ...] = ()
    invocation: LeanInvocationRecord | None = None
    source_script: str = ""

    def __post_init__(self) -> None:
        freeze_attr(self, "checked_axioms", tuple(self.checked_axioms))
        freeze_attr(self, "outcomes", tuple(self.outcomes))
        freeze_attr(self, "inconclusive_axioms",
                    tuple(self.inconclusive_axioms))
        freeze_attr(self, "failed_axioms", tuple(self.failed_axioms))


@dataclass(frozen=True)
class LeanHarnessSpec:
    """Generated `_OracleHarness.lean` text and expected printed targets."""

    module_name: str
    proof_mode: str
    source_text: str
    printed_names: tuple[str, ...]
    axiom_target_names: tuple[str, ...]
    bridge_theorem_names: tuple[str, ...] = ()
    sensitivity_theorem_names: tuple[str, ...] = ()
    cardinality_theorem_names: tuple[str, ...] = ()
    reset_theorem_names: tuple[str, ...] = ()
    uses_bv_decide: bool = False

    def __post_init__(self) -> None:
        freeze_attr(self, "printed_names", tuple(self.printed_names))
        freeze_attr(self, "axiom_target_names", tuple(self.axiom_target_names))
        freeze_attr(self, "bridge_theorem_names",
                    tuple(self.bridge_theorem_names))
        freeze_attr(self, "sensitivity_theorem_names",
                    tuple(self.sensitivity_theorem_names))
        freeze_attr(self, "cardinality_theorem_names",
                    tuple(self.cardinality_theorem_names))
        freeze_attr(self, "reset_theorem_names",
                    tuple(self.reset_theorem_names))


@dataclass(frozen=True)
class LeanRunResult:
    """Complete deep-frozen outcome returned by `LeanRunner`."""

    status: LeanVerdictStatus
    passed: bool
    proof_mode: str
    spec_path: str
    compile_record: LeanInvocationRecord
    harness_record: LeanInvocationRecord
    bv_cert_result: BvCertCheckResult
    preflight_verdict: LeanSyntaxVerdict
    print_verdict: LeanSyntaxVerdict
    bundle_verdict: LeanSyntaxVerdict
    print_outputs: Mapping[str, str] = field(default_factory=_empty_str_map)
    axiom_checks: Mapping[str, LeanAxiomCheckResult] = field(
        default_factory=_empty_axiom_map)
    bv_decide_axioms: tuple[str, ...] = ()
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    requires_stage2_scope_audit: bool = False
    requires_four_witness_cardinality: bool = False
    bridge_theorems: tuple[str, ...] = ()
    sensitivity_theorems: tuple[str, ...] = ()
    cardinality_theorems: tuple[str, ...] = ()
    reset_theorems: tuple[str, ...] = ()
    harness_source: str = ""
    metadata: Mapping[str, str] = field(default_factory=_empty_str_map)

    def __post_init__(self) -> None:
        p_map = {str(k): str(v) for k, v in self.print_outputs.items()}
        freeze_attr(self, "print_outputs", MappingProxyType(p_map))
        freeze_attr(self, "axiom_checks",
                    MappingProxyType(dict(self.axiom_checks)))
        freeze_attr(self, "bv_decide_axioms", tuple(self.bv_decide_axioms))
        freeze_attr(self, "bridge_theorems", tuple(self.bridge_theorems))
        freeze_attr(self, "sensitivity_theorems",
                    tuple(self.sensitivity_theorems))
        freeze_attr(self, "cardinality_theorems",
                    tuple(self.cardinality_theorems))
        freeze_attr(self, "reset_theorems", tuple(self.reset_theorems))
        m_map = {str(k): str(v) for k, v in self.metadata.items()}
        freeze_attr(self, "metadata", MappingProxyType(m_map))
        audit = bool(self.requires_stage2_scope_audit or
                     self.is_constant_state_reset or
                     self.has_domain_restriction)
        freeze_attr(self, "requires_stage2_scope_audit", audit)

    @property
    def inconclusive(self) -> bool:
        """Returns True when stopped at an inconclusive kernel boundary."""
        return self.status == LeanVerdictStatus.INCONCLUSIVE_BOUNDARY

    def to_summary_dict(self) -> dict[str, object]:
        """Returns a deterministic JSON-serializable verification summary."""
        return {
            "status":
                self.status.value,
            "passed":
                self.passed,
            "proof_mode":
                self.proof_mode,
            "spec_path":
                self.spec_path,
            "is_constant_state_reset":
                self.is_constant_state_reset,
            "has_domain_restriction":
                self.has_domain_restriction,
            "requires_stage2_scope_audit":
                self.requires_stage2_scope_audit,
            "requires_four_witness_cardinality":
                self.requires_four_witness_cardinality,
            "bv_cert_status":
                self.bv_cert_result.status.value,
            "bv_decide_axioms":
                list(self.bv_decide_axioms),
            "bridge_theorems":
                list(self.bridge_theorems),
            "sensitivity_theorems":
                list(self.sensitivity_theorems),
            "cardinality_theorems":
                list(self.cardinality_theorems),
            "reset_theorems":
                list(self.reset_theorems),
            "metadata":
                dict(self.metadata),
        }
