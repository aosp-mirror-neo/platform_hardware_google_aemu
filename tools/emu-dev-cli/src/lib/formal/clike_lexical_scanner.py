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
"""Pure zero-I/O table-driven lexical scanner for C-like languages."""

from __future__ import annotations

from typing import Final

from lib.formal.clike_js_template import scan_js_regex_literal
from lib.formal.clike_lexical_delimiters import (
    find_java_unicode_escape_offset,
    scan_kotlin_backtick_ident,
    scan_number,
    scan_preprocessor_line,
)
from lib.formal.clike_lexical_rules import LexicalScanResult, is_regex_capable
from lib.formal.clike_lexical_types import LanguageLexicalProfile, LexToken
from lib.formal.clike_scanner_steps import (
    HSPACE,
    ScanCursor,
    handle_backslash_splice,
    handle_delimiter,
    handle_prefixed_literal,
    handle_punct_and_brackets,
)
from lib.formal.normalizer_types import NormalizationFallbackReason

__PURE_ZERO_IO__: Final[bool] = True


def scan_clike_tokens(
    text: str,
    profile: LanguageLexicalProfile,
    *,
    label: str = "text",
    rel_path: str = "",
) -> LexicalScanResult:
    """Scans normalized text using `profile`'s declarative `DelimiterSpec`s."""
    n = len(text)
    if n == 0:
        return LexicalScanResult(tokens=(), opaque_tokens=(), line_count=0)
    total = text.count("\n") + (0 if text.endswith("\n") else 1)
    cur = ScanCursor(
        text=text,
        profile=profile,
        label=label,
        path_label=rel_path or f"<{profile.name}>",
        total_lines=total,
    )
    if profile.import_family == "java":
        u_off = find_java_unicode_escape_offset(text)
        if u_off is not None:
            u_line = text.count("\n", 0, u_off) + 1
            return cur.fail(
                NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                f"{cur.path_label}: {label} L{u_line} Java source contains "
                "a live `\\u` Unicode escape (JLS §3.3).",
                "Remove raw `\\u` Unicode escapes or run full verification.",
                line=u_line,
            )
    if profile.allow_backslash_line_continuation:
        tri_off = text.find("??/")
        if tri_off >= 0:
            tri_line = text.count("\n", 0, tri_off) + 1
            return cur.fail(
                NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA,
                f"{cur.path_label}: {label} L{tri_line} uses C/C++ "
                "trigraph `??/`.",
                "Avoid trigraph sequences or run full verification.",
                line=tri_line,
            )

    while cur.pos < n:
        i = cur.pos
        ch = text[i]
        if ch in HSPACE or (ch == "\ufeff" and i == 0):
            cur.pos += 1
            continue
        if ch == "\n":
            cur.line += 1
            cur.pos += 1
            cur.line_start = cur.pos
            cur.at_line_start = True
            cur.consecutive_newlines += 1
            # In Go, a blank line terminates any adjacent `cgo` comment block.
            if profile.supports_go_asi and cur.consecutive_newlines >= 2:
                cur.pending_go_comments.clear()
            continue
        if profile.import_family == "ts_js" and ch in ("\u2028", "\u2029"):
            return cur.fail(
                NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                f"{cur.path_label}: {label} L{cur.line} contains JS "
                "U+2028/U+2029 line separator.",
                "Normalize U+2028/U+2029 line terminators to LF.",
            )
        if profile.allow_backslash_line_continuation:
            if ch == "\\" and i + 1 < n and text[i + 1] == "\n":
                err = handle_backslash_splice(cur)
                if err is not None:
                    return err
                continue
        if profile.supports_preprocessor_lines and cur.at_line_start and (
                ch == "#" or text.startswith("%:", i)):
            start_ln, start_col = cur.line, cur.col_at(i)
            end, end_ln, err_r, lex = scan_preprocessor_line(
                text,
                i,
                start_ln,
                allow_cpp_raw=profile.supports_cpp_raw_string,
                allow_cpp_sep=profile.supports_cpp_digit_separator)
            if err_r is not None:
                if err_r == NormalizationFallbackReason.UNCLOSED_COMMENT:
                    detail = (f"{cur.path_label}: {label} L{end_ln} unclosed "
                              "block comment `/* ... */` inside preprocessor "
                              "directive.")
                    remed = ("Close the block comment inside the preprocessor "
                             "directive.")
                else:
                    detail = (f"{cur.path_label}: {label} L{end_ln} unclosed "
                              "string, char, or `R\"...\"` literal inside "
                              "preprocessor directive.")
                    remed = ("Close the string, char, or `R\"...\"` literal "
                             "inside the preprocessor directive.")
                return cur.fail(err_r, detail, remed, line=end_ln)
            cur.emit_opaque("preprocessor", lex, start_ln, end_ln, start_col)
            cur.advance_to(end, end_ln)
            continue
        if (text.startswith("*/", i) and not text.startswith("*/*", i) and
                not text.startswith("*//", i)):
            return cur.fail(
                NormalizationFallbackReason.NESTING_VIOLATION,
                f"{cur.path_label}: {label} L{cur.line} stray `*/` delimiter.",
                "Fix unbalanced `/* ... */` comment nesting.",
            )

        handled, err = handle_delimiter(cur)
        if err is not None:
            return err
        if handled:
            continue

        handled, err = handle_prefixed_literal(cur)
        if err is not None:
            return err
        if handled:
            continue

        if profile.supports_kotlin_backtick_ident and ch == "`":
            end_bt = scan_kotlin_backtick_ident(text, i)
            if end_bt is None:
                return cur.fail(
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                    f"{cur.path_label}: {label} L{cur.line} unclosed Kotlin "
                    "`` ` ``.",
                    "Close the Kotlin backtick-quoted identifier.",
                )
            cur.emit(LexToken("ident", text[i:end_bt], cur.line, cur.line))
            cur.pos = end_bt
            continue

        if (profile.supports_regex_literal_hazard and ch == "/" and
                is_regex_capable(cur.tokens, cur.last_paren_ctrl)):
            end_rx = scan_js_regex_literal(text, i)
            if end_rx is None:
                return cur.fail(
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                    f"{cur.path_label}: {label} L{cur.line} unclosed regex "
                    "`/`.",
                    "Close the regex literal or run full verification.",
                )
            cur.emit_opaque("regex_line", text[i:end_rx], cur.line, cur.line,
                            cur.col_at(i))
            cur.pos = end_rx
            continue

        if ch.isdigit() or (ch == "." and i + 1 < n and text[i + 1].isdigit()):
            end = scan_number(
                text,
                i,
                allow_cpp_sep=profile.supports_cpp_digit_separator,
                allow_trailing_dot=profile.allow_trailing_decimal_dot)
            cur.emit(LexToken("number", text[i:end], cur.line, cur.line))
            cur.pos = end
            continue

        if ch == "_" or (profile.allow_dollar_ident and
                         ch == "$") or ch.isalpha():
            j = i + 1
            while j < n and (text[j] == "_" or
                             (profile.allow_dollar_ident and text[j] == "$") or
                             text[j].isalnum()):
                j += 1
            cur.emit(LexToken("ident", text[i:j], cur.line, cur.line))
            cur.pos = j
            continue

        op = next(
            (o for o in profile.multi_char_operators if text.startswith(o, i)),
            None)
        if op is not None:
            cur.emit(LexToken("op", op, cur.line, cur.line))
            cur.pos += len(op)
            continue

        handle_punct_and_brackets(cur, ch)

    return LexicalScanResult(tuple(cur.tokens), tuple(cur.opaque), total)


__all__ = (
    "LexicalScanResult",
    "scan_clike_tokens",
)
