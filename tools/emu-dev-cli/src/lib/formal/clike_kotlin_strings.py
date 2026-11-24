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
"""Pure zero-I/O recursive Kotlin template-string scanners (`${...}`)."""

from __future__ import annotations

from typing import Final

from lib.formal.clike_js_template import scan_quoted_literal
from lib.formal.clike_lexical_delimiters import (
    scan_block_comment,
    scan_kotlin_backtick_ident,
)
from lib.formal.clike_lexical_types import DelimiterSpec
from lib.formal.normalizer_types import NormalizationFallbackReason

__PURE_ZERO_IO__: Final[bool] = True

MAX_KOTLIN_TEMPLATE_DEPTH: Final[int] = 32
_KOTLIN_BLOCK_SPEC: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="/*",
    close_delim="*/",
    kind="block_comment",
    allows_nested_open=True,
)


def _skip_kotlin_interpolation(
    text: str,
    start: int,
    line: int,
    depth: int,
) -> tuple[int, int, NormalizationFallbackReason | None]:
    """Skips inside Kotlin `${ ... }` up to its matching closing `}`."""
    if depth > MAX_KOTLIN_TEMPLATE_DEPTH:
        return start, line, NormalizationFallbackReason.NESTING_VIOLATION
    n = len(text)
    i = start
    cur_line = line
    brace_depth = 1
    while i < n and brace_depth > 0:
        ch = text[i]
        if ch == "\n":
            cur_line += 1
            i += 1
        elif text.startswith("//", i):
            nl = text.find("\n", i + 2)
            i = n if nl < 0 else nl
        elif text.startswith("/*", i):
            i, cur_line, closed = scan_block_comment(text, i, cur_line,
                                                     _KOTLIN_BLOCK_SPEC)
            if not closed:
                return n, cur_line, NormalizationFallbackReason.UNCLOSED_COMMENT
        elif text.startswith('"""', i):
            i, cur_line, err, _ = scan_kotlin_triple_raw(
                text, i, cur_line, depth + 1)
            if err is not None:
                return i, cur_line, err
        elif ch == '"':
            i, cur_line, err, _, _ = scan_kotlin_dq_string(
                text, i, cur_line, depth + 1)
            if err is not None:
                return i, cur_line, err
        elif ch == "'":
            end_c, cur_line, closed, _ = scan_quoted_literal(
                text,
                i,
                cur_line,
                "'",
                allow_backslash_escape=True,
                allow_line_continuation=False)
            if not closed:
                return end_c, cur_line, (
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING)
            i = end_c
        elif ch == "`":
            end_bt = scan_kotlin_backtick_ident(text, i)
            if end_bt is None:
                return i, cur_line, (
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING)
            i = end_bt
        elif ch == "{":
            brace_depth += 1
            i += 1
        elif ch == "}":
            brace_depth -= 1
            i += 1
        else:
            i += 1
    if brace_depth > 0:
        return n, cur_line, NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING
    return i, cur_line, None


def scan_kotlin_dq_string(
    text: str,
    start: int,
    line: int,
    depth: int = 0,
) -> tuple[int, int, NormalizationFallbackReason | None, str, bool]:
    """Scans Kotlin `"..."` string tracking nested `${...}` interpolations."""
    if depth > MAX_KOTLIN_TEMPLATE_DEPTH:
        return start, line, NormalizationFallbackReason.NESTING_VIOLATION, "", False
    n = len(text)
    i = start + 1
    cur_line = line
    has_interp = False
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n or text[i + 1] == "\n":
                return i, cur_line, (NormalizationFallbackReason.
                                     UNCLOSED_QUOTE_OR_STRING), "", has_interp
            i += 2
            continue
        if ch == '"':
            end = i + 1
            return end, cur_line, None, text[start:end], has_interp
        if ch == "\n":
            return i, cur_line, (NormalizationFallbackReason.
                                 UNCLOSED_QUOTE_OR_STRING), "", has_interp
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            has_interp = True
            i, cur_line, err = _skip_kotlin_interpolation(
                text, i + 2, cur_line, depth + 1)
            if err is not None:
                return i, cur_line, err, "", has_interp
            continue
        i += 1
    return n, cur_line, (
        NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING), "", has_interp


def scan_kotlin_triple_raw(
    text: str,
    start: int,
    line: int,
    depth: int = 0,
) -> tuple[int, int, NormalizationFallbackReason | None, str]:
    """Scans Kotlin escape-free `\"\"\"...\"\"\"` tracking `${...}` nesting."""
    if depth > MAX_KOTLIN_TEMPLATE_DEPTH:
        return start, line, NormalizationFallbackReason.NESTING_VIOLATION, ""
    n = len(text)
    i = start + 3
    cur_line = line
    while i < n:
        if text.startswith('"""', i):
            end = i + 3
            extra = 0
            # Kotlin greedily consumes up to 2 extra trailing `"` quotes so
            # nested quotes right before `"""` stay inside the literal.
            while end < n and text[end] == '"' and extra < 2:
                end += 1
                extra += 1
            return end, cur_line, None, text[start:end]
        if text.startswith("${", i):
            i, cur_line, err = _skip_kotlin_interpolation(
                text, i + 2, cur_line, depth + 1)
            if err is not None:
                return i, cur_line, err, ""
            continue
        if text[i] == "\n":
            cur_line += 1
        i += 1
    return n, cur_line, NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING, ""


__all__ = (
    "MAX_KOTLIN_TEMPLATE_DEPTH",
    "scan_kotlin_dq_string",
    "scan_kotlin_triple_raw",
)
