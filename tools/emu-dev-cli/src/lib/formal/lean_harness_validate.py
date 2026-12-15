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
"""Pure zero-I/O Lean identifier, ground-term, and witness coverage guards."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Final

from core.errors import FormalGateError
from lib.formal.lean_runner_args import check_no_nul
from lib.formal.lean_runner_requests import (
    LeanCardinalityWitness,
    LeanResetWitness,
    LeanSensitivityWitness,
)
from lib.formal.lean_syntax_oracle import (
    BANNED_LEAN_KEYWORDS,
    LeanSyntaxVerdict,
    lex_lean_source,
)

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str,
                                          ...]] = ("lib.formal.toolchains",)

_QUAL_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:_root_\.)?[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*$")
_ATOMIC_TERM_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_'.]*|\d+)$")
_HARNESS_DECL_KEYWORDS: Final[frozenset[str]] = frozenset(
    "def end import inductive instance lemma mutual namespace section "
    "set_option structure theorem".split())
_TERM_TACTIC_KEYWORDS: Final[frozenset[str]] = frozenset(
    "by bv_decide decide exists forall fun rfl".split())
_INJECTION_WORDS: Final[frozenset[str]] = (BANNED_LEAN_KEYWORDS |
                                           _HARNESS_DECL_KEYWORDS |
                                           _TERM_TACTIC_KEYWORDS)
_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_'])([A-Za-z_][A-Za-z0-9_']*)(?![A-Za-z0-9_'])")
_OPEN_CLOSE: Final[dict[str, str]] = {"(": ")", "[": "]", "{": "}", "⟨": "⟩"}
_CLOSE_SET: Final[frozenset[str]] = frozenset(_OPEN_CLOSE.values())
_HASH_CMD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[\s(\[{⟨,])#\s*[A-Za-z_]")


def validate_lean_identifier(name: str, *, field_label: str) -> str:
    """Ensures `name` is a single injection-free qualified Lean identifier."""
    raw_str = check_no_nul(str(name), field_name=field_label)
    cleaned = raw_str.strip()
    if (not cleaned or "\n" in raw_str or "\r" in raw_str or
            not _QUAL_NAME_RE.match(cleaned)):
        raise FormalGateError(
            f"Invalid Lean identifier for {field_label}: {name!r}.",
            remediation="Use a plain qualified identifier like `Spec.safe` "
            "(no spaces, comments, or guillemets).",
            details={
                "field": field_label,
                "value": repr(name)
            })
    body = cleaned[7:] if cleaned.startswith("_root_.") else cleaned
    for seg in body.split("."):
        if seg == "_" or seg in _INJECTION_WORDS:
            raise FormalGateError(
                f"Reserved Lean keyword/wildcard {seg!r} is not allowed in "
                f"{field_label}: {cleaned!r}.",
                remediation="Rename the declaration to a non-reserved "
                "identifier.",
                details={
                    "field": field_label,
                    "segment": seg
                })
    return cleaned


def validate_lean_ground_term(term: str, *, field_label: str) -> str:
    """Validates a ground term using Lean 4 comment/string/char lexing."""
    raw_str = check_no_nul(str(term), field_name=field_label)
    if "\n" in raw_str or "\r" in raw_str:
        raise FormalGateError(
            f"Forbidden newline inside ground witness term for {field_label}: "
            f"{raw_str[:80]!r}.",
            remediation="Pass a single-line ground Lean value.",
            details={
                "field": field_label,
                "term": raw_str[:120]
            })
    cleaned = raw_str.strip()
    if not cleaned:
        raise FormalGateError(
            f"Empty Lean ground term for {field_label}.",
            remediation=f"Supply a non-empty ground value for {field_label}.",
            details={"field": field_label})
    lex = lex_lean_source(cleaned)
    if lex.errors:
        first = lex.errors[0]
        raise FormalGateError(
            f"Malformed literal in ground witness term for {field_label}: "
            f"{first.message}",
            remediation=first.remediation or
            "Close all string, char, raw-string, and comment literals.",
            details={
                "field": field_label,
                "term": cleaned[:120],
                "error_code": first.code,
            })
    if lex.comment_spans or lex.guillemet_count > 0:
        raise FormalGateError(
            f"Forbidden comment or guillemet inside ground witness term for "
            f"{field_label}: {cleaned!r}.",
            remediation="Remove comments (`--`, `/- ... -/`) and guillemets "
            "(`«...»`) from witness arguments.",
            details={
                "field": field_label,
                "term": cleaned[:120]
            })
    san = lex.sanitized_source
    if ";" in san or ":=" in san or _HASH_CMD_RE.search(san):
        raise FormalGateError(
            f"Forbidden syntax inside ground witness term for {field_label}: "
            f"{cleaned!r}.",
            remediation="Pass a single-line ground Lean value without "
            "commands, semicolons, or assignments.",
            details={
                "field": field_label,
                "term": cleaned[:120]
            })
    stack: list[str] = []
    for ch in san:
        if ch in _OPEN_CLOSE:
            stack.append(_OPEN_CLOSE[ch])
        elif ch in _CLOSE_SET:
            if not stack or stack[-1] != ch:
                raise FormalGateError(
                    f"Unbalanced delimiter {ch!r} in ground witness term for "
                    f"{field_label}: {cleaned!r}.",
                    remediation="Balance all parentheses/brackets/braces.",
                    details={
                        "field": field_label,
                        "term": cleaned[:120]
                    })
            stack.pop()
    if stack:
        raise FormalGateError(
            f"Unterminated delimiter in ground witness term for "
            f"{field_label}: {cleaned!r}.",
            remediation="Close all parentheses/brackets/braces.",
            details={
                "field": field_label,
                "term": cleaned[:120]
            })
    for sym in ("λ", "∀", "∃"):
        if sym in san:
            raise FormalGateError(
                f"Forbidden Lean keyword {sym!r} inside ground witness "
                f"term for {field_label}.",
                remediation="Remove escape-hatch/declaration/tactic keywords "
                "from witness arguments.",
                details={
                    "field": field_label,
                    "keyword": sym
                })
    for m in _WORD_RE.finditer(san):
        if m.group(1) in _INJECTION_WORDS:
            raise FormalGateError(
                f"Forbidden Lean keyword {m.group(1)!r} inside ground witness "
                f"term for {field_label}.",
                remediation="Remove escape-hatch/declaration/tactic keywords "
                "from witness arguments.",
                details={
                    "field": field_label,
                    "keyword": m.group(1)
                })
    return cleaned


def _is_single_bracketed(term: str, open_ch: str, close_ch: str) -> bool:
    if not (term.startswith(open_ch) and term.endswith(close_ch)):
        return False
    lex = lex_lean_source(term)
    if lex.errors or lex.comment_spans:
        return False
    san = lex.sanitized_source
    if len(san) != len(term):
        return False
    dep = 0
    for i, ch in enumerate(san):
        if ch == open_ch:
            dep += 1
        elif ch == close_ch:
            dep -= 1
            if dep == 0 and i < len(san) - 1:
                return False
    return dep == 0


def wrap_arg(term: str) -> str:
    """Parenthesizes compound expressions for Lean function application."""
    if _ATOMIC_TERM_RE.match(term):
        return term
    for op, cl in _OPEN_CLOSE.items():
        if _is_single_bracketed(term, op, cl):
            return term
    return f"({term})"


def format_args(args: Sequence[str], *, field_label: str) -> str:
    """Validates and joins ground application arguments."""
    return " ".join(
        wrap_arg(validate_lean_ground_term(a, field_label=field_label))
        for a in args)


def format_app(fn_name: str, args: Sequence[str], *, field_label: str) -> str:
    """Formats `fn_name arg_0 ... arg_n` with validated ground arguments."""
    return f"{fn_name} {format_args(args, field_label=field_label)}"


def check_required_witness_coverage(
    verdict: LeanSyntaxVerdict,
    sensitivity_witnesses: Sequence[LeanSensitivityWitness],
    cardinality_witnesses: Sequence[LeanCardinalityWitness],
    *,
    reset_witness: LeanResetWitness | None,
    fallback_reset_arg: str | None,
    require_sensitivity: bool,
    require_cardinality: bool,
) -> LeanResetWitness | None:
    """Checks witness coverage of all required parameters before running Lean."""
    sens_indices = {w.param_index for w in sensitivity_witnesses}
    if len(sens_indices) != len(sensitivity_witnesses):
        raise FormalGateError(
            "Duplicate param_index entries in sensitivity_witnesses.",
            remediation="Provide at most one sensitivity witness per param.",
            details={"count": len(sensitivity_witnesses)})
    card_indices = {w.param_index for w in cardinality_witnesses}
    if len(card_indices) != len(cardinality_witnesses):
        raise FormalGateError(
            "Duplicate param_index entries in cardinality_witnesses.",
            remediation="Provide at most one cardinality witness per param.",
            details={"count": len(cardinality_witnesses)})
    params = verdict.domain_params
    if reset_witness is not None and (not verdict.is_constant_state_reset or
                                      len(params) != 1):
        raise FormalGateError(
            "LeanResetWitness is only valid for 1-argument constant-state-"
            f"reset specs (got arity={len(params)}, "
            f"is_constant_state_reset={verdict.is_constant_state_reset}).",
            remediation="Use `LeanSensitivityWitness` for non-reset or "
            "multi-argument specs and omit `reset_witness`.",
            details={
                "arity": len(params),
                "is_constant_state_reset": verdict.is_constant_state_reset,
            })
    eff_reset = reset_witness
    if verdict.is_constant_state_reset and eff_reset is None:
        if len(params) == 1 and 0 not in sens_indices and fallback_reset_arg:
            eff_reset = LeanResetWitness(state_value=fallback_reset_arg)
    if require_sensitivity:
        missing: list[str] = []
        pre_ob = verdict.pre_state_obligation
        if pre_ob is not None and pre_ob.is_homogeneous_state_step:
            if verdict.is_constant_state_reset and len(params) == 1:
                if eff_reset is None and 0 not in sens_indices:
                    missing.append(
                        f"param 0 ({params[0].name}: {params[0].type_expr}, "
                        "reset witness)")
            elif 0 not in sens_indices:
                missing.append(
                    f"param 0 ({params[0].name}: {params[0].type_expr})")
        for aux in verdict.auxiliary_obligations:
            if (aux.requires_two_copy_witness and
                    aux.param_index not in sens_indices):
                missing.append(f"param {aux.param_index} ({aux.param_name}: "
                               f"{aux.type_expr})")
        if missing:
            raise FormalGateError(
                "Missing required concrete sensitivity witness(es) for: "
                f"{', '.join(missing)}.",
                remediation="Supply `LeanSensitivityWitness` entries for every "
                "domain parameter (or `LeanResetWitness` for 1-arg constant "
                "resets).",
                details={"missing_params": missing})
    if require_cardinality and verdict.requires_four_witness_cardinality:
        fid = verdict.domain_fidelity
        by_name = {p.name: p.index for p in params}
        missing_c: list[str] = []
        unresolved = False
        if fid is not None:
            for pname in fid.constrained_wide_params:
                pidx = by_name.get(pname)
                if pidx is None:
                    unresolved = True
                elif pidx not in card_indices:
                    missing_c.append(f"param {pidx} ({pname})")
        if fid is None or unresolved or (not fid.constrained_wide_params and
                                         not card_indices):
            wide_params = [p for p in params if p.is_scalar_wide]
            candidates = wide_params or [
                p for p in params if not p.is_finite_domain
            ]
            for p in candidates:
                if p.index not in card_indices:
                    tag = f"param {p.index} ({p.name})"
                    if tag not in missing_c:
                        missing_c.append(tag)
            if not candidates and not card_indices and params:
                missing_c.append(f"param {params[0].index} ({params[0].name})")
        if missing_c:
            raise FormalGateError(
                "Missing required 4-witness pairwise-distinct cardinality "
                f"witness(es) for constrained scalar parameter(s): "
                f"{', '.join(missing_c)}.",
                remediation="Supply `LeanCardinalityWitness` with 4 distinct "
                "ground values satisfying P for each constrained scalar param.",
                details={"missing_cardinality_params": missing_c})
    return eff_reset
