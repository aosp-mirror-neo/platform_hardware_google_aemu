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
"""Pure zero-I/O alias inliner and lexically scoped α-normalizer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from lib.formal.lean_syntax_expr import (
    CLOSE_DELIMS,
    IDENT_RE,
    OPEN_DELIMS,
    scan_binder_names,
    split_top_let,
    split_top_level_apps,
    strip_outer_parens,
    strip_univ_suffix,
    tokenize_lean_expr,
)
from lib.formal.lean_syntax_liveness import is_pattern_var

__PURE_ZERO_IO__: Final[bool] = True

MAX_INLINE_CHARS: Final[int] = 65_536

_SYNONYMS: Final[dict[str, str]] = {
    "->": "→",
    "/\\": "∧",
    "\\/": "∨",
    "<->": "↔",
    "<=": "≤",
    ">=": "≥",
    "!=": "≠",
    "forall": "∀",
    "exists": "∃",
    "λ": "fun",
}


def _subst(expr: str, mapping: Mapping[str, str]) -> str:
    """Capture-avoiding substitution skipping shadowed binders and labels."""
    toks = tokenize_lean_expr(expr)
    out: list[str] = []
    scope_stack: list[tuple[int, frozenset[str]]] = []
    # Pending `(depth, name)` binders for `let`/`have` activate AFTER `;`/`in`.
    pending_let: list[tuple[int, str]] = []
    shadow: frozenset[str] = frozenset()
    dep, i, n = 0, 0, len(toks)
    while i < n:
        t = toks[i]
        if t in OPEN_DELIMS:
            dep += 1
            out.append(t)
            i += 1
            continue
        if t in CLOSE_DELIMS:
            while pending_let and pending_let[-1][0] >= dep:
                pending_let.pop()
            while scope_stack and scope_stack[-1][0] >= dep:
                scope_stack.pop()
            shadow = (frozenset().union(
                *(s for _, s in scope_stack)) if scope_stack else frozenset())
            dep = max(0, dep - 1)
            out.append(t)
            i += 1
            continue
        if t in (";", "in") and pending_let and pending_let[-1][0] == dep:
            _, nm = pending_let.pop()
            if nm != "_":
                scope_stack.append((dep, frozenset({nm})))
                shadow = shadow | frozenset({nm})
            out.append(t)
            i += 1
            continue
        if t in ("fun", "λ", "∀", "forall", "∃", "exists"):
            names, end_i = scan_binder_names(toks, i + 1)
            out.extend(toks[i:end_i])
            new_s = frozenset(names)
            if new_s:
                scope_stack.append((dep, new_s))
                shadow = shadow | new_s
            i = end_i
            continue
        if t in ("let", "have") and i + 1 < n and IDENT_RE.match(toks[i + 1]):
            nm = toks[i + 1]
            out.extend((t, nm))
            pending_let.append((dep, nm))
            i += 2
            continue
        prev_t = toks[i - 1] if i > 0 else ""
        next_t = toks[i + 1] if i + 1 < n else ""
        if (prev_t != "." and next_t != ":=" and t not in shadow and
                t in mapping):
            out.append(f"({mapping[t]})")
        else:
            out.append(t)
        i += 1
    return " ".join(out)


def inline_trivial_aliases(
        expr: str,
        definitions: Mapping[str, tuple[tuple[str, ...], str]],
        *,
        max_depth: int = 16,
        max_chars: int = MAX_INLINE_CHARS,
        _visited: frozenset[str] = frozenset(),
) -> str:
    """Transitively inlines local wrapper definitions and `let` aliases."""
    text = strip_outer_parens(expr)
    if max_depth <= 0 or not text or len(text) > max_chars:
        return text
    top_let = split_top_let(text)
    if top_let is not None:
        lname, rhs, rest = top_let
        r_in = inline_trivial_aliases(
            rhs,
            definitions,
            max_depth=max_depth - 1,
            max_chars=max_chars,
            _visited=_visited,
        )
        expanded = _subst(rest, {lname: r_in})
        if len(expanded) > max_chars:
            return text
        return inline_trivial_aliases(
            expanded,
            definitions,
            max_depth=max_depth - 1,
            max_chars=max_chars,
            _visited=_visited,
        )
    apps = split_top_level_apps(text)
    if not apps:
        return text
    raw_head = strip_univ_suffix(apps[0])
    explicit_at = raw_head.startswith("@")
    head = raw_head.lstrip("@")
    if head in ("id", "Function.id"):
        if explicit_at and len(apps) >= 3:
            return inline_trivial_aliases(
                " ".join(apps[2:]),
                definitions,
                max_depth=max_depth - 1,
                max_chars=max_chars,
                _visited=_visited,
            )
        if not explicit_at and len(apps) >= 2:
            return inline_trivial_aliases(
                " ".join(apps[1:]),
                definitions,
                max_depth=max_depth - 1,
                max_chars=max_chars,
                _visited=_visited,
            )
    clean_head = head[7:] if head.startswith("_root_.") else head
    key = (clean_head if clean_head in definitions else clean_head.rsplit(
        ".", 1)[-1])
    if key in definitions and key not in _visited:
        params, body = definitions[key]
        args = apps[1:]
        if len(args) == len(params):
            sub_vis = _visited | {key}
            sub = {
                p:
                    inline_trivial_aliases(
                        a,
                        definitions,
                        max_depth=max_depth - 1,
                        max_chars=max_chars,
                        _visited=sub_vis,
                    ) for p, a in zip(params, args)
            }
            expanded = _subst(body, sub)
            if len(expanded) > max_chars:
                return text
            return inline_trivial_aliases(
                expanded,
                definitions,
                max_depth=max_depth - 1,
                max_chars=max_chars,
                _visited=sub_vis,
            )
    return text


def _collapse_singleton_parens(tokens: Sequence[str]) -> list[str]:
    """Collapses nested `( atom )` groups in linear `O(n)` stack time."""
    out: list[str] = []
    for tok in tokens:
        if (tok == ")" and len(out) >= 2 and out[-2] == "(" and
                out[-1] not in ("(", ")")):
            atom = out.pop()
            out.pop()
            out.append(atom)
        else:
            out.append(tok)
    return out


def alpha_normalize_lean_expr(
        expr: str,
        param_names: Sequence[str] = (),
) -> str:
    """Produces a lexically scoped α-normalized token representation."""
    toks = tokenize_lean_expr(strip_outer_parens(expr))
    base_env: dict[str, str] = {
        p: f"$p{i}" for i, p in enumerate(param_names) if p != "_"
    }
    env_stack: list[tuple[int, dict[str, str]]] = [(0, base_env)]
    pending_let: list[tuple[int, str, str]] = []
    ctr = [0]

    def fresh() -> str:
        lbl = f"$l{ctr[0]}"
        ctr[0] += 1
        return lbl

    def cur_env() -> dict[str, str]:
        return env_stack[-1][1]

    out: list[str] = []
    dep, i, n = 0, 0, len(toks)
    while i < n:
        t = _SYNONYMS.get(toks[i], toks[i])
        if t == "@":
            i += 1
            continue
        if t in OPEN_DELIMS:
            dep += 1
            out.append(t)
            i += 1
            continue
        if t in CLOSE_DELIMS:
            while pending_let and pending_let[-1][0] >= dep:
                pending_let.pop()
            while len(env_stack) > 1 and env_stack[-1][0] >= dep:
                env_stack.pop()
            dep = max(0, dep - 1)
            out.append(t)
            i += 1
            continue
        if t in (";", "in") and pending_let and pending_let[-1][0] == dep:
            _, b, lbl = pending_let.pop()
            if b != "_":
                inner = dict(cur_env())
                inner[b] = lbl
                env_stack.append((dep, inner))
            out.append(t)
            i += 1
            continue
        if t in ("fun", "∀", "∃"):
            out.append(t)
            names, end_i = scan_binder_names(toks, i + 1)
            inner = dict(cur_env())
            fresh_map: dict[str, str] = {}
            for nm in names:
                if nm not in fresh_map:
                    fresh_map[nm] = fresh()
                inner[nm] = fresh_map[nm]
            in_ty = False
            for bt in toks[i + 1:end_i]:
                bt_s = _SYNONYMS.get(bt, bt)
                if bt_s in OPEN_DELIMS or bt_s in CLOSE_DELIMS:
                    in_ty = False
                    out.append(bt_s)
                elif bt_s == ":":
                    in_ty = True
                    out.append(":")
                elif not in_ty and bt_s in fresh_map:
                    out.append(fresh_map[bt_s])
                elif in_ty and bt_s in cur_env():
                    out.append(cur_env()[bt_s])
                else:
                    out.append(bt_s)
            env_stack.append((dep, inner))
            i = end_i
            continue
        if t == "|" and i + 1 < n:
            arr, pdep = i + 1, 0
            while arr < n and not (pdep == 0 and toks[arr] == "=>"):
                if toks[arr] in OPEN_DELIMS:
                    pdep += 1
                elif toks[arr] in CLOSE_DELIMS:
                    if pdep == 0:
                        break
                    pdep -= 1
                arr += 1
            if arr < n and toks[arr] == "=>":
                cut = -1
                for k in range(len(env_stack) - 1, 0, -1):
                    d_k = env_stack[k][0]
                    if d_k == dep + 1000:
                        cut = k
                        break
                    if (d_k % 1000) < dep:
                        break
                if cut != -1:
                    del env_stack[cut:]
                pat = toks[i + 1:arr]
                inner = dict(cur_env())
                out.append("|")
                for pi, pt in enumerate(pat):
                    if is_pattern_var(pat, pi):
                        inner[pt] = fresh()
                        out.append(inner[pt])
                    else:
                        out.append(_SYNONYMS.get(pt, pt))
                out.append("=>")
                env_stack.append((dep + 1000, inner))
                i = arr + 1
                continue
        if t in ("let", "have") and i + 1 < n and IDENT_RE.match(toks[i + 1]):
            b = toks[i + 1]
            lbl = fresh() if b != "_" else "_"
            out.extend((t, lbl))
            pending_let.append((dep, b, lbl))
            i += 2
            continue
        prev_t = toks[i - 1] if i > 0 else ""
        next_t = toks[i + 1] if i + 1 < n else ""
        ren = cur_env()
        out.append(ren[t] if (
            prev_t != "." and next_t != ":=" and t in ren) else t)
        i += 1
    return " ".join(_collapse_singleton_parens(out))
