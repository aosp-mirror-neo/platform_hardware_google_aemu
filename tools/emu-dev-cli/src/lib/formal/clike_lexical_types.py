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
"""Pure zero-I/O immutable types for table-driven C-like lexical scanning."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from lib.formal.normalizer_types import (
    freeze_str_set,
    freeze_str_tuple,
    require_non_bool_int,
)

__PURE_ZERO_IO__: Final[bool] = True

VALID_DELIMITER_KINDS: Final[frozenset[str]] = frozenset({
    "block_comment",
    "char",
    "line_comment",
    "multiline_string",
    "raw_string",
    "string",
    "template_literal",
})

VALID_OPAQUE_KINDS: Final[frozenset[str]] = frozenset({
    "multiline_string",
    "preprocessor",
    "raw_string",
    "regex_line",
    "template_literal",
})

VALID_IMPORT_FAMILIES: Final[frozenset[str]] = frozenset({
    "cpp",
    "go",
    "java",
    "kotlin",
    "none",
    "ts_js",
})

ASI_SEMI_LEXEME: Final[str] = "<ASI_SEMI>"


def _require_bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(
            f"Invalid {label}={value!r}: expected bool, got "
            f"{type(value).__name__}. Pass True or False explicitly.")
    return value


@dataclass(frozen=True)
class DelimiterSpec:
    """Declarative immutable specification for a comment or literal span."""

    open_delim: str
    close_delim: str
    kind: str
    allows_backslash_escape: bool = False
    allows_nested_open: bool = False
    emits_opaque_token: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.open_delim, str) or not self.open_delim:
            raise ValueError(
                "DelimiterSpec.open_delim must be a non-empty string.")
        if not isinstance(self.close_delim, str):
            raise TypeError(
                "DelimiterSpec.close_delim must be a string ('' for EOL).")
        if self.kind not in VALID_DELIMITER_KINDS:
            allowed = ", ".join(sorted(VALID_DELIMITER_KINDS))
            raise ValueError(
                f"Invalid DelimiterSpec.kind={self.kind!r}; expected one of: "
                f"{allowed}.")
        object.__setattr__(
            self,
            "allows_backslash_escape",
            _require_bool(self.allows_backslash_escape,
                          "allows_backslash_escape"),
        )
        object.__setattr__(
            self,
            "allows_nested_open",
            _require_bool(self.allows_nested_open, "allows_nested_open"),
        )
        object.__setattr__(
            self,
            "emits_opaque_token",
            _require_bool(self.emits_opaque_token, "emits_opaque_token"),
        )


@dataclass(frozen=True)
class OpaqueConstructToken:
    """Canonical opaque token for non-normalizable lexical constructs."""

    kind: str
    raw_lexeme: str
    line: int = 1
    end_line: int = 1
    col: int = 1

    def __post_init__(self) -> None:
        if self.kind not in VALID_OPAQUE_KINDS:
            allowed = ", ".join(sorted(VALID_OPAQUE_KINDS))
            raise ValueError(
                f"Invalid OpaqueConstructToken.kind={self.kind!r}; expected "
                f"one of: {allowed}.")
        if not isinstance(self.raw_lexeme, str):
            raise TypeError("OpaqueConstructToken.raw_lexeme must be str.")
        ln = require_non_bool_int(self.line, label="line", minimum=1)
        end_ln = require_non_bool_int(self.end_line,
                                      label="end_line",
                                      minimum=ln)
        col = require_non_bool_int(self.col, label="col", minimum=1)
        object.__setattr__(self, "line", ln)
        object.__setattr__(self, "end_line", end_ln)
        object.__setattr__(self, "col", col)


@dataclass(frozen=True)
class LexToken:
    """Immutable scanned lexical token carrying exact 1-based line bounds."""

    kind: str
    value: str
    line: int
    end_line: int
    opaque_kind: str = ""

    def __post_init__(self) -> None:
        ln = require_non_bool_int(self.line, label="line", minimum=1)
        end_ln = require_non_bool_int(self.end_line,
                                      label="end_line",
                                      minimum=ln)
        object.__setattr__(self, "kind", str(self.kind))
        object.__setattr__(self, "value", str(self.value))
        object.__setattr__(self, "line", ln)
        object.__setattr__(self, "end_line", end_ln)
        object.__setattr__(self, "opaque_kind", str(self.opaque_kind))

    def as_comparable(self) -> tuple[str, str, str]:
        """Returns the line-insensitive structural comparison key."""
        return (self.kind, self.opaque_kind, self.value)


_BOOL_PROFILE_FIELDS: Final[tuple[str, ...]] = (
    "supports_cpp_digit_separator",
    "supports_cpp_raw_string",
    "supports_cpp_udl_suffix",
    "supports_preprocessor_lines",
    "supports_template_literals",
    "supports_kotlin_string_templates",
    "supports_regex_literal_hazard",
    "supports_arrow_newline_asi",
    "supports_go_asi",
    "supports_kotlin_signed_newline_asi",
    "supports_kotlin_backtick_ident",
    "allow_dollar_ident",
    "allow_backslash_line_continuation",
    "allow_quoted_line_continuation",
    "allow_trailing_decimal_dot",
)


@dataclass(frozen=True)
class LanguageLexicalProfile:
    """Deep-frozen lexical configuration table for one C-like language."""

    name: str
    extensions: frozenset[str]
    delimiters: tuple[DelimiterSpec, ...]
    multi_char_operators: tuple[str, ...]
    import_family: str = "none"
    supports_cpp_digit_separator: bool = False
    supports_cpp_raw_string: bool = False
    supports_cpp_udl_suffix: bool = False
    supports_preprocessor_lines: bool = False
    supports_template_literals: bool = False
    supports_kotlin_string_templates: bool = False
    supports_regex_literal_hazard: bool = False
    supports_arrow_newline_asi: bool = False
    supports_go_asi: bool = False
    supports_kotlin_signed_newline_asi: bool = False
    supports_kotlin_backtick_ident: bool = False
    allow_dollar_ident: bool = False
    allow_backslash_line_continuation: bool = False
    allow_quoted_line_continuation: bool = False
    allow_trailing_decimal_dot: bool = False
    asi_restricted_keywords: frozenset[str] = frozenset()
    asi_suppressing_next_tokens: frozenset[str] = frozenset()
    asi_before_unary_ops: frozenset[str] = frozenset()
    string_prefixes: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("LanguageLexicalProfile.name must be non-empty.")
        if self.import_family not in VALID_IMPORT_FAMILIES:
            allowed = ", ".join(sorted(VALID_IMPORT_FAMILIES))
            raise ValueError(
                f"Invalid import_family={self.import_family!r}; expected one "
                f"of: {allowed}.")
        for field_name in _BOOL_PROFILE_FIELDS:
            _require_bool(getattr(self, field_name), field_name)
        exts = freeze_str_set(self.extensions, label="extensions")
        raw_ops = freeze_str_tuple(self.multi_char_operators,
                                   label="multi_char_operators")
        ops = tuple(
            sorted({op for op in raw_ops if op}, key=lambda s: (-len(s), s)))
        delims = tuple(self.delimiters)
        for spec in delims:
            if not isinstance(spec, DelimiterSpec):
                raise TypeError(f"delimiters must hold DelimiterSpec, got "
                                f"{type(spec).__name__}.")
        # Pre-sort delimiters longest `open_delim` first so greedy matches win.
        sorted_delims = tuple(
            sorted(delims, key=lambda d: (-len(d.open_delim), d.open_delim)))
        prefs = freeze_str_set(self.string_prefixes, label="string_prefixes")
        object.__setattr__(self, "extensions",
                           frozenset(e.lower() for e in exts))
        object.__setattr__(self, "delimiters", sorted_delims)
        object.__setattr__(self, "multi_char_operators", ops)
        object.__setattr__(
            self, "asi_restricted_keywords",
            freeze_str_set(self.asi_restricted_keywords,
                           label="asi_restricted_keywords"))
        object.__setattr__(
            self, "asi_suppressing_next_tokens",
            freeze_str_set(self.asi_suppressing_next_tokens,
                           label="asi_suppressing_next_tokens"))
        object.__setattr__(
            self, "asi_before_unary_ops",
            freeze_str_set(self.asi_before_unary_ops,
                           label="asi_before_unary_ops"))
        object.__setattr__(self, "string_prefixes", prefs)
        object.__setattr__(self, "_sorted_string_prefixes",
                           tuple(sorted(prefs, key=lambda s: (-len(s), s))))

    def sorted_delimiters(self) -> tuple[DelimiterSpec, ...]:
        """Returns delimiters ordered longest `open_delim` first."""
        return self.delimiters

    def sorted_string_prefixes(self) -> tuple[str, ...]:
        """Returns literal prefixes ordered longest first."""
        return object.__getattribute__(self, "_sorted_string_prefixes")


__all__ = (
    "ASI_SEMI_LEXEME",
    "DelimiterSpec",
    "LanguageLexicalProfile",
    "LexToken",
    "OpaqueConstructToken",
    "VALID_DELIMITER_KINDS",
    "VALID_IMPORT_FAMILIES",
    "VALID_OPAQUE_KINDS",
)
