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
_MAX_WITNESS_UNWRAP_DEPTH: Final[int] = 16
_LEADING_FORALL_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:∀|forall(?![A-Za-z0-9_']))"
)
_LEADING_EXISTS_RE: Final[re.Pattern[str]] = re.compile(
    r"^exists(?![A-Za-z0-9_'])"
)
_LEADING_LAMBDA_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:fun|λ)(?![A-Za-z0-9_'])"
)
_FORBIDDEN_WITNESS_WRAPPER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:let|fun|λ|match|have)(?![A-Za-z0-9_'])"
)


def extract_inductive_prop_head(type_expr: str) -> str:
    """Returns canonical inductive ground `Prop` head using Lean precedence."""
    cur = strip_outer_parens(type_expr.strip())
    if not cur or _LEADING_FORALL_RE.match(cur):
        return ""
    if find_depth0_arrow(cur)[0] >= 0:
        return ""
    if cur.startswith("∃") or _LEADING_EXISTS_RE.match(cur):
        return "Exists"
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


def _check_app_reflexivity(cur: str, label: str) -> LeanViolation | None:
    apps = split_top_level_apps(cur)
    if len(apps) < 3:
        return None
    raw_hd = strip_head_symbol(apps[0])
    if "." in raw_hd and not raw_hd.startswith(("Init.", "Prelude.")):
        return None
    hd = raw_hd.rsplit(".", 1)[-1]
    if hd in ("Eq", "Iff") and _eq_norm(apps[-2]) == _eq_norm(apps[-1]):
        return LeanViolation(
            "REFLEXIVE_CONCLUSION",
            f"Reflexive {hd} relation in {label} is forbidden.",
            token=cur[:80],
            remediation="Replace reflexive goal with real property.",
        )
    return None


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
        return LeanViolation(
            "TRIVIAL_TRUE_CONCLUSION",
            f"Trivial literal True {label} is forbidden.",
            token="True",
            remediation="Prove a non-trivial invariant.",
        )
    app_violation = _check_app_reflexivity(cur, label)
    if app_violation is not None:
        return app_violation
    for ops, kind in ((("=",), "equality"), (("↔", "<->"), "biconditional")):
        parts = split_top_level_op(cur, ops)
        if len(parts) == 2 and _eq_norm(parts[0]) == _eq_norm(parts[1]):
            return LeanViolation(
                "REFLEXIVE_CONCLUSION",
                f"Reflexive {kind} in {label} is forbidden.",
                token=cur[:80],
                remediation="Prove a genuine non-reflexive relation.",
            )
    return None


def _expand_prop_compound(
    cur: str,
    depth: int,
    stack: list[tuple[str, int]],
) -> None:
    for ops in (("↔", "<->"), ("∨", "\\/"), ("∧", "/\\")):
        pts = split_top_level_op(cur, ops)
        if len(pts) > 1:
            stack.extend((p, depth + 1) for p in reversed(pts))
            return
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
        if _LEADING_LAMBDA_RE.match(cur):
            errs.append(
                LeanViolation(
                    "PROP_ALIAS_EXTRA_LAMBDA",
                    f"Prop helper {decl_name} hides an excess lambda.",
                    token=decl_name,
                    remediation="Do not wrap arrows inside Prop alias.",
                )
            )
            continue
        if _LEADING_FORALL_RE.match(cur):
            errs.append(
                LeanViolation(
                    "PROP_ALIAS_QUANTIFIER_HIDING",
                    f"Prop alias {decl_name} hides universal quantifier.",
                    token=decl_name,
                    remediation="Put binders on the theorem header.",
                )
            )
            continue
        if find_depth0_arrow(cur)[0] >= 0:
            errs.append(
                LeanViolation(
                    "PROP_ALIAS_ARROW_HIDING",
                    f"Prop alias {decl_name} hides an implication arrow.",
                    token=decl_name,
                    remediation="Declare hypotheses explicitly.",
                )
            )
            continue
        _expand_prop_compound(cur, depth, stack)


def validate_prop_alias_body(
    decl: LeanPrintDecl,
    *,
    allow_trivial_true: bool = False,
) -> tuple[LeanViolation, ...]:
    """Validates unfolded `#print` body of a `def`/`abbrev` Prop helper."""
    tele = parse_theorem_telescope(decl.type_expr, name=decl.name)
    if normalize_lean_type(tele.body_type) != "Prop" or not decl.value_expr:
        return ()
    _, inner = unwrap_leading_fun(
        decl.value_expr.strip(), max_params=tele.arity
    )
    inner = strip_outer_parens(inner)
    errs: list[LeanViolation] = []
    _scan_prop_subclauses(inner, decl.name, errs)
    refl = validate_conclusion_not_reflexive(inner, label=decl.name)
    if refl is not None and not (
        allow_trivial_true and refl.code == "TRIVIAL_TRUE_CONCLUSION"
    ):
        errs.append(refl)
    return tuple(errs)


def _step_witness_spine(
    cur: str,
    *,
    goal_head: str,
    allow_and_intro_root: bool,
) -> tuple[list[str], bool]:
    """Peels one outer witness wrapper (`⟨...⟩`, `Exists.intro`, `id`, or `And.intro`).

    Accepts both implicit-elided and `@`-explicit Lean application arities
    (3 or 5 tokens for `Exists.intro`/`And.intro`, 2 or 3 tokens for `id`).
    """
    if (
        cur.startswith("⟨")
        and find_matching_delim(cur, 0) == len(cur) - 1
        and (goal_head == "Exists" or allow_and_intro_root)
    ):
        parts = split_top_level_op(cur[1:-1], (",",))
        if len(parts) >= 2:
            if goal_head == "Exists":
                return [strip_outer_parens(parts[-1])], True
            return [strip_outer_parens(p) for p in parts], True
    apps = split_top_level_apps(cur)
    hd = strip_head_symbol(apps[0]) if apps else ""
    if hd == "Exists.intro" and len(apps) in (3, 5):
        return [strip_outer_parens(apps[-1])], True
    if hd in ("id", "Function.id") and len(apps) in (2, 3):
        return [strip_outer_parens(apps[-1])], True
    if allow_and_intro_root and hd == "And.intro" and len(apps) in (3, 5):
        return [strip_outer_parens(apps[-2]), strip_outer_parens(apps[-1])], True
    return [cur], False


def _unwrap_witness_spines(
    value_expr: str,
    *,
    goal_head: str,
    allow_and_intro_root: bool = False,
) -> list[str]:
    """Unwraps outer `@Exists.intro`/`@id` (and `@And.intro` iff permitted)."""
    resolved: list[str] = []
    stack: list[tuple[str, int]] = [(strip_outer_parens(value_expr), 0)]
    while stack:
        cur, depth = stack.pop()
        if depth >= _MAX_WITNESS_UNWRAP_DEPTH:
            resolved.append(cur)
            continue
        stepped, did_step = _step_witness_spine(
            cur,
            goal_head=goal_head,
            allow_and_intro_root=allow_and_intro_root,
        )
        if not did_step:
            resolved.append(cur)
            continue
        stack.extend((item, depth + 1) for item in reversed(stepped))
    return resolved


def _validate_single_witness_spine(
    decl_name: str,
    spine: str,
    *,
    want: str,
    expected_target_arity: int,
) -> LeanViolation | None:
    if _FORBIDDEN_WITNESS_WRAPPER_RE.match(spine):
        return LeanViolation(
            "WITNESS_ROOT_SPINE_FORBIDDEN_WRAPPER",
            f"Witness {decl_name} wraps target in forbidden form.",
            token=spine[:40],
            remediation="Apply target at witness root spine.",
        )
    apps = split_top_level_apps(spine)
    actual = strip_head_symbol(apps[0]) if apps else ""
    if actual != want:
        return LeanViolation(
            "WITNESS_ROOT_SPINE_MISMATCH",
            f"Witness {decl_name} root is "
            f"{actual or '<empty>'}, expected {want}.",
            token=actual,
            remediation="Instantiate target directly at root.",
        )
    if len(apps) - 1 != expected_target_arity:
        return LeanViolation(
            "WITNESS_ARITY_MISMATCH",
            f"Witness {decl_name} applies {want} to "
            f"{len(apps) - 1} arg(s); expected "
            f"{expected_target_arity}.",
            token=want,
            remediation="Saturate all binder arguments.",
        )
    return None


def _validate_witness_target(
    decl_name: str,
    body: str,
    head: str,
    *,
    target_name: str,
    expected_target_arity: int,
    allow_and_intro_root: bool,
) -> LeanViolation | None:
    spines = _unwrap_witness_spines(
        body, goal_head=head, allow_and_intro_root=allow_and_intro_root
    )
    want = strip_guillemets(target_name).lstrip("@").strip()
    if allow_and_intro_root and len(spines) > 1:
        matched = [
            sp
            for sp in spines
            if (apps := split_top_level_apps(sp))
            and strip_head_symbol(apps[0]) == want
            and len(apps) - 1 == expected_target_arity
        ]
        if not matched:
            return LeanViolation(
                "WITNESS_ROOT_SPINE_MISMATCH",
                f"Witness {decl_name} conjunction has no saturated "
                f"root call to {want} ({expected_target_arity} args).",
                token=want,
                remediation=f"Include a direct saturated call to {want}.",
            )
        return None
    return _validate_single_witness_spine(
        decl_name,
        spines[0] if spines else "",
        want=want,
        expected_target_arity=expected_target_arity,
    )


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
        return False, (
            LeanViolation(
                "MALFORMED_WITNESS_PRINT",
                str(exc),
                remediation="Pass output of pp.explicit #print <Witness>.",
            ),
        )
    errs: list[LeanViolation] = []
    tele = parse_theorem_telescope(decl.type_expr, name=decl.name)
    if tele.arity != 0:
        errs.append(
            LeanViolation(
                "WITNESS_NOT_PI_FREE",
                f"Witness {decl.name} must have arity 0; found {tele.arity}.",
                token=decl.name,
                remediation="Remove binders and arrows from witness type.",
            )
        )
    head = extract_inductive_prop_head(decl.type_expr)
    if not head:
        errs.append(
            LeanViolation(
                "WITNESS_NON_INDUCTIVE_HEAD",
                f"Witness {decl.name} lacks a ground inductive head.",
                token=decl.type_expr[:60],
                remediation="Use And, Exists, Eq, Ne, Not, Or, or Iff.",
            )
        )
    refl = validate_conclusion_not_reflexive(decl.type_expr, label=decl.name)
    if refl is not None and refl.code == "REFLEXIVE_CONCLUSION":
        errs.append(refl)
    body = strip_outer_parens(decl.value_expr)
    if _LEADING_LAMBDA_RE.match(body) and head not in (
        "Not",
        "Ne",
    ):
        errs.append(
            LeanViolation(
                "WITNESS_LEADING_LAMBDA",
                f"Witness {decl.name} begins with a lambda.",
                token=decl.name,
                remediation="Avoid wrapping hidden arrows.",
            )
        )
    if target_name is not None and expected_target_arity is not None:
        target_err = _validate_witness_target(
            decl.name,
            body,
            head,
            target_name=target_name,
            expected_target_arity=expected_target_arity,
            allow_and_intro_root=allow_and_intro_root,
        )
        if target_err is not None:
            errs.append(target_err)
    return not errs, tuple(errs)


__all__ = [
    "extract_inductive_prop_head",
    "validate_conclusion_not_reflexive",
    "validate_ground_witness_print",
    "validate_prop_alias_body",
]
