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
"""Pure zero-I/O balanced scope, import, and banned escape-hatch checks."""

from __future__ import annotations

import re
from typing import Final

from lib.formal.lean_syntax_constants import (
    ALLOWED_IMPORT_RE,
    BANNED_LEAN_KEYWORDS,
    DECL_MOD_PREFIX_PATTERN,
    PRELUDE_OPERATOR_CLASSES,
)
from lib.formal.lean_syntax_expr import (
    CLOSE_DELIMS,
    OPEN_DELIMS,
    find_depth0_colon,
    is_ident_char,
    normalize_lean_type,
)
from lib.formal.lean_syntax_lexer import (
    line_starts,
    offset_to_line_col,
    strip_guillemets,
)
from lib.formal.lean_syntax_types import (
    LeanScopeCheckResult,
    LeanScopeFrame,
    LeanViolation,
)

__PURE_ZERO_IO__: Final[bool] = True

_CMD_FOLLOW_BLOCKLIST: Final[frozenset[str]] = frozenset(
    "abbrev attribute axiom by class constant def deriving end example export "
    "import in inductive infix infixl infixr instance lemma let local macro "
    "mutual namespace noncomputable notation opaque open partial postfix "
    "prefix private protected public scoped section set_option structure "
    "syntax theorem universe universes unsafe variable variables where".split())

_NON_CMD_PREV: Final[frozenset[str]] = frozenset(
    {".", ":", ":=", "=>", "=", "|", ","})

_SCOPE_TOK_RE: Final[re.Pattern[str]] = re.compile(
    r":=|=>|[()\[\]{}⦃⦄⟨⟩;.,=|:#@]|[A-Za-z_][A-Za-z0-9_'.]*")

_QUAL_NAME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*$")

_BANNED_KW_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_'])(?:" +
    "|".join(re.escape(k) for k in sorted(BANNED_LEAN_KEYWORDS)) +
    r")(?![A-Za-z0-9_'])")

_IMPORT_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*((?:(?:module|prelude|public|private|meta)\s+)*)"
    r"import(?:\s+(all))?(?:\s+(.*))?$")

_HASH_EVAL_RE: Final[re.Pattern[str]] = re.compile(r"#\s*eval(?![A-Za-z0-9_'])")

_DECIDE_NATIVE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_'])decide\b[^\n;]*?"
    r"(?:(?:\+\s*native(?![A-Za-z0-9_']))|"
    r"(?:native\s*:=\s*true(?![A-Za-z0-9_'])))")

_DEBUG_OPT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_'])debug\s*\.\s*([A-Za-z_][A-Za-z0-9_']*)")

_UNSAFE_OPT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_'])set_option\s+"
    r"(?:(?:relaxedAutoImplicit|autoImplicit)\s+true|"
    r"warn\.sorry\s+false|pp\.explicit\s+false)(?![A-Za-z0-9_'])")

_ATTR_INST_RE: Final[re.Pattern[str]] = re.compile(
    r"@\s*\[[^\]]*\b(?:default_)?instance\b[^\]]*\]", re.DOTALL)

_ATTR_CMD_INST_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_'])attribute\s*\[[^\]]*\b(?:default_)?instance\b[^\]]*\]",
    re.DOTALL)

_INSTANCE_DECL_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?:^|[;\n]|\bin\s+|(?<=\s)){DECL_MOD_PREFIX_PATTERN}"
    r"(?<!\.)(?P<kw>instance)(?![A-Za-z0-9_'])")

_STRUCT_INDUCT_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?:^|[;\n]|\bin\s+)\s*{DECL_MOD_PREFIX_PATTERN}"
    r"(structure|inductive)\s+"
    r"([A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*)")


def _after_depth0_colon(text: str) -> str:
    idx = find_depth0_colon(text, stop_at_assign=True)
    return text[idx + 1:].strip() if idx >= 0 else ""


def _decl_header_slice(text: str, start: int) -> str:
    depth, n = 0, len(text)
    for i in range(start, n):
        c = text[i]
        if c in OPEN_DELIMS:
            depth += 1
        elif c in CLOSE_DELIMS:
            depth = max(0, depth - 1)
        elif depth == 0:
            if c in ("|", ";") or text[i:i + 2] == ":=":
                return text[start:i]
            for kw in ("where", "deriving"):
                k = len(kw)
                if (text.startswith(kw, i) and
                    (i == start or not is_ident_char(text[i - 1])) and
                    (i + k == n or not is_ident_char(text[i + k]))):
                    return text[start:i]
    return text[start:]


def _in_brackets(src: str, pos: int) -> bool:
    """Returns True when `pos` sits inside `@[...]` or non-zero delim depth."""
    dep = 0
    for c in src[:pos]:
        if c in OPEN_DELIMS:
            dep += 1
        elif c in CLOSE_DELIMS:
            dep = max(0, dep - 1)
    return dep > 0


def scan_balanced_scopes(stripped_source: str) -> LeanScopeCheckResult:
    """Checks `section`, `namespace`, and `mutual` ... `end` balance to EOF."""
    stack: list[LeanScopeFrame] = []
    errs: list[LeanViolation] = []
    max_d, depth = 0, 0
    for ln, line in enumerate(stripped_source.split("\n"), 1):
        toks = [
            (m.group(0), m.start() + 1) for m in _SCOPE_TOK_RE.finditer(line)
        ]
        prev, i = "", 0
        while i < len(toks):
            tok, col = toks[i]
            if tok in OPEN_DELIMS:
                depth += 1
            elif tok in CLOSE_DELIMS:
                depth = max(0, depth - 1)
            elif (depth == 0 and prev not in _NON_CMD_PREV and
                  tok in ("section", "namespace", "mutual")):
                name = ""
                if tok != "mutual" and i + 1 < len(toks):
                    nxt = toks[i + 1][0]
                    if (nxt not in _CMD_FOLLOW_BLOCKLIST and
                            _QUAL_NAME_RE.match(nxt)):
                        name = nxt
                        i += 1
                if tok == "namespace" and not name:
                    errs.append(
                        LeanViolation("MALFORMED_NAMESPACE",
                                      "Namespace declaration requires a name.",
                                      ln,
                                      col,
                                      tok,
                                      remediation="Add a namespace name."))
                elif tok == "namespace":
                    for seg in name.split("."):
                        stack.append(LeanScopeFrame("namespace", seg, ln, col))
                    max_d = max(max_d, len(stack))
                else:
                    stack.append(LeanScopeFrame(tok, name, ln, col))
                    max_d = max(max_d, len(stack))
            elif (depth == 0 and prev not in _NON_CMD_PREV and tok == "end"):
                end_nm = ""
                if i + 1 < len(toks):
                    nxt = toks[i + 1][0]
                    if (nxt not in _CMD_FOLLOW_BLOCKLIST and
                            _QUAL_NAME_RE.match(nxt)):
                        end_nm = nxt
                        i += 1
                if not stack:
                    errs.append(
                        LeanViolation("UNMATCHED_END",
                                      "Unexpected end with no open scope.",
                                      ln,
                                      col,
                                      f"end {end_nm}".strip(),
                                      remediation="Remove the extra end."))
                elif end_nm and "." in end_nm:
                    segs = end_nm.split(".")
                    k = len(segs)
                    if (len(stack) >= k and
                        [f.name for f in stack[-k:]] == segs and
                            all(f.kind == "namespace" for f in stack[-k:])):
                        del stack[-k:]
                    else:
                        top = stack.pop()
                        exp = f"end {top.name}" if top.name else "end"
                        errs.append(
                            LeanViolation(
                                "MISMATCHED_END",
                                f"Mismatched scope terminator: expected {exp} "
                                f"for {top.kind} opened at L{top.line}, "
                                f"found end {end_nm}.",
                                ln,
                                col,
                                f"end {end_nm}",
                                remediation=f"Close with {exp}."))
                else:
                    top = stack.pop()
                    if top.name != end_nm:
                        exp = f"end {top.name}" if top.name else "end"
                        got = f"end {end_nm}" if end_nm else "end"
                        errs.append(
                            LeanViolation(
                                "MISMATCHED_END",
                                f"Mismatched scope terminator: expected {exp} "
                                f"for {top.kind} opened at L{top.line}, "
                                f"found {got}.",
                                ln,
                                col,
                                got,
                                remediation=f"Close with {exp}."))
            prev = tok
            i += 1
    for frame in stack:
        lbl = f"{frame.kind} {frame.name}".strip()
        exp = f"end {frame.name}" if frame.name else "end"
        errs.append(
            LeanViolation("UNCLOSED_SCOPE",
                          f"Scope {lbl} opened at L{frame.line} unclosed.",
                          frame.line,
                          frame.column,
                          lbl,
                          remediation=f"Close {lbl} with {exp} before EOF."))
    return LeanScopeCheckResult(not errs and not stack, max_d, tuple(stack),
                                tuple(errs))


def validate_imports(
    stripped_source: str,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[LeanViolation, ...]]:
    """Validates every `import` statement against `^(?:Init|Std)...$`."""
    allowed: list[str] = []
    bad: list[str] = []
    errs: list[LeanViolation] = []
    for ln, raw_line in enumerate(stripped_source.split("\n"), 1):
        for seg in raw_line.split(";"):
            m = _IMPORT_LINE_RE.match(seg)
            if not m:
                continue
            mods, has_all, rest = ((m.group(1) or "").strip(), bool(m.group(2)),
                                   (m.group(3) or "").strip())
            if mods or has_all:
                tag = f"{mods} import{' all' if has_all else ''}".strip()
                errs.append(
                    LeanViolation("DISALLOWED_IMPORT_MODIFIER",
                                  f"Import modifier is forbidden: {tag}.",
                                  ln,
                                  1,
                                  tag,
                                  remediation="Use plain imports."))
            if not rest:
                bad.append("")
                errs.append(
                    LeanViolation("DISALLOWED_IMPORT",
                                  "Import statement is missing a module name.",
                                  ln,
                                  1,
                                  remediation="Add Init/Std target."))
                continue
            for mod in rest.split():
                if ALLOWED_IMPORT_RE.match(mod):
                    allowed.append(mod)
                else:
                    bad.append(mod)
                    errs.append(
                        LeanViolation(
                            "DISALLOWED_IMPORT",
                            f"Disallowed Lean import {mod}; only Init and Std "
                            "modules are allowed.",
                            ln,
                            1,
                            mod,
                            remediation="Import Init or Std submodules only."))
    return tuple(allowed), tuple(bad), tuple(errs)


def scan_banned_patterns(
    stripped_source: str,) -> tuple[tuple[str, ...], tuple[LeanViolation, ...]]:
    """Scans guillemet-stripped comment-free Lean code for soundness escapes."""
    src = strip_guillemets(stripped_source)
    starts = line_starts(src)
    hits: list[str] = []
    errs: list[LeanViolation] = []

    for m in _BANNED_KW_RE.finditer(src):
        kw = m.group(0)
        ln, col = offset_to_line_col(starts, m.start())
        hits.append(kw)
        errs.append(
            LeanViolation("BANNED_KEYWORD",
                          f"Forbidden Lean soundness escape keyword: {kw}.",
                          ln,
                          col,
                          kw,
                          remediation="Remove soundness escape keyword."))

    for pat, code, lbl, msg in (
        (_HASH_EVAL_RE, "BANNED_EVAL_DIRECTIVE", "#eval",
         "Command #eval is forbidden in formal specs."),
        (_DECIDE_NATIVE_RE, "BANNED_DECIDE_NATIVE", "decide +native",
         "Tactic decide +native is forbidden; use decide or bv_decide."),
        (_DEBUG_OPT_RE, "BANNED_DEBUG_OPTION", "debug.*",
         "Compiler debug option reference is forbidden."),
        (_UNSAFE_OPT_RE, "BANNED_UNSAFE_OPTION", "set_option",
         "Option lowering Lean kernel checks is forbidden."),
        (_ATTR_INST_RE, "BANNED_INSTANCE_ATTR", "@[...instance...]",
         "Custom instance attribute is forbidden."),
        (_ATTR_CMD_INST_RE, "BANNED_INSTANCE_ATTR",
         "attribute [...instance...]",
         "Custom instance attribute command is forbidden."),
    ):
        for m in pat.finditer(src):
            ln, col = offset_to_line_col(starts, m.start())
            hits.append(lbl)
            errs.append(
                LeanViolation(code,
                              msg,
                              ln,
                              col,
                              m.group(0).strip(),
                              remediation="Use kernel-checked constructs."))

    seen_inst: set[int] = set()
    for m in _INSTANCE_DECL_RE.finditer(src):
        off = m.start("kw")
        if off in seen_inst or _in_brackets(src, off):
            continue
        seen_inst.add(off)
        ln, col = offset_to_line_col(starts, off)
        after = _after_depth0_colon(_decl_header_slice(src, m.end("kw")))
        cls_tok = after.split()[0] if after else ""
        tail = cls_tok.lstrip("@").split("(", 1)[0].rsplit(".", 1)[-1]
        tok = f"instance:{tail}" if tail else "instance"
        hits.append(tok)
        msg = (f"Custom instance for prelude class {tail} is forbidden."
               if tail in PRELUDE_OPERATOR_CLASSES else
               "Custom instance declarations are forbidden.")
        errs.append(
            LeanViolation("BANNED_INSTANCE_DECL",
                          msg,
                          ln,
                          col,
                          tok,
                          remediation="Use deriving DecidableEq/BEq/Repr."))

    for m in _STRUCT_INDUCT_RE.finditer(src):
        kind, dname = m.group(1), m.group(2)
        after = _after_depth0_colon(_decl_header_slice(src, m.end()))
        sort_s = normalize_lean_type(after)
        is_prop_sort = bool(
            re.search(r"(?:^|→|,)\s*Prop$", sort_s) or
            re.search(r"(?:^|→|,)\s*Sort\s+(?:0|Nat\.zero)$", sort_s))
        if is_prop_sort:
            ln, col = offset_to_line_col(starts, m.start())
            tag = f"{kind}:{dname}:Prop"
            hits.append(tag)
            errs.append(
                LeanViolation(
                    "BANNED_PROP_WRAPPER",
                    f"Prop-valued {kind} wrapper {dname} is forbidden.",
                    ln,
                    col,
                    tag,
                    remediation="Use abbrev/prelude inductive Prop heads."))
    return tuple(hits), tuple(errs)
