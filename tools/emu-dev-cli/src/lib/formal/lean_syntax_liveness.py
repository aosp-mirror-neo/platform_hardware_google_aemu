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
"""Pure zero-I/O live free-variable counter and reference graph helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set as AbstractSet
import re
from typing import Final

from lib.formal.lean_syntax_expr import (
    CLOSE_DELIMS,
    IDENT_RE,
    OPEN_DELIMS,
    scan_binder_names,
    split_top_let,
    strip_univ_suffix,
    tokenize_lean_expr,
)

__PURE_ZERO_IO__: Final[bool] = True

_KW_SKIP: Final[frozenset[str]] = frozenset(
    "fun let in if then else match with do return where by have show from at "
    "forall exists true false True False rfl trivial decide bv_decide omega "
    "simp exact apply intro intros cases none some ok error nil cons Prop "
    "Type Sort".split())


def is_pattern_var(pat: Sequence[str], idx: int) -> bool:
    """Returns True when `pat[idx]` is a match-arm pattern binder variable."""
    tok = pat[idx]
    if tok == "_" or tok in _KW_SKIP or not IDENT_RE.match(tok):
        return False
    if idx > 0 and pat[idx - 1] == ".":
        return False
    if idx + 1 < len(pat) and pat[idx + 1] == ".":
        return False
    if not (tok[0].islower() or tok.startswith("_")):
        return False
    if idx == 0 and len(pat) > 1:
        return pat[1] in (",", "⟩", "+", "::")
    return True


def _merge_counts(dst: dict[str, int], src: Mapping[str, int]) -> None:
    for key, val in src.items():
        dst[key] = dst.get(key, 0) + val


def _extract_tok_let(
    toks: Sequence[str],
    i: int,
) -> tuple[list[str], Sequence[str], int] | None:
    """Extracts inline `(bound_names, rhs_toks, next_idx)` for `let`/`have`."""
    n = len(toks)
    k = i + 1
    if k >= n:
        return None
    if toks[k] == "⟨":
        names, j = scan_binder_names(toks, k)
        k = j
    elif IDENT_RE.match(toks[k]):
        names = [toks[k]] if toks[k] != "_" else ["_"]
        k += 1
    else:
        return None
    dep, eq_idx = 0, -1
    while k < n:
        t = toks[k]
        if t in OPEN_DELIMS:
            dep += 1
        elif t in CLOSE_DELIMS:
            if dep == 0:
                return None
            dep -= 1
        elif dep == 0 and t == ":=":
            eq_idx = k
            break
        k += 1
    if eq_idx < 0:
        return None
    rhs_s = eq_idx + 1
    dep, nested = 0, 0
    j = rhs_s
    while j < n:
        t = toks[j]
        if t in OPEN_DELIMS:
            dep += 1
        elif t in CLOSE_DELIMS:
            if dep == 0:
                return None
            dep -= 1
        elif dep == 0:
            if t in ("let", "have"):
                nested += 1
            elif t == "in":
                if nested > 0:
                    nested -= 1
                else:
                    return names, toks[rhs_s:j], j + 1
            elif t == ";" and nested == 0:
                return names, toks[rhs_s:j], j + 1
        j += 1
    return None


def _live_counts_toks(
    toks: Sequence[str],
    bound: frozenset[str],
) -> dict[str, int]:
    """Single-pass scoped live free-variable counter over tokenized Lean."""
    counts: dict[str, int] = {}
    i, n = 0, len(toks)
    let_frames: list[tuple[list[str], Sequence[str]]] = []
    while i < n:
        t = toks[i]
        if t in ("let", "have"):
            got = _extract_tok_let(toks, i)
            if got is not None:
                names, rhs_toks, nxt = got
                let_frames.append((names, rhs_toks))
                i = nxt
                continue
        if t in ("fun", "λ", "∀", "forall", "∃", "exists"):
            names, sep = scan_binder_names(toks, i + 1)
            while sep < n and toks[sep] not in ("=>", ","):
                sep += 1
            end, pdep = sep + 1, 0
            while end < n:
                ct = toks[end]
                if ct in OPEN_DELIMS:
                    pdep += 1
                elif ct in CLOSE_DELIMS:
                    if pdep == 0:
                        break
                    pdep -= 1
                end += 1
            sub = _live_counts_toks(toks[sep + 1:end], bound | frozenset(names))
            _merge_counts(counts, sub)
            i = end
            continue
        if t == "|":
            arr, dep = i + 1, 0
            while arr < n and not (dep == 0 and toks[arr] == "=>"):
                if toks[arr] in OPEN_DELIMS:
                    dep += 1
                elif toks[arr] in CLOSE_DELIMS:
                    dep = max(0, dep - 1)
                arr += 1
            if arr < n:
                pat = toks[i + 1:arr]
                arm_b = frozenset(pat[pi]
                                  for pi in range(len(pat))
                                  if is_pattern_var(pat, pi))
                end, bdep = arr + 1, 0
                while end < n and not (bdep == 0 and toks[end] == "|"):
                    if toks[end] in OPEN_DELIMS:
                        bdep += 1
                    elif toks[end] in CLOSE_DELIMS:
                        if bdep == 0:
                            break
                        bdep -= 1
                    end += 1
                sub = _live_counts_toks(toks[arr + 1:end], bound | arm_b)
                _merge_counts(counts, sub)
                i = end
                continue
        if t not in bound and IDENT_RE.match(t) and t not in _KW_SKIP:
            prev_t = toks[i - 1] if i > 0 else ""
            next_t = toks[i + 1] if i + 1 < n else ""
            if prev_t != "." and next_t != ":=":
                counts[t] = counts.get(t, 0) + 1
        i += 1
    for names, rhs_toks in reversed(let_frames):
        used = any(counts.pop(nm, 0) > 0 and nm != "_" for nm in names)
        if used:
            _merge_counts(counts, _live_counts_toks(rhs_toks, bound))
    return counts


def count_unshadowed_free_occurrences(
        body_expr: str,
        param_name: str,
        *,
        bound_params: Sequence[str] = (),
) -> int:
    """Counts live unshadowed occurrences of `param_name` in linear time."""
    if not param_name or param_name == "_" or param_name.startswith("_param_"):
        return 0
    if param_name in bound_params:
        return 0
    frames: list[tuple[str, str]] = []
    cur = body_expr
    while (top := split_top_let(cur)) is not None:
        lname, rhs, cur = top
        frames.append((lname, rhs))
    shadow = frozenset(bound_params)
    live = _live_counts_toks(tokenize_lean_expr(cur), shadow)
    for lname, rhs in reversed(frames):
        need = live.pop(lname, 0)
        if lname != "_" and need > 0:
            _merge_counts(live,
                          _live_counts_toks(tokenize_lean_expr(rhs), shadow))
    return live.get(param_name, 0)


def collect_referenced_definitions(
        expr: str,
        defined_names: AbstractSet[str],
        *,
        shadowed: AbstractSet[str] = frozenset(),
) -> frozenset[str]:
    """Returns subset of `defined_names` referenced inside `expr`."""
    if not defined_names:
        return frozenset()
    by_suffix: dict[str, list[str]] = {}
    for full in defined_names:
        parts = full.split(".")
        for k in range(len(parts)):
            by_suffix.setdefault(".".join(parts[k:]), []).append(full)
    found: set[str] = set()
    cleaned = strip_univ_suffix(expr)
    for m in re.finditer(r"[^\W\d][\w'✝.]*", cleaned):
        sym = m.group(0).strip(".")
        if sym.startswith("_root_."):
            sym = sym[7:]
        if not sym or sym in shadowed:
            continue
        if sym in defined_names:
            found.add(sym)
        elif sym in by_suffix:
            found.update(by_suffix[sym])
        elif "." in sym:
            head, _, tail = sym.partition(".")
            last = sym.rsplit(".", 1)[-1]
            # Generalized dot notation (`x.method`) uses a lowercase base.
            if head and head[0].islower() and last in by_suffix:
                found.update(by_suffix[last])
            elif head and head[0].islower() and tail in by_suffix:
                found.update(by_suffix[tail])
    return frozenset(found)


def matches_qualified_target(
    sym: str,
    target: str,
    owner_ns: str,
) -> bool:
    """Checks if `sym` resolves to `target` inside namespace `owner_ns`."""
    clean_sym = sym[7:] if sym.startswith("_root_.") else sym
    clean_tgt = target[7:] if target.startswith("_root_.") else target
    if clean_sym == clean_tgt:
        return True
    if "." not in clean_sym and "." in clean_tgt:
        tgt_ns, _, tgt_short = clean_tgt.rpartition(".")
        return clean_sym == tgt_short and (owner_ns == tgt_ns or
                                           owner_ns.startswith(f"{tgt_ns}."))
    return False


def has_transitive_ref(
    body: str,
    owner_name: str,
    target: str,
    helpers: Mapping[str, tuple[tuple[str, ...], str]],
) -> bool:
    """Checks direct or transitive references scoped by namespace."""
    clean_tgt = target[7:] if target.startswith("_root_.") else target
    tgt_ns, _, tgt_short = clean_tgt.rpartition(".")
    universe: set[str] = set(helpers.keys()) | {clean_tgt}
    visited: set[str] = set()
    queue: list[tuple[str, str]] = [
        (owner_name.rpartition(".")[0], r)
        for r in collect_referenced_definitions(body, universe)
    ]
    while queue:
        cur_ns, cur = queue.pop()
        if matches_qualified_target(cur, clean_tgt, cur_ns):
            return True
        if cur == tgt_short and (not tgt_ns or cur_ns == tgt_ns):
            return True
        if cur in visited:
            continue
        visited.add(cur)
        if cur in helpers and not matches_qualified_target(
                cur, owner_name, cur_ns):
            h_ns = cur.rpartition(".")[0]
            for nxt in collect_referenced_definitions(helpers[cur][1],
                                                      universe):
                queue.append((h_ns, nxt))
    return False
