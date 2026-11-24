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
"""Pure zero-I/O Prop-alias, reflexivity, and ground witness validators."""

from __future__ import annotations

import re
from typing import Final

from lib.formal.lean_syntax_constants import GROUND_INDUCTIVE_HEADS
from lib.formal.lean_syntax_decls import parse_print_declaration
from lib.formal.lean_syntax_expr import (
    find_depth0_arrow,
    find_matching_delim,
    normalize_lean_type,
    split_top_let,
    split_top_level_apps,
    split_top_level_op,
    strip_head_symbol,
    strip_outer_parens,
    unwrap_leading_fun,
)
from lib.formal.lean_syntax_lexer import strip_guillemets
from lib.formal.lean_syntax_telescope import parse_theorem_telescope
from lib.formal.lean_syntax_types import LeanPrintDecl, LeanViolation

__PURE_ZERO_IO__: Final[bool] = True

_MAX_PROP_DEPTH: Final[int] = 64


def extract_inductive_prop_head(type_expr: str) -> str:
    """Returns canonical inductive ground `Prop` head using Lean precedence."""
    cur = strip_outer_parens(type_expr.strip())
    if not cur or re.match(r"^(?:∀|forall(?![A-Za-z0-9_']))", cur):
        return ""
    if find_depth0_arrow(cur)[0] >= 0:
        return ""
    if cur.startswith("∃") or re.match(r"^exists(?![A-Za-z0-9_'])", cur):
        return "Exists"
    # Low-to-high precedence: `↔` < `∨` < `∧` < `¬` < `≠`/`=`.
    for ops, label in ((("↔", "<->"), "Iff"), (("∨", "\\/"), "Or"),
                       (("∧", "/\\"), "And")):
        if len(split_top_level_op(cur, ops)) > 1:
            return label
    if cur.startswith("¬"):
        return "Not"
    for ops, label in ((("≠", "!="), "Ne"), (("=",), "Eq")):
        if len(split_top_level_op(cur, ops)) > 1:
            return label
    apps = split_top_level_apps(cur)
    raw = strip_head_symbol(apps[0]) if apps else ""
    if "." in raw and not raw.startswith(("Init.", "Prelude.")):
        return ""
    head = raw.rsplit(".", 1)[-1]
    return head if head in GROUND_INDUCTIVE_HEADS else ""


def _eq_norm(expr: str) -> str:
    return " ".join(strip_outer_parens(strip_head_symbol(expr)).split())


def validate_conclusion_not_reflexive(
    type_expr: str,
    *,
    label: str = "conclusion",
) -> LeanViolation | None:
    """Rejects literal `True` and syntactically reflexive `x = x` goals."""
    cur = strip_outer_parens(type_expr.strip())
    while (let_split := split_top_let(cur)) is not None:
        cur = strip_outer_parens(let_split[2])
    if strip_head_symbol(cur) == "True":
        return LeanViolation("TRIVIAL_TRUE_CONCLUSION",
                             f"Trivial literal True {label} is forbidden.",
                             token="True",
                             remediation="Prove a non-trivial invariant.")
    apps = split_top_level_apps(cur)
    if apps:
        raw_hd = strip_head_symbol(apps[0])
        if ("." not in raw_hd or raw_hd.startswith(("Init.", "Prelude."))):
            hd = raw_hd.rsplit(".", 1)[-1]
            if hd in ("Eq", "Iff") and len(apps) >= 3:
                if _eq_norm(apps[-2]) == _eq_norm(apps[-1]):
                    return LeanViolation(
                        "REFLEXIVE_CONCLUSION",
                        f"Reflexive {hd} relation in {label} is forbidden.",
                        token=cur[:80],
                        remediation="Replace reflexive goal with real property."
                    )
    for ops, kind in ((("=",), "equality"), (("↔", "<->"), "biconditional")):
        parts = split_top_level_op(cur, ops)
        if len(parts) == 2 and _eq_norm(parts[0]) == _eq_norm(parts[1]):
            return LeanViolation(
                "REFLEXIVE_CONCLUSION",
                f"Reflexive {kind} in {label} is forbidden.",
                token=cur[:80],
                remediation="Prove a genuine non-reflexive relation.")
    return None


def _scan_prop_subclauses(
    expr: str,
    decl_name: str,
    errs: list[LeanViolation],
) -> None:
    """Iteratively inspects compound `And`/`Or`/`Iff`/`let` Prop subclauses."""
    stack: list[tuple[str, int]] = [(expr, 0)]
    steps = 0
    while stack and steps < 512:
        steps += 1
        raw, depth = stack.pop()
        cur = strip_outer_parens(raw)
        if not cur or depth > _MAX_PROP_DEPTH:
            continue
        if (let_sp := split_top_let(cur)) is not None:
            stack.append((let_sp[2], depth + 1))
            continue
        if re.match(r"^(?:fun|λ)(?![A-Za-z0-9_'])", cur):
            errs.append(
                LeanViolation(
                    "PROP_ALIAS_EXTRA_LAMBDA",
                    f"Prop helper {decl_name} hides an excess lambda.",
                    token=decl_name,
                    remediation="Do not wrap arrows inside Prop alias."))
            continue
        if re.match(r"^(?:∀|forall(?![A-Za-z0-9_']))", cur):
            errs.append(
                LeanViolation(
                    "PROP_ALIAS_QUANTIFIER_HIDING",
                    f"Prop alias {decl_name} hides universal quantifier.",
                    token=decl_name,
                    remediation="Put binders on the theorem header."))
            continue
        if find_depth0_arrow(cur)[0] >= 0:
            errs.append(
                LeanViolation(
                    "PROP_ALIAS_ARROW_HIDING",
                    f"Prop alias {decl_name} hides an implication arrow.",
                    token=decl_name,
                    remediation="Declare hypotheses explicitly."))
            continue
        for ops in (("↔", "<->"), ("∨", "\\/"), ("∧", "/\\")):
            pts = split_top_level_op(cur, ops)
            if len(pts) > 1:
                for p in reversed(pts):
                    stack.append((p, depth + 1))
                break
        else:
            apps = split_top_level_apps(cur)
            if apps:
                hd = strip_head_symbol(apps[0]).rsplit(".", 1)[-1]
                if hd in ("And", "Or", "Iff") and len(apps) == 3:
                    stack.append((apps[2], depth + 1))
                    stack.append((apps[1], depth + 1))
                elif hd == "Not" and len(apps) == 2:
                    stack.append((apps[1], depth + 1))
            if cur.startswith("¬"):
                stack.append((cur[1:].strip(), depth + 1))


def validate_prop_alias_body(
    decl: LeanPrintDecl,
    *,
    allow_trivial_true: bool = False,
) -> tuple[LeanViolation, ...]:
    """Validates unfolded `#print` body of a `def`/`abbrev` Prop helper."""
    tele = parse_theorem_telescope(decl.type_expr, name=decl.name)
    if normalize_lean_type(tele.body_type) != "Prop" or not decl.value_expr:
        return ()
    _, inner = unwrap_leading_fun(decl.value_expr.strip(),
                                  max_params=tele.arity)
    inner = strip_outer_parens(inner)
    errs: list[LeanViolation] = []
    _scan_prop_subclauses(inner, decl.name, errs)
    refl = validate_conclusion_not_reflexive(inner, label=decl.name)
    if refl is not None and not (allow_trivial_true and
                                 refl.code == "TRIVIAL_TRUE_CONCLUSION"):
        errs.append(refl)
    return tuple(errs)


def _unwrap_witness_spines(
    value_expr: str,
    *,
    goal_head: str,
    allow_and_intro_root: bool = False,
) -> list[str]:
    """Unwraps outer `@Exists.intro`/`@id` (and `@And.intro` iff permitted)."""
    frontier = [strip_outer_parens(value_expr)]
    for _ in range(16):
        next_f: list[str] = []
        changed = False
        for cur in frontier:
            if (cur.startswith("⟨") and
                    find_matching_delim(cur, 0) == len(cur) - 1 and
                (goal_head == "Exists" or allow_and_intro_root)):
                parts = split_top_level_op(cur[1:-1], (",",))
                if len(parts) >= 2:
                    if goal_head == "Exists":
                        next_f.append(strip_outer_parens(parts[-1]))
                    else:
                        next_f.extend(strip_outer_parens(p) for p in parts)
                    changed = True
                    continue
            apps = split_top_level_apps(cur)
            hd = strip_head_symbol(apps[0]) if apps else ""
            if hd == "Exists.intro" and len(apps) in (3, 5):
                next_f.append(strip_outer_parens(apps[-1]))
                changed = True
            elif hd in ("id", "Function.id") and len(apps) in (2, 3):
                next_f.append(strip_outer_parens(apps[-1]))
                changed = True
            elif (allow_and_intro_root and hd == "And.intro" and
                  len(apps) in (3, 5)):
                next_f.append(strip_outer_parens(apps[-2]))
                next_f.append(strip_outer_parens(apps[-1]))
                changed = True
            else:
                next_f.append(cur)
        frontier = next_f
        if not changed:
            break
    return frontier


def validate_ground_witness_print(
    witness_print: str,
    *,
    target_name: str | None = None,
    expected_target_arity: int | None = None,
    allow_and_intro_root: bool = False,
) -> tuple[bool, tuple[LeanViolation, ...]]:
    """Validates right-of-`:` `Pi`-free `#print` witness header and spine."""
    try:
        decl = parse_print_declaration(witness_print)
    except ValueError as exc:
        return False, (LeanViolation(
            "MALFORMED_WITNESS_PRINT",
            str(exc),
            remediation="Pass output of pp.explicit #print <Witness>.",
        ),)
    errs: list[LeanViolation] = []
    tele = parse_theorem_telescope(decl.type_expr, name=decl.name)
    if tele.arity != 0:
        errs.append(
            LeanViolation(
                "WITNESS_NOT_PI_FREE",
                f"Witness {decl.name} must have arity 0; found {tele.arity}.",
                token=decl.name,
                remediation="Remove binders and arrows from witness type."))
    head = extract_inductive_prop_head(decl.type_expr)
    if not head:
        errs.append(
            LeanViolation(
                "WITNESS_NON_INDUCTIVE_HEAD",
                f"Witness {decl.name} lacks a ground inductive head.",
                token=decl.type_expr[:60],
                remediation="Use And, Exists, Eq, Ne, Not, Or, or Iff."))
    refl = validate_conclusion_not_reflexive(decl.type_expr, label=decl.name)
    if refl is not None and refl.code == "REFLEXIVE_CONCLUSION":
        errs.append(refl)
    body = strip_outer_parens(decl.value_expr)
    if re.match(r"^(?:fun|λ)(?![A-Za-z0-9_'])",
                body) and head not in ("Not", "Ne"):
        errs.append(
            LeanViolation("WITNESS_LEADING_LAMBDA",
                          f"Witness {decl.name} begins with a lambda.",
                          token=decl.name,
                          remediation="Avoid wrapping hidden arrows."))
    if target_name is not None and expected_target_arity is not None:
        spines = _unwrap_witness_spines(
            body, goal_head=head, allow_and_intro_root=allow_and_intro_root)
        want = strip_guillemets(target_name).lstrip("@").strip()
        if allow_and_intro_root and len(spines) > 1:
            matched = [
                sp for sp in spines
                if (apps := split_top_level_apps(sp)) and strip_head_symbol(
                    apps[0]) == want and len(apps) - 1 == expected_target_arity
            ]
            if not matched:
                errs.append(
                    LeanViolation(
                        "WITNESS_ROOT_SPINE_MISMATCH",
                        f"Witness {decl.name} conjunction has no saturated "
                        f"root call to {want} ({expected_target_arity} args).",
                        token=want,
                        remediation="Include a direct saturated call to "
                        f"{want}."))
        else:
            spine = spines[0] if spines else ""
            if re.match(r"^(?:let|fun|λ|match|have)(?![A-Za-z0-9_'])", spine):
                errs.append(
                    LeanViolation(
                        "WITNESS_ROOT_SPINE_FORBIDDEN_WRAPPER",
                        f"Witness {decl.name} wraps target in forbidden form.",
                        token=spine[:40],
                        remediation="Apply target at witness root spine."))
            else:
                apps = split_top_level_apps(spine)
                actual = strip_head_symbol(apps[0]) if apps else ""
                if actual != want:
                    errs.append(
                        LeanViolation(
                            "WITNESS_ROOT_SPINE_MISMATCH",
                            f"Witness {decl.name} root is "
                            f"{actual or '<empty>'}, expected {want}.",
                            token=actual,
                            remediation="Instantiate target directly at root."))
                elif len(apps) - 1 != expected_target_arity:
                    errs.append(
                        LeanViolation(
                            "WITNESS_ARITY_MISMATCH",
                            f"Witness {decl.name} applies {want} to "
                            f"{len(apps) - 1} arg(s); expected "
                            f"{expected_target_arity}.",
                            token=want,
                            remediation="Saturate all binder arguments."))
    return not errs, tuple(errs)
