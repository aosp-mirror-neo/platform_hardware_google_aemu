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
"""Pure zero-I/O `NonTrivialOutcome` dispatch and anti-pinning policy checks."""

from __future__ import annotations

from collections.abc import Sequence, Set as AbstractSet
import re
from typing import Final

from lib.formal.lean_syntax_expr import (
    normalize_lean_type,
    split_top_level_apps,
    split_top_level_op,
    strip_head_symbol,
    strip_outer_parens,
    tokenize_lean_expr,
    unwrap_leading_fun,
)
from lib.formal.lean_syntax_types import (
    DomainFidelityCheck,
    LeanParamInfo,
    LeanViolation,
    NonTrivialOutcomeSpec,
    PreconditionAntiPinningVerdict,
)

__PURE_ZERO_IO__: Final[bool] = True

_INT_LIT_RE: Final[re.Pattern[str]] = re.compile(r"^-?\d+$")
_UNSIGNED_HEADS: Final[frozenset[str]] = frozenset(
    {"Nat", "UInt8", "UInt16", "UInt32", "UInt64", "USize", "BitVec", "Fin"})
_MAX_TREE_NODES: Final[int] = 4096


def build_nontrivial_outcome(
    return_type: str,
    param0_type: str,
    *,
    call_expr: str = "fixed_step w",
    state_var_expr: str = "w_1",
    arity: int = 1,
) -> NonTrivialOutcomeSpec:
    """Dispatches `NonTrivialOutcome` formula from `fixed_step` return type."""
    ret = normalize_lean_type(return_type)
    p0 = normalize_lean_type(param0_type)
    head = ret.split()[0].rsplit(".", 1)[-1] if ret else ""
    if head == "Option":
        return NonTrivialOutcomeSpec(ret, p0, "option",
                                     f"({call_expr}).isSome = true", True)
    if head == "Except":
        return NonTrivialOutcomeSpec(ret, p0, "except",
                                     f"({call_expr}).isOk = true", True)
    if ret and p0 and ret == p0:
        return NonTrivialOutcomeSpec(ret, p0, "homogeneous_state",
                                     f"{call_expr} ≠ {state_var_expr}", arity
                                     > 1)
    return NonTrivialOutcomeSpec(ret, p0, "heterogeneous_total", "True", True)


def _has_param(expr: str, param_names: AbstractSet[str]) -> bool:
    toks = tokenize_lean_expr(expr)
    return any((i == 0 or toks[i - 1] != ".") and t in param_names
               for i, t in enumerate(toks))


def _unwrap_bool_eq_true(clause: str) -> str:
    """Unwraps `b = true`, `true = b`, `@Eq Bool b Bool.true`, `decide`."""
    cur = strip_outer_parens(clause)
    for _ in range(4):
        parts = split_top_level_op(cur, ("=",))
        if len(parts) == 2:
            a, b = strip_outer_parens(parts[0]), strip_outer_parens(parts[1])
            if b in ("true", "Bool.true"):
                cur = a
                continue
            if a in ("true", "Bool.true"):
                cur = b
                continue
        apps = split_top_level_apps(cur)
        if apps:
            hd = strip_head_symbol(apps[0]).rsplit(".", 1)[-1]
            if hd == "Eq" and len(apps) >= 3:
                a = strip_outer_parens(apps[-2])
                b = strip_outer_parens(apps[-1])
                if b in ("true", "Bool.true"):
                    cur = a
                    continue
                if a in ("true", "Bool.true"):
                    cur = b
                    continue
            if hd == "decide" and len(apps) >= 2:
                cur = strip_outer_parens(apps[1])
                continue
        break
    return cur


def _match_eq_to_ground(
    clause: str,
    wide: AbstractSet[str],
    all_names: AbstractSet[str],
) -> str | None:
    cur = _unwrap_bool_eq_true(clause)
    if not cur:
        return None
    apps = split_top_level_apps(cur)
    if apps:
        hd = strip_head_symbol(apps[0]).rsplit(".", 1)[-1]
        if hd in ("Eq", "BEq", "beq") and len(apps) >= 3:
            a, b = strip_outer_parens(apps[-2]), strip_outer_parens(apps[-1])
            if a in wide and not _has_param(b, all_names):
                return a
            if b in wide and not _has_param(a, all_names):
                return b
    for op in ("==", "="):
        parts = split_top_level_op(cur, (op,))
        if len(parts) != 2:
            continue
        lhs, rhs = strip_outer_parens(parts[0]), strip_outer_parens(parts[1])
        if lhs in wide and not _has_param(rhs, all_names):
            return lhs
        if rhs in wide and not _has_param(lhs, all_names):
            return rhs
        if rhs in ("0", "nat_lit 0", "(nat_lit 0)"):
            diff = split_top_level_op(lhs, ("-",))
            if len(diff) == 2:
                d0, d1 = (strip_outer_parens(diff[0]),
                          strip_outer_parens(diff[1]))
                if d0 in wide and not _has_param(d1, all_names):
                    return d0
                if d1 in wide and not _has_param(d0, all_names):
                    return d1
    return None


def _match_list_pin(
    clause: str,
    wide: AbstractSet[str],
    all_names: AbstractSet[str],
) -> str | None:
    cur = strip_outer_parens(clause)
    parts = split_top_level_op(cur, ("∈",))
    if len(parts) == 2:
        lhs, rhs = strip_outer_parens(parts[0]), strip_outer_parens(parts[1])
        if (lhs in wide and rhs.startswith("[") and rhs.endswith("]") and
                not _has_param(rhs, all_names)):
            return lhs
    apps = split_top_level_apps(cur)
    if apps:
        hd = strip_head_symbol(apps[0])
        if hd in ("List.mem", "Membership.mem") and len(apps) >= 3:
            a, b = strip_outer_parens(apps[-2]), strip_outer_parens(apps[-1])
            if a in wide and b.startswith("[") and not _has_param(b, all_names):
                return a
            if b in wide and a.startswith("[") and not _has_param(a, all_names):
                return b
    return None


def _split_bool_tree(expr: str, head: str, ops: tuple[str, ...]) -> list[str]:
    """Iteratively flattens `And`/`Or` trees without Python recursion depth."""
    out: list[str] = []
    stack = [expr]
    steps = 0
    while stack:
        steps += 1
        cur = strip_outer_parens(stack.pop())
        if not cur:
            continue
        if steps > _MAX_TREE_NODES:
            out.append(cur)
            continue
        apps = split_top_level_apps(cur)
        if apps:
            hd = strip_head_symbol(apps[0]).rsplit(".", 1)[-1]
            if hd == head and len(apps) == 3:
                stack.append(apps[2])
                stack.append(apps[1])
                continue
        parts = split_top_level_op(cur, ops)
        if len(parts) > 1:
            stack.extend(reversed(parts))
            continue
        out.append(cur)
    return out


def _is_false_lit(expr: str) -> bool:
    norm = strip_head_symbol(strip_outer_parens(expr))
    return norm in ("False", "false", "Bool.false", "¬ True", "Not True",
                    "¬True")


def _bound_literals(
    clauses: Sequence[str],
    wide: AbstractSet[str],
) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    lows: dict[str, set[int]] = {}
    highs: dict[str, set[int]] = {}
    for cl in clauses:
        for op, delta in (("≤", 0), ("<=", 0), ("<", 1)):
            pts = split_top_level_op(cl, (op,))
            if len(pts) == 2:
                a, b = strip_outer_parens(pts[0]), strip_outer_parens(pts[1])
                if b in wide and _INT_LIT_RE.match(a):
                    lows.setdefault(b, set()).add(int(a) + delta)
                if a in wide and _INT_LIT_RE.match(b):
                    highs.setdefault(a, set()).add(int(b) - delta)
        for op, delta in (("≥", 0), (">=", 0), (">", 1)):
            pts = split_top_level_op(cl, (op,))
            if len(pts) == 2:
                a, b = strip_outer_parens(pts[0]), strip_outer_parens(pts[1])
                if a in wide and _INT_LIT_RE.match(b):
                    lows.setdefault(a, set()).add(int(b) + delta)
                if b in wide and _INT_LIT_RE.match(a):
                    highs.setdefault(b, set()).add(int(a) - delta)
    return lows, highs


def evaluate_precondition_anti_pinning(
    precond_body: str,
    params: Sequence[LeanParamInfo],
    *,
    known_enums: AbstractSet[str] = frozenset(),
) -> tuple[PreconditionAntiPinningVerdict, DomainFidelityCheck]:
    """Enforces `PreconditionAntiPinningPolicy` and `DomainFidelityCheck`."""
    fnames, unwrapped = unwrap_leading_fun(
        precond_body, max_params=len(params) if params else None)
    inner = strip_outer_parens(unwrapped)
    is_trivial = strip_head_symbol(inner) in ("", "True")

    pnames = [
        fnames[i] if i < len(fnames) and fnames[i] != "_" else p.name
        for i, p in enumerate(params)
    ]
    all_names = frozenset(pnames) | frozenset(p.name for p in params)
    finite_p = tuple(
        p.name
        for p in params
        if p.is_finite_domain or p.is_bool or p.is_user_enum or p.type_expr in
        known_enums or p.type_expr.rsplit(".", 1)[-1] in known_enums)
    finite_set = frozenset(finite_p)
    # Audit all non-finite types (including wide scalars & non-enum structs).
    pin_targets = frozenset(
        nm for p, nm in zip(params, pnames) if p.name not in finite_set)
    unsigned_by_nm = {
        nm for p, nm in zip(params, pnames)
        if (p.type_expr.split()[0].rsplit(".", 1)[-1] if p.type_expr else ""
           ) in _UNSIGNED_HEADS
    }
    enum_types = frozenset(
        p.type_expr
        for p in params
        if p.is_user_enum or p.is_bool or p.type_expr in known_enums)

    errs: list[LeanViolation] = []
    eq_pin, disj_pin = False, False
    constrained: list[str] = []

    if not is_trivial:
        for p, alias in zip(params, pnames):
            if _has_param(inner, frozenset({p.name, alias})):
                constrained.append(p.name)
        clauses = _split_bool_tree(inner, "And", ("∧", "/\\", "&&"))
        if len(clauses) == 1 and _is_false_lit(clauses[0]) or any(
                _is_false_lit(c) for c in clauses):
            errs.append(
                LeanViolation(
                    "PRECOND_VACUOUS_FALSE",
                    "Precondition contains a literal False conjunct.",
                    token=inner[:80],
                    remediation="Provide a satisfiable precondition."))
        for cl in clauses:
            if (nm := _match_eq_to_ground(cl, pin_targets,
                                          all_names)) is not None:
                eq_pin = True
                errs.append(
                    LeanViolation(
                        "PRECOND_CONSTANT_PINNING",
                        f"Precondition pins scalar parameter {nm} to a "
                        "constant.",
                        token=cl[:80],
                        remediation="Use a relational domain invariant."))
                continue
            if (nm := _match_list_pin(cl, pin_targets, all_names)) is not None:
                disj_pin = True
                errs.append(
                    LeanViolation(
                        "PRECOND_FINITE_DISJUNCTION_PINNING",
                        f"Precondition restricts scalar parameter {nm} to a "
                        "finite list.",
                        token=cl[:80],
                        remediation="Replace list enumeration with invariant."))
                continue
            disjs = _split_bool_tree(cl, "Or", ("∨", "\\/", "||"))
            if len(disjs) > 1:
                active = [d for d in disjs if not _is_false_lit(d)]
                if not active:
                    errs.append(
                        LeanViolation(
                            "PRECOND_VACUOUS_FALSE",
                            "Precondition disjunction reduces to False.",
                            token=cl[:80],
                            remediation="Provide a satisfiable precondition."))
                    continue
                pins = [
                    _match_eq_to_ground(d, pin_targets, all_names)
                    for d in active
                ]
                if all(x is not None for x in pins) and len(set(pins)) == 1:
                    disj_pin = True
                    errs.append(
                        LeanViolation(
                            "PRECOND_FINITE_DISJUNCTION_PINNING",
                            f"Precondition pins scalar parameter {pins[0]} to "
                            "a finite constant disjunction.",
                            token=cl[:80],
                            remediation="Avoid enumerating fixed constants."))
        lows, highs = _bound_literals(clauses, pin_targets)
        for nm in sorted(set(lows) | set(highs)):
            if nm in lows and nm in highs:
                lo, hi = max(lows[nm]), min(highs[nm])
                if lo > hi or (hi - lo) < 3:
                    eq_pin = True
                    errs.append(
                        LeanViolation(
                            "PRECOND_CONSTANT_PINNING",
                            f"Precondition narrows {nm} to fewer than 4 "
                            f"values ([{lo}, {hi}]).",
                            token=nm,
                            remediation="Allow at least four distinct values."))
            elif nm in highs and nm in unsigned_by_nm and min(highs[nm]) < 3:
                eq_pin = True
                errs.append(
                    LeanViolation(
                        "PRECOND_CONSTANT_PINNING",
                        f"Precondition caps unsigned {nm} below 4 distinct "
                        f"values (<= {min(highs[nm])}).",
                        token=nm,
                        remediation="Allow at least four distinct values."))

    c_wide = tuple(p.name
                   for p in params
                   if p.name in constrained and p.name not in finite_set)
    needs_four = (not is_trivial) and bool(c_wide)
    restricted = (not is_trivial) or bool(finite_p)
    notes: list[str] = []
    if not is_trivial:
        notes.append("Non-trivial precondition requires Stage 2 scope audit.")
    if finite_p:
        notes.append("Finite enum or Bool domain requires Stage 2 audit.")
    if needs_four:
        notes.append("Verify 4 pairwise-distinct ground witnesses under P.")

    verdict = PreconditionAntiPinningVerdict(not errs,
                                             is_trivial, eq_pin, disj_pin,
                                             tuple(constrained), needs_four,
                                             tuple(errs))
    fidelity = DomainFidelityCheck(restricted, not is_trivial, finite_p,
                                   enum_types, c_wide, needs_four, tuple(errs),
                                   tuple(notes))
    return verdict, fidelity
