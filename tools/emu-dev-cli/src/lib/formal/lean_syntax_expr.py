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
"""Pure zero-I/O Lean expression tokenizer and balanced-delimiter helpers."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

OPEN_DELIMS: Final[frozenset[str]] = frozenset({"(", "[", "{", "⦃", "⟨"})
CLOSE_DELIMS: Final[frozenset[str]] = frozenset({")", "]", "}", "⦄", "⟩"})
_PAIRS: Final[dict[str, str]] = {
    "(": ")",
    "[": "]",
    "{": "}",
    "⦃": "⦄",
    "⟨": "⟩",
}
_TOK_RE: Final[re.Pattern[str]] = re.compile(
    r":=|::|=>|<->|->|/\\|\\/|==|!=|<=|>=|&&&|\|\|\||\^\^\^|~~~|<<<|>>>|"
    r"&&|\|\||\+\+|\{\{|\}\}|"
    r"[()\[\]{}⦃⦄⟨⟩.,;:|@¬≠≤≥∧∨↔→∀∃λ∈∉↑+\-*/%^~&=<>$?!#]|"
    r"\d+#\d+|0x[0-9a-fA-F]+|0b[01]+|0o[0-7]+|\d+|"
    r"(?!λ)[^\W\d][\w'✝]*|\S")
IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^(?!λ$)[^\W\d][\w'✝]*$")


def is_ident_char(ch: str) -> bool:
    """Returns True for Lean identifier continuation characters."""
    return bool(ch) and (ch.isalnum() or ch in ("_", "'", "✝"))


def strip_univ_suffix(symbol: str) -> str:
    """Removes universe instantiation suffixes such as `.{0, u}`."""
    return re.sub(r"\.\{[^{}]*\}", "", symbol)


def strip_head_symbol(token: str) -> str:
    """Strips optional leading `@` and universe `.{...}` suffix."""
    return strip_univ_suffix(token).lstrip("@").strip()


def strip_outer_parens(expr: str) -> str:
    """Repeatedly removes redundant matching outer `(...)` parentheses."""
    text = expr.strip()
    while len(text) >= 2 and text[0] == "(" and text[-1] == ")":
        if find_matching_delim(text, 0) == len(text) - 1:
            text = text[1:-1].strip()
        else:
            break
    return text


def normalize_lean_type(type_expr: str) -> str:
    """Normalizes spacing, arrows, and outer parens of a Lean type string."""
    s = strip_outer_parens(strip_univ_suffix(type_expr.strip()))
    s = s.replace("<->", "↔").replace("->", "→")
    return " ".join(s.split()).lstrip("@").strip()


def find_matching_delim(text: str, start: int) -> int:
    """Returns index of closing delimiter matching `text[start]`, or `-1`."""
    opener = text[start]
    if opener not in _PAIRS:
        return -1
    stack = [_PAIRS[opener]]
    for idx in range(start + 1, len(text)):
        c = text[idx]
        if c in _PAIRS:
            stack.append(_PAIRS[c])
        elif stack and c == stack[-1]:
            stack.pop()
            if not stack:
                return idx
        elif c in CLOSE_DELIMS:
            return -1
    return -1


def find_depth0_colon(
    text: str,
    start: int = 0,
    *,
    stop_at_assign: bool = False,
) -> int:
    """Finds the first `:` (not `:=`) at delimiter depth 0."""
    dep, i, n = 0, start, len(text)
    while i < n:
        c = text[i]
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
        elif dep == 0 and c == ":":
            if i + 1 < n and text[i + 1] == "=":
                if stop_at_assign:
                    return -1
                i += 2
                continue
            return i
        i += 1
    return -1


def _match_kw_at(text: str, pos: int, kw: str) -> bool:
    end = pos + len(kw)
    if not text.startswith(kw, pos):
        return False
    ok_l = pos == 0 or not is_ident_char(text[pos - 1])
    ok_r = end == len(text) or not is_ident_char(text[end])
    return ok_l and ok_r


def find_depth0_assign(text: str, start: int = 0) -> int:
    """Finds declaration `:=` at depth 0, skipping nested `let ... :=`."""
    dep, let_pending, i, n = 0, 0, start, len(text)
    while i < n - 1:
        c = text[i]
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
        elif dep == 0:
            if _match_kw_at(text, i, "let") or _match_kw_at(text, i, "have"):
                let_pending += 1
                i += 3 if text.startswith("let", i) else 4
                continue
            if text[i:i + 2] == ":=":
                if let_pending > 0:
                    let_pending -= 1
                    i += 2
                    continue
                return i
        i += 1
    return -1


def find_depth0_arrow(text: str) -> tuple[int, int]:
    """Returns `(idx, width)` of first depth-0 `→`/`->` (not `<->`)."""
    dep = 0
    for i, c in enumerate(text):
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
        elif dep == 0:
            if c == "→":
                return i, 1
            if text[i:i + 2] == "->" and not (i > 0 and text[i - 1] == "<"):
                return i, 2
    return -1, 0


def split_top_level_apps(expr: str) -> tuple[str, ...]:
    """Splits `f a (b c) d` into balanced application items at depth 0."""
    text = strip_outer_parens(expr)
    parts: list[str] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        if text[i] in _PAIRS:
            end = find_matching_delim(text, i)
            if end < 0:
                parts.append(text[i:].strip())
                break
            parts.append(text[i:end + 1])
            i = end + 1
            continue
        start = i
        while i < n:
            c = text[i]
            if c in _PAIRS:
                end = find_matching_delim(text, i)
                i = n if end < 0 else end + 1
                continue
            if c.isspace():
                break
            if c in (";", ","):
                if i == start:
                    i += 1
                break
            i += 1
        tok = text[start:i].strip()
        if tok:
            parts.append(tok)
    return tuple(parts)


def split_top_level_op(expr: str, operators: tuple[str,
                                                   ...]) -> tuple[str, ...]:
    """Splits `expr` at delimiter depth 0 on standalone operators."""
    text = strip_outer_parens(expr)
    if not text:
        return ()
    ordered = sorted(operators, key=len, reverse=True)
    parts: list[str] = []
    depth, last, i, n = 0, 0, 0, len(text)
    while i < n:
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0:
            hit = ""
            for op in ordered:
                if not text.startswith(op, i):
                    continue
                end = i + len(op)
                if op.isalpha():
                    if ((i > 0 and is_ident_char(text[i - 1])) or
                        (end < n and is_ident_char(text[end]))):
                        continue
                elif op == "=" and (
                    (i > 0 and text[i - 1] in ("<", ">", "!", ":", "=")) or
                    (end < n and text[end] in ("=", ">"))):
                    continue
                elif op == "-" and ((i > 0 and text[i - 1] == "<") or
                                    (end < n and text[end] == ">")):
                    continue
                elif op == "->" and i > 0 and text[i - 1] == "<":
                    continue
                hit = op
                break
            if hit:
                seg = text[last:i].strip()
                if seg:
                    parts.append(seg)
                i += len(hit)
                last = i
                continue
        i += 1
    tail = text[last:].strip()
    if tail:
        parts.append(tail)
    return tuple(parts)


def tokenize_lean_expr(expr: str) -> tuple[str, ...]:
    """Losslessly tokenizes non-whitespace characters of a Lean expression."""
    return tuple(m.group(0) for m in _TOK_RE.finditer(strip_univ_suffix(expr)))


def scan_binder_names(
    tokens: Sequence[str],
    idx: int,
    *,
    keep_anon: bool = False,
) -> tuple[list[str], int]:
    """Extracts bound names from a `fun`/`∀` binder list until `=>`/`,`."""
    names: list[str] = []
    pairs = {
        "(": ")",
        "{": "}",
        "⦃": "⦄",
        "[": "]",
        "{{": "}}",
        "⟨": "⟩",
    }
    n = len(tokens)
    while idx < n and tokens[idx] not in ("=>", ",", ":="):
        t = tokens[idx]
        if t in pairs:
            end_tok = pairs[t]
            idx += 1
            dep, in_ty = 0, False
            while idx < n:
                cur = tokens[idx]
                if cur == end_tok and dep == 0:
                    idx += 1
                    break
                if cur in pairs:
                    dep += 1
                elif cur in pairs.values():
                    dep = max(0, dep - 1)
                elif cur == ":" and dep == 0:
                    in_ty = True
                elif (not in_ty and dep == 0 and IDENT_RE.match(cur) and
                      (keep_anon or cur != "_")):
                    names.append(cur)
                idx += 1
        elif t == ":":
            break
        elif IDENT_RE.match(t) and (keep_anon or t != "_"):
            names.append(t)
            idx += 1
        else:
            idx += 1
    return names, idx


def unwrap_leading_fun(
    expr: str,
    max_params: int | None = None,
) -> tuple[tuple[str, ...], str]:
    """Strips leading `fun`/`λ` binders positionally up to `max_params`."""
    cur = strip_outer_parens(expr)
    params: list[str] = []
    while max_params is None or len(params) < max_params:
        m = re.match(r"^(?:fun(?![\w'✝])|λ)\s*", cur)
        if not m:
            break
        rest = cur[m.end():]
        dep, arrow = 0, -1
        for i in range(len(rest) - 1):
            c = rest[i]
            if c in OPEN_DELIMS:
                dep += 1
            elif c in CLOSE_DELIMS:
                dep = max(0, dep - 1)
            elif dep == 0 and rest[i:i + 2] == "=>":
                arrow = i
                break
        if arrow < 0:
            break
        toks = tokenize_lean_expr(rest[:arrow])
        bound, _ = scan_binder_names(toks, 0, keep_anon=True)
        if not bound:
            break
        if max_params is not None and len(params) + len(bound) > max_params:
            take = max_params - len(params)
            params.extend(bound[:take])
            tail_b = " ".join(bound[take:])
            cur = f"fun {tail_b} => {rest[arrow + 2:].strip()}"
            break
        params.extend(bound)
        cur = strip_outer_parens(rest[arrow + 2:].strip())
    return tuple(params), cur


def split_top_let(expr: str) -> tuple[str, str, str] | None:
    """Splits leading `let`/`have` `x [: T] := rhs; rest` (or `in`/newline)."""
    text = strip_outer_parens(expr)
    m = re.match(r"^(?:let|have)\s+([^\W\d][\w'✝]*)", text)
    if not m:
        return None
    name, n = m.group(1), len(text)
    dep, eq_pos = 0, -1
    for i in range(m.end(), n - 1):
        c = text[i]
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
        elif dep == 0 and text[i:i + 2] == ":=":
            eq_pos = i
            break
    if eq_pos < 0:
        return None
    rhs_s = eq_pos + 2
    while rhs_s < n and text[rhs_s].isspace():
        rhs_s += 1
    dep, nested_let = 0, 0
    for i in range(rhs_s, n):
        c = text[i]
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
        elif dep == 0:
            if _match_kw_at(text, i, "let") or _match_kw_at(text, i, "have"):
                nested_let += 1
            elif _match_kw_at(text, i, "in") and i > rhs_s:
                if nested_let > 0:
                    nested_let -= 1
                else:
                    rest = text[i + 2:].strip()
                    if rest:
                        return name, text[rhs_s:i].strip(), rest
            elif c in (";", "\n"):
                rhs = text[rhs_s:i].strip()
                rest = text[i + 1:].strip()
                if rhs and rest and nested_let == 0:
                    return name, rhs, rest
    return None
