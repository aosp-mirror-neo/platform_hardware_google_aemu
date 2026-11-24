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
"""Pure zero-I/O static ES/TS `import` declaration parser."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from lib.formal.clike_lexical_types import LexToken
from lib.formal.normalizer_types import ImportBinding

__PURE_ZERO_IO__: Final[bool] = True

_MEMBER_PREV: Final[frozenset[str]] = frozenset({".", "?.", "::"})


def unquote_literal(raw: str) -> str:
    """Strips outer matching quote/backtick delimiters from a literal token."""
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'", "`"):
        return raw[1:-1]
    return raw


def unquote_go_import_path(raw: str) -> str:
    """Unquotes a Go import path, keeping raw vs escaped distinction.

    Double-quoted strings decode backslash escapes (`"a\\x62c"` -> `abc`), while
    raw backtick strings keep backslashes verbatim. Tag raw literals that
    contain `\\` so they cannot alias interpreted double-quoted literals.
    """
    inner = unquote_literal(raw)
    if raw.startswith("`") and "\\" in inner:
        return f"raw:{inner}"
    return inner


def _try_consume_inline_type(
    clause: Sequence[LexToken],
    i: int,
    stmt_type: bool,
) -> tuple[bool, int] | None:
    """Disambiguates inline `type` modifier vs imported identifier `type`.

    Handles `{ type }`, `{ type as x }`, `{ type as }`, `{ type as as x }`,
    `{ type Foo }`, and `{ type 'k-v' as kv }`.
    """
    if clause[i].kind != "ident" or clause[i].value != "type":
        return stmt_type, i
    m = len(clause)
    nxt = clause[i + 1] if i + 1 < m else None
    if nxt is None or nxt.kind not in ("ident", "string"):
        return stmt_type, i
    if nxt.kind == "string" or nxt.value not in (",", "}", "as"):
        return None if stmt_type else (True, i + 1)
    after = clause[i + 2] if i + 2 < m else None
    if after is None or after.value in (",", "}") or (
            after.kind == "ident" and after.value == "as"):
        return None if stmt_type else (True, i + 1)
    return stmt_type, i


def _decode_named_specifiers(
    clause: Sequence[LexToken],
    start: int,
    module: str,
    stmt_type: bool,
    line: int,
) -> tuple[list[ImportBinding], int] | None:
    """Decodes `{ spec, ... }` strictly enforcing commas and inline `type`."""
    m = len(clause)
    i = start + 1  # Past opening `{`.
    if i < m and clause[i].value == "}":
        return [], i + 1
    out: list[ImportBinding] = []
    need_comma = False
    while i < m and clause[i].value != "}":
        if need_comma:
            if clause[i].value != ",":
                return None
            i += 1
            need_comma = False
            if i < m and clause[i].value == "}":
                break
            if i < m and clause[i].value == ",":
                return None
        elif clause[i].value == ",":
            return None
        inline = _try_consume_inline_type(clause, i, stmt_type)
        if inline is None:
            return None
        is_t, i = inline
        if i >= m or clause[i].kind not in ("ident", "string"):
            return None
        is_str_spec = clause[i].kind == "string"
        sym = unquote_literal(clause[i].value)
        i += 1
        if is_str_spec:
            if not (i + 1 < m and clause[i].value == "as" and
                    clause[i + 1].kind == "ident"):
                return None
            local, i = clause[i + 1].value, i + 2
        elif (i + 1 < m and clause[i].kind == "ident" and
              clause[i].value == "as"):
            if clause[i + 1].kind != "ident":
                return None
            local, i = clause[i + 1].value, i + 2
        else:
            local = sym
        out.append(
            ImportBinding(module, sym, local, is_type_only=is_t, line=line))
        need_comma = True
    if i >= m or clause[i].value != "}":
        return None
    return out, i + 1


def _decode_ts_clause(
    clause: Sequence[LexToken],
    module: str,
    stmt_type: bool,
    line: int,
) -> list[ImportBinding] | None:
    """Strictly decodes an ES/TS static `import` clause before `from`."""
    m = len(clause)
    if m == 0:
        return None
    i = 0
    out: list[ImportBinding] = []
    seen_default = False
    if clause[i].kind == "ident":
        out.append(
            ImportBinding(module,
                          "default",
                          clause[i].value,
                          is_type_only=stmt_type,
                          line=line))
        seen_default = True
        i += 1
        if i == m:
            return out
        # Require an explicit `,` separating default binding from `*`/`{...}`
        # so `import defer * as ns` and `import source mod` fail closed.
        if stmt_type or clause[i].value != ",":
            return None
        i += 1
        if i >= m:
            return None

    if clause[i].value == "*":
        if (i + 3 == m and clause[i + 1].kind == "ident" and
                clause[i + 1].value == "as" and clause[i + 2].kind == "ident"):
            out.append(
                ImportBinding(module,
                              "*",
                              clause[i + 2].value,
                              is_type_only=stmt_type,
                              line=line))
            return out
        return None

    if clause[i].value == "{":
        decoded = _decode_named_specifiers(clause, i, module, stmt_type, line)
        if decoded is None:
            return None
        named, end_i = decoded
        if end_i != m:
            return None
        out.extend(named)
        if not out:
            # `import {} from 'mod'` evaluates `'mod'` at runtime per ECMA-262
            # §16.2.2; `import type {} from 'mod'` is type-only.
            return [
                ImportBinding(
                    module,
                    "{}",
                    "",
                    is_side_effect=(not stmt_type),
                    is_type_only=stmt_type,
                    line=line,
                )
            ]
        # Under `tsc --verbatimModuleSyntax`, `import { type T } from './m'`
        # keeps a runtime side-effect import `import './m'`, unlike
        # `import type { T } from './m'` which is completely erased.
        if not stmt_type and not seen_default and all(
                b.is_type_only for b in named):
            out.append(
                ImportBinding(module, "{}", "", is_side_effect=True, line=line))
        return out
    return None


def parse_ts_import_stmt(
    tokens: Sequence[LexToken],
    start: int,
) -> tuple[list[ImportBinding], int, int, bool]:
    """Parses one static ES/TS `import` statement starting at `start`."""
    n, ln, j = len(tokens), tokens[start].line, start + 1
    if j < n and tokens[j].kind == "string":
        mod, end_ln = unquote_literal(tokens[j].value), tokens[j].end_line
        j += 1
        if j < n and tokens[j].value == ";":
            end_ln, j = tokens[j].end_line, j + 1
        return [ImportBinding(mod, "", "", is_side_effect=True,
                              line=ln)], j, end_ln, True
    stmt_type = False
    if (j + 1 < n and tokens[j].kind == "ident" and
            tokens[j].value == "type" and
            tokens[j + 1].value not in ("from", ",", ";", "=")):
        stmt_type, j = True, j + 1
    clause: list[LexToken] = []
    inner = 0
    while j < n:
        cur = tokens[j]
        if cur.value == "{":
            inner += 1
        elif cur.value == "}":
            inner = max(0, inner - 1)
        elif inner == 0 and cur.kind == "ident" and cur.value == "from":
            break
        # Abort immediately on a new `import` keyword or statement boundary so
        # pathological `import x\n` streams cannot degrade into O(n^2) scans.
        elif inner == 0 and (cur.value in (";", "=") or
                             (cur.kind == "ident" and cur.value == "import")):
            return [], start, ln, False
        clause.append(cur)
        j += 1
    if (not clause or j + 1 >= n or tokens[j].value != "from" or
            tokens[j + 1].kind != "string"):
        return [], start, ln, False
    mod = unquote_literal(tokens[j + 1].value)
    end_ln, k = tokens[j + 1].end_line, j + 2
    if k < n and tokens[k].kind == "ident" and tokens[k].value in ("assert",
                                                                   "with"):
        return [], start, ln, False
    if k < n and tokens[k].value == ";":
        end_ln, k = tokens[k].end_line, k + 1
    parsed = _decode_ts_clause(clause, mod, stmt_type, ln)
    if not parsed:
        return [], start, ln, False
    return parsed, k, end_ln, True


def is_member_access(tokens: Sequence[LexToken], idx: int) -> bool:
    """Returns True when `tokens[idx]` follows `.`, `?.`, or `::`."""
    return idx > 0 and tokens[idx - 1].value in _MEMBER_PREV


__all__ = (
    "is_member_access",
    "parse_ts_import_stmt",
    "unquote_go_import_path",
    "unquote_literal",
)
