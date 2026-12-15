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
"""Pure zero-I/O surface declaration, enum, binder, and `#print` parsers."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
import re
from typing import Final

from lib.formal.lean_syntax_constants import DECL_MOD_PREFIX_PATTERN
from lib.formal.lean_syntax_expr import (
    CLOSE_DELIMS, OPEN_DELIMS, find_depth0_assign, find_depth0_colon,
    find_matching_delim, normalize_lean_type, strip_univ_suffix,
)
from lib.formal.lean_syntax_lexer import strip_guillemets
from lib.formal.lean_syntax_types import LeanBinder, LeanDeclSummary, LeanPrintDecl

__PURE_ZERO_IO__: Final[bool] = True

_QUAL_IDENT: Final[str] = (
    r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")
_QUAL_IDENT_RE: Final[re.Pattern[str]] = re.compile(rf"^({_QUAL_IDENT})$")
_ATTR_MOD_RE: Final[re.Pattern[str]] = re.compile(r"@\s*\[([^\]]*)\]")
_PROP_RETURN_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|→|,)\s*Prop$")
_ENUM_BLOCK_STOP_RE: Final[re.Pattern[str]] = re.compile(
    r"\n\s*(?:def|abbrev|theorem|lemma|end|namespace|section|mutual|"
    r"set_option|open|example|#)\b"
)
_DECL_BLOCK_STOP_RE: Final[re.Pattern[str]] = re.compile(
    r"\n\s*(?:end|namespace|section|structure|inductive|mutual|"
    r"set_option|#print|#check|#guard)\b"
)
_ENUM_ARM_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_']*(?:\s*:\s*([A-Za-z_][A-Za-z0-9_']*))?$"
)

PRINT_HEAD_RE: Final[re.Pattern[str]] = re.compile(
    rf"^\s*({DECL_MOD_PREFIX_PATTERN})"
    r"(theorem|def|abbrev|opaque|axiom|constant|inductive|structure|"
    rf"instance|lemma)\s+({_QUAL_IDENT})(?:\.\{{[^{{}}]*\}})?")

_SPLIT_PRINT_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?m)^(?={DECL_MOD_PREFIX_PATTERN}"
    r"(?:theorem|def|abbrev|opaque|axiom|constant|inductive|structure|"
    r"instance|lemma)\s+[A-Za-z_«])")

_STRUCT_HEAD_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?:^|[;\n])\s*{DECL_MOD_PREFIX_PATTERN}"
    rf"(inductive|structure)\s+({_QUAL_IDENT})")

_DECL_HEAD_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?:^|[;\n])\s*{DECL_MOD_PREFIX_PATTERN}"
    rf"(def|abbrev|theorem|lemma)\s+({_QUAL_IDENT})(?:\.\{{[^{{}}]*\}})?")

_BINDER_KIND: Final[dict[str, str]] = {
    "(": "explicit", "{": "implicit", "⦃": "strict_implicit", "[": "instance",
}

_NS_TOK_RE: Final[re.Pattern[str]] = re.compile(
    r":=|=>|[()\[\]{}⦃⦄⟨⟩;]|"
    r"[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*")

_SCOPE_CMD_BLOCK: Final[frozenset[str]] = frozenset(
    "abbrev attribute axiom by class constant def deriving end example export "
    "import in inductive infix infixl infixr instance lemma let local macro "
    "mutual namespace noncomputable notation opaque open partial postfix "
    "prefix private protected public scoped section set_option structure "
    "syntax theorem universe universes unsafe variable variables where".split())


def find_double_brace_end(text: str, start: int) -> int:
    """Finds matching `}}` closing `{{` at `start`, tracking inner braces."""
    if not text.startswith("{{", start):
        return -1
    depth = 0
    i = start + 2
    n = len(text)
    while i < n:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            if depth == 0 and text.startswith("}}", i):
                return i
            depth = max(0, depth - 1)
        i += 1
    return -1


def expand_binder(raw: str, kind: str) -> list[LeanBinder]:
    """Expands one bracketed binder group, handling defaults `(x := v)`."""
    inner = raw.strip()
    if not inner:
        return []
    is_ex = kind == "explicit"
    is_tc = kind == "instance"
    col = find_depth0_colon(inner, stop_at_assign=False)
    if col < 0:
        asgn = find_depth0_assign(inner)
        if asgn >= 0:
            nm_s = inner[:asgn].strip().split()
            nm = nm_s[0] if nm_s else "_"
            return [LeanBinder(nm, "_", kind, is_ex, is_tc)]
        nm = "_inst" if is_tc else inner
        return [LeanBinder(nm, inner, kind, is_ex, is_tc)]
    lhs = inner[:col].strip()
    rhs_full = inner[col + 1:].strip()
    asgn = find_depth0_assign(rhs_full)
    rhs = rhs_full[:asgn].strip() if asgn >= 0 else rhs_full
    names = [t for t in lhs.split() if t] or ["_"]
    return [LeanBinder(nm, rhs, kind, is_ex, is_tc) for nm in names]


def _is_leading_eq_arm_bar(text: str, i: int) -> bool:
    prev_ch = text[i - 1] if i > 0 else "\n"
    nxt_ch = text[i + 1] if i + 1 < len(text) else ""
    if prev_ch not in ("\n", " ", "\t") or nxt_ch == "|":
        return False
    line_start = text.rfind("\n", 0, i)
    return not text[line_start + 1:i].strip()


def _split_depth0_eq_arm_or_assign(text: str) -> tuple[str, str]:
    """Splits `text` into `(header, body)` at the first depth-0 `:=` or eq-compiler `|`."""
    asgn = find_depth0_assign(text)
    depth = 0
    i = 0
    limit = asgn if asgn >= 0 else len(text)
    while i < limit:
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and c == "|" and _is_leading_eq_arm_bar(text, i):
            return text[:i].strip(), text[i:].strip()
        i += 1
    if asgn >= 0:
        return text[:asgn].strip(), text[asgn + 2:].strip()
    return text.strip(), ""


def _consume_scope_name(
    toks: list[tuple[str, int, int]],
    i: int,
) -> tuple[str, int, int]:
    end = toks[i][2]
    if i + 1 >= len(toks):
        return "", end, i
    nxt = toks[i + 1][0]
    if nxt not in _SCOPE_CMD_BLOCK and _QUAL_IDENT_RE.match(nxt):
        return nxt, toks[i + 1][2], i + 1
    return "", end, i


def _pop_namespace_end(stack: list[tuple[str, str]], end_nm: str) -> None:
    if not end_nm:
        if stack and stack[-1][1] == "":
            stack.pop()
        return
    segs = list(reversed(end_nm.split(".")))
    if len(stack) < len(segs):
        return
    top_names = [f[1] for f in stack[-len(segs):]]
    if list(reversed(top_names)) == segs:
        del stack[-len(segs):]
    elif stack and stack[-1][1] == end_nm:
        stack.pop()


def _build_namespace_index(
    stripped_source: str,
) -> tuple[list[int], list[str]]:
    """Builds `O(N)` sorted `(offsets, dotted_prefix)` table for lookup."""
    offsets: list[int] = [0]
    prefixes: list[str] = [""]
    stack: list[tuple[str, str]] = []
    depth = 0
    toks = [
        (m.group(0), m.start(), m.end())
        for m in _NS_TOK_RE.finditer(stripped_source)
    ]
    i = 0
    n = len(toks)
    while i < n:
        tok, _, end = toks[i]
        if tok in OPEN_DELIMS:
            depth += 1
        elif tok in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0 and tok in ("namespace", "section", "mutual"):
            name = ""
            if tok != "mutual":
                name, end, i = _consume_scope_name(toks, i)
            if tok == "namespace" and name:
                stack.extend(("namespace", seg) for seg in name.split("."))
            elif tok != "namespace":
                stack.append((tok, name))
            offsets.append(end)
            prefixes.append(".".join(v for k, v in stack if k == "namespace"))
        elif depth == 0 and tok == "end":
            end_nm, end, i = _consume_scope_name(toks, i)
            _pop_namespace_end(stack, end_nm)
            offsets.append(end)
            prefixes.append(".".join(v for k, v in stack if k == "namespace"))
        i += 1
    return offsets, prefixes


def _namespace_at(index: tuple[list[int], list[str]], pos: int) -> str:
    offsets, prefixes = index
    slot = max(0, bisect_right(offsets, pos) - 1)
    return prefixes[slot]


def _qualify(ns: str, raw_name: str) -> str:
    if raw_name.startswith("_root_."):
        return raw_name[7:]
    return f"{ns}.{raw_name}" if ns else raw_name


def _parse_modifiers(prefix: str) -> tuple[str, ...]:
    joined_attrs = ",".join(_ATTR_MOD_RE.findall(prefix))
    mods = [p.strip() for p in joined_attrs.split(",") if p.strip()]
    bare = _ATTR_MOD_RE.sub(" ", prefix)
    mods.extend(w.strip() for w in bare.split() if w.strip())
    return tuple(mods)


def parse_print_declaration(print_output: str) -> LeanPrintDecl:
    """Parses a single `#print <Name>` block into `LeanPrintDecl`."""
    cleaned = strip_guillemets(print_output).strip()
    if not cleaned:
        raise ValueError("Empty Lean #print declaration output.")
    m = PRINT_HEAD_RE.match(cleaned)
    if not m:
        raise ValueError(f"Unable to parse Lean #print header: {cleaned[:80]}")
    mod_prefix, kind, raw_name = m.group(1), m.group(2), m.group(3)
    rest = cleaned[m.end():].strip()
    head_s, val_s = _split_depth0_eq_arm_or_assign(rest)
    colon_idx = find_depth0_colon(head_s)
    if colon_idx >= 0:
        pre = head_s[:colon_idx].strip()
        rhs = head_s[colon_idx + 1:].strip()
        type_expr = f"∀ {pre}, {rhs}" if pre else rhs
    else:
        type_expr = head_s
    return LeanPrintDecl(
        kind=kind,
        name=strip_univ_suffix(raw_name),
        type_expr=type_expr,
        value_expr=val_s,
        modifiers=_parse_modifiers(mod_prefix),
        raw_text=cleaned,
    )


def parse_print_declarations(stdout: str) -> tuple[LeanPrintDecl, ...]:
    """Splits a multi-declaration `#print` stream into `LeanPrintDecl`s."""
    text = strip_guillemets(stdout).strip()
    if not text:
        return ()
    chunks = [c.strip() for c in _SPLIT_PRINT_RE.split(text) if c.strip()]
    return tuple(
        parse_print_declaration(c) for c in chunks if PRINT_HEAD_RE.match(c))


def _is_prop_return_type(ret_type: str) -> bool:
    norm = normalize_lean_type(ret_type)
    if not norm:
        return False
    return bool(_PROP_RETURN_RE.search(norm))


def _parse_structure_field_types(block: str) -> list[str]:
    fields: list[str] = []
    for ln in block.split("\n"):
        s = ln.strip()
        if not s or s.startswith(("where", "deriving", "extends")):
            continue
        col = find_depth0_colon(s, stop_at_assign=True)
        if col < 0:
            fields.append("<non_enum>")
            continue
        ft = s[col + 1:].strip()
        asgn = find_depth0_assign(ft)
        if asgn >= 0:
            ft = ft[:asgn].strip()
        fm = _QUAL_IDENT_RE.match(ft)
        fields.append(fm.group(1) if fm else "<non_enum>")
    return fields


_PRIMITIVE_ENUM_TYPES: Final[frozenset[str]] = frozenset(
    {"Bool", "Unit", "Empty"}
)


def _mark_enum_resolved(
    name: str,
    enums: set[str],
    frontier: list[str],
) -> None:
    short = name.rsplit(".", 1)[-1]
    for key in (name, short):
        if key not in enums:
            enums.add(key)
            frontier.append(key)


def _register_structure_dependents(
    name: str, unresolved: set[str], dependents: dict[str, list[str]],
) -> None:
    for dep_type in unresolved:
        dependents.setdefault(dep_type, []).append(name)


def _notify_enum_dependents(
    resolved: str,
    dependents: dict[str, list[str]],
    remaining: dict[str, int],
    enums: set[str],
    frontier: list[str],
) -> None:
    for dep_name in dependents.pop(resolved, ()):
        if dep_name in enums:
            continue
        remaining[dep_name] -= 1
        if remaining[dep_name] == 0:
            _mark_enum_resolved(dep_name, enums, frontier)


def _propagate_structure_enums(
    st_map: Mapping[str, list[str]], enums: set[str],
) -> None:
    """Resolves structure enum types in O(V + E) via reverse-dependency worklist.

    Tracks both qualified and unqualified type names in `enums` so field references
    using either form decrement waiting structure counts uniformly.
    """
    remaining: dict[str, int] = {}
    dependents: dict[str, list[str]] = {}
    frontier: list[str] = []
    for name, ftypes in st_map.items():
        if name in enums:
            continue
        unresolved = {
            ft for ft in ftypes if ft not in _PRIMITIVE_ENUM_TYPES and ft not in enums
        }
        if not unresolved:
            _mark_enum_resolved(name, enums, frontier)
            continue
        remaining[name] = len(unresolved)
        _register_structure_dependents(name, unresolved, dependents)
    while frontier:
        _notify_enum_dependents(frontier.pop(), dependents, remaining, enums, frontier)


def _is_unit_enum_arm(arm: str, short_name: str) -> bool:
    m = _ENUM_ARM_RE.match(arm.split("deriving", 1)[0].strip())
    return bool(m and m.group(1) in (None, short_name))


def extract_declared_user_enums(stripped_source: str) -> frozenset[str]:
    """Discovers finite user-declared `inductive`/`structure` enum types."""
    ns_idx = _build_namespace_index(stripped_source)
    ind_map: dict[str, list[str]] = {}
    st_map: dict[str, list[str]] = {}
    blocks = list(_STRUCT_HEAD_RE.finditer(stripped_source))
    for i, m in enumerate(blocks):
        kind, raw_name = m.group(1), m.group(2)
        qname = _qualify(_namespace_at(ns_idx, m.start()), raw_name)
        end = (
            blocks[i + 1].start() if i + 1 < len(blocks) else len(stripped_source)
        )
        block = stripped_source[m.end():end]
        stop = _ENUM_BLOCK_STOP_RE.search(block)
        if stop:
            block = block[:stop.start()]
        if kind == "inductive":
            ind_map[qname] = [
                ln.strip()[1:].strip()
                for ln in block.split("\n")
                if ln.strip().startswith("|")
            ]
        else:
            fields = _parse_structure_field_types(block)
            if fields:
                st_map[qname] = fields
    enums: set[str] = set()
    for name, arms in ind_map.items():
        short = name.rsplit(".", 1)[-1]
        if arms and all(_is_unit_enum_arm(a, short) for a in arms):
            enums.update((name, short))
    _propagate_structure_enums(st_map, enums)
    return frozenset(enums)


def _extract_header_params(p_part: str) -> tuple[LeanBinder, ...]:
    params: list[LeanBinder] = []
    pos = 0
    while pos < len(p_part):
        if p_part.startswith("{{", pos):
            open_len, kind, close = 2, "strict_implicit", find_double_brace_end(p_part, pos)
        elif (kind := _BINDER_KIND.get(p_part[pos])) is not None:
            open_len, close = 1, find_matching_delim(p_part, pos)
        else:
            pos += 1
            continue
        if close < 0:
            break
        params.extend(expand_binder(p_part[pos + open_len:close], kind))
        pos = close + open_len
    return tuple(params)


def extract_surface_declarations(
    stripped_source: str,
) -> tuple[LeanDeclSummary, ...]:
    """Extracts top-level `def`/`abbrev`/`theorem`/`lemma` summaries."""
    ns_idx = _build_namespace_index(stripped_source)
    matches = list(_DECL_HEAD_RE.finditer(stripped_source))
    out: list[LeanDeclSummary] = []
    for i, m in enumerate(matches):
        kind, raw_name = m.group(1), m.group(2)
        name = _qualify(_namespace_at(ns_idx, m.start()), raw_name)
        end = (
            matches[i + 1].start() if i + 1 < len(matches) else len(stripped_source)
        )
        chunk = stripped_source[m.end():end]
        stop = _DECL_BLOCK_STOP_RE.search(chunk)
        if stop:
            chunk = chunk[:stop.start()]
        line_no = stripped_source[:m.start() + 1].count("\n") + 1
        header, body = _split_depth0_eq_arm_or_assign(chunk)
        col_i = find_depth0_colon(header)
        p_part = header[:col_i].strip() if col_i >= 0 else header
        ret = header[col_i + 1:].strip() if col_i >= 0 else ""
        params = _extract_header_params(p_part)
        out.append(
            LeanDeclSummary(
                kind, name, params, ret, body, line_no, _is_prop_return_type(ret)
            )
        )
    return tuple(out)


__all__ = [
    "PRINT_HEAD_RE",
    "expand_binder",
    "extract_declared_user_enums",
    "extract_surface_declarations",
    "find_double_brace_end",
    "parse_print_declaration",
    "parse_print_declarations",
]
