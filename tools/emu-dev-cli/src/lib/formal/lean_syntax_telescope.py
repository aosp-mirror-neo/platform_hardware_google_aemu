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
"""Pure zero-I/O Pi telescope parser and parameter type classifier."""

from __future__ import annotations

from collections.abc import Set as AbstractSet
import re
from typing import Final

from lib.formal.lean_syntax_constants import WIDE_SCALAR_TYPE_HEADS
from lib.formal.lean_syntax_decls import (
    PRINT_HEAD_RE,
    expand_binder,
    find_double_brace_end,
    parse_print_declaration,
)
from lib.formal.lean_syntax_expr import (
    CLOSE_DELIMS,
    OPEN_DELIMS,
    find_depth0_arrow,
    find_depth0_colon,
    find_matching_delim,
    normalize_lean_type,
    strip_outer_parens,
)
from lib.formal.lean_syntax_lexer import strip_guillemets
from lib.formal.lean_syntax_types import (
    LeanBinder,
    LeanParamInfo,
    LeanTheoremTelescope,
    LeanViolation,
)

__PURE_ZERO_IO__: Final[bool] = True

_WIDTH_ARG: Final[str] = (
    r"(?:\(\s*nat_lit\s+(\d+)\s*\)|"
    r"\(\s*@?OfNat\.ofNat\s+Nat\s+(?:\(?\s*nat_lit\s+(\d+)\s*\)?|(\d+))"
    r"[^()]*\)|\(\s*(\d+)\s*\)|(\d+))")
_BITVEC_RE: Final[re.Pattern[str]] = re.compile(
    rf"^(?:[A-Za-z0-9_']+\.)*BitVec(?![A-Za-z0-9_'])(?:\s+{_WIDTH_ARG})?")
_FIN_RE: Final[re.Pattern[str]] = re.compile(
    rf"^(?:[A-Za-z0-9_']+\.)*Fin(?![A-Za-z0-9_'])(?:\s+{_WIDTH_ARG})?")

_KIND_MAP: Final[dict[str, str]] = {
    "(": "explicit",
    "{": "implicit",
    "⦃": "strict_implicit",
    "[": "instance",
}


def _extract_literal_width(match: re.Match[str]) -> int | None:
    for grp in match.groups():
        if grp is not None:
            return int(grp)
    return None


def _has_depth0_subtype_sep(inner: str) -> bool:
    """Returns True when `{x : T // P}` has a depth-0 `//` subtype divider."""
    dep = 0
    for i in range(len(inner) - 1):
        c = inner[i]
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
        elif dep == 0 and inner[i:i + 2] == "//":
            return True
    return False


def _consume_forall(text: str) -> tuple[list[LeanBinder], str] | None:
    m = re.match(r"^(?:∀|forall(?![A-Za-z0-9_']))\s*", text)
    if not m:
        return None
    rest, dep, comma = text[m.end():], 0, -1
    for i, c in enumerate(rest):
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
        elif dep == 0 and c == ",":
            comma = i
            break
    if comma < 0:
        return None
    hdr, tail = rest[:comma].strip(), rest[comma + 1:].strip()
    out: list[LeanBinder] = []
    pos, n = 0, len(hdr)
    while pos < n:
        while pos < n and hdr[pos].isspace():
            pos += 1
        if pos >= n:
            break
        if hdr.startswith("{{", pos):
            end = find_double_brace_end(hdr, pos)
            if end < 0:
                break
            out.extend(expand_binder(hdr[pos + 2:end], "strict_implicit"))
            pos = end + 2
        elif hdr[pos] in _KIND_MAP:
            end = find_matching_delim(hdr, pos)
            if end < 0:
                break
            out.extend(expand_binder(hdr[pos + 1:end], _KIND_MAP[hdr[pos]]))
            pos = end + 1
        else:
            # Consume bare binder chunk up to the next explicit/implicit group.
            stop = pos
            saw_colon = False
            while stop < n:
                ch = hdr[stop]
                if ch == ":" and not saw_colon:
                    saw_colon = True
                    stop += 1
                    continue
                if ch in _KIND_MAP and not saw_colon:
                    break
                stop += 1
            chunk = hdr[pos:stop].strip()
            if chunk:
                if saw_colon:
                    out.extend(expand_binder(chunk, "explicit"))
                else:
                    for tok in chunk.split():
                        out.append(LeanBinder(tok, "_", "explicit", True,
                                              False))
            if stop == pos:
                break
            pos = stop
    return out, tail


def parse_theorem_telescope(
    source_or_type: str,
    *,
    name: str = "",
) -> LeanTheoremTelescope:
    """Computes the exact delimiter-depth-0 Pi telescope and arity."""
    cleaned = strip_guillemets(source_or_type).strip()
    mods: tuple[str, ...] = ()
    dname, type_expr = name, cleaned
    if PRINT_HEAD_RE.match(cleaned):
        decl = parse_print_declaration(cleaned)
        dname = dname or decl.name
        mods, type_expr = decl.modifiers, decl.type_expr
    binders: list[LeanBinder] = []
    anon, cur = 0, strip_outer_parens(type_expr)
    while cur:
        got = _consume_forall(cur)
        if got is not None:
            grp, cur = got
            binders.extend(grp)
            cur = strip_outer_parens(cur)
            continue
        ai, w = find_depth0_arrow(cur)
        if ai < 0:
            break
        dom = cur[:ai].strip()
        cur = strip_outer_parens(cur[ai + w:].strip())
        if (dom.startswith("{{") and
                find_double_brace_end(dom, 0) == len(dom) - 2):
            binders.extend(expand_binder(dom[2:-2], "strict_implicit"))
        elif (len(dom) >= 2 and dom[0] in _KIND_MAP and
              find_matching_delim(dom, 0) == len(dom) - 1 and
              not (dom[0] == "{" and _has_depth0_subtype_sep(dom[1:-1])) and
              (dom[0] == "[" or find_depth0_colon(dom[1:-1]) >= 0)):
            binders.extend(expand_binder(dom[1:-1], _KIND_MAP[dom[0]]))
        else:
            binders.append(
                LeanBinder(f"_param_{anon}", dom, "arrow", True, False, True))
            anon += 1
    return LeanTheoremTelescope(dname, tuple(binders), cur, mods, type_expr)


def classify_param_type(
        type_expr: str,
        *,
        index: int,
        name: str,
        known_enums: AbstractSet[str] = frozenset(),
) -> LeanParamInfo:
    """Classifies a parameter type as `Bool`/finite enum vs wide scalar."""
    norm = normalize_lean_type(type_expr)
    head = norm.split()[0].rsplit(".", 1)[-1] if norm else ""
    is_bool = head == "Bool"
    is_enum = norm in known_enums or head in known_enums
    if is_bool or is_enum or head in ("Unit", "Empty", "PUnit", "PEmpty"):
        return LeanParamInfo(index, name, norm, is_bool, is_enum, True, False)
    if (bm := _BITVEC_RE.match(norm)):
        w = _extract_literal_width(bm)
        finite = w is not None and w <= 1
        return LeanParamInfo(index,
                             name,
                             norm,
                             is_finite_domain=finite,
                             is_scalar_wide=not finite)
    if (fm := _FIN_RE.match(norm)):
        b = _extract_literal_width(fm)
        finite = b is not None and b < 4
        return LeanParamInfo(index,
                             name,
                             norm,
                             is_finite_domain=finite,
                             is_scalar_wide=not finite)
    return LeanParamInfo(index,
                         name,
                         norm,
                         is_scalar_wide=head in WIDE_SCALAR_TYPE_HEADS)


def extract_pi_domain_params(
    signature_or_print: str,
    *,
    known_enums: AbstractSet[str] = frozenset(),
) -> tuple[tuple[LeanParamInfo, ...], str]:
    """Derives explicit domain parameter info and return type from Pi type."""
    tele = parse_theorem_telescope(signature_or_print)
    infos = tuple(
        classify_param_type(
            b.type_expr, index=i, name=b.name, known_enums=known_enums)
        for i, b in enumerate(tele.explicit_binders))
    return infos, normalize_lean_type(tele.body_type)


def check_zero_implicit_prefix_binders(
    telescope: LeanTheoremTelescope,
    *,
    label: str = "",
) -> tuple[LeanViolation, ...]:
    """Rejects implicit `{...}`, strict-implicit `⦃...⦄`, and `[...]` args."""
    tgt = label or telescope.name or "declaration"
    errs: list[LeanViolation] = []
    for b in telescope.binders:
        if b.kind in ("implicit", "strict_implicit"):
            errs.append(
                LeanViolation(
                    "IMPLICIT_BINDER_FORBIDDEN",
                    f"Signature of {tgt} has {b.kind} binder {b.name}.",
                    token=b.name,
                    remediation="Use explicit parameters on bridge signatures.")
            )
        elif b.is_typeclass:
            errs.append(
                LeanViolation(
                    "INSTANCE_BINDER_FORBIDDEN",
                    f"Signature of {tgt} has instance binder {b.type_expr}.",
                    token=b.type_expr,
                    remediation="Remove synthesized typeclass hypotheses."))
    return tuple(errs)
