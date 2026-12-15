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
"""Pure zero-I/O `#print axioms` and shadowed-instance explicit checkers."""

from __future__ import annotations

from collections.abc import Mapping
import re
from types import MappingProxyType
from typing import Final

from lib.formal.lean_syntax_constants import (
    ALLOWED_STANDARD_AXIOMS,
    BENIGN_STD_INST_NAMES,
    BV_DECIDE_AXIOM_RE,
    NATIVE_DECIDE_AXIOM_RE,
    PRELUDE_OPERATOR_CLASSES,
)
from lib.formal.lean_syntax_lexer import strip_guillemets
from lib.formal.lean_syntax_types import LeanAxiomCheckResult, LeanViolation

__PURE_ZERO_IO__: Final[bool] = True

_AXIOMS_NONE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*'([^\n]+?)'\s+does\s+not\s+depend\s+on\s+any\s+axioms\.?\s*$")

_AXIOMS_LIST_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*'([^\n]+?)'\s+depends\s+on\s+axioms:\s*\[([^\]]*)\]\s*$",
    re.DOTALL)

_INST_CLASSES_ALT: Final[str] = "|".join(
    re.escape(c)
    for c in sorted(PRELUDE_OPERATOR_CLASSES, key=len, reverse=True))
_INST_SHADOW_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?<![A-Za-z0-9_'])([A-Za-z_][A-Za-z0-9_'.]*\.inst"
    rf"(?:{_INST_CLASSES_ALT})[A-Za-z0-9_']*)")


def classify_axiom_name(axiom_name: str) -> str:
    """Classifies one `#print axioms` symbol into allowlist buckets."""
    cleaned = strip_guillemets(axiom_name).strip()
    if cleaned in ALLOWED_STANDARD_AXIOMS:
        return "standard"
    if NATIVE_DECIDE_AXIOM_RE.match(cleaned):
        return "native_decide"
    if BV_DECIDE_AXIOM_RE.match(cleaned):
        return "bv_decide"
    return "disallowed"


def _merge_axiom_entry(
    out: dict[str, LeanAxiomCheckResult],
    name: str,
    axioms: frozenset[str],
    bad: frozenset[str],
    bv: tuple[str, ...],
) -> None:
    prev = out.get(name)
    if prev is None:
        out[name] = LeanAxiomCheckResult(name, axioms, bad, bv, not bad)
        return
    merged_bv = prev.bv_decide_axioms + tuple(
        x for x in bv if x not in prev.bv_decide_axioms)
    merged_bad = prev.disallowed_axioms | bad
    out[name] = LeanAxiomCheckResult(
        name,
        prev.axioms | axioms,
        merged_bad,
        merged_bv,
        not merged_bad,
    )


def parse_print_axioms_checked(
    stdout: str,
) -> tuple[Mapping[str, LeanAxiomCheckResult], tuple[LeanViolation, ...]]:
    """Parses `#print axioms` output monotonically and fails closed on noise."""
    out: dict[str, LeanAxiomCheckResult] = {}
    matched_spans: list[tuple[int, int]] = []
    for m in _AXIOMS_NONE_RE.finditer(stdout):
        matched_spans.append(m.span())
        nm = strip_guillemets(m.group(1)).strip()
        _merge_axiom_entry(out, nm, frozenset(), frozenset(), ())
    for m in _AXIOMS_LIST_RE.finditer(stdout):
        matched_spans.append(m.span())
        nm = strip_guillemets(m.group(1)).strip()
        all_ax, bad_ax, bv_ax = [], [], []
        for piece in m.group(2).split(","):
            sym = piece.strip()
            if not sym:
                continue
            all_ax.append(sym)
            bkt = classify_axiom_name(sym)
            if bkt == "bv_decide":
                bv_ax.append(sym)
            elif bkt != "standard":
                bad_ax.append(sym)
        _merge_axiom_entry(
            out,
            nm,
            frozenset(all_ax),
            frozenset(bad_ax),
            tuple(bv_ax),
        )
    chars = list(stdout)
    for start, end in matched_spans:
        for idx in range(start, end):
            if chars[idx] != "\n":
                chars[idx] = " "
    residual = "".join(chars).strip()
    errs: list[LeanViolation] = []
    if stdout.strip() and residual:
        errs.append(
            LeanViolation(
                "MALFORMED_AXIOMS_OUTPUT",
                f"Unparsed #print axioms stdout residual: {residual[:80]}.",
                remediation="Verify Lean #print axioms completed without "
                "errors or extra diagnostic output.",
            ))
    return MappingProxyType(out), tuple(errs)


def parse_print_axioms(stdout: str) -> Mapping[str, LeanAxiomCheckResult]:
    """Parses multi-line `#print axioms` output against closed allowlist."""
    parsed, _ = parse_print_axioms_checked(stdout)
    return parsed


def check_explicit_print_for_shadowed_instances(
    print_text: str,) -> tuple[LeanViolation, ...]:
    """Flags non-standard operator/literal instances in explicit `#print`."""
    cleaned = strip_guillemets(print_text)
    errs: list[LeanViolation] = []
    seen: set[str] = set()
    for m in _INST_SHADOW_RE.finditer(cleaned):
        sym = m.group(1)
        if sym in seen or sym in BENIGN_STD_INST_NAMES:
            continue
        if sym.startswith(("Init.", "Std.", "Lean.")):
            continue
        seen.add(sym)
        errs.append(
            LeanViolation(
                "SHADOWED_PRELUDE_INSTANCE",
                f"Explicit print references custom instance {sym}.",
                token=sym,
                remediation="Use standard Init or Std typeclass instances.",
            ))
    return tuple(errs)
