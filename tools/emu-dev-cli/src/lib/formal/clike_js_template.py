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
"""Pure zero-I/O JS/TS template-literal and regex-literal scanners."""

from __future__ import annotations

from typing import Final

from lib.formal.normalizer_types import NormalizationFallbackReason

__PURE_ZERO_IO__: Final[bool] = True

MAX_TEMPLATE_DEPTH: Final[int] = 32
INTERP_REGEX_KEYWORDS: Final[frozenset[str]] = frozenset(
    "await break case continue debugger default delete do else extends in "
    "instanceof new of return throw typeof void yield".split())
CTRL_HEADER_KEYWORDS: Final[frozenset[str]] = frozenset(
    {"for", "if", "while", "with"})


def scan_quoted_literal(
    text: str,
    start: int,
    line: int,
    delim: str,
    *,
    allow_backslash_escape: bool,
    allow_line_continuation: bool,
) -> tuple[int, int, bool, bool]:
    """Scans `'...'` / `\"...\"` returning `(end, end_line, closed, multi)`."""
    n = len(text)
    i = start + len(delim)
    cur_line = line
    multiline = False
    while i < n:
        ch = text[i]
        if allow_backslash_escape and ch == "\\":
            if i + 1 >= n:
                return i, cur_line, False, multiline
            if text[i + 1] == "\n":
                if not allow_line_continuation:
                    return i, cur_line, False, multiline
                cur_line += 1
                multiline = True
            i += 2
            continue
        if ch == delim:
            return i + len(delim), cur_line, True, multiline
        if ch == "\n":
            return i, cur_line, False, multiline
        i += 1
    return n, cur_line, False, multiline


def scan_js_regex_literal(text: str, start: int) -> int | None:
    """Scans a JS/TS single-line `/pattern/flags` regex literal."""
    n = len(text)
    i = start + 1
    in_class = False
    while i < n:
        ch = text[i]
        if ch in ("\n", "\u2028", "\u2029"):
            return None
        if ch == "\\":
            if i + 1 >= n or text[i + 1] in ("\n", "\u2028", "\u2029"):
                return None
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            i += 1
            while i < n and text[i].isalpha():
                i += 1
            return i
        i += 1
    return None


def scan_js_template_literal(
    text: str,
    start: int,
    line: int,
    depth: int = 0,
) -> tuple[int, int, NormalizationFallbackReason | None, str]:
    """Scans JS/TS `` `...${...}...` `` template literal with nested braces."""
    if depth > MAX_TEMPLATE_DEPTH:
        return start, line, NormalizationFallbackReason.NESTING_VIOLATION, ""
    n = len(text)
    i = start + 1
    cur_line = line
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                return n, cur_line, (
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING), ""
            if text[i + 1] == "\n":
                cur_line += 1
            i += 2
            continue
        if ch == "`":
            end = i + 1
            return end, cur_line, None, text[start:end]
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            i, cur_line, err = _skip_interpolation(text, i + 2, cur_line,
                                                   depth + 1)
            if err is not None:
                return i, cur_line, err, ""
            continue
        if ch == "\n":
            cur_line += 1
        i += 1
    return n, cur_line, NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING, ""


def _skip_interpolation(
    text: str,
    start: int,
    line: int,
    depth: int,
) -> tuple[int, int, NormalizationFallbackReason | None]:
    """Skips inside JS/TS `${ ... }`, handling regex literals like `/}/`."""
    if depth > MAX_TEMPLATE_DEPTH:
        return start, line, NormalizationFallbackReason.NESTING_VIOLATION
    n = len(text)
    i = start
    cur_line = line
    brace_depth = 1
    regex_capable = True
    paren_stack: list[bool] = []
    last_ident = ""
    prev_ident = ""
    while i < n and brace_depth > 0:
        ch = text[i]
        if ch in (" ", "\t", "\f", "\v"):
            i += 1
        elif ch == "\n":
            cur_line += 1
            i += 1
        elif ch in ("\u2028", "\u2029"):
            return i, cur_line, NormalizationFallbackReason.ENCODING_OR_NUL_ERROR
        elif text.startswith("//", i):
            nl = text.find("\n", i + 2)
            end = n if nl < 0 else nl
            chunk = text[i + 2:end]
            if "\u2028" in chunk or "\u2029" in chunk:
                return end, cur_line, (
                    NormalizationFallbackReason.ENCODING_OR_NUL_ERROR)
            i = end
        elif text.startswith("/*", i):
            close = text.find("*/", i + 2)
            if close < 0:
                return n, cur_line, NormalizationFallbackReason.UNCLOSED_COMMENT
            cur_line += text[i:close + 2].count("\n")
            i = close + 2
        elif ch in ('"', "'"):
            i, cur_line, closed, _ = scan_quoted_literal(
                text,
                i,
                cur_line,
                ch,
                allow_backslash_escape=True,
                allow_line_continuation=True)
            if not closed:
                return i, cur_line, (
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING)
            regex_capable = False
            prev_ident, last_ident = "", ""
        elif ch == "`":
            i, cur_line, err, _ = scan_js_template_literal(
                text, i, cur_line, depth + 1)
            if err is not None:
                return i, cur_line, err
            regex_capable = False
            prev_ident, last_ident = "", ""
        elif ch == "/":
            if regex_capable:
                end_rx = scan_js_regex_literal(text, i)
                if end_rx is None:
                    return i, cur_line, (
                        NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING)
                i = end_rx
                regex_capable = False
            else:
                i += 2 if i + 1 < n and text[i + 1] == "=" else 1
                regex_capable = True
            prev_ident, last_ident = "", ""
        elif ch == "{":
            brace_depth += 1
            regex_capable = True
            prev_ident, last_ident = "", ""
            i += 1
        elif ch == "}":
            brace_depth -= 1
            regex_capable = True
            prev_ident, last_ident = "", ""
            i += 1
        elif ch == "(":
            is_ctrl = (last_ident in CTRL_HEADER_KEYWORDS or
                       (prev_ident == "for" and last_ident == "await"))
            paren_stack.append(is_ctrl)
            regex_capable = True
            prev_ident, last_ident = "", ""
            i += 1
        elif ch == ")":
            regex_capable = paren_stack.pop() if paren_stack else False
            prev_ident, last_ident = "", ""
            i += 1
        elif ch == "]":
            regex_capable = False
            prev_ident, last_ident = "", ""
            i += 1
        elif ch in ("_", "$") or ch.isalpha():
            j = i + 1
            while j < n and (text[j] in ("_", "$") or text[j].isalnum()):
                j += 1
            prev_ident, last_ident = last_ident, text[i:j]
            regex_capable = last_ident in INTERP_REGEX_KEYWORDS
            i = j
        elif ch.isdigit():
            while i < n and (text[i].isalnum() or text[i] in ("_", ".")):
                i += 1
            regex_capable = False
            prev_ident, last_ident = "", ""
        elif text.startswith("++", i) or text.startswith("--", i):
            regex_capable = False
            prev_ident, last_ident = "", ""
            i += 2
        else:
            regex_capable = ch != "."
            prev_ident, last_ident = "", ""
            i += 1
    if brace_depth > 0:
        return n, cur_line, NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING
    return i, cur_line, None


__all__ = (
    "CTRL_HEADER_KEYWORDS",
    "INTERP_REGEX_KEYWORDS",
    "MAX_TEMPLATE_DEPTH",
    "scan_js_regex_literal",
    "scan_js_template_literal",
    "scan_quoted_literal",
)
