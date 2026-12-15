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
"""Pure zero-I/O deep-frozen dataclass models for the Lean syntax oracle."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_syntax_constants import LeanProofMode

__PURE_ZERO_IO__: Final[bool] = True


def _freeze(obj: object, attr: str, value: object) -> None:
    object.__setattr__(obj, attr, value)


@dataclass(frozen=True)
class LeanViolation:
    """Single immutable syntax or soundness oracle diagnostic."""

    code: str
    message: str
    line: int = 0
    column: int = 0
    token: str = ""
    severity: str = "error"
    remediation: str = ""

    def format_line(self) -> str:
        """Formats a concise human-readable diagnostic string."""
        loc = f"L{self.line}:{self.column} " if self.line > 0 else ""
        return f"[{self.code}] {loc}{self.message}"


@dataclass(frozen=True)
class LeanScopeFrame:
    """One `section`, `namespace`, or `mutual` frame on the scope stack."""

    kind: str
    name: str
    line: int
    column: int


@dataclass(frozen=True)
class LeanScopeCheckResult:
    """Balanced EOF check result for `section`/`namespace`/`mutual` scopes."""

    balanced: bool
    max_depth: int
    unclosed_frames: tuple[LeanScopeFrame, ...] = ()
    violations: tuple[LeanViolation, ...] = ()

    def __post_init__(self) -> None:
        _freeze(self, "unclosed_frames", tuple(self.unclosed_frames))
        _freeze(self, "violations", tuple(self.violations))


@dataclass(frozen=True)
class LeanLexerResult:
    """Result of Lean 4 comment, literal, raw-string, and hole lexing."""

    sanitized_source: str
    stripped_source: str
    line_count: int
    comment_spans: tuple[tuple[int, int], ...] = ()
    interpolation_hole_spans: tuple[tuple[int, int], ...] = ()
    raw_string_count: int = 0
    guillemet_count: int = 0
    errors: tuple[LeanViolation, ...] = ()

    def __post_init__(self) -> None:
        _freeze(self, "comment_spans",
                tuple((int(a), int(b)) for a, b in self.comment_spans))
        _freeze(
            self, "interpolation_hole_spans",
            tuple((int(a), int(b)) for a, b in self.interpolation_hole_spans))
        _freeze(self, "errors", tuple(self.errors))


@dataclass(frozen=True)
class LeanBinder:
    """One parsed binder in a theorem or function Pi telescope."""

    name: str
    type_expr: str
    kind: str
    is_explicit: bool
    is_typeclass: bool = False
    is_arrow: bool = False


@dataclass(frozen=True)
class LeanTheoremTelescope:
    """Parsed delimiter-depth-0 Pi telescope for a Lean declaration."""

    name: str
    binders: tuple[LeanBinder, ...]
    body_type: str
    modifiers: tuple[str, ...] = ()
    raw_signature: str = ""
    has_implicit_prefix: bool = False
    has_instance_prefix: bool = False

    def __post_init__(self) -> None:
        bs = tuple(self.binders)
        _freeze(self, "binders", bs)
        _freeze(self, "modifiers", tuple(self.modifiers))
        _freeze(
            self, "has_implicit_prefix", self.has_implicit_prefix or
            any(b.kind in ("implicit", "strict_implicit") for b in bs))
        _freeze(self, "has_instance_prefix", self.has_instance_prefix or
                any(b.is_typeclass for b in bs))

    @property
    def arity(self) -> int:
        return len(self.binders)

    @property
    def explicit_binders(self) -> tuple[LeanBinder, ...]:
        return tuple(b for b in self.binders if b.is_explicit)

    @property
    def explicit_arity(self) -> int:
        return len(self.explicit_binders)


@dataclass(frozen=True)
class LeanPrintDecl:
    """Parsed `#print <QualifiedName>` declaration snapshot."""

    kind: str
    name: str
    type_expr: str
    value_expr: str
    modifiers: tuple[str, ...] = ()
    raw_text: str = ""

    def __post_init__(self) -> None:
        _freeze(self, "modifiers", tuple(self.modifiers))


@dataclass(frozen=True)
class LeanDeclSummary:
    """Top-level `def`/`abbrev`/`theorem`/`lemma` summary from source."""

    kind: str
    name: str
    params: tuple[LeanBinder, ...]
    return_type: str
    body: str
    line: int
    is_prop: bool = False

    def __post_init__(self) -> None:
        _freeze(self, "params", tuple(self.params))


@dataclass(frozen=True)
class LeanParamInfo:
    """Domain classification metadata for one explicit parameter."""

    index: int
    name: str
    type_expr: str
    is_bool: bool = False
    is_user_enum: bool = False
    is_finite_domain: bool = False
    is_scalar_wide: bool = False


@dataclass(frozen=True)
class NonTrivialOutcomeSpec:
    """Return-type-dispatched witness outcome formula for `fixed_step`."""

    return_type: str
    param0_type: str
    category: str
    expression_template: str
    requires_aux_sensitivity: bool = True


@dataclass(frozen=True)
class AuxiliaryParameterSensitivityObligation:
    """Syntactic/ground sensitivity obligation for auxiliary parameters."""

    param_index: int
    param_name: str
    type_expr: str
    is_heterogeneous_encoder: bool
    unshadowed_free_occurrences: int
    requires_two_copy_witness: bool
    satisfied_syntactically: bool
    detail: str = ""


@dataclass(frozen=True)
class PreStateProgressOrSensitivityObligation:
    """Sensitivity or constant-reset progress obligation for `param_0`."""

    param_name: str
    type_expr: str
    return_type: str
    is_homogeneous_state_step: bool
    is_constant_state_reset: bool
    free_in_fixed_step: bool
    free_in_buggy_step: bool
    requires_stage2_scope_audit: bool
    required_witness_mode: str
    detail: str = ""


@dataclass(frozen=True)
class PreconditionAntiPinningVerdict:
    """Result of syntactic constant/disjunction pinning check on `P`."""

    passed: bool
    is_trivial_true: bool
    has_equality_pinning: bool
    has_finite_disjunction_pinning: bool
    constrained_params: tuple[str, ...] = ()
    requires_cardinality_check: bool = False
    violations: tuple[LeanViolation, ...] = ()

    def __post_init__(self) -> None:
        _freeze(self, "constrained_params", tuple(self.constrained_params))
        _freeze(self, "violations", tuple(self.violations))


@dataclass(frozen=True)
class DomainFidelityCheck:
    """Domain restriction & Stage 2 scope-audit classification for `(P, T)`."""

    has_domain_restriction: bool
    nontrivial_precondition: bool
    finite_domain_params: tuple[str, ...] = ()
    enum_type_names: frozenset[str] = frozenset()
    constrained_wide_params: tuple[str, ...] = ()
    requires_four_witness_cardinality: bool = False
    pinned_violations: tuple[LeanViolation, ...] = ()
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _freeze(self, "finite_domain_params", tuple(self.finite_domain_params))
        _freeze(self, "enum_type_names", frozenset(self.enum_type_names))
        _freeze(self, "constrained_wide_params",
                tuple(self.constrained_wide_params))
        _freeze(self, "pinned_violations", tuple(self.pinned_violations))
        _freeze(self, "notes", tuple(self.notes))


@dataclass(frozen=True)
class LeanAxiomCheckResult:
    """Parsed `#print axioms <Name>` allowlist check result."""

    target_name: str
    axioms: frozenset[str] = frozenset()
    disallowed_axioms: frozenset[str] = frozenset()
    bv_decide_axioms: tuple[str, ...] = ()
    is_clean: bool = True

    def __post_init__(self) -> None:
        _freeze(self, "axioms", frozenset(self.axioms))
        _freeze(self, "disallowed_axioms", frozenset(self.disallowed_axioms))
        _freeze(self, "bv_decide_axioms", tuple(self.bv_decide_axioms))


@dataclass(frozen=True)
class LeanDifferentialPair:
    """Validated shared-`(P, R)` `state_transition_proof` contract."""

    precondition_name: str
    postcondition_name: str
    buggy_step_name: str
    fixed_step_name: str
    theorem_name: str
    witness_name: str
    counterexample_name: str
    domain_arity: int
    param_infos: tuple[LeanParamInfo, ...]
    return_type: str
    nontrivial_outcome: NonTrivialOutcomeSpec
    pre_state_obligation: PreStateProgressOrSensitivityObligation | None
    auxiliary_obligations: tuple[AuxiliaryParameterSensitivityObligation, ...]
    is_constant_state_reset: bool
    domain_fidelity: DomainFidelityCheck
    violations: tuple[LeanViolation, ...] = ()

    def __post_init__(self) -> None:
        _freeze(self, "param_infos", tuple(self.param_infos))
        _freeze(self, "auxiliary_obligations",
                tuple(self.auxiliary_obligations))
        _freeze(self, "violations", tuple(self.violations))


@dataclass(frozen=True)
class LeanEquivalencePair:
    """Validated `EquivalenceSoundnessContract` for `equivalence_proof`."""

    precondition_name: str
    old_step_name: str
    new_step_name: str
    theorem_name: str
    witness_name: str
    domain_arity: int
    param_infos: tuple[LeanParamInfo, ...]
    return_type: str
    nontrivial_outcome: NonTrivialOutcomeSpec
    mutually_non_referential: bool
    ast_inequality_holds: bool
    old_normalized_ast: str
    new_normalized_ast: str
    auxiliary_obligations: tuple[AuxiliaryParameterSensitivityObligation, ...]
    domain_fidelity: DomainFidelityCheck
    violations: tuple[LeanViolation, ...] = ()

    def __post_init__(self) -> None:
        _freeze(self, "param_infos", tuple(self.param_infos))
        _freeze(self, "auxiliary_obligations",
                tuple(self.auxiliary_obligations))
        _freeze(self, "violations", tuple(self.violations))


def _empty_proxy() -> MappingProxyType[str, object]:
    return MappingProxyType({})


@dataclass(frozen=True)
class LeanSyntaxVerdict:
    """Complete deep-frozen verdict emitted by `lean_syntax_oracle`."""

    ok: bool
    proof_mode: str = LeanProofMode.STANDALONE.value
    imports: tuple[str, ...] = ()
    disallowed_imports: tuple[str, ...] = ()
    scope_balanced: bool = True
    scope_unclosed: tuple[LeanScopeFrame, ...] = ()
    violations: tuple[LeanViolation, ...] = ()
    warnings: tuple[LeanViolation, ...] = ()
    banned_hits: tuple[str, ...] = ()
    declared_enums: frozenset[str] = frozenset()
    declared_prop_defs: Mapping[str, str] = field(default_factory=_empty_proxy)
    domain_arity: int = 0
    domain_params: tuple[LeanParamInfo, ...] = ()
    return_type: str = ""
    nontrivial_outcome: NonTrivialOutcomeSpec | None = None
    is_constant_state_reset: bool = False
    has_domain_restriction: bool = False
    requires_stage2_scope_audit: bool = False
    requires_four_witness_cardinality: bool = False
    pre_state_obligation: PreStateProgressOrSensitivityObligation | None = None
    auxiliary_obligations: tuple[AuxiliaryParameterSensitivityObligation,
                                 ...] = ()
    domain_fidelity: DomainFidelityCheck | None = None
    differential_pair: LeanDifferentialPair | None = None
    equivalence_pair: LeanEquivalencePair | None = None
    theorem_telescopes: Mapping[str, LeanTheoremTelescope] = field(
        default_factory=_empty_proxy)
    witness_checks: Mapping[str, bool] = field(default_factory=_empty_proxy)
    axiom_checks: Mapping[str, LeanAxiomCheckResult] = field(
        default_factory=_empty_proxy)
    metadata: Mapping[str, str] = field(default_factory=_empty_proxy)

    def __post_init__(self) -> None:
        _freeze(self, "imports", tuple(self.imports))
        _freeze(self, "disallowed_imports", tuple(self.disallowed_imports))
        _freeze(self, "scope_unclosed", tuple(self.scope_unclosed))
        _freeze(self, "violations", tuple(self.violations))
        _freeze(self, "warnings", tuple(self.warnings))
        _freeze(self, "banned_hits", tuple(self.banned_hits))
        _freeze(self, "declared_enums", frozenset(self.declared_enums))
        _freeze(
            self, "declared_prop_defs",
            MappingProxyType({
                str(k): str(v) for k, v in self.declared_prop_defs.items()
            }))
        _freeze(self, "domain_params", tuple(self.domain_params))
        _freeze(self, "auxiliary_obligations",
                tuple(self.auxiliary_obligations))
        _freeze(self, "theorem_telescopes",
                MappingProxyType(dict(self.theorem_telescopes)))
        _freeze(
            self, "witness_checks",
            MappingProxyType({
                str(k): bool(v) for k, v in self.witness_checks.items()
            }))
        _freeze(self, "axiom_checks", MappingProxyType(dict(self.axiom_checks)))
        _freeze(
            self, "metadata",
            MappingProxyType({
                str(k): str(v) for k, v in self.metadata.items()
            }))
        audit = bool(self.requires_stage2_scope_audit or
                     self.is_constant_state_reset or
                     self.has_domain_restriction)
        _freeze(self, "requires_stage2_scope_audit", audit)

    def error_messages(self) -> tuple[str, ...]:
        """Returns formatted diagnostic strings for every recorded error."""
        return tuple(v.format_line() for v in self.violations)

    def raise_for_errors(self) -> None:
        """Raises `FormalGateError` when this verdict contains any error."""
        if self.ok and not self.violations:
            return
        msgs = self.error_messages()
        summary = ("Lean syntax oracle rejected spec."
                   if not msgs else msgs[0] if len(msgs) == 1 else
                   f"Lean syntax oracle rejected spec with {len(msgs)} "
                   f"violation(s): {'; '.join(msgs[:3])}")
        remed = next((v.remediation for v in self.violations if v.remediation),
                     "Fix the rejected Lean constructs and rerun the oracle.")
        raise FormalGateError(
            summary,
            remediation=remed,
            details={
                "proof_mode": self.proof_mode,
                "violation_codes": [v.code for v in self.violations],
                "violation_count": len(self.violations),
            },
        )
