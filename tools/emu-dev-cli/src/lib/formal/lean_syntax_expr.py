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
_BINDER_PAIRS: Final[dict[str, str]] = {
    "(": ")",
    "{": "}",
    "⦃": "⦄",
    "[": "]",
    "{{": "}}",
    "⟨": "⟩",
}
_TOP_LET_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:let|have)\s+([^\W\d][\w'✝]*)"
)

_TOK_RE: Final[re.Pattern[str]] = re.compile(
    r":=|::|=>|<->|->|/\\|\\/|==|!=|<=|>=|&&&|\|\|\||\^\^\^|~~~|<<<|>>>|"
    r"&&|\|\||\+\+|\{\{|\}\}|"
    r"[()\[\]{}⦃⦄⟨⟩.,;:|@¬≠≤≥∧∨↔→∀∃λ∈∉↑+\-*/%^~&=<>$?!#]|"
    r"\d+#\d+|0x[0-9a-fA-F]+|0b[01]+|0o[0-7]+|\d+|"
    r"(?!λ)[^\W\d][\w'✝]*|\S")
IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^(?!λ$)[^\W\d][\w'✝]*$")
_UNIV_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"\.\{[^{}]*\}")
_LEADING_FUN_RE: Final[re.Pattern[str]] = re.compile(r"^(?:fun(?![\w'✝])|λ)\s*")


def is_ident_char(ch: str) -> bool:
    """Returns True for Lean identifier continuation characters."""
    return bool(ch) and (ch.isalnum() or ch in ("_", "'", "✝"))


def strip_univ_suffix(symbol: str) -> str:
    """Removes universe instantiation suffixes such as `.{0, u}`."""
    return _UNIV_SUFFIX_RE.sub("", symbol)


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
    depth = 0
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and text[i:i + 2] == ":=":
            if stop_at_assign:
                return -1
            i += 2
            continue
        elif depth == 0 and c == ":":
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
    depth = 0
    let_pending = 0
    i = start
    n = len(text)
    while i < n - 1:
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and (
            _match_kw_at(text, i, "let") or _match_kw_at(text, i, "have")
        ):
            let_pending += 1
            i += 3 if text.startswith("let", i) else 4
            continue
        elif depth == 0 and text[i:i + 2] == ":=":
            if let_pending == 0:
                return i
            let_pending -= 1
            i += 2
            continue
        i += 1
    return -1


def find_depth0_arrow(text: str) -> tuple[int, int]:
    """Returns `(idx, width)` of first depth-0 `→`/`->` (not `<->`)."""
    depth = 0
    for i, c in enumerate(text):
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and c == "→":
            return i, 1
        elif depth == 0 and text[i:i + 2] == "->" and not (
            i > 0 and text[i - 1] == "<"
        ):
            return i, 2
    return -1, 0


def _scan_unbracketed_app_token(text: str, start: int) -> int:
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        if c in _PAIRS:
            end = find_matching_delim(text, i)
            i = n if end < 0 else end + 1
            continue
        if c.isspace():
            return i
        if c in (";", ","):
            return i + 1 if i == start else i
        i += 1
    return i


def split_top_level_apps(expr: str) -> tuple[str, ...]:
    """Splits `f a (b c) d` into balanced application items at depth 0."""
    text = strip_outer_parens(expr)
    parts: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        if text[i] in _PAIRS:
            end = find_matching_delim(text, i)
            if end < 0:
                parts.append(text[i:].strip())
                break
            parts.append(text[i:end + 1])
            i = end + 1
            continue
        end = _scan_unbracketed_app_token(text, i)
        tok = text[i:end].strip()
        if tok:
            parts.append(tok)
        i = end
    return tuple(parts)


def _is_standalone_op_at(text: str, i: int, op: str) -> bool:
    if not text.startswith(op, i):
        return False
    end = i + len(op)
    n = len(text)
    if op.isalpha():
        left_id = i > 0 and is_ident_char(text[i - 1])
        right_id = end < n and is_ident_char(text[end])
        return not (left_id or right_id)
    if op == "=":
        bad_left = i > 0 and text[i - 1] in ("<", ">", "!", ":", "=")
        bad_right = end < n and text[end] in ("=", ">")
        return not (bad_left or bad_right)
    if op == "-":
        return not ((i > 0 and text[i - 1] == "<") or (end < n and text[end] == ">"))
    if op == "->":
        return not (i > 0 and text[i - 1] == "<")
    return True


def _match_standalone_op(text: str, i: int, ordered: Sequence[str]) -> str:
    for op in ordered:
        if _is_standalone_op_at(text, i, op):
            return op
    return ""


def split_top_level_op(expr: str, operators: tuple[str, ...]) -> tuple[str, ...]:
    """Splits `expr` at delimiter depth 0 on standalone operators."""
    text = strip_outer_parens(expr)
    if not text:
        return ()
    ordered = sorted(operators, key=len, reverse=True)
    parts: list[str] = []
    depth = 0
    last = 0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and (hit := _match_standalone_op(text, i, ordered)):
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


def _scan_bracketed_binder_group(
    tokens: Sequence[str],
    idx: int,
    end_tok: str,
    *,
    keep_anon: bool,
) -> tuple[list[str], int]:
    names: list[str] = []
    depth = 0
    in_ty = False
    n = len(tokens)
    close_vals = _BINDER_PAIRS.values()
    while idx < n:
        cur = tokens[idx]
        if cur == end_tok and depth == 0:
            return names, idx + 1
        if cur in _BINDER_PAIRS:
            depth += 1
        elif cur in close_vals:
            depth = max(0, depth - 1)
        elif cur == ":" and depth == 0:
            in_ty = True
        elif (
            not in_ty
            and depth == 0
            and IDENT_RE.match(cur)
            and (keep_anon or cur != "_")
        ):
            names.append(cur)
        idx += 1
    return names, idx


def scan_binder_names(
    tokens: Sequence[str],
    idx: int,
    *,
    keep_anon: bool = False,
) -> tuple[list[str], int]:
    """Extracts bound names from a `fun`/`∀` binder list until `=>`/`,`."""
    names: list[str] = []
    n = len(tokens)
    while idx < n and tokens[idx] not in ("=>", ",", ":="):
        t = tokens[idx]
        if t in _BINDER_PAIRS:
            group_names, idx = _scan_bracketed_binder_group(
                tokens, idx + 1, _BINDER_PAIRS[t], keep_anon=keep_anon
            )
            names.extend(group_names)
        elif t == ":":
            break
        elif IDENT_RE.match(t) and (keep_anon or t != "_"):
            names.append(t)
            idx += 1
        else:
            idx += 1
    return names, idx


def _find_depth0_fat_arrow(text: str) -> int:
    depth = 0
    for i in range(len(text) - 1):
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and text[i:i + 2] == "=>":
            return i
    return -1


def unwrap_leading_fun(
    expr: str,
    max_params: int | None = None,
) -> tuple[tuple[str, ...], str]:
    """Strips leading `fun`/`λ` binders positionally up to `max_params`."""
    cur = strip_outer_parens(expr)
    params: list[str] = []
    while max_params is None or len(params) < max_params:
        m = _LEADING_FUN_RE.match(cur)
        if not m:
            break
        rest = cur[m.end():]
        arrow = _find_depth0_fat_arrow(rest)
        if arrow < 0:
            break
        bound, _ = scan_binder_names(
            tokenize_lean_expr(rest[:arrow]), 0, keep_anon=True
        )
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


def _find_let_rhs_split(text: str, rhs_s: int) -> tuple[str, str] | None:
    depth = 0
    nested_let = 0
    n = len(text)
    for i in range(rhs_s, n):
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth != 0:
            continue
        elif _match_kw_at(text, i, "let") or _match_kw_at(text, i, "have"):
            nested_let += 1
        elif _match_kw_at(text, i, "in") and i > rhs_s and nested_let > 0:
            nested_let -= 1
        elif _match_kw_at(text, i, "in") and i > rhs_s and (rest := text[i + 2:].strip()):
            return text[rhs_s:i].strip(), rest
        elif (
            c in (";", "\n")
            and nested_let == 0
            and (rhs := text[rhs_s:i].strip())
            and (rest := text[i + 1:].strip())
        ):
            return rhs, rest
    return None


def split_top_let(expr: str) -> tuple[str, str, str] | None:
    """Splits leading `let`/`have` `x [: T] := rhs; rest` (or `in`/newline)."""
    text = strip_outer_parens(expr)
    m = _TOP_LET_RE.match(text)
    if not m:
        return None
    name = m.group(1)
    n = len(text)
    depth = 0
    eq_pos = -1
    for i in range(m.end(), n - 1):
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and text[i:i + 2] == ":=":
            eq_pos = i
            break
    if eq_pos < 0:
        return None
    rhs_s = eq_pos + 2
    while rhs_s < n and text[rhs_s].isspace():
        rhs_s += 1
    split = _find_let_rhs_split(text, rhs_s)
    if split is None:
        return None
    return name, split[0], split[1]


__all__ = [
    "CLOSE_DELIMS",
    "IDENT_RE",
    "OPEN_DELIMS",
    "find_depth0_arrow",
    "find_depth0_assign",
    "find_depth0_colon",
    "find_matching_delim",
    "is_ident_char",
    "normalize_lean_type",
    "scan_binder_names",
    "split_top_let",
    "split_top_level_apps",
    "split_top_level_op",
    "strip_head_symbol",
    "strip_outer_parens",
    "strip_univ_suffix",
    "tokenize_lean_expr",
    "unwrap_leading_fun",
]
