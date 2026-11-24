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
"""Pure zero-I/O low-level delimiter and literal scanners for C-like tokens."""

from __future__ import annotations

from typing import Final

from lib.formal.clike_js_template import (
    MAX_TEMPLATE_DEPTH,
    scan_js_regex_literal,
    scan_js_template_literal,
    scan_quoted_literal,
)
from lib.formal.clike_lexical_types import DelimiterSpec
from lib.formal.normalizer_types import NormalizationFallbackReason

__PURE_ZERO_IO__: Final[bool] = True

_HEX_CHARS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")
_BIN_CHARS: Final[frozenset[str]] = frozenset("01")
_DEC_CHARS: Final[frozenset[str]] = frozenset("0123456789")
_RAW_DELIM_INVALID: Final[frozenset[str]] = frozenset(" \t\r\n\v\f()\\")
CPP_RAW_PREFIXES: Final[tuple[str, ...]] = ("u8R", "uR", "UR", "LR", "R")


def _match_spliced_block_close(
    text: str,
    pos: int,
    *,
    allow_splice: bool,
) -> tuple[int, int] | None:
    """Matches `*/` or C/C++ phase-2 spliced `*\\\\\\n/` at `pos`."""
    n = len(text)
    if pos >= n or text[pos] != "*":
        return None
    j = pos + 1
    newlines = 0
    if allow_splice:
        while j + 1 < n and text[j] == "\\" and text[j + 1] == "\n":
            newlines += 1
            j += 2
    if j < n and text[j] == "/":
        return j + 1, newlines
    return None


def scan_block_comment(
    text: str,
    start: int,
    line: int,
    spec: DelimiterSpec,
    *,
    allow_splice: bool = False,
) -> tuple[int, int, bool]:
    """Scans flat or depth-counted nested `/* ... */` comments."""
    n = len(text)
    open_d, close_d = spec.open_delim, spec.close_delim
    i = start + len(open_d)
    depth = 1
    std_block = (open_d == "/*" and close_d == "*/")
    while i < n and depth > 0:
        if spec.allows_nested_open and text.startswith(open_d, i):
            depth += 1
            i += len(open_d)
        elif std_block and allow_splice and text[i] == "*":
            hit = _match_spliced_block_close(text, i, allow_splice=True)
            if hit is not None:
                i, extra_nl = hit
                line += extra_nl
                depth -= 1
            else:
                i += 1
        elif text.startswith(close_d, i):
            depth -= 1
            i += len(close_d)
        else:
            if text[i] == "\n":
                line += 1
            i += 1
    return i, line, depth == 0


def find_java_unicode_escape_offset(chunk: str) -> int | None:
    """Returns first offset of an unescaped Java `\\u` (JLS §3.3), or None."""
    n = len(chunk)
    i = 0
    while i < n:
        if chunk[i] == "\\":
            bs_start = i
            while i < n and chunk[i] == "\\":
                i += 1
            if i < n and chunk[i] == "u" and (i - bs_start) % 2 == 1:
                return i - 1
        else:
            i += 1
    return None


def scan_cpp_raw_string(
    text: str,
    start: int,
    line: int,
    prefix_len: int,
) -> tuple[int, int, str] | None:
    """Scans C++11 `R"delim(...)delim"` with zero backslash escaping."""
    n = len(text)
    delim_start = start + prefix_len + 1
    i = delim_start
    while i < n and text[i] != "(":
        if text[i] in _RAW_DELIM_INVALID or (i - delim_start) >= 16:
            return None
        i += 1
    if i >= n or text[i] != "(":
        return None
    closer = f"){text[delim_start:i]}\""
    close_idx = text.find(closer, i + 1)
    if close_idx < 0:
        return None
    end = close_idx + len(closer)
    return end, line + text[start:end].count("\n"), text[start:end]


def scan_java_text_block(
    text: str,
    start: int,
    line: int,
) -> tuple[int, int, str] | None:
    """Scans Java 15+ backslash-escaped `\"\"\"...\"\"\"` text blocks."""
    n = len(text)
    i = start + 3
    cur_line = line
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            if text[i + 1] == "\n":
                cur_line += 1
            i += 2
            continue
        if text.startswith('"""', i):
            end = i + 3
            return end, cur_line, text[start:end]
        if ch == "\n":
            cur_line += 1
        i += 1
    return None


def _is_cpp_digit_separator(text: str, pos: int, bound: int) -> bool:
    """Returns True when `'` at `pos` separates digits inside a numeric token."""
    n = len(text)
    if pos <= bound or pos + 1 >= n:
        return False
    if text[pos - 1] not in _HEX_CHARS or text[pos + 1] not in _HEX_CHARS:
        return False
    k = pos - 1
    while k >= bound and (text[k] in _HEX_CHARS or
                          text[k] in ("'", "x", "X", "b", "B")):
        k -= 1
    # Guard against `u8'x'` literal prefix where the run includes `u`.
    if k >= bound and (text[k].isalpha() or text[k] == "_"):
        return False
    return text[k + 1].isdigit()


def scan_preprocessor_line(
    text: str,
    start: int,
    line: int,
    *,
    allow_cpp_raw: bool = True,
    allow_cpp_sep: bool = True,
) -> tuple[int, int, NormalizationFallbackReason | None, str]:
    """Scans a logical C/C++ `#...` or `%:...` directive with `\\` splicing."""
    n = len(text)
    i = start
    cur_line = line
    in_quote: str | None = None
    while i < n:
        ch = text[i]
        if in_quote is not None:
            if ch == "\\":
                if i + 1 >= n:
                    return n, cur_line, (NormalizationFallbackReason.
                                         UNCLOSED_QUOTE_OR_STRING), ""
                if text[i + 1] == "\n":
                    cur_line += 1
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
                i += 1
                continue
            if ch == "\n":
                return i, cur_line, (
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING), ""
            i += 1
            continue
        if text.startswith("/*", i):
            end_i = i + 2
            closed = False
            while end_i < n:
                hit = _match_spliced_block_close(text, end_i, allow_splice=True)
                if hit is not None:
                    end_i, extra_nl = hit
                    cur_line += extra_nl
                    closed = True
                    break
                if text[end_i] == "\n":
                    cur_line += 1
                end_i += 1
            if not closed:
                return n, cur_line, (
                    NormalizationFallbackReason.UNCLOSED_COMMENT), ""
            i = end_i
            continue
        if text.startswith("//", i):
            nl = text.find("\n", i + 2)
            if nl < 0:
                i = n
                break
            if nl > i and text[nl - 1] == "\\":
                cur_line += 1
                i = nl + 1
                continue
            i = nl
            break
        if allow_cpp_raw and (i == start or not (text[i - 1].isalnum() or
                                                 text[i - 1] == "_")):
            raw_p = next(
                (p for p in CPP_RAW_PREFIXES if text.startswith(p + '"', i)),
                None)
            if raw_p is not None:
                res = scan_cpp_raw_string(text, i, cur_line, len(raw_p))
                if res is None:
                    return n, cur_line, (NormalizationFallbackReason.
                                         UNCLOSED_QUOTE_OR_STRING), ""
                i, cur_line = res[0], res[1]
                continue
        if ch == "'" and allow_cpp_sep and _is_cpp_digit_separator(
                text, i, start):
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            i += 1
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            cur_line += 1
            i += 2
            continue
        if ch == "\n":
            break
        i += 1
    if in_quote is not None:
        return n, cur_line, (
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING), ""
    return i, cur_line, None, text[start:i].strip()


def scan_number(
    text: str,
    start: int,
    *,
    allow_cpp_sep: bool,
    allow_trailing_dot: bool = False,
) -> int:
    """Scans numeric literal supporting C++ `'` and JVM/Go/TS `_` separators."""
    n = len(text)
    i = start
    digits = _DEC_CHARS
    if text[i] == "0" and i + 1 < n and text[i + 1] in ("x", "X"):
        digits = _HEX_CHARS
        i += 2
    elif text[i] == "0" and i + 1 < n and text[i + 1] in ("b", "B"):
        digits = _BIN_CHARS
        i += 2

    sep_char = "'" if allow_cpp_sep else "_"

    def _digits(pos: int, allowed: frozenset[str]) -> int:
        while pos < n:
            if text[pos] in allowed:
                pos += 1
            elif (text[pos] == sep_char and pos + 1 < n and
                  text[pos + 1] in allowed):
                pos += 2
            else:
                break
        return pos

    i = _digits(i, digits)
    if i < n and text[i] == "." and digits is not _BIN_CHARS:
        next_ch = text[i + 1] if i + 1 < n else ""
        if digits is _HEX_CHARS:
            # Consume hex fraction (including empty `0x1.p0`) only if a valid
            # `p`/`P` binary exponent follows so `0xFF.and` / `0xFF.plus` stay
            # split at `.`.
            if next_ch in _HEX_CHARS:
                probe = _digits(i + 1, _HEX_CHARS)
            elif next_ch in ("p", "P"):
                probe = i + 1
            else:
                probe = -1
            if probe >= 0 and probe < n and text[probe] in ("p", "P"):
                exp_pos = probe + 1
                if exp_pos < n and text[exp_pos] in ("+", "-"):
                    exp_pos += 1
                if exp_pos < n and text[exp_pos] in _DEC_CHARS:
                    i = probe
        elif next_ch in _DEC_CHARS:
            i = _digits(i + 1, _DEC_CHARS)
        elif allow_trailing_dot and next_ch != "." and not (
                next_ch.isalpha() or next_ch in ("_", "$")):
            i += 1
    exp_chars = ("p", "P") if digits is _HEX_CHARS else ("e", "E")
    if i < n and text[i] in exp_chars:
        probe = i + 1
        if probe < n and text[probe] in ("+", "-"):
            probe += 1
        if probe < n and text[probe] in _DEC_CHARS:
            i = _digits(probe, _DEC_CHARS)
    while i < n and (text[i].isalnum() or text[i] == "_"):
        i += 1
    return i


def scan_kotlin_backtick_ident(text: str, start: int) -> int | None:
    """Scans a single-line Kotlin backtick-escaped identifier `` `name` ``."""
    close = text.find("`", start + 1)
    if close < 0 or close == start + 1 or text.find("\n", start + 1,
                                                    close) >= 0:
        return None
    return close + 1


__all__ = (
    "CPP_RAW_PREFIXES",
    "MAX_TEMPLATE_DEPTH",
    "find_java_unicode_escape_offset",
    "scan_block_comment",
    "scan_cpp_raw_string",
    "scan_java_text_block",
    "scan_js_regex_literal",
    "scan_js_template_literal",
    "scan_kotlin_backtick_ident",
    "scan_number",
    "scan_preprocessor_line",
    "scan_quoted_literal",
)
