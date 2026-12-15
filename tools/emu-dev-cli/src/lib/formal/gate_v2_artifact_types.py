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
"""Pure zero-I/O solver timeout policy, proof artifacts, and dispatch result."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Any, Final

from lib.formal.anchor_primitives import require_bool, require_nonempty_str
from lib.formal.gate_v2_coordinator_primitives import (
    ActiveProofMode,
    CAPSULE_LEAN_TIMEOUT_SEC,
    CAPSULE_TLC_TIMEOUT_SEC,
    CAPSULE_Z3_TIMEOUT_SEC,
    DEFAULT_EXEMPTION_TIMEOUT_SEC,
    DEFAULT_LEAN_TIMEOUT_SEC,
    DEFAULT_PROVIDER_TIMEOUT_SEC,
    DEFAULT_SPECIALIST_TIMEOUT_SEC,
    DEFAULT_TLC_TIMEOUT_SEC,
    DEFAULT_Z3_TIMEOUT_SEC,
    SolverStatus,
    VALID_ACTIVE_PROOF_MODES,
    freeze_string_tuple,
    normalize_solver_status,
    validate_non_negative_duration,
    validate_positive_timeout,
    validate_text_no_nul,
)
from lib.formal.receipt_primitives import (
    FormalEngine,
    deep_freeze_json_value,
    normalize_engine,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)

# Same identifier shape `tlc_lexer` accepts in `---- MODULE <Name> ----`.
_TLA_MODULE_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*")
_TLA_FILE_SUFFIX: Final[str] = ".tla"


def _require_tla_module_name(value: object, *, label: str) -> str:
    """Validates a bare TLA+ module identifier staged as `<name>.tla`."""
    name = require_nonempty_str(value, label=label).strip()
    if not _TLA_MODULE_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid {label}={name!r}: expected a TLA+ module identifier "
            "([A-Za-z_][A-Za-z0-9_]*) without dots or path separators.")
    return name


def _reject_colliding_module_names(staged: Sequence[tuple[str, str]]) -> None:
    """Rejects `(label, module_name)` pairs that would share a staged file.

    Names are compared case-insensitively because macOS and Windows scratch
    filesystems would otherwise let one module silently overwrite another.
    """
    owner_by_name: dict[str, str] = {}
    for label, name in staged:
        folded = name.lower()
        if folded in owner_by_name:
            raise ValueError(
                f"TLC module name {name!r} ({label}) collides with "
                f"{owner_by_name[folded]}; staged module names must be "
                "case-insensitively distinct.")
        owner_by_name[folded] = label


@dataclass(frozen=True)
class SolverTimeoutPolicy:
    """Bounded timeout ceilings (seconds) for solvers, provider, and agents."""

    z3_timeout_sec: float = DEFAULT_Z3_TIMEOUT_SEC
    lean_timeout_sec: float = DEFAULT_LEAN_TIMEOUT_SEC
    tlc_timeout_sec: float = DEFAULT_TLC_TIMEOUT_SEC
    provider_timeout_sec: float = DEFAULT_PROVIDER_TIMEOUT_SEC
    specialist_timeout_sec: float = DEFAULT_SPECIALIST_TIMEOUT_SEC
    exemption_timeout_sec: float = DEFAULT_EXEMPTION_TIMEOUT_SEC

    def __post_init__(self) -> None:
        for attr in (
                "z3_timeout_sec",
                "lean_timeout_sec",
                "tlc_timeout_sec",
                "provider_timeout_sec",
                "specialist_timeout_sec",
                "exemption_timeout_sec",
        ):
            val = validate_positive_timeout(getattr(self, attr), label=attr)
            object.__setattr__(self, attr, val)

    @classmethod
    def capsule_max(cls) -> SolverTimeoutPolicy:
        """Returns unattended Marina capsule timeout ceilings (10/25/30s)."""
        return cls(
            z3_timeout_sec=CAPSULE_Z3_TIMEOUT_SEC,
            lean_timeout_sec=CAPSULE_LEAN_TIMEOUT_SEC,
            tlc_timeout_sec=CAPSULE_TLC_TIMEOUT_SEC,
        )

    def timeout_for_engine(self, engine: FormalEngine) -> float:
        """Returns configured solver timeout in seconds for `engine`."""
        eng = normalize_engine(engine, label="engine")
        if eng == "tlc":
            return self.tlc_timeout_sec
        if eng == "lean":
            return self.lean_timeout_sec
        if eng == "smt":
            return self.z3_timeout_sec
        return self.provider_timeout_sec


@dataclass(frozen=True)
class TlcProofArtifact:
    """In-memory differential `Buggy`/`Fixed` TLA+ specification bundle."""

    __hash__ = None  # type: ignore[assignment]

    buggy_tla_source: str
    buggy_cfg_source: str
    fixed_tla_source: str
    fixed_cfg_source: str
    target: str | None = None
    expect_deadlock: bool = False
    allow_deadlock: bool = False
    allow_init_diff: bool = False
    enforce_env_parity: bool = True
    allowed_differing_ops: tuple[str, ...] = ()
    module_sources: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    buggy_module_name: str = "Buggy"
    fixed_module_name: str = "Fixed"

    def __post_init__(self) -> None:
        for attr in (
                "buggy_tla_source",
                "buggy_cfg_source",
                "fixed_tla_source",
                "fixed_cfg_source",
        ):
            val = validate_text_no_nul(getattr(self, attr), label=attr)
            if not val.strip():
                raise ValueError(f"TlcProofArtifact.{attr} must be non-empty.")
            object.__setattr__(self, attr, val)
        if self.target is not None:
            tgt = validate_text_no_nul(self.target, label="target").strip()
            object.__setattr__(self, "target", tgt or None)
        for flag in (
                "expect_deadlock",
                "allow_deadlock",
                "allow_init_diff",
                "enforce_env_parity",
        ):
            object.__setattr__(self, flag,
                               require_bool(getattr(self, flag), label=flag))
        if not self.expect_deadlock and not self.target:
            raise ValueError("TlcProofArtifact requires either `target` or "
                             "`expect_deadlock=True`.")
        ops = freeze_string_tuple(self.allowed_differing_ops,
                                  label="allowed_differing_ops")
        object.__setattr__(self, "allowed_differing_ops", ops)
        if not isinstance(self.module_sources, Mapping):
            raise ValueError("module_sources must be a mapping.")
        buggy = _require_tla_module_name(self.buggy_module_name,
                                         label="buggy_module_name")
        fixed = _require_tla_module_name(self.fixed_module_name,
                                         label="fixed_module_name")
        staged = [("buggy_module_name", buggy), ("fixed_module_name", fixed)]
        mods: dict[str, str] = {}
        for raw_key, source in sorted(self.module_sources.items()):
            key = require_nonempty_str(raw_key,
                                       label="module_sources key").strip()
            label = f"module_sources[{key!r}]"
            module_name = _require_tla_module_name(
                key.removesuffix(_TLA_FILE_SUFFIX), label=label)
            staged.append((label, module_name))
            mods[key] = validate_text_no_nul(source, label=label)
        _reject_colliding_module_names(staged)
        object.__setattr__(self, "module_sources", MappingProxyType(mods))
        object.__setattr__(self, "buggy_module_name", buggy)
        object.__setattr__(self, "fixed_module_name", fixed)

    @property
    def mode(self) -> ActiveProofMode:
        """Differential `Buggy`/`Fixed` bundles only prove state transitions."""
        return "state_transition_proof"


@dataclass(frozen=True)
class SmtProofArtifact:
    """In-memory SMT-LIB2 differential or equivalence proof artifact."""

    mode: ActiveProofMode
    buggy_source: str = ""
    fixed_source: str = ""
    equiv_source: str = ""
    step_fn: str = "step"
    post_state_var: str = "post"
    old_step_fn: str = "old_step"
    new_step_fn: str = "new_step"
    old_post_var: str | None = None
    new_post_var: str | None = None
    success_ctor: str | None = None
    allow_constant_state_reset: bool = False
    label: str = "Query.smt2"

    def __post_init__(self) -> None:
        if self.mode not in VALID_ACTIVE_PROOF_MODES:
            raise ValueError(
                f"Invalid SmtProofArtifact.mode={self.mode!r}: expected one of "
                f"{sorted(VALID_ACTIVE_PROOF_MODES)}.")
        buggy = validate_text_no_nul(self.buggy_source, label="buggy_source")
        fixed = validate_text_no_nul(self.fixed_source, label="fixed_source")
        equiv = validate_text_no_nul(self.equiv_source, label="equiv_source")
        if self.mode == "state_transition_proof":
            if not buggy.strip() or not fixed.strip():
                raise ValueError(
                    "SmtProofArtifact(state_transition_proof) requires both "
                    "`buggy_source` and `fixed_source`.")
            require_nonempty_str(self.step_fn, label="step_fn")
            require_nonempty_str(self.post_state_var, label="post_state_var")
        else:
            if not equiv.strip():
                raise ValueError(
                    "SmtProofArtifact(equivalence_proof) requires non-empty "
                    "`equiv_source`.")
            require_nonempty_str(self.old_step_fn, label="old_step_fn")
            require_nonempty_str(self.new_step_fn, label="new_step_fn")
        object.__setattr__(self, "buggy_source", buggy)
        object.__setattr__(self, "fixed_source", fixed)
        object.__setattr__(self, "equiv_source", equiv)
        object.__setattr__(
            self, "allow_constant_state_reset",
            require_bool(self.allow_constant_state_reset,
                         label="allow_constant_state_reset"))
        object.__setattr__(
            self, "label",
            require_nonempty_str(self.label, label="label").strip())


@dataclass(frozen=True)
class LeanProofArtifact:
    """In-memory Lean 4 differential or equivalence proof artifact."""

    mode: ActiveProofMode
    source: str
    theorem_name: str
    witness_name: str = ""
    counterexample_name: str = ""
    precond_name: str = "P"
    postcond_name: str = "R"
    buggy_step_name: str = "buggy_step"
    fixed_step_name: str = "fixed_step"
    old_step_name: str = "old_step"
    new_step_name: str = "new_step"
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    skip_syntax_precheck: bool = False

    def __post_init__(self) -> None:
        if self.mode not in VALID_ACTIVE_PROOF_MODES:
            raise ValueError(
                f"Invalid LeanProofArtifact.mode={self.mode!r}: expected one "
                f"of {sorted(VALID_ACTIVE_PROOF_MODES)}.")
        src = validate_text_no_nul(self.source, label="source")
        if not src.strip():
            raise ValueError("LeanProofArtifact.source must be non-empty.")
        thm = require_nonempty_str(self.theorem_name,
                                   label="theorem_name").strip()
        object.__setattr__(self, "source", src)
        object.__setattr__(self, "theorem_name", thm)
        object.__setattr__(
            self, "witness_name",
            validate_text_no_nul(self.witness_name,
                                 label="witness_name").strip())
        object.__setattr__(
            self, "counterexample_name",
            validate_text_no_nul(self.counterexample_name,
                                 label="counterexample_name").strip())
        for sym_attr in (
                "precond_name",
                "postcond_name",
                "buggy_step_name",
                "fixed_step_name",
                "old_step_name",
                "new_step_name",
        ):
            sym_val = validate_text_no_nul(getattr(self, sym_attr),
                                           label=sym_attr).strip()
            if not sym_val:
                raise ValueError(
                    f"LeanProofArtifact.{sym_attr} must be non-empty.")
            object.__setattr__(self, sym_attr, sym_val)
        for flag in (
                "is_constant_state_reset",
                "has_domain_restriction",
                "skip_syntax_precheck",
        ):
            object.__setattr__(self, flag,
                               require_bool(getattr(self, flag), label=flag))


@dataclass(frozen=True)
class SolverDispatchResult:
    """Deep-frozen normalized verdict emitted by solver dispatch adapters."""

    __hash__ = None  # type: ignore[assignment]

    engine: FormalEngine
    status: SolverStatus
    passed: bool
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    reason: str = ""
    duration_sec: float = 0.0
    timed_out: bool = False
    counterexample_summary: str = ""
    artifact_refs: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        eng = normalize_engine(self.engine, label="engine")
        st = normalize_solver_status(self.status, label="status")
        ok = require_bool(self.passed, label="passed")
        if ok and st != "verified":
            raise ValueError(
                f"Inconsistent SolverDispatchResult: passed=True requires "
                f"status='verified', got {st!r}.")
        if not ok and st == "verified":
            raise ValueError(
                "Inconsistent SolverDispatchResult: status='verified' "
                "requires passed=True.")
        if not isinstance(self.metadata, Mapping):
            raise ValueError(
                "SolverDispatchResult.metadata must be a mapping.")
        object.__setattr__(self, "engine", eng)
        object.__setattr__(self, "status", st)
        object.__setattr__(self, "passed", ok)
        object.__setattr__(
            self, "is_constant_state_reset",
            require_bool(self.is_constant_state_reset,
                         label="is_constant_state_reset"))
        object.__setattr__(
            self, "has_domain_restriction",
            require_bool(self.has_domain_restriction,
                         label="has_domain_restriction"))
        object.__setattr__(self, "timed_out",
                           require_bool(self.timed_out, label="timed_out"))
        object.__setattr__(
            self, "duration_sec",
            validate_non_negative_duration(self.duration_sec,
                                           label="duration_sec"))
        object.__setattr__(
            self, "reason",
            validate_text_no_nul(self.reason, label="reason").strip())
        object.__setattr__(
            self, "counterexample_summary",
            validate_text_no_nul(self.counterexample_summary,
                                 label="counterexample_summary").strip())
        object.__setattr__(
            self, "artifact_refs",
            freeze_string_tuple(self.artifact_refs, label="artifact_refs"))
        object.__setattr__(
            self, "metadata",
            deep_freeze_json_value(self.metadata, label="metadata"))

    @property
    def requires_stage2_scope_audit(self) -> bool:
        """Returns True if reset or domain restriction needs Stage-2 audit."""
        return self.is_constant_state_reset or self.has_domain_restriction


__all__ = [
    "LeanProofArtifact",
    "SmtProofArtifact",
    "SolverDispatchResult",
    "SolverTimeoutPolicy",
    "TlcProofArtifact",
]
