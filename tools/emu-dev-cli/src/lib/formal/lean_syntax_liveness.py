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

_QUAL_SYM_RE: Final[re.Pattern[str]] = re.compile(r"[^\W\d][\w'✝.]*")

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


def _find_balanced_scope_end(
    toks: Sequence[str],
    start: int,
    *,
    stop_tok: str | None = None,
) -> int:
    end = start
    depth = 0
    n = len(toks)
    while end < n:
        ct = toks[end]
        if depth == 0 and stop_tok is not None and ct == stop_tok:
            return end
        if ct in OPEN_DELIMS:
            depth += 1
        elif ct in CLOSE_DELIMS and depth == 0:
            return end
        elif ct in CLOSE_DELIMS:
            depth -= 1
        end += 1
    return end


def _find_let_rhs_end(toks: Sequence[str], rhs_s: int) -> int:
    depth = 0
    nested = 0
    j = rhs_s
    n = len(toks)
    while j < n:
        t = toks[j]
        if t in OPEN_DELIMS:
            depth += 1
        elif t in CLOSE_DELIMS and depth == 0:
            return -1
        elif t in CLOSE_DELIMS:
            depth -= 1
        elif depth == 0 and t in ("let", "have"):
            nested += 1
        elif depth == 0 and t == "in" and nested == 0:
            return j
        elif depth == 0 and t == "in":
            nested -= 1
        elif depth == 0 and t == ";" and nested == 0:
            return j
        j += 1
    return -1


def _extract_tok_let(
    toks: Sequence[str],
    i: int,
) -> tuple[list[str], Sequence[str], int] | None:
    """Extracts inline `(bound_names, rhs_toks, next_idx)` for `let`/`have`."""
    k = i + 1
    if k >= len(toks):
        return None
    if toks[k] == "⟨":
        names, k = scan_binder_names(toks, k)
    elif IDENT_RE.match(toks[k]):
        names = [toks[k]] if toks[k] != "_" else ["_"]
        k += 1
    else:
        return None
    eq_idx = _find_balanced_scope_end(toks, k, stop_tok=":=")
    if eq_idx >= len(toks) or toks[eq_idx] != ":=":
        return None
    rhs_s = eq_idx + 1
    rhs_end = _find_let_rhs_end(toks, rhs_s)
    if rhs_end < 0:
        return None
    return names, toks[rhs_s:rhs_end], rhs_end + 1


def _find_match_arm_arrow(toks: Sequence[str], start: int) -> int:
    arr = start
    depth = 0
    n = len(toks)
    while arr < n and not (depth == 0 and toks[arr] == "=>"):
        if toks[arr] in OPEN_DELIMS:
            depth += 1
        elif toks[arr] in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        arr += 1
    return arr


def _parse_binder_scope(
    toks: Sequence[str],
    i: int,
) -> tuple[frozenset[str], int, int]:
    """Parses a `fun`/`∀`/`∃` binder into `(bound_names, body_start, scope_end)`."""
    n = len(toks)
    names, sep = scan_binder_names(toks, i + 1)
    while sep < n and toks[sep] not in ("=>", ","):
        sep += 1
    body_start = sep + 1
    end = _find_balanced_scope_end(toks, body_start)
    return frozenset(names), body_start, end


def _parse_match_arm(
    toks: Sequence[str],
    i: int,
) -> tuple[frozenset[str], int, int] | None:
    """Parses a `| pat => body` arm into `(bound_names, body_start, arm_end)`."""
    arr = _find_match_arm_arrow(toks, i + 1)
    if arr >= len(toks):
        return None
    pat = toks[i + 1:arr]
    arm_b = frozenset(
        pat[pi] for pi in range(len(pat)) if is_pattern_var(pat, pi)
    )
    body_start = arr + 1
    end = _find_balanced_scope_end(toks, body_start, stop_tok="|")
    return arm_b, body_start, end


def _live_counts_toks(
    toks: Sequence[str],
    bound: frozenset[str],
) -> dict[str, int]:
    """Single-pass scoped live free-variable counter over tokenized Lean."""
    counts: dict[str, int] = {}
    i = 0
    n = len(toks)
    let_frames: list[tuple[list[str], Sequence[str]]] = []
    while i < n:
        t = toks[i]
        if t in ("let", "have") and (got := _extract_tok_let(toks, i)) is not None:
            names, rhs_toks, nxt = got
            let_frames.append((names, rhs_toks))
            i = nxt
            continue
        if t in ("fun", "λ", "∀", "forall", "∃", "exists"):
            extra_b, body_s, end = _parse_binder_scope(toks, i)
            _merge_counts(counts, _live_counts_toks(toks[body_s:end], bound | extra_b))
            i = end
            continue
        if t == "|" and (arm := _parse_match_arm(toks, i)) is not None:
            arm_b, body_s, end = arm
            _merge_counts(counts, _live_counts_toks(toks[body_s:end], bound | arm_b))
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


def _index_symbol_suffixes(full: str, by_suffix: dict[str, list[str]]) -> None:
    parts = full.split(".")
    for k in range(len(parts)):
        by_suffix.setdefault(".".join(parts[k:]), []).append(full)


def _build_suffix_index(
    defined_names: AbstractSet[str],
) -> dict[str, list[str]]:
    """Maps every dotted suffix of each defined symbol to its full qualified names.

    Prebuilt once per traversal so namespace-qualified and unqualified references
    resolve in O(1) dictionary lookups rather than re-indexing per helper body.
    """
    by_suffix: dict[str, list[str]] = {}
    for full in defined_names:
        _index_symbol_suffixes(full, by_suffix)
    return by_suffix


def _collect_refs_with_index(
    expr: str,
    defined_names: AbstractSet[str],
    by_suffix: Mapping[str, list[str]],
    *,
    shadowed: AbstractSet[str] = frozenset(),
) -> frozenset[str]:
    found: set[str] = set()
    cleaned = strip_univ_suffix(expr)
    for m in _QUAL_SYM_RE.finditer(cleaned):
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
            if head and head[0].islower() and last in by_suffix:
                found.update(by_suffix[last])
            elif head and head[0].islower() and tail in by_suffix:
                found.update(by_suffix[tail])
    return frozenset(found)


def collect_referenced_definitions(
        expr: str,
        defined_names: AbstractSet[str],
        *,
        shadowed: AbstractSet[str] = frozenset(),
) -> frozenset[str]:
    """Returns subset of `defined_names` referenced inside `expr`."""
    if not defined_names:
        return frozenset()
    by_suffix = _build_suffix_index(defined_names)
    return _collect_refs_with_index(
        expr, defined_names, by_suffix, shadowed=shadowed
    )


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
    by_suffix = _build_suffix_index(universe)
    visited: set[str] = set()
    queue: list[tuple[str, str]] = [
        (owner_name.rpartition(".")[0], r)
        for r in _collect_refs_with_index(body, universe, by_suffix)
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
            refs = _collect_refs_with_index(helpers[cur][1], universe, by_suffix)
            queue.extend((h_ns, nxt) for nxt in refs)
    return False


__all__ = [
    "collect_referenced_definitions",
    "count_unshadowed_free_occurrences",
    "has_transitive_ref",
    "is_pattern_var",
    "matches_qualified_target",
]
