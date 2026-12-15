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
"""Pure zero-I/O high-level Lean spec evaluators."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set as AbstractSet
from types import MappingProxyType
from typing import Final

from lib.formal.lean_syntax_bundle import (
    check_axioms_stdout,
    dedupe_violations,
    index_decls,
    lookup_decl,
    summary_to_decl,
)
from lib.formal.lean_syntax_constants import LeanProofMode
from lib.formal.lean_syntax_contracts import (
    validate_differential_pair,
    validate_equivalence_pair,
)
from lib.formal.lean_syntax_decls import (
    extract_declared_user_enums,
    extract_surface_declarations,
)
from lib.formal.lean_syntax_expr import normalize_lean_type
from lib.formal.lean_syntax_lexer import lex_lean_source
from lib.formal.lean_syntax_rules import (
    scan_balanced_scopes,
    scan_banned_patterns,
    validate_imports,
)
from lib.formal.lean_syntax_telescope import (
    check_zero_implicit_prefix_binders,
    parse_theorem_telescope,
)
from lib.formal.lean_syntax_types import (
    LeanDifferentialPair,
    LeanEquivalencePair,
    LeanPrintDecl,
    LeanSyntaxVerdict,
    LeanTheoremTelescope,
    LeanViolation,
)
from lib.formal.lean_syntax_witness import (
    validate_conclusion_not_reflexive,
    validate_ground_witness_print,
    validate_prop_alias_body,
)

__PURE_ZERO_IO__: Final[bool] = True


def _audit_witness_pair(
    by_name: Mapping[str, LeanPrintDecl],
    theorem_name: str,
    witness_name: str,
    *,
    require_sat: bool,
) -> tuple[dict[str, LeanTheoremTelescope], dict[str, bool],
           list[LeanViolation]]:
    teles: dict[str, LeanTheoremTelescope] = {}
    wits: dict[str, bool] = {}
    errs: list[LeanViolation] = []
    thm = lookup_decl(by_name, theorem_name)
    arity: int | None = None
    if thm is not None:
        label = thm.name or theorem_name
        tele = parse_theorem_telescope(thm.type_expr, name=label)
        teles[label] = tele
        arity = tele.arity
        errs.extend(check_zero_implicit_prefix_binders(tele, label=label))
        if (refl := validate_conclusion_not_reflexive(tele.body_type,
                                                      label=label)):
            errs.append(refl)
    elif require_sat:
        errs.append(
            LeanViolation("MISSING_TARGET_PRINT",
                          f"Missing theorem declaration for {theorem_name}.",
                          token=theorem_name,
                          remediation="Include target theorem #print."))
    wit = lookup_decl(by_name, witness_name)
    if wit is not None and wit.raw_text:
        sat_t = thm.name if (require_sat and thm is not None) else None
        sat_k = arity if (require_sat and thm is not None) else None
        ok, w_errs = validate_ground_witness_print(wit.raw_text,
                                                   target_name=sat_t,
                                                   expected_target_arity=sat_k)
        wits[witness_name] = ok
        errs.extend(w_errs)
    elif require_sat:
        errs.append(
            LeanViolation("MISSING_WITNESS_PRINT",
                          f"Missing #print output for witness {witness_name}.",
                          token=witness_name,
                          remediation="Supply witness #print output."))
    return teles, wits, errs


def _audit_counterexample(
    by_name: Mapping[str, LeanPrintDecl],
    counterexample_name: str,
    teles: dict[str, LeanTheoremTelescope],
    wits: dict[str, bool],
    errs: list[LeanViolation],
) -> None:
    ce = lookup_decl(by_name, counterexample_name)
    if ce is None:
        return
    label = ce.name or counterexample_name
    if ce.kind in ("theorem", "lemma") and ce.type_expr:
        tele = parse_theorem_telescope(ce.type_expr, name=label)
        teles[label] = tele
        errs.extend(check_zero_implicit_prefix_binders(tele, label=label))
        if (refl := validate_conclusion_not_reflexive(tele.body_type,
                                                      label=label)):
            errs.append(refl)
    if ce.raw_text:
        ok, w_errs = validate_ground_witness_print(ce.raw_text)
        wits[counterexample_name] = ok
        errs.extend(w_errs)


def _resolve_required(
    by_name: Mapping[str, LeanPrintDecl],
    needed: Mapping[str, str],
    errs: list[LeanViolation],
) -> dict[str, LeanPrintDecl] | None:
    found: dict[str, LeanPrintDecl] = {}
    for role, nm in needed.items():
        d = lookup_decl(by_name, nm)
        if d is None:
            errs.append(
                LeanViolation("MISSING_DECLARATION",
                              f"Required {role} declaration {nm} is missing.",
                              token=nm,
                              remediation=f"Declare {nm} or supply #print."))
        else:
            found[role] = d
    return found if len(found) == len(needed) else None


def _analyze_source_state(
    source: str,
    *,
    proof_mode: str,
    print_outputs: Mapping[str, str] | None,
    axioms_stdout: str,
    exempt_true_prop_names: AbstractSet[str],
) -> tuple[LeanSyntaxVerdict, dict[str, LeanPrintDecl], dict[str, tuple[tuple[
        str, ...], str]]]:
    """Runs lex/decl/index once so pair specs share state without re-lexing."""
    lex = lex_lean_source(source)
    imports, bad_imports, imp_errs = validate_imports(lex.stripped_source)
    scope = scan_balanced_scopes(lex.stripped_source)
    hits, ban_errs = scan_banned_patterns(lex.stripped_source)
    enums = extract_declared_user_enums(lex.stripped_source)
    sums = extract_surface_declarations(lex.stripped_source)
    by_name, parsed_prints, helpers, pr_errs = index_decls(sums, print_outputs)
    ex_short = {n.rsplit(".", 1)[-1] for n in exempt_true_prop_names}
    pdefs: dict[str, str] = {}
    prop_errs: list[LeanViolation] = []
    teles: dict[str, LeanTheoremTelescope] = {}
    audited_prints: set[int] = set()
    for s in sums:
        decl = lookup_decl(by_name, s.name) or summary_to_decl(s)
        if decl.raw_text:
            audited_prints.add(id(decl))
        if s.kind in ("def", "abbrev") and s.is_prop and s.name not in pdefs:
            pdefs[s.name] = decl.value_expr
            allow_t = (s.name in exempt_true_prop_names or
                       s.name.rsplit(".", 1)[-1] in ex_short)
            prop_errs.extend(
                validate_prop_alias_body(decl, allow_trivial_true=allow_t))
        elif s.kind in ("theorem", "lemma") and s.return_type:
            tele = parse_theorem_telescope(decl.type_expr, name=s.name)
            teles[s.name] = tele
            if (r := validate_conclusion_not_reflexive(tele.body_type,
                                                       label=s.name)):
                prop_errs.append(r)
    for _, pd in parsed_prints:
        if id(pd) in audited_prints:
            continue
        tele = parse_theorem_telescope(pd.type_expr, name=pd.name)
        if (pd.kind in ("def", "abbrev") and
                normalize_lean_type(tele.body_type) == "Prop"):
            pdefs[pd.name] = pd.value_expr
            allow_t = (pd.name in exempt_true_prop_names or
                       pd.name.rsplit(".", 1)[-1] in ex_short)
            prop_errs.extend(
                validate_prop_alias_body(pd, allow_trivial_true=allow_t))
        elif pd.kind in ("theorem", "lemma"):
            teles[pd.name] = tele
            if (r := validate_conclusion_not_reflexive(tele.body_type,
                                                       label=pd.name)):
                prop_errs.append(r)
    ax_map, ax_errs = check_axioms_stdout(axioms_stdout)
    errs = dedupe_violations([
        *lex.errors, *imp_errs, *scope.violations, *ban_errs, *pr_errs,
        *prop_errs, *ax_errs
    ])
    meta = {
        "line_count": str(lex.line_count),
        "raw_string_count": str(lex.raw_string_count),
        "guillemet_count": str(lex.guillemet_count),
    }
    verdict = LeanSyntaxVerdict(ok=not errs,
                                proof_mode=proof_mode,
                                imports=imports,
                                disallowed_imports=bad_imports,
                                scope_balanced=scope.balanced,
                                scope_unclosed=scope.unclosed_frames,
                                violations=errs,
                                banned_hits=hits,
                                declared_enums=enums,
                                declared_prop_defs=MappingProxyType(pdefs),
                                theorem_telescopes=MappingProxyType(teles),
                                axiom_checks=MappingProxyType(ax_map),
                                metadata=MappingProxyType(meta))
    return verdict, by_name, helpers


def analyze_lean_source(
    source: str,
    *,
    proof_mode: str = LeanProofMode.STANDALONE.value,
    print_outputs: Mapping[str, str] | None = None,
    axioms_stdout: str = "",
    exempt_true_prop_names: AbstractSet[str] = frozenset(),
) -> LeanSyntaxVerdict:
    """Runs lexer, import, scope, banned-escape, Prop-alias, and axiom gates."""
    verdict, _, _ = _analyze_source_state(
        source,
        proof_mode=proof_mode,
        print_outputs=print_outputs,
        axioms_stdout=axioms_stdout,
        exempt_true_prop_names=exempt_true_prop_names)
    return verdict


def _assemble_pair_verdict(
    base: LeanSyntaxVerdict,
    mode: str,
    violations: Sequence[LeanViolation],
    teles: Mapping[str, LeanTheoremTelescope],
    wits: Mapping[str, bool],
    *,
    diff_pair: LeanDifferentialPair | None = None,
    equiv_pair: LeanEquivalencePair | None = None,
) -> LeanSyntaxVerdict:
    dedup = dedupe_violations(violations)
    active = diff_pair if diff_pair is not None else equiv_pair
    fid = active.domain_fidelity if active is not None else None
    is_rst = diff_pair.is_constant_state_reset if diff_pair else False
    has_r = fid.has_domain_restriction if fid else False
    return LeanSyntaxVerdict(
        ok=not dedup,
        proof_mode=mode,
        imports=base.imports,
        disallowed_imports=base.disallowed_imports,
        scope_balanced=base.scope_balanced,
        scope_unclosed=base.scope_unclosed,
        violations=dedup,
        warnings=base.warnings,
        banned_hits=base.banned_hits,
        declared_enums=base.declared_enums,
        declared_prop_defs=base.declared_prop_defs,
        domain_arity=active.domain_arity if active else 0,
        domain_params=active.param_infos if active else (),
        return_type=active.return_type if active else "",
        nontrivial_outcome=active.nontrivial_outcome if active else None,
        is_constant_state_reset=is_rst,
        has_domain_restriction=has_r,
        requires_stage2_scope_audit=is_rst or has_r,
        requires_four_witness_cardinality=(fid.requires_four_witness_cardinality
                                           if fid else False),
        pre_state_obligation=(diff_pair.pre_state_obligation
                              if diff_pair else None),
        auxiliary_obligations=active.auxiliary_obligations if active else (),
        domain_fidelity=fid,
        differential_pair=diff_pair,
        equivalence_pair=equiv_pair,
        theorem_telescopes=MappingProxyType(dict(teles)),
        witness_checks=MappingProxyType(dict(wits)),
        axiom_checks=base.axiom_checks,
        metadata=base.metadata)


def validate_lean_differential_spec(
    source: str,
    *,
    precond_name: str,
    postcond_name: str,
    buggy_step_name: str,
    fixed_step_name: str,
    theorem_name: str,
    witness_name: str,
    counterexample_name: str,
    print_outputs: Mapping[str, str] | None = None,
    axioms_stdout: str = "",
    allow_constant_state_reset: bool = True,
    require_witness_saturation: bool = False,
) -> LeanSyntaxVerdict:
    """Validates a shared-`(P, R)` `state_transition_proof` spec."""
    mode = LeanProofMode.STATE_TRANSITION.value
    base, by_name, helpers = _analyze_source_state(
        source,
        proof_mode=mode,
        print_outputs=print_outputs,
        axioms_stdout=axioms_stdout,
        exempt_true_prop_names={precond_name})
    errs = list(base.violations)
    found = _resolve_required(
        by_name, {
            "pre": precond_name,
            "post": postcond_name,
            "buggy": buggy_step_name,
            "fixed": fixed_step_name,
        }, errs)
    pair, teles, wits = None, dict(base.theorem_telescopes), {}
    if found is not None:
        pair = validate_differential_pair(
            precond_decl=found["pre"],
            postcond_decl=found["post"],
            buggy_step_decl=found["buggy"],
            fixed_step_decl=found["fixed"],
            theorem_name=theorem_name,
            witness_name=witness_name,
            counterexample_name=counterexample_name,
            known_enums=base.declared_enums,
            helper_defs=helpers,
            allow_constant_state_reset=allow_constant_state_reset)
        errs.extend(pair.violations)
        tt, tw, te = _audit_witness_pair(by_name,
                                         theorem_name,
                                         witness_name,
                                         require_sat=require_witness_saturation)
        teles.update(tt)
        wits.update(tw)
        errs.extend(te)
        _audit_counterexample(by_name, counterexample_name, teles, wits, errs)
    return _assemble_pair_verdict(base, mode, errs, teles, wits, diff_pair=pair)


def validate_lean_equivalence_spec(
    source: str,
    *,
    precond_name: str,
    old_step_name: str,
    new_step_name: str,
    theorem_name: str,
    witness_name: str,
    print_outputs: Mapping[str, str] | None = None,
    axioms_stdout: str = "",
    require_witness_saturation: bool = False,
) -> LeanSyntaxVerdict:
    """Validates an `EquivalenceSoundnessContract` spec."""
    mode = LeanProofMode.EQUIVALENCE.value
    base, by_name, helpers = _analyze_source_state(
        source,
        proof_mode=mode,
        print_outputs=print_outputs,
        axioms_stdout=axioms_stdout,
        exempt_true_prop_names={precond_name})
    errs = list(base.violations)
    found = _resolve_required(by_name, {
        "pre": precond_name,
        "old": old_step_name,
        "new": new_step_name,
    }, errs)
    pair, teles, wits = None, dict(base.theorem_telescopes), {}
    if found is not None:
        pair = validate_equivalence_pair(precond_decl=found["pre"],
                                         old_step_decl=found["old"],
                                         new_step_decl=found["new"],
                                         theorem_name=theorem_name,
                                         witness_name=witness_name,
                                         known_enums=base.declared_enums,
                                         helper_defs=helpers)
        errs.extend(pair.violations)
        tt, tw, te = _audit_witness_pair(by_name,
                                         theorem_name,
                                         witness_name,
                                         require_sat=require_witness_saturation)
        teles.update(tt)
        wits.update(tw)
        errs.extend(te)
    return _assemble_pair_verdict(base,
                                  mode,
                                  errs,
                                  teles,
                                  wits,
                                  equiv_pair=pair)
