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
"""Pure zero-I/O axiom, print-coverage, bridge-telescope & result verifiers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from types import MappingProxyType
from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_harness_validate import check_required_witness_coverage
from lib.formal.lean_runner_output import (
    ParsedHarnessOutput,
    clip_diagnostic_text,
    resolve_named_entry,
)
from lib.formal.lean_runner_requests import (
    LeanCardinalityWitness,
    LeanResetWitness,
    LeanSensitivityWitness,
)
from lib.formal.lean_runner_types import (
    BvCertCheckResult,
    BvCertStatus,
    KERNEL_BRIDGE_NAMESPACE,
    LeanHarnessSpec,
    LeanInvocationRecord,
    LeanRunResult,
    LeanVerdictStatus,
)
from lib.formal.lean_syntax_oracle import (
    LeanAxiomCheckResult,
    LeanPrintDecl,
    LeanSyntaxVerdict,
    check_zero_implicit_prefix_binders,
    classify_axiom_name,
    lex_lean_source,
    parse_print_axioms_checked,
    parse_print_declaration,
    parse_theorem_telescope,
    strip_head_symbol,
    strip_outer_parens,
    unwrap_leading_fun,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_ESCAPE_AXIOMS: Final[frozenset[str]] = frozenset({
    "Lean.ofReduceBool",
    "Lean.trustCompiler",
    "sorryAx",
})
_RESERVED_NS_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<![A-Za-z0-9_']){re.escape(KERNEL_BRIDGE_NAMESPACE)}"
    r"(?![A-Za-z0-9_'])")
_ATTR_LIST_OPEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:@|(?<![A-Za-z0-9_'.])attribute(?![A-Za-z0-9_']))\s*\[")
_INIT_ATTR_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_'])(?:builtin_)?init(?![A-Za-z0-9_'])")


def _extract_balanced_bracket_body(text: str, open_idx: int) -> str:
    """Returns text inside `[...]` starting at `open_idx` (fail-closed EOF)."""
    depth = 1
    for idx in range(open_idx + 1, len(text)):
        depth += (text[idx] == "[") - (text[idx] == "]")
        if depth == 0:
            return text[open_idx + 1:idx]
    return text[open_idx + 1:]


def reject_reserved_namespace(source: str, *, display_path: str) -> None:
    """Rejects candidate `.lean` source declaring `_KernelBridgeOracle`."""
    stripped = lex_lean_source(source).stripped_source
    if _RESERVED_NS_RE.search(stripped):
        raise FormalGateError(
            f"Candidate spec `{display_path}` references reserved oracle "
            f"namespace `{KERNEL_BRIDGE_NAMESPACE}`.",
            remediation=f"Remove all `{KERNEL_BRIDGE_NAMESPACE}` namespaces, "
            "declarations, and `open` statements from the candidate spec.",
            details={
                "spec_path": display_path,
                "reserved_namespace": KERNEL_BRIDGE_NAMESPACE,
            })


def reject_initializer_attributes(source: str, *, display_path: str) -> None:
    """Rejects `[init]`/`[builtin_init]` attributes (`@[...]` / `attribute`)."""
    stripped = lex_lean_source(source).stripped_source
    for attr_open in _ATTR_LIST_OPEN_RE.finditer(stripped):
        body = _extract_balanced_bracket_body(stripped, attr_open.end() - 1)
        hit = _INIT_ATTR_TOKEN_RE.search(body)
        if hit is not None:
            attr_name = hit.group(0)
            raise FormalGateError(
                f"Candidate spec `{display_path}` uses forbidden initializer "
                f"attribute `[{attr_name}]`.",
                remediation="Remove `init` and `builtin_init` attributes "
                "(`@[init]`, `attribute [init]`, etc.) so imported modules "
                "cannot run arbitrary `IO` at load time.",
                details={
                    "spec_path": display_path,
                    "forbidden_attribute": attr_name,
                })


def ensure_printed_names_present(
    parsed: ParsedHarnessOutput,
    expected_names: Sequence[str],
) -> None:
    """Raises `FormalGateError` if any expected `#print` block is missing."""
    missing = [
        nm for nm in expected_names
        if resolve_named_entry(parsed.print_outputs, nm) is None
    ]
    if missing:
        raise FormalGateError(
            f"Missing `#print` output for declaration(s): "
            f"{', '.join(missing)}.",
            remediation="Ensure `_OracleHarness.lean` completes `#print` "
            "for every required declaration.",
            details={"missing_prints": missing})


def verify_harness_axioms(
    axioms_stdout: str,
    expected_targets: Sequence[str],
) -> tuple[Mapping[str, LeanAxiomCheckResult], tuple[str, ...]]:
    """Checks `#print axioms` output against the closed allowlist."""
    if not axioms_stdout.strip():
        raise FormalGateError(
            "Lean harness produced no `#print axioms` output for expected "
            f"target(s): {', '.join(expected_targets)}.",
            remediation="Ensure `_OracleHarness.lean` ran to completion and "
            "printed axioms for every theorem.",
            details={"expected_targets": list(expected_targets)})
    parsed_map, parse_errs = parse_print_axioms_checked(axioms_stdout)
    if parse_errs:
        first = parse_errs[0]
        raise FormalGateError(
            f"Malformed `#print axioms` output: {first.message}",
            remediation=first.remediation or
            "Inspect Lean output for truncated or non-standard lines.",
            details={
                "error_codes": [e.code for e in parse_errs],
                "axioms_preview": clip_diagnostic_text(axioms_stdout),
            })
    disallowed_msgs: list[str] = []
    native_hits: list[str] = []
    bad_axioms: list[str] = []
    bv_axioms: list[str] = []
    for tgt, res in sorted(parsed_map.items()):
        if not res.is_clean:
            for ax in sorted(res.disallowed_axioms):
                bad_axioms.append(ax)
                if classify_axiom_name(ax) == "native_decide" or (
                        ax in _ESCAPE_AXIOMS):
                    native_hits.append(f"{tgt}:{ax}")
            joined = ", ".join(sorted(res.disallowed_axioms))
            disallowed_msgs.append(f"`{tgt}` uses [{joined}]")
        for bv in res.bv_decide_axioms:
            if bv not in bv_axioms:
                bv_axioms.append(bv)
    if disallowed_msgs:
        raise FormalGateError(
            "Disallowed axiom(s) detected in `#print axioms`: "
            f"{'; '.join(disallowed_msgs)}.",
            remediation="Only standard axioms (propext, Classical.choice, "
            "Quot.sound) and verified `bv_decide` axioms are allowed. "
            "Remove `sorry`, `axiom`, `native_decide`, `decide +native`, "
            "`ofReduceBool`, and `trustCompiler`.",
            details={
                "disallowed_axioms": sorted(set(bad_axioms)),
                "native_or_escape_hits": native_hits,
            })
    missing = [
        tgt for tgt in expected_targets
        if resolve_named_entry(parsed_map, tgt) is None
    ]
    if missing:
        raise FormalGateError(
            "Missing `#print axioms` result for target(s): "
            f"{', '.join(missing)}.",
            remediation="Verify every theorem in `_OracleHarness.lean` emitted "
            "a complete `#print axioms` line.",
            details={"missing_axiom_targets": missing})
    return MappingProxyType(dict(parsed_map)), tuple(sorted(bv_axioms))


def verify_bridge_telescopes(
    parsed_decls: Mapping[str, LeanPrintDecl],
    bridge_names: Sequence[str],
    *,
    domain_arity: int,
) -> None:
    """Enforces 0-implicit-binder `theorem` shapes on kernel bridge theorems."""
    for bname in bridge_names:
        found = resolve_named_entry(parsed_decls, bname)
        if found is None:
            raise FormalGateError(
                f"Missing `#print` output for kernel bridge theorem "
                f"`{bname}`.",
                remediation="Ensure `_OracleHarness.lean` prints every bridge "
                f"theorem in `{KERNEL_BRIDGE_NAMESPACE}`.",
                details={"bridge_theorem": bname})
        _, decl = found
        if decl.kind != "theorem":
            raise FormalGateError(
                f"Bridge declaration `{bname}` must be a `theorem`, got "
                f"`{decl.kind}`.",
                remediation="Use `theorem` bindings (never `def`) inside "
                f"`{KERNEL_BRIDGE_NAMESPACE}`.",
                details={
                    "bridge_theorem": bname,
                    "kind": decl.kind
                })
        tele = parse_theorem_telescope(decl.type_expr, name=bname)
        implicit_errs = check_zero_implicit_prefix_binders(tele, label=bname)
        if implicit_errs:
            summary = "; ".join(e.message for e in implicit_errs)
            raise FormalGateError(
                f"Bridge theorem `{bname}` leaked forbidden binder(s): "
                f"{summary}.",
                remediation="Use explicit parameters only; remove `{...}`, "
                "`⦃...⦄`, and `[...]` prefix binders.",
                details={
                    "bridge_theorem": bname,
                    "violation_codes": [e.code for e in implicit_errs],
                })
        short = bname.rsplit(".", 1)[-1]
        if short in ("_diff_bridge", "_equiv_bridge"):
            want = domain_arity + 1
            if tele.arity != want or tele.explicit_arity != want:
                raise FormalGateError(
                    f"Bridge theorem `{bname}` telescope arity mismatch: "
                    f"got {tele.arity} binder(s) ({tele.explicit_arity} "
                    f"explicit), expected {want} ({domain_arity} domain + 1 "
                    "precondition hypothesis).",
                    remediation="Match `∀ x_1 ... x_n, P x_1 ... x_n → ...` "
                    "with zero extra hypotheses or implicit binders.",
                    details={
                        "bridge_theorem": bname,
                        "actual_arity": tele.arity,
                        "expected_arity": want,
                    })
        elif tele.arity != 0:
            raise FormalGateError(
                f"Ground bridge theorem `{bname}` must have 0 binders, "
                f"got {tele.arity}.",
                remediation="Discharge witness/counterexample bridges as "
                "closed ground `Prop` goals.",
                details={
                    "bridge_theorem": bname,
                    "actual_arity": tele.arity
                })


def reconcile_elaborated_verdict(
    *,
    preflight: LeanSyntaxVerdict,
    print_verdict: LeanSyntaxVerdict,
    harness: LeanHarnessSpec,
    parsed_decls: Mapping[str, LeanPrintDecl],
    sensitivity_witnesses: Sequence[LeanSensitivityWitness],
    cardinality_witnesses: Sequence[LeanCardinalityWitness],
    reset_witness: LeanResetWitness | None,
    fallback_reset_arg: str | None,
    require_sensitivity: bool,
    require_cardinality: bool,
) -> None:
    """Re-checks elaborated `print_verdict` against `preflight` & harness."""
    if not harness.bridge_theorem_names:
        return
    if print_verdict.domain_arity != preflight.domain_arity:
        raise FormalGateError(
            f"Elaborated domain arity ({print_verdict.domain_arity}) disagrees "
            f"with preflight arity ({preflight.domain_arity}).",
            remediation="Verify `P` and step signatures match after unfolding.",
            details={
                "preflight_arity": preflight.domain_arity,
                "elaborated_arity": print_verdict.domain_arity,
            })
    verify_bridge_telescopes(parsed_decls,
                             harness.bridge_theorem_names,
                             domain_arity=print_verdict.domain_arity)
    if (require_cardinality and
            print_verdict.requires_four_witness_cardinality and
            not harness.cardinality_theorem_names):
        raise FormalGateError(
            "Elaborated precondition requires 4-witness cardinality checks, "
            "but none were emitted in `_OracleHarness.lean`.",
            remediation="Supply `LeanCardinalityWitness` entries for every "
            "constrained wide parameter.",
            details={
                "preflight_required":
                    preflight.requires_four_witness_cardinality,
                "elaborated_required":
                    print_verdict.requires_four_witness_cardinality,
            })
    if (print_verdict.is_constant_state_reset
            != preflight.is_constant_state_reset):
        if require_sensitivity and (not print_verdict.is_constant_state_reset
                                    and not harness.sensitivity_theorem_names):
            raise FormalGateError(
                "Elaborated step is not a constant state reset, but "
                "`_OracleHarness.lean` omitted 2-copy sensitivity witnesses.",
                remediation="Supply concrete `LeanSensitivityWitness` entries "
                "for the elaborated step function.",
                details={
                    "preflight_constant_reset":
                        preflight.is_constant_state_reset,
                    "elaborated_constant_reset":
                        print_verdict.is_constant_state_reset,
                })
    check_required_witness_coverage(print_verdict,
                                    sensitivity_witnesses,
                                    cardinality_witnesses,
                                    reset_witness=reset_witness,
                                    fallback_reset_arg=fallback_reset_arg,
                                    require_sensitivity=require_sensitivity,
                                    require_cardinality=require_cardinality)


def filter_trivial_true_precond_prints(
    print_outputs: Mapping[str, str],
    precond_name: str,
) -> dict[str, str]:
    """Omits a literally-`True` precondition for `validate_lean_print_bundle`."""
    filtered = dict(print_outputs)
    found = resolve_named_entry(filtered, precond_name)
    if found is None:
        return filtered
    key, raw = found
    try:
        decl = parse_print_declaration(str(raw))
    except ValueError:
        return filtered
    if decl.kind not in ("def", "abbrev") or not decl.value_expr:
        return filtered
    tele = parse_theorem_telescope(decl.type_expr, name=decl.name)
    _, inner = unwrap_leading_fun(decl.value_expr.strip(),
                                  max_params=tele.arity)
    if strip_head_symbol(strip_outer_parens(inner)) == "True":
        filtered.pop(key, None)
    return filtered


def finalize_lean_run_result(
    *,
    lean_bin: str,
    display_path: str,
    proof_mode: str,
    compile_rec: LeanInvocationRecord,
    harness_rec: LeanInvocationRecord,
    harness: LeanHarnessSpec,
    parsed: ParsedHarnessOutput,
    preflight: LeanSyntaxVerdict,
    print_verdict: LeanSyntaxVerdict,
    bundle_verdict: LeanSyntaxVerdict,
    axiom_map: Mapping[str, LeanAxiomCheckResult],
    bv_axioms: tuple[str, ...],
    bv_result: BvCertCheckResult,
    raise_on_inconclusive: bool,
) -> LeanRunResult:
    """Assembles the immutable `LeanRunResult` (raising if requested)."""
    is_inc = bv_result.status == BvCertStatus.INCONCLUSIVE_BOUNDARY
    status = (LeanVerdictStatus.INCONCLUSIVE_BOUNDARY
              if is_inc else LeanVerdictStatus.PASSED)
    if is_inc and raise_on_inconclusive:
        raise FormalGateError(
            f"`bv_decide` certificate check hit deterministic "
            f"heartbeat/recursion boundary (`inconclusive_boundary`) for "
            f"`{display_path}` on axiom(s): "
            f"{', '.join(bv_result.inconclusive_axioms)}.",
            remediation="Increase `bv_cert_max_heartbeats` / "
            "`bv_cert_max_rec_depth` or split wide bitvector proofs.",
            details={
                "verdict_status": status.value,
                "spec_path": display_path,
                "inconclusive_axioms": list(bv_result.inconclusive_axioms),
            })
    return LeanRunResult(
        status=status,
        passed=not is_inc,
        proof_mode=proof_mode,
        spec_path=display_path,
        compile_record=compile_rec,
        harness_record=harness_rec,
        bv_cert_result=bv_result,
        preflight_verdict=preflight,
        print_verdict=print_verdict,
        bundle_verdict=bundle_verdict,
        print_outputs=parsed.print_outputs,
        axiom_checks=axiom_map,
        bv_decide_axioms=bv_axioms,
        is_constant_state_reset=print_verdict.is_constant_state_reset,
        has_domain_restriction=print_verdict.has_domain_restriction,
        requires_stage2_scope_audit=print_verdict.requires_stage2_scope_audit,
        requires_four_witness_cardinality=(
            print_verdict.requires_four_witness_cardinality),
        bridge_theorems=harness.bridge_theorem_names,
        sensitivity_theorems=harness.sensitivity_theorem_names,
        cardinality_theorems=harness.cardinality_theorem_names,
        reset_theorems=harness.reset_theorem_names,
        harness_source=harness.source_text,
        metadata={
            "lean_bin": lean_bin,
            "lean_path": harness_rec.lean_path,
            "bv_cert_status": bv_result.status.value,
            "domain_arity": str(print_verdict.domain_arity),
        })
