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
"""Pure zero-I/O static import extractors for C/C++, Java, Kotlin, TS/JS, Go."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Final

from lib.formal.clike_import_ts import (
    is_member_access,
    parse_ts_import_stmt,
    unquote_go_import_path,
)
from lib.formal.clike_lexical_types import LanguageLexicalProfile, LexToken
from lib.formal.normalizer_types import ImportBinding, require_non_bool_int

__PURE_ZERO_IO__: Final[bool] = True

# Recognizes both `#include` and ISO C/C++ digraph `%:include`.
_INCLUDE_RE: Final[re.Pattern[str]] = re.compile(
    r'^(?:#|%:)\s*include\s*([<"])([^>"\r\n]+)[>"]')
_GO_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[^\W\d]\w*$")
_GO_MAJOR_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"^v\d+$")


def freeze_line_spans(
    raw: Sequence[tuple[int, int]],
    *,
    label: str,
) -> tuple[tuple[int, int], ...]:
    """Deep-freezes a sequence of 1-based `(start_line, end_line)` pairs."""
    return tuple((
        require_non_bool_int(s, label=f"{label}[{idx}][0]", minimum=1),
        require_non_bool_int(e, label=f"{label}[{idx}][1]", minimum=1),
    ) for idx, (s, e) in enumerate(raw))


@dataclass(frozen=True)
class ImportExtractionResult:
    """Deep-frozen top-level import bindings and remaining body tokens."""

    bindings: tuple[ImportBinding, ...]
    body_tokens: tuple[LexToken, ...]
    import_line_spans: tuple[tuple[int, int], ...]
    raw_includes: tuple[tuple[int, str], ...] = ()
    malformed_line: int | None = None
    malformed_detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "bindings", tuple(self.bindings))
        object.__setattr__(self, "body_tokens", tuple(self.body_tokens))
        object.__setattr__(
            self,
            "import_line_spans",
            freeze_line_spans(self.import_line_spans,
                              label="import_line_spans"),
        )
        object.__setattr__(
            self,
            "raw_includes",
            tuple(
                (require_non_bool_int(ln, label="raw_includes.line", minimum=1),
                 str(target)) for ln, target in self.raw_includes),
        )


def _extract_cpp_includes(tokens: Sequence[LexToken]) -> ImportExtractionResult:
    """Tracks `#include` directives in order while retaining body tokens."""
    bindings: list[ImportBinding] = []
    includes: list[tuple[int, str]] = []
    spans: list[tuple[int, int]] = []
    for tok in tokens:
        if tok.kind != "opaque" or tok.opaque_kind != "preprocessor":
            continue
        match = _INCLUDE_RE.match(tok.value)
        if not match:
            continue
        delim = match.group(1)
        close = ">" if delim == "<" else delim
        norm = f"{delim}{match.group(2).strip()}{close}"
        includes.append((tok.line, norm))
        spans.append((tok.line, tok.end_line))
        bindings.append(
            ImportBinding(norm,
                          "#include",
                          norm,
                          is_side_effect=True,
                          line=tok.line))
    return ImportExtractionResult(tuple(bindings), tuple(tokens), tuple(spans),
                                  tuple(includes))


def _jvm_err(
    bindings: Sequence[ImportBinding],
    tokens: Sequence[LexToken],
    spans: Sequence[tuple[int, int]],
    *,
    line: int,
    detail: str,
) -> ImportExtractionResult:
    return ImportExtractionResult(tuple(bindings),
                                  tuple(tokens),
                                  tuple(spans),
                                  malformed_line=line,
                                  malformed_detail=detail)


def _extract_jvm_imports(
    tokens: Sequence[LexToken],
    *,
    is_kotlin: bool,
) -> ImportExtractionResult:
    """Extracts Java/Kotlin top-level `import` declarations strictly."""
    n = len(tokens)
    bindings: list[ImportBinding] = []
    body: list[LexToken] = []
    spans: list[tuple[int, int]] = []
    depth, i = 0, 0
    while i < n:
        tok = tokens[i]
        if tok.value == "{":
            depth += 1
        elif tok.value == "}":
            depth = max(0, depth - 1)
        elif (depth == 0 and tok.kind == "ident" and tok.value == "import" and
              not is_member_access(tokens, i)):
            j, start_ln, end_ln = i + 1, tok.line, tok.end_line
            is_static = False
            is_module = False
            if (not is_kotlin and j < n and tokens[j].kind == "ident" and
                    tokens[j].value == "static"):
                is_static, j = True, j + 1
            elif (not is_kotlin and j + 1 < n and tokens[j].kind == "ident" and
                  tokens[j].value == "module" and
                  tokens[j + 1].kind == "ident"):
                # Java 23/25 `import module <name>;` (JEP 476/511) imports a
                # full module's exported public classes as a wildcard scope.
                is_module, j = True, j + 1
            parts: list[str] = []
            alias_name: str | None = None
            is_wild = False
            expect_seg = True
            saw_semi = False
            while j < n:
                cur = tokens[j]
                if cur.value == ";" or (is_kotlin and cur.kind == "asi_semi"):
                    if expect_seg:
                        return _jvm_err(
                            bindings,
                            tokens,
                            spans,
                            line=cur.line,
                            detail="Malformed `import` ending in `.` before "
                            f"{cur.value!r}.",
                        )
                    saw_semi = cur.value == ";"
                    end_ln, j = cur.end_line, j + 1
                    break
                if expect_seg:
                    if cur.kind == "ident":
                        parts.append(cur.value)
                        end_ln, expect_seg, j = cur.end_line, False, j + 1
                        continue
                    if cur.value == "*" and parts and not is_module:
                        is_wild = True
                        parts.append("*")
                        end_ln, expect_seg, j = cur.end_line, False, j + 1
                        continue
                    return _jvm_err(
                        bindings,
                        tokens,
                        spans,
                        line=cur.line,
                        detail=("Expected identifier or `*` inside `import`, "
                                f"got {cur.value!r}."))
                if not is_wild and alias_name is None and cur.value == ".":
                    end_ln, expect_seg, j = cur.end_line, True, j + 1
                    continue
                if (is_kotlin and not is_wild and alias_name is None and
                        cur.kind == "ident" and cur.value == "as"):
                    if j + 1 < n and tokens[j + 1].kind == "ident":
                        alias_name = tokens[j + 1].value
                        end_ln, j = tokens[j + 1].end_line, j + 2
                        continue
                    return _jvm_err(bindings,
                                    tokens,
                                    spans,
                                    line=cur.line,
                                    detail="Malformed Kotlin `import ... as`.")
                if is_kotlin and cur.line > end_ln:
                    break
                expected = "`.` or `as <alias>`" if is_kotlin else "`.` or `;`"
                return _jvm_err(
                    bindings,
                    tokens,
                    spans,
                    line=cur.line,
                    detail=(f"Unexpected trailing token {cur.value!r} in "
                            f"`import` declaration; expected {expected}."))
            if not parts or expect_seg:
                return _jvm_err(bindings,
                                tokens,
                                spans,
                                line=start_ln,
                                detail="Malformed `import` declaration.")
            if not is_kotlin and not saw_semi:
                return _jvm_err(bindings,
                                tokens,
                                spans,
                                line=start_ln,
                                detail="Java `import` missing terminating `;`.")
            if is_module:
                mod = f"module:{'.'.join(parts)}"
                bindings.append(
                    ImportBinding(mod,
                                  "*",
                                  "*",
                                  is_wildcard=True,
                                  line=start_ln))
            else:
                sym = parts[-1]
                prefix = ".".join(parts[:-1]) if len(parts) > 1 else ""
                mod = f"static:{prefix}" if is_static else prefix
                local = (alias_name if alias_name is not None else
                         ("*" if is_wild else sym))
                bindings.append(
                    ImportBinding(
                        mod,
                        sym,
                        local,
                        is_wildcard=is_wild,
                        line=start_ln,
                        is_explicit_alias=(alias_name is not None),
                    ))
            spans.append((start_ln, end_ln))
            i = j
            continue
        body.append(tok)
        i += 1
    return ImportExtractionResult(tuple(bindings), tuple(body), tuple(spans))


def _go_default_alias(pkg_path: str) -> str:
    """Returns conservative default alias or `""` for ambiguous Go paths.

    Versioned (`v0`/`v1`/`vN`), hyphenated, dotted, or non-identifier Go import
    paths can bind a `package <name>` unrelated to the URL suffix without
    reading source from disk, so return `""` to fail closed on deletion.
    """
    trimmed = pkg_path.rstrip("/")
    if not trimmed or trimmed.startswith("raw:"):
        return ""
    parts = [p for p in trimmed.split("/") if p]
    if not parts:
        return ""
    last = parts[-1]
    if _GO_MAJOR_VERSION_RE.match(last) or not _GO_IDENT_RE.match(last):
        return ""
    return last


def _parse_go_spec(
    tokens: Sequence[LexToken],
    pos: int,
) -> tuple[ImportBinding | None, int, int]:
    alias: str | None = None
    start_ln = tokens[pos].line
    cur = tokens[pos]
    if cur.kind == "ident" or cur.value == ".":
        alias = cur.value
        pos += 1
        if pos >= len(tokens):
            return None, pos, start_ln
        cur = tokens[pos]
    if (cur.kind == "string" or
        (cur.kind == "opaque" and cur.opaque_kind == "raw_string")):
        pkg = unquote_go_import_path(cur.value)
        local = alias if alias is not None else _go_default_alias(pkg)
        b = ImportBinding(
            pkg,
            "",
            local,
            is_side_effect=(alias == "_"),
            is_wildcard=(alias == "."),
            line=start_ln,
            is_explicit_alias=(alias is not None),
        )
        return b, pos + 1, cur.end_line
    return None, pos, start_ln


def _extract_go_imports(tokens: Sequence[LexToken]) -> ImportExtractionResult:
    """Extracts top-level single and parenthesized Go `import` declarations."""
    n = len(tokens)
    bindings: list[ImportBinding] = []
    body: list[LexToken] = []
    spans: list[tuple[int, int]] = []
    depth, i = 0, 0
    while i < n:
        tok = tokens[i]
        if tok.value == "{":
            depth += 1
        elif tok.value == "}":
            depth = max(0, depth - 1)
        elif (depth == 0 and tok.kind == "ident" and tok.value == "import" and
              not is_member_access(tokens, i)):
            j, start_ln = i + 1, tok.line
            if j < n and tokens[j].value == "(":
                j, closed, end_ln = j + 1, False, tok.end_line
                while j < n:
                    if tokens[j].value == ")":
                        end_ln, j, closed = tokens[j].end_line, j + 1, True
                        break
                    if tokens[j].value == ";" or tokens[j].kind == "asi_semi":
                        j += 1
                        continue
                    spec, j, end_ln = _parse_go_spec(tokens, j)
                    if spec is None:
                        bad = tokens[min(j, n - 1)]
                        return _jvm_err(
                            bindings,
                            tokens,
                            spans,
                            line=bad.line,
                            detail=(
                                "Malformed Go import group item: expected "
                                f'`[alias] "pkg/path"`, got {bad.value!r}.'))
                    bindings.append(spec)
                if not closed:
                    return _jvm_err(bindings,
                                    tokens,
                                    spans,
                                    line=start_ln,
                                    detail="Unclosed Go `import (...)` block.")
            elif j < n:
                spec, j, end_ln = _parse_go_spec(tokens, j)
                if spec is None:
                    bad = tokens[min(j, n - 1)]
                    return _jvm_err(
                        bindings,
                        tokens,
                        spans,
                        line=start_ln,
                        detail=("Malformed Go `import` statement: expected "
                                '`[alias] "pkg/path"` or `(...)`, got '
                                f"{bad.value!r}."))
                bindings.append(spec)
            else:
                return _jvm_err(bindings,
                                tokens,
                                spans,
                                line=start_ln,
                                detail="Truncated Go `import` statement.")
            if j < n and (tokens[j].value == ";" or
                          tokens[j].kind == "asi_semi"):
                j += 1
            spans.append((start_ln, end_ln))
            i = j
            continue
        body.append(tok)
        i += 1
    return ImportExtractionResult(tuple(bindings), tuple(body), tuple(spans))


def _extract_ts_js_imports(
    tokens: Sequence[LexToken],) -> ImportExtractionResult:
    """Extracts static ES/TS `import` declarations (keeping dynamic imports)."""
    n = len(tokens)
    bindings: list[ImportBinding] = []
    body: list[LexToken] = []
    spans: list[tuple[int, int]] = []
    depth, i = 0, 0
    while i < n:
        tok = tokens[i]
        if tok.value == "{":
            depth += 1
        elif tok.value == "}":
            depth = max(0, depth - 1)
        elif (depth == 0 and tok.kind == "ident" and tok.value == "import" and
              not is_member_access(tokens, i) and i + 1 < n and
              tokens[i + 1].value not in ("(", ".")):
            parsed, next_i, end_ln, ok = parse_ts_import_stmt(tokens, i)
            if ok:
                bindings.extend(parsed)
                spans.append((tok.line, end_ln))
                i = next_i
                continue
        body.append(tok)
        i += 1
    return ImportExtractionResult(tuple(bindings), tuple(body), tuple(spans))


def extract_clike_imports(
    tokens: Sequence[LexToken],
    profile: LanguageLexicalProfile,
) -> ImportExtractionResult:
    """Dispatches static import extraction for a `LanguageLexicalProfile`."""
    family = profile.import_family
    if family == "cpp":
        return _extract_cpp_includes(tokens)
    if family == "java":
        return _extract_jvm_imports(tokens, is_kotlin=False)
    if family == "kotlin":
        return _extract_jvm_imports(tokens, is_kotlin=True)
    if family == "go":
        return _extract_go_imports(tokens)
    if family == "ts_js":
        return _extract_ts_js_imports(tokens)
    return ImportExtractionResult((), tuple(tokens), ())


__all__ = (
    "ImportExtractionResult",
    "extract_clike_imports",
    "freeze_line_spans",
)
