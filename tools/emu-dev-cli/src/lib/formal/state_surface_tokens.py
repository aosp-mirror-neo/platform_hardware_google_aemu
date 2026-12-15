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
"""Pure zero-I/O token and comment line projections for Stage A."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Final

from lib.formal.clike_lexical_normalizer import (
    CLikeLexicalNormalizer,
    resolve_lexical_profile,
)
from lib.formal.clike_lexical_profiles import ALL_PROFILES
from lib.formal.clike_lexical_types import LanguageLexicalProfile
from lib.formal.diff_token_normalizer import (
    PYTHON_EXTENSIONS,
    YAML_EXTENSIONS,
)
from lib.formal.normalizer_types import MAX_FULL_TOKENIZE_BYTES
from lib.formal.state_surface_comment_scan import (
    scan_multiline_comments_fallback,)
from lib.formal.state_surface_py_tokens import (
    join_code_tokens,
    project_python_lines,
    scan_quoted_step,
)
from lib.formal.yaml_line_scanner import scan_yaml_lines

__PURE_ZERO_IO__: Final[bool] = True

HASH_COMMENT_EXTENSIONS: Final[frozenset[str]] = (PYTHON_EXTENSIONS |
                                                  YAML_EXTENSIONS |
                                                  frozenset({".sh", ".bash"}))
_NESTED_BLOCK_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".kt", ".kts", ".rs"})
CPP_DIGIT_SEP_EXTENSIONS: Final[frozenset[str]] = frozenset(
    ext for profile in ALL_PROFILES if profile.supports_cpp_digit_separator
    for ext in profile.extensions)
_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")


def _scan_brace_interpolation(
    lexeme: str,
    start: int,
    start_line: int,
) -> tuple[int, int, dict[int, list[str]]]:
    """Scans `${...}` with brace-depth matching, splitting exprs by line."""
    n = len(lexeme)
    i = start
    cur_line = start_line
    depth = 1
    quote: str | None = None
    line_buf: dict[int, list[str]] = {}
    while i < n and depth > 0:
        ch = lexeme[i]
        if ch == "\n":
            cur_line += 1
            i += 1
            continue
        emit_line = cur_line
        nxt, cur_line, quote, chunk = scan_quoted_step(
            lexeme,
            i,
            cur_line,
            quote,
            quotes=('"', "'", "`"),
            allow_triple=False,
        )
        if chunk is not None:
            line_buf.setdefault(emit_line, []).append(chunk)
            i = nxt
            continue
        if lexeme.startswith("//", i):
            nl = lexeme.find("\n", i + 2)
            i = n if nl < 0 else nl
            continue
        if lexeme.startswith("/*", i):
            close = lexeme.find("*/", i + 2)
            if close < 0:
                i = n
                break
            cur_line += lexeme[i:close + 2].count("\n")
            i = close + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                i += 1
                break
        line_buf.setdefault(cur_line, []).append(ch)
        i += 1
    by_line: dict[int, list[str]] = {}
    for ln, chars in line_buf.items():
        joined = "".join(chars).strip()
        if joined:
            by_line[ln] = [joined]
    return i, cur_line, by_line


def _extract_template_exprs_by_line(
    lexeme: str,
    start_line: int,
    *,
    allow_dollar_ident: bool,
    allow_backslash_escape: bool,
) -> dict[int, list[str]]:
    """Extracts `${...}` and optional `$ident` expressions per 1-based line."""
    n = len(lexeme)
    i = 0
    cur_line = start_line
    out: dict[int, list[str]] = {}
    while i < n:
        ch = lexeme[i]
        if allow_backslash_escape and ch == "\\":
            if i + 1 < n and lexeme[i + 1] == "\n":
                cur_line += 1
            i += 2
            continue
        if ch == "\n":
            cur_line += 1
            i += 1
            continue
        if lexeme.startswith("${", i):
            nxt, cur_line, exprs = _scan_brace_interpolation(
                lexeme, i + 2, cur_line)
            for ln, parts in exprs.items():
                out.setdefault(ln, []).extend(parts)
            i = nxt
            continue
        if (allow_dollar_ident and ch == "$" and i + 1 < n and
            (lexeme[i + 1].isalpha() or lexeme[i + 1] == "_")):
            j = i + 2
            while j < n and (lexeme[j].isalnum() or lexeme[j] == "_"):
                j += 1
            out.setdefault(cur_line, []).append(lexeme[i + 1:j])
            i = j
            continue
        i += 1
    return out


def _append_exprs_or_empty(
    by_line: dict[int, list[str]],
    exprs: dict[int, list[str]],
    fallback_line: int,
) -> None:
    if exprs:
        for ln, parts in exprs.items():
            by_line.setdefault(ln, []).extend(parts)
    else:
        by_line.setdefault(fallback_line, []).append('""')


def _append_multiline_text(
    by_line: dict[int, list[str]],
    text: str,
    start_line: int,
) -> None:
    for off, sl in enumerate(text.split("\n")):
        if sl.strip():
            by_line.setdefault(start_line + off, []).append(sl)


def _project_clike_lines(
    text: str,
    rel_path: str,
    profile: LanguageLexicalProfile,
    max_bytes: int,
) -> dict[int, str] | None:
    """Projects `CLikeLexicalNormalizer` non-comment tokens onto line map."""
    scan_res = CLikeLexicalNormalizer().scan(
        text,
        profile=profile,
        rel_path=rel_path,
        max_bytes=max_bytes,
    )
    if scan_res.error is not None:
        return None
    by_line: dict[int, list[str]] = {}
    for tok in scan_res.tokens:
        if tok.kind == "asi_semi":
            continue
        if tok.kind == "string" and profile.supports_kotlin_string_templates:
            exprs = (_extract_template_exprs_by_line(
                tok.value,
                tok.line,
                allow_dollar_ident=True,
                allow_backslash_escape=True,
            ) if "$" in tok.value else {})
            _append_exprs_or_empty(by_line, exprs, tok.line)
            continue
        if tok.kind in ("string", "char"):
            by_line.setdefault(tok.line, []).append('""')
            continue
        if tok.kind == "opaque":
            if tok.opaque_kind == "preprocessor":
                _append_multiline_text(by_line, tok.value, tok.line)
            elif tok.opaque_kind == "template_literal" or (
                    tok.opaque_kind == "raw_string" and
                    profile.supports_kotlin_string_templates):
                exprs = _extract_template_exprs_by_line(
                    tok.value,
                    tok.line,
                    allow_dollar_ident=profile.supports_kotlin_string_templates,
                    allow_backslash_escape=(tok.opaque_kind != "raw_string"),
                )
                _append_exprs_or_empty(by_line, exprs, tok.line)
            else:
                by_line.setdefault(tok.line, []).append('""')
            continue
        if "\n" in tok.value:
            _append_multiline_text(by_line, tok.value, tok.line)
        else:
            by_line.setdefault(tok.line, []).append(tok.value)
    return {ln: join_code_tokens(parts) for ln, parts in by_line.items()}


def _project_yaml_lines(text: str, rel_path: str) -> dict[int, str] | None:
    """Projects comment-stripped YAML `YamlLogicalLine`s onto 1-based lines."""
    scanned, _, err = scan_yaml_lines(text.replace("\r\n", "\n"),
                                      label="text",
                                      rel_path=rel_path)
    if err is not None:
        return None
    out: dict[int, str] = {}
    for item in scanned:
        if item.tokens:
            out[item.line_no] = (
                f"{' ' * item.indent_col}{' '.join(item.tokens)}")
    return out


def scan_comment_line(
    line: str,
    *,
    hash_comments: bool,
    block_depth: int = 0,
    nested_blocks: bool = False,
    digit_separators: bool = False,
) -> tuple[str, int]:
    """Strips comments outside quotes; returns `(cleaned, block_depth)`."""
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(line)
    while i < n:
        if not hash_comments and block_depth > 0:
            if nested_blocks and line.startswith("/*", i):
                block_depth += 1
                i += 2
            elif line.startswith("*/", i):
                block_depth -= 1
                i += 2
            else:
                i += 1
            continue
        ch = line[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if (not hash_comments and digit_separators and ch == "'" and
                0 < i < n - 1 and line[i - 1] in _HEX_DIGITS and
                line[i + 1] in _HEX_DIGITS and line[max(0, i - 2):i] != "u8"):
            buf.append(ch)
            i += 1
            continue
        if ch in ('"', "'", "`"):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if hash_comments and ch == "#":
            break
        if not hash_comments and line.startswith("//", i):
            break
        if not hash_comments and line.startswith("/*", i):
            block_depth = 1
            i += 2
            continue
        buf.append(ch)
        i += 1
    return ("".join(buf), block_depth)


def comment_scan_flags(rel_path: str) -> tuple[str, bool, bool, bool]:
    """Returns `(ext, hash_comments, nested_blocks, digit_separators)`."""
    ext = PurePosixPath(rel_path).suffix.lower()
    return (
        ext,
        ext in HASH_COMMENT_EXTENSIONS,
        ext in _NESTED_BLOCK_EXTENSIONS,
        ext in CPP_DIGIT_SEP_EXTENSIONS,
    )


def strip_comments_fallback(
    text: str,
    *,
    rel_path: str,
) -> dict[int, str] | None:
    """Multi-line string/comment stripper; returns `None` on unclosed `/*`."""
    ext, hash_only, nested_blocks, digit_seps = comment_scan_flags(rel_path)
    return scan_multiline_comments_fallback(
        text,
        ext=ext,
        hash_only=hash_only,
        nested_blocks=nested_blocks,
        digit_seps=digit_seps,
    )


def extract_non_comment_lines(
    text: str | None,
    rel_path: str,
    *,
    max_bytes: int = MAX_FULL_TOKENIZE_BYTES,
) -> dict[int, str] | None:
    """Extracts 1-based non-comment, non-docstring code lines from `text`.

    Returns `None` when `text` is `None`, contains NUL bytes, or exceeds
    `max_bytes`.
    """
    if text is None or "\x00" in text:
        return None
    if len(text.encode("utf-8", errors="replace")) > max_bytes:
        return None
    ext = PurePosixPath(rel_path).suffix.lower()
    projected: dict[int, str] | None = None
    if ext in PYTHON_EXTENSIONS:
        projected = project_python_lines(text)
    elif ext in YAML_EXTENSIONS:
        projected = _project_yaml_lines(text, rel_path)
    else:
        profile = resolve_lexical_profile(rel_path=rel_path)
        if profile is not None:
            projected = _project_clike_lines(text, rel_path, profile, max_bytes)
    if projected is not None:
        return projected
    return strip_comments_fallback(text, rel_path=rel_path)


__all__ = (
    "CPP_DIGIT_SEP_EXTENSIONS",
    "HASH_COMMENT_EXTENSIONS",
    "comment_scan_flags",
    "extract_non_comment_lines",
    "scan_comment_line",
    "strip_comments_fallback",
)
