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
"""Pure zero-I/O declaration indexing and `#print` bundle validator."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Final

from lib.formal.lean_syntax_axioms import (
    check_explicit_print_for_shadowed_instances,
    parse_print_axioms_checked,
)
from lib.formal.lean_syntax_constants import FORBIDDEN_PRINT_DECL_KINDS
from lib.formal.lean_syntax_decls import parse_print_declaration
from lib.formal.lean_syntax_expr import normalize_lean_type, unwrap_leading_fun
from lib.formal.lean_syntax_telescope import (
    check_zero_implicit_prefix_binders,
    parse_theorem_telescope,
)
from lib.formal.lean_syntax_types import (
    LeanAxiomCheckResult,
    LeanBinder,
    LeanDeclSummary,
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

IndexedDecls = tuple[
    dict[str, LeanPrintDecl],
    list[tuple[str, LeanPrintDecl]],
    dict[str, tuple[tuple[str, ...], str]],
    list[LeanViolation],
]


def _fmt_binder(b: LeanBinder) -> str:
    if b.kind == "implicit":
        return f"{{{b.name} : {b.type_expr}}}"
    if b.kind == "strict_implicit":
        return f"⦃{b.name} : {b.type_expr}⦄"
    if b.kind == "instance":
        return f"[{b.type_expr}]"
    return f"({b.name} : {b.type_expr})"


def summary_to_decl(s: LeanDeclSummary) -> LeanPrintDecl:
    """Converts a surface `LeanDeclSummary` into a `LeanPrintDecl` view."""
    ret = s.return_type.strip()
    if s.params:
        hdr = " ".join(_fmt_binder(b) for b in s.params)
        ty = f"∀ {hdr}, {ret}" if ret else f"∀ {hdr}, _"
        ex = " ".join(b.name for b in s.params if b.is_explicit)
        val = f"fun {ex} => {s.body}" if ex and s.body else s.body
        return LeanPrintDecl(s.kind, s.name, ty, val)
    return LeanPrintDecl(s.kind, s.name, ret, s.body)


def index_decls(
    summaries: Sequence[LeanDeclSummary],
    print_outputs: Mapping[str, str] | None,
) -> IndexedDecls:
    """Indexes surface summaries & explicit `#print` outputs fail-closed."""
    by_name: dict[str, LeanPrintDecl] = {}
    parsed_prints: list[tuple[str, LeanPrintDecl]] = []
    helpers: dict[str, tuple[tuple[str, ...], str]] = {}
    errs: list[LeanViolation] = []
    for s in summaries:
        d = summary_to_decl(s)
        short = s.name.rsplit(".", 1)[-1]
        by_name[s.name] = d
        by_name.setdefault(short, d)
        if s.kind in ("def", "abbrev") and s.body:
            pns = tuple(b.name for b in s.params if b.is_explicit)
            body = s.body
            fn_pns, inner = unwrap_leading_fun(s.body)
            if fn_pns:
                pns = pns + fn_pns
                body = inner
            helpers[s.name] = (pns, body)
            helpers.setdefault(short, (pns, body))
    if print_outputs:
        print_shorts: set[str] = set()
        for key, raw in print_outputs.items():
            errs.extend(check_explicit_print_for_shadowed_instances(raw))
            try:
                pd = parse_print_declaration(raw)
            except ValueError as exc:
                errs.append(
                    LeanViolation("MALFORMED_PRINT_OUTPUT",
                                  f"Failed #print parse for {key}: {exc}",
                                  token=key))
                continue
            parsed_prints.append((key, pd))
            if pd.kind in FORBIDDEN_PRINT_DECL_KINDS:
                errs.append(
                    LeanViolation(
                        "FORBIDDEN_PRINT_DECL_KIND",
                        f"Forbidden #print kind {pd.kind} for "
                        f"{pd.name or key}.",
                        token=pd.name or key,
                        remediation="Use kernel-checked defs or theorems."))
            sp = pd.name.rsplit(".", 1)[-1]
            if pd.name:
                by_name[pd.name] = pd
            by_name[key] = pd
            if sp and sp not in print_shorts:
                by_name[sp] = pd
                print_shorts.add(sp)
            if pd.kind in ("def", "abbrev") and pd.value_expr:
                pns, inner = unwrap_leading_fun(pd.value_expr)
                helpers[pd.name] = (pns, inner)
                if sp and sp not in helpers:
                    helpers[sp] = (pns, inner)
    return by_name, parsed_prints, helpers, errs


def lookup_decl(
    by_name: Mapping[str, LeanPrintDecl],
    name: str,
) -> LeanPrintDecl | None:
    """Looks up a declaration by exact name, sans `_root_.`, or short name."""
    if name in by_name:
        return by_name[name]
    clean = name[7:] if name.startswith("_root_.") else name
    if clean in by_name:
        return by_name[clean]
    return by_name.get(clean.rsplit(".", 1)[-1])


def dedupe_violations(
    items: Sequence[LeanViolation],) -> tuple[LeanViolation, ...]:
    """Deduplicates violations by `(code, line, column, message)`."""
    seen: set[tuple[str, int, int, str]] = set()
    out: list[LeanViolation] = []
    for v in items:
        key = (v.code, v.line, v.column, v.message)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return tuple(out)


def check_axioms_stdout(
    axioms_stdout: str,
) -> tuple[dict[str, LeanAxiomCheckResult], list[LeanViolation]]:
    """Checks `#print axioms` stdout monotonically and fails closed on noise."""
    if not axioms_stdout.strip():
        return {}, []
    parsed_map, parse_errs = parse_print_axioms_checked(axioms_stdout)
    parsed = dict(parsed_map)
    errs: list[LeanViolation] = list(parse_errs)
    for tgt, r in sorted(parsed.items()):
        if not r.is_clean:
            bad = ", ".join(sorted(r.disallowed_axioms))
            errs.append(
                LeanViolation(
                    "DISALLOWED_AXIOM",
                    f"Declaration {tgt} uses disallowed axiom(s): {bad}.",
                    token=tgt,
                    remediation="Use propext, Classical.choice, Quot.sound."))
    return parsed, errs


def _lookup_bundle_telescope(
    teles: Mapping[str, LeanTheoremTelescope],
    key_index: Mapping[str, LeanTheoremTelescope],
    name: str,
) -> tuple[str, LeanTheoremTelescope] | None:
    clean = name[7:] if name.startswith("_root_.") else name
    if clean in teles:
        return clean, teles[clean]
    if clean in key_index:
        found = key_index[clean]
        return found.name or clean, found
    short = clean.rsplit(".", 1)[-1]
    for canon, tele in teles.items():
        if canon.rsplit(".", 1)[-1] == short:
            return canon, tele
    return None


def validate_lean_print_bundle(
    print_outputs: Mapping[str, str],
    *,
    axioms_stdout: str = "",
    target_name: str | None = None,
    witness_name: str | None = None,
    require_witness_saturation: bool = True,
    allow_and_intro_root: bool = False,
) -> LeanSyntaxVerdict:
    """Validates `#print` & `#print axioms` output bundle fail-closed."""
    by_name, parsed_prints, _, errs = index_decls((), print_outputs)
    teles: dict[str, LeanTheoremTelescope] = {}
    key_index: dict[str, LeanTheoremTelescope] = {}
    pdefs: dict[str, str] = {}
    for key, d in parsed_prints:
        label = d.name or key
        tele = parse_theorem_telescope(d.type_expr, name=label)
        if (d.kind in ("def", "abbrev") and
                normalize_lean_type(tele.body_type) == "Prop"):
            pdefs[label] = d.value_expr
            errs.extend(validate_prop_alias_body(d))
        elif d.kind in ("theorem", "lemma"):
            teles[label] = tele
            key_index[key] = tele
            errs.extend(check_zero_implicit_prefix_binders(tele, label=label))
            if (r := validate_conclusion_not_reflexive(tele.body_type,
                                                       label=label)):
                errs.append(r)
    ax_map, ax_errs = check_axioms_stdout(axioms_stdout)
    errs.extend(ax_errs)
    wits: dict[str, bool] = {}
    if witness_name is not None:
        raw = print_outputs.get(witness_name)
        if raw is None:
            wd = lookup_decl(by_name, witness_name)
            raw = wd.raw_text if wd is not None else None
        if not raw:
            errs.append(
                LeanViolation("MISSING_WITNESS_PRINT",
                              f"Missing #print output for {witness_name}.",
                              token=witness_name,
                              remediation="Supply witness #print output."))
        else:
            sat_name: str | None = None
            sat_arity: int | None = None
            if require_witness_saturation and target_name is not None:
                found_t = _lookup_bundle_telescope(teles, key_index,
                                                   target_name)
                if found_t is None:
                    errs.append(
                        LeanViolation("MISSING_TARGET_PRINT",
                                      f"Missing #print for {target_name}.",
                                      token=target_name,
                                      remediation="Include target #print."))
                else:
                    sat_name, tt = found_t
                    sat_arity = tt.arity
            ok, w_errs = validate_ground_witness_print(
                raw,
                target_name=sat_name,
                expected_target_arity=sat_arity,
                allow_and_intro_root=allow_and_intro_root)
            wits[witness_name] = ok
            errs.extend(w_errs)
    dedup = dedupe_violations(errs)
    return LeanSyntaxVerdict(
        ok=not dedup,
        violations=dedup,
        declared_prop_defs=MappingProxyType(pdefs),
        theorem_telescopes=MappingProxyType(teles),
        witness_checks=MappingProxyType(wits),
        axiom_checks=MappingProxyType(ax_map),
    )
