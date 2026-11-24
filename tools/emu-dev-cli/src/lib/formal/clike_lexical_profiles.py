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
"""Pure zero-I/O declarative language profile tables for C-like normalizer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Final

from lib.formal.clike_lexical_types import (
    DelimiterSpec,
    LanguageLexicalProfile,
)

__PURE_ZERO_IO__: Final[bool] = True

_LINE_COMMENT: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="//",
    close_delim="\n",
    kind="line_comment",
    allows_backslash_escape=False,
    allows_nested_open=False,
    emits_opaque_token=False,
)
_FLAT_BLOCK: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="/*",
    close_delim="*/",
    kind="block_comment",
    allows_backslash_escape=False,
    allows_nested_open=False,
    emits_opaque_token=False,
)
_NESTED_BLOCK: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="/*",
    close_delim="*/",
    kind="block_comment",
    allows_backslash_escape=False,
    allows_nested_open=True,
    emits_opaque_token=False,
)
_DQ_STR: Final[DelimiterSpec] = DelimiterSpec(
    open_delim='"',
    close_delim='"',
    kind="string",
    allows_backslash_escape=True,
    allows_nested_open=False,
    emits_opaque_token=False,
)
_SQ_CHAR: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="'",
    close_delim="'",
    kind="char",
    allows_backslash_escape=True,
    allows_nested_open=False,
    emits_opaque_token=False,
)
_SQ_STR: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="'",
    close_delim="'",
    kind="string",
    allows_backslash_escape=True,
    allows_nested_open=False,
    emits_opaque_token=False,
)
_JAVA_TEXT_BLOCK: Final[DelimiterSpec] = DelimiterSpec(
    open_delim='"""',
    close_delim='"""',
    kind="multiline_string",
    allows_backslash_escape=True,
    allows_nested_open=False,
    emits_opaque_token=True,
)
_KOTLIN_RAW_STR: Final[DelimiterSpec] = DelimiterSpec(
    open_delim='"""',
    close_delim='"""',
    kind="raw_string",
    allows_backslash_escape=False,
    allows_nested_open=False,
    emits_opaque_token=True,
)
_GO_RAW_STR: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="`",
    close_delim="`",
    kind="raw_string",
    allows_backslash_escape=False,
    allows_nested_open=False,
    emits_opaque_token=True,
)
_JS_TEMPLATE: Final[DelimiterSpec] = DelimiterSpec(
    open_delim="`",
    close_delim="`",
    kind="template_literal",
    allows_backslash_escape=True,
    allows_nested_open=True,
    emits_opaque_token=True,
)

_SHARED_OPS: Final[tuple[str, ...]] = (
    "<<=",
    ">>=",
    "++",
    "--",
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "<<",
    ">>",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
    "...",
)
_CPP_OPS: Final[tuple[str, ...]] = (
    *_SHARED_OPS,
    "<=>",
    "->*",
    ".*",
    "::",
    "->",
    "##",
)
_JAVA_OPS: Final[tuple[str, ...]] = (*_SHARED_OPS, ">>>=", ">>>", "::", "->")
_KOTLIN_OPS: Final[tuple[str, ...]] = (
    "===",
    "!==",
    "..<",
    "..",
    "::",
    "->",
    "?.",
    "?:",
    "!!",
    "++",
    "--",
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
)
_TS_JS_OPS: Final[tuple[str, ...]] = (
    *_SHARED_OPS,
    ">>>=",
    ">>>",
    "===",
    "!==",
    "**=",
    "**",
    "&&=",
    "||=",
    "??=",
    "=>",
    "?.",
    "??",
)
_GO_OPS: Final[tuple[str, ...]] = (*_SHARED_OPS, "&^=", "&^", "<-", ":=")

C_PROFILE: Final[LanguageLexicalProfile] = LanguageLexicalProfile(
    name="c",
    extensions=frozenset({".c"}),
    delimiters=(_LINE_COMMENT, _FLAT_BLOCK, _DQ_STR, _SQ_CHAR),
    multi_char_operators=_CPP_OPS,
    import_family="cpp",
    supports_cpp_digit_separator=True,
    supports_preprocessor_lines=True,
    allow_backslash_line_continuation=True,
    allow_quoted_line_continuation=True,
    allow_trailing_decimal_dot=True,
    string_prefixes=frozenset({"u8", "u", "U", "L"}),
)

CPP_PROFILE: Final[LanguageLexicalProfile] = replace(
    C_PROFILE,
    name="cpp",
    extensions=frozenset(
        {".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl", ".inc"}),
    supports_cpp_raw_string=True,
    supports_cpp_udl_suffix=True,
)

JAVA_PROFILE: Final[LanguageLexicalProfile] = LanguageLexicalProfile(
    name="java",
    extensions=frozenset({".java"}),
    delimiters=(_LINE_COMMENT, _FLAT_BLOCK, _JAVA_TEXT_BLOCK, _DQ_STR,
                _SQ_CHAR),
    multi_char_operators=_JAVA_OPS,
    import_family="java",
    allow_dollar_ident=True,
    allow_trailing_decimal_dot=True,
)

KOTLIN_PROFILE: Final[LanguageLexicalProfile] = LanguageLexicalProfile(
    name="kotlin",
    extensions=frozenset({".kt", ".kts"}),
    delimiters=(_LINE_COMMENT, _NESTED_BLOCK, _KOTLIN_RAW_STR, _DQ_STR,
                _SQ_CHAR),
    multi_char_operators=_KOTLIN_OPS,
    import_family="kotlin",
    supports_kotlin_string_templates=True,
    supports_kotlin_signed_newline_asi=True,
    supports_kotlin_backtick_ident=True,
    asi_restricted_keywords=frozenset({"return", "throw", "break", "continue"}),
    asi_suppressing_next_tokens=frozenset({".", "?."}),
    asi_before_unary_ops=frozenset({"++", "--"}),
)

# Note: `.tsx` / `.jsx` intentionally stay unmapped (`UNSUPPORTED_LANGUAGE`)
# until a balanced JSX/TSX lexical mode handles `<tag>...</tag>` text nodes
# so literal `//` URLs and `/* ... */` inside JSX text cannot be stripped.
TYPESCRIPT_PROFILE: Final[LanguageLexicalProfile] = LanguageLexicalProfile(
    name="typescript",
    extensions=frozenset({".ts", ".mts", ".cts"}),
    delimiters=(_LINE_COMMENT, _FLAT_BLOCK, _JS_TEMPLATE, _DQ_STR, _SQ_STR),
    multi_char_operators=_TS_JS_OPS,
    import_family="ts_js",
    supports_template_literals=True,
    supports_regex_literal_hazard=True,
    supports_arrow_newline_asi=True,
    allow_dollar_ident=True,
    allow_quoted_line_continuation=True,
    allow_trailing_decimal_dot=True,
    asi_restricted_keywords=frozenset({
        "abstract",
        "accessor",
        "async",
        "break",
        "continue",
        "declare",
        "interface",
        "namespace",
        "return",
        "throw",
        "type",
        "using",
        "yield",
    }),
    asi_suppressing_next_tokens=frozenset({".", "?."}),
    asi_before_unary_ops=frozenset({"++", "--", "!"}),
)

JAVASCRIPT_PROFILE: Final[LanguageLexicalProfile] = replace(
    TYPESCRIPT_PROFILE,
    name="javascript",
    extensions=frozenset({".js", ".mjs", ".cjs"}),
    asi_restricted_keywords=frozenset({
        "accessor",
        "async",
        "break",
        "continue",
        "return",
        "throw",
        "using",
        "yield",
    }),
    asi_before_unary_ops=frozenset({"++", "--"}),
)

GO_PROFILE: Final[LanguageLexicalProfile] = LanguageLexicalProfile(
    name="go",
    extensions=frozenset({".go"}),
    delimiters=(_LINE_COMMENT, _FLAT_BLOCK, _GO_RAW_STR, _DQ_STR, _SQ_CHAR),
    multi_char_operators=_GO_OPS,
    import_family="go",
    supports_go_asi=True,
    allow_trailing_decimal_dot=True,
    asi_restricted_keywords=frozenset(
        {"return", "break", "continue", "fallthrough"}),
    asi_suppressing_next_tokens=frozenset(),
    asi_before_unary_ops=frozenset({"++", "--"}),
)

ALL_PROFILES: Final[tuple[LanguageLexicalProfile, ...]] = (
    C_PROFILE,
    CPP_PROFILE,
    JAVA_PROFILE,
    KOTLIN_PROFILE,
    TYPESCRIPT_PROFILE,
    JAVASCRIPT_PROFILE,
    GO_PROFILE,
)

LANGUAGE_PROFILES: Final[Mapping[str, LanguageLexicalProfile]] = (
    MappingProxyType({profile.name: profile for profile in ALL_PROFILES}))

EXTENSION_TO_PROFILE: Final[Mapping[str, LanguageLexicalProfile]] = (
    MappingProxyType({
        ext: profile for profile in ALL_PROFILES for ext in profile.extensions
    }))

__all__ = (
    "ALL_PROFILES",
    "CPP_PROFILE",
    "C_PROFILE",
    "EXTENSION_TO_PROFILE",
    "GO_PROFILE",
    "JAVASCRIPT_PROFILE",
    "JAVA_PROFILE",
    "KOTLIN_PROFILE",
    "LANGUAGE_PROFILES",
    "TYPESCRIPT_PROFILE",
)
