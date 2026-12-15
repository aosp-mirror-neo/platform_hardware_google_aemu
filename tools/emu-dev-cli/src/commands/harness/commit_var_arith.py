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
"""Pure zero-I/O arithmetic, subscript, and parameter-expansion scanners.

Internal helper module backing `commands.harness.commit_var_mutations`.
All functions operate strictly on token text / `SubstitutionSpan` metadata
with zero filesystem, environment, or subprocess I/O.
"""

from __future__ import annotations

from collections.abc import Iterator
import re
from typing import Final

from core.shell_lexer import SubstitutionKind, SubstitutionSpan

__PURE_ZERO_IO__: Final[bool] = True

_ARITH_OP_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:(?<![=!<>])=(?!=)|<<=|>>=|[-+*/%&|^]=|\+\+|--)")
_INNER_BRACKET_RE: Final[re.Pattern[str]] = re.compile(r"\[[^\[\]]*\]")
_SAFE_BANG_PARAM_RE: Final[re.Pattern[str]] = re.compile(
    r"\A![A-Za-z_][A-Za-z0-9_]*(?:[@*]|\[[@*]\])\Z")
_MAX_SUBSCRIPT_DEPTH: Final[int] = 16


def _arith_assign_re(var_pattern: str) -> re.Pattern[str]:
    """Matches prefix/postfix `++`/`--` and compound/simple `=` assignments."""
    target = rf"{var_pattern}(?:\[[^\[\]]*\])?"
    return re.compile(rf"(?:(?:\+\+|--)\s*{target}|{target}\s*"
                      r"(?:[-+*/%&|^]=|(?<![=!<>])=(?!=)|<<=|>>=|\+\+|--))")


ARITH_ANY_ASSIGN_RE: Final[re.Pattern[str]] = _arith_assign_re(
    r"[A-Za-z_][A-Za-z0-9_]*")
_HOME_ARITH_ASSIGN_RE: Final[re.Pattern[str]] = _arith_assign_re(r"\bHOME\b")
_IFS_ARITH_ASSIGN_RE: Final[re.Pattern[str]] = _arith_assign_re(r"\bIFS\b")


def base_var_name(raw_name: str | None) -> str:
    """Strips an optional Bash `[index]` suffix from a variable name."""
    return (raw_name or "").split("[", 1)[0]


def arith_mutates_var(expr: str, var_name: str | None = None) -> bool:
    """True when Bash arithmetic `expr` may assign/increment `var_name`."""
    cleaned = expr.replace("\\\n", "")
    if not cleaned:
        return False
    if "$" in cleaned and _ARITH_OP_RE.search(cleaned):
        return True
    if var_name is None:
        pat = ARITH_ANY_ASSIGN_RE
    elif var_name == "HOME":
        pat = _HOME_ARITH_ASSIGN_RE
    elif var_name == "IFS":
        pat = _IFS_ARITH_ASSIGN_RE
    else:
        pat = _arith_assign_re(rf"\b{re.escape(var_name)}\b")
    cur = cleaned
    for _ in range(_MAX_SUBSCRIPT_DEPTH):
        if pat.search(cur):
            return True
        nxt = _INNER_BRACKET_RE.sub("", cur)
        if nxt == cur:
            break
        cur = nxt
    return "[" in cur and bool(_ARITH_OP_RE.search(cleaned))


def is_indirect_param_expansion(inner: str) -> bool:
    """True when `${!...}` is indirect expansion (not key/prefix listing)."""
    cleaned = inner.replace("\\\n", "")
    return (len(cleaned) > 1 and cleaned.startswith("!") and
            _SAFE_BANG_PARAM_RE.match(cleaned) is None)


def sub_mutates_any_var(sub: SubstitutionSpan) -> bool:
    """True when a parameter or arithmetic expansion may mutate any variable."""
    inner = sub.inner_text.replace("\\\n", "")
    if sub.kind == SubstitutionKind.PARAMETER:
        return (is_indirect_param_expansion(inner) or "=" in inner or
                arith_mutates_var(inner))
    return sub.kind == SubstitutionKind.ARITHMETIC and arith_mutates_var(inner)


def sub_mutates_var(sub: SubstitutionSpan, var_name: str) -> bool:
    """True when a parameter/arithmetic expansion may mutate `var_name`."""
    inner = sub.inner_text.replace("\\\n", "")
    if sub.kind == SubstitutionKind.PARAMETER:
        if is_indirect_param_expansion(inner):
            return True
        if "=" in inner and (base_var_name(
                sub.var_name) == var_name or inner.startswith(
                    (f"{var_name}=", f"{var_name}:=", f"{var_name}["))):
            return True
        return arith_mutates_var(inner, var_name)
    if sub.kind == SubstitutionKind.ARITHMETIC:
        return arith_mutates_var(inner, var_name)
    return False


def split_decl_lhs(text: str) -> str:
    """Returns assignment LHS, ignoring `=` inside balanced `[...]`."""
    depth = 0
    for idx, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
        elif ch == "=" and depth == 0:
            lhs = text[:idx]
            return lhs[:-1] if lhs.endswith("+") else lhs
    return text


def iter_bracket_subscripts(
    text: str,
    *,
    require_assign: bool = False,
) -> Iterator[str]:
    """Yields inner text of balanced `[...]` spans (ignoring prior stray `[`)."""
    cleaned = text.replace("\\\n", "")
    opens: list[int] = []
    for idx, ch in enumerate(cleaned):
        if ch == "[":
            opens.append(idx + 1)
        elif ch == "]" and opens:
            start = opens.pop()
            if not require_assign or cleaned[idx + 1:].startswith(("=", "+=")):
                yield cleaned[start:idx]
    if opens and not require_assign:
        yield cleaned[opens[0]:]


def subscripts_mutate(
    text: str,
    var_name: str | None,
    *,
    require_assign: bool = False,
) -> bool:
    """True when any bracketed subscript in `text` mutates `var_name`."""
    if "[" not in text or (require_assign and "=" not in text):
        return False
    return any(
        arith_mutates_var(sub, var_name)
        for sub in iter_bracket_subscripts(text, require_assign=require_assign))


def extract_bracket_subscript(text: str) -> str | None:
    """Returns inner text of a leading balanced `[...]` subscript."""
    if not text.startswith("["):
        return None
    depth = 0
    for idx, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[1:idx]
    return text[1:]


__all__: Final[tuple[str, ...]] = (
    "ARITH_ANY_ASSIGN_RE",
    "arith_mutates_var",
    "base_var_name",
    "extract_bracket_subscript",
    "is_indirect_param_expansion",
    "iter_bracket_subscripts",
    "split_decl_lhs",
    "sub_mutates_any_var",
    "sub_mutates_var",
    "subscripts_mutate",
)
