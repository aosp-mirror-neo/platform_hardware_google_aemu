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
"""Pure zero-I/O generator for `_BvCertEnvCheck.lean` (`bv_decide` checker).

Kernel checks (`addDeclCore`) verify axiom shape, transitive closure safety
(`checkClosure`), and string-literal `certExpr` equality; `verifyBVExpr` is
re-evaluated via `Lean.addAndCompile` + `evalConst Bool` (IR interpreter)
because `bitblast`, `relabelNat`, and `LRAT.check` use `opaque` constants
(`mixHash`, `System.Platform.getNumBits`) cannot reduce in kernel `Eq.refl`.
"""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_runner_args import (
    check_no_nul,
    check_sequence_not_scalar,
    validate_positive_int,
)
from lib.formal.lean_runner_types import (
    BV_CERT_FAIL_TAG,
    BV_CERT_INCONCLUSIVE_TAG,
    BV_CERT_OK_TAG,
    BV_CERT_SUMMARY_TAG,
    DEFAULT_BV_CERT_MAX_HEARTBEATS,
    DEFAULT_BV_CERT_MAX_REC_DEPTH,
    SPEC_CANDIDATE_MODULE,
)
from lib.formal.lean_bv_cert_lean import lean_bv_cert_helper_lines
from lib.formal.lean_syntax_oracle import classify_axiom_name

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_SAFE_MOD_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*$")
_SAFE_BV_STR_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.@']+$")
_HEARTBEAT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:\(deterministic\)\s+timeout|"
    r"maximum\s+number\s+of\s+heartbeats|"
    r"deep\s+recursion\s+was\s+detected|"
    r"maximum\s+recursion\s+depth\s+has\s+been\s+reached|"
    r"\bstack\s+overflow\b)",
    re.IGNORECASE,
)


def _lean_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def validate_bv_decide_axiom_names(
    axiom_names: Sequence[str],) -> tuple[str, ...]:
    """Validates and deduplicates `._native.bv_decide.ax_*` axiom names."""
    check_sequence_not_scalar(axiom_names, field_name="axiom_names")
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in axiom_names:
        raw_str = check_no_nul(str(raw), field_name="axiom_names")
        name = raw_str.strip()
        if not name or not _SAFE_BV_STR_RE.match(name):
            raise FormalGateError(
                f"Invalid bv_decide axiom name {raw!r} for bv_decide "
                "certificate verification.",
                remediation="Inspect `#print axioms` output; only plain "
                "`._native.bv_decide.ax_<idx>` names are permitted.",
                details={"axiom_name": str(raw)})
        bucket = classify_axiom_name(name)
        if bucket != "bv_decide":
            raise FormalGateError(
                f"Refusing to certify non-bv_decide axiom {name!r} "
                f"(classified as {bucket!r}).",
                remediation="Replace `native_decide` or custom axioms with "
                "kernel-checked proofs or standard `bv_decide`.",
                details={
                    "axiom_name": name,
                    "classification": bucket
                })
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    if not ordered:
        raise FormalGateError(
            "No bv_decide axioms supplied to certificate generator.",
            remediation="Run `_BvCertEnvCheck` only when `bv_decide` axioms "
            "appear in `#print axioms`.",
            details={"field": "axiom_names"})
    return tuple(ordered)


def is_heartbeat_exhaustion_text(text: str) -> bool:
    """Returns True when Lean output reports deterministic exhaustion."""
    return bool(_HEARTBEAT_RE.search(text))


def _format_string_list(decl_name: str, items: Sequence[str]) -> str:
    if not items:
        return f"private def {decl_name} : List String := []"
    body = ",\n  ".join(_lean_quote(x) for x in items)
    return f"private def {decl_name} : List String := [\n  {body}\n]"


def _validate_module_names(import_modules: Sequence[str]) -> tuple[str, ...]:
    check_sequence_not_scalar(import_modules, field_name="import_modules")
    mods: list[str] = []
    for raw_m in import_modules:
        mod = check_no_nul(str(raw_m), field_name="import_modules").strip()
        if not _SAFE_MOD_RE.match(mod):
            raise FormalGateError(
                f"Invalid Lean module name {raw_m!r} for bv_decide cert.",
                remediation="Use plain module names like `SpecCandidate`.",
                details={"module": str(raw_m)})
        if mod not in mods:
            mods.append(mod)
    if not mods:
        mods.append(SPEC_CANDIDATE_MODULE)
    return tuple(mods)


def _validate_target_theorems(
    target_theorem_names: Sequence[str],) -> tuple[str, ...]:
    check_sequence_not_scalar(target_theorem_names,
                              field_name="target_theorem_names")
    thms: list[str] = []
    for raw_t in target_theorem_names:
        t = check_no_nul(str(raw_t), field_name="target_theorem_names").strip()
        if not t or not _SAFE_MOD_RE.match(t):
            raise FormalGateError(
                f"Invalid target theorem name {raw_t!r} for bv_decide cert.",
                remediation="Provide a valid qualified Lean theorem name.",
                details={"theorem": str(raw_t)})
        if t.startswith("_root_."):
            t = t[7:]
        if t and t not in thms:
            thms.append(t)
    return tuple(thms)


def build_bv_cert_check_source(
    bv_axiom_names: Sequence[str],
    *,
    import_modules: Sequence[str] = (SPEC_CANDIDATE_MODULE,),
    target_theorem_names: Sequence[str] = (),
    max_heartbeats: int = DEFAULT_BV_CERT_MAX_HEARTBEATS,
    max_rec_depth: int = DEFAULT_BV_CERT_MAX_REC_DEPTH,
) -> str:
    """Synthesizes read-only `_BvCertEnvCheck.lean` (`trustLevel := 0`)."""
    checked = validate_bv_decide_axiom_names(bv_axiom_names)
    mods = _validate_module_names(import_modules)
    thms = _validate_target_theorems(target_theorem_names)
    hb = validate_positive_int(max_heartbeats, name="max_heartbeats")
    rec = validate_positive_int(max_rec_depth, name="max_rec_depth")
    imp_arr = ", ".join(
        f"{{ module := `{m}, importAll := true }}" for m in mods)
    ok_tag = BV_CERT_OK_TAG
    inc_tag = BV_CERT_INCONCLUSIVE_TAG
    fail_tag = BV_CERT_FAIL_TAG
    sum_tag = BV_CERT_SUMMARY_TAG
    helpers = lean_bv_cert_helper_lines(
        ok_tag=ok_tag,
        inc_tag=inc_tag,
        fail_tag=fail_tag,
    )
    lines: tuple[str, ...] = (
        "-- Auto-generated read-only bv_decide certifier; do not edit.",
        "import Lean.Environment",
        "import Lean.Util.CollectAxioms",
        "import Lean.Message",
        "import Lean.AddDecl",
        "import Std.Tactic.BVDecide.Reflect",
        "",
        "open Lean",
        "",
        _format_string_list("expectedBvAxioms", checked),
        "",
        _format_string_list("targetTheoremNames", thms),
        "",
        *helpers,
        "",
        "unsafe def main : IO Unit := do",
        f"  let maxHb : USize := USize.ofNat {hb}",
        f"  let maxRec : USize := USize.ofNat {rec}",
        f"  let imports : Array Import := #[{imp_arr}]",
        "  unsafe Lean.enableInitializersExecution",
        "  let env ← Lean.importModules imports {} (trustLevel := 0) "
        "(loadExts := true)",
        "  let kenv : Kernel.Environment := env.checked.get",
        "  let mut verified : Nat := 0",
        "  let mut inconclusive : Nat := 0",
        "  let mut failed : Nat := 0",
        "  let mut seenUnlisted : List String := []",
        "  let mut seenBadAxioms : List String := []",
        "  for thmStr in targetTheoremNames do",
        "    match findExactName kenv thmStr with",
        "    | none =>",
        "      failed := failed + 1",
        f'      IO.println s!"{fail_tag}|'
        '{thmStr}|missing_target|not found"',
        "    | some (tnm, _) =>",
        "      for ax in collectTransitiveAxioms kenv tnm do",
        "        let s := ax.toString",
        "        if !isStdAxiom s && !expectedBvAxioms.contains s then",
        "          if isBvDecideMarker ax then",
        "            if !seenUnlisted.contains s then",
        "              seenUnlisted := s :: seenUnlisted",
        "          else if !seenBadAxioms.contains s then",
        "            seenBadAxioms := s :: seenBadAxioms",
        "            failed := failed + 1",
        f'            IO.println s!"{fail_tag}|'
        '{s}|unlisted_axiom|{thmStr}"',
        "  let mut idx : Nat := 0",
        "  for axStr in expectedBvAxioms do",
        "    idx := idx + 1",
        "    let (dv, di, df) ← verifyOneBvAxiom env kenv",
        "      maxHb maxRec idx axStr",
        "    verified := verified + dv",
        "    inconclusive := inconclusive + di",
        "    failed := failed + df",
        "  for u in seenUnlisted do",
        "    failed := failed + 1",
        f'    IO.println s!"{fail_tag}|'
        '{u}|unlisted_bv_decide|missing"',
        "  let tot := verified + inconclusive + failed",
        f'  IO.println s!"{sum_tag}|checked={{tot}}|verified={{verified}}|'
        'inconclusive={inconclusive}|failed={failed}"',
        "  if failed > 0 then",
        '    throw <| IO.userError s!"bv_cert_failed:{failed}"',
        "",
    )
    return "\n".join(lines)
