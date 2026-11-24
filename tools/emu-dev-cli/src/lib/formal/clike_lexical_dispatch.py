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
"""Pure zero-I/O per-kind delimiter dispatch helpers for C-like lexing."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Final

from lib.formal.clike_js_template import (
    MAX_TEMPLATE_DEPTH,
    scan_js_template_literal,
    scan_quoted_literal,
)
from lib.formal.clike_kotlin_strings import (
    MAX_KOTLIN_TEMPLATE_DEPTH,
    scan_kotlin_dq_string,
    scan_kotlin_triple_raw,
)
from lib.formal.clike_lexical_delimiters import (
    scan_block_comment,
    scan_java_text_block,
)
from lib.formal.clike_lexical_rules import LexicalScanResult, make_scan_error
from lib.formal.clike_lexical_types import (
    DelimiterSpec,
    LanguageLexicalProfile,
)
from lib.formal.normalizer_types import NormalizationFallbackReason

__PURE_ZERO_IO__: Final[bool] = True

_GO_DIRECTIVE_PREFIXES: Final[tuple[str, ...]] = (
    "//go:",
    "//line ",
    "//export ",
)
_GO_PLUS_BUILD_RE: Final[re.Pattern[str]] = re.compile(r"^//\s*\+build\b")


@dataclass(frozen=True)
class DelimiterMatch:
    """Structured dispatch result returned by `dispatch_delimiter`."""

    end: int
    end_line: int
    action: str  # "skip" | "skip_block" | "token" | "opaque" | "err"
    token_kind: str = ""
    lexeme: str = ""
    error: LexicalScanResult | None = None


def _emit_kind_for_spec(
    spec: DelimiterSpec,
    *,
    default_opaque: str,
) -> tuple[str, str]:
    """Maps a `DelimiterSpec` to `("opaque" | "token", kind)`."""
    if spec.emits_opaque_token:
        return "opaque", default_opaque
    return "token", spec.kind


def _format_nested_literal_error(
    err_r: NormalizationFallbackReason,
    *,
    construct: str,
    max_depth: int,
    unclosed_remediation: str,
) -> tuple[str, str]:
    """Formats cause-specific `(detail_suffix, remediation)` for nested scans."""
    if err_r == NormalizationFallbackReason.NESTING_VIOLATION:
        return (
            f"{construct} exceeds {max_depth}-level interpolation nesting limit.",
            f"Reduce interpolation nesting depth to <= {max_depth} levels or "
            "run full verification.",
        )
    if err_r == NormalizationFallbackReason.UNCLOSED_COMMENT:
        return (
            f"unclosed block comment inside {construct}.",
            "Close the nested `/* ... */` block comment and re-run verification.",
        )
    if err_r == NormalizationFallbackReason.ENCODING_OR_NUL_ERROR:
        return (
            f"ECMAScript U+2028/U+2029 line separator inside {construct}.",
            "Replace U+2028/U+2029 line terminators with LF.",
        )
    return (
        f"unclosed {construct} or nested literal.",
        unclosed_remediation,
    )


def _scan_line_comment_delim(
    spec: DelimiterSpec,
    text: str,
    pos: int,
    line: int,
    profile: LanguageLexicalProfile,
    label: str,
    path_label: str,
    line_count: int,
) -> DelimiterMatch:
    n = len(text)
    cur, cur_line = pos + len(spec.open_delim), line
    while True:
        nl = text.find("\n", cur)
        end = n if nl < 0 else nl
        chunk = text[pos:end]
        if (profile.import_family == "ts_js" and
            ("\u2028" in chunk or "\u2029" in chunk)):
            err = make_scan_error(
                profile,
                NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                f"{path_label}: {label} L{cur_line} `//` comment contains "
                "ECMAScript U+2028/U+2029 line separator.",
                "Replace U+2028/U+2029 line terminators with LF.",
                line=cur_line,
                label=label,
                line_count=line_count,
            )
            return DelimiterMatch(end, cur_line, "err", error=err)
        if nl >= 0 and profile.allow_backslash_line_continuation and (
                nl > pos and text[nl - 1] == "\\"):
            cur_line += 1
            cur = nl + 1
            continue
        if profile.supports_go_asi and (chunk.startswith(_GO_DIRECTIVE_PREFIXES)
                                        or _GO_PLUS_BUILD_RE.match(chunk)):
            return DelimiterMatch(end, cur_line, "opaque", "preprocessor",
                                  chunk)
        return DelimiterMatch(end, cur_line, "skip", lexeme=chunk)


def _scan_block_comment_delim(
    spec: DelimiterSpec,
    text: str,
    pos: int,
    line: int,
    profile: LanguageLexicalProfile,
    label: str,
    path_label: str,
    line_count: int,
) -> DelimiterMatch:
    end, end_ln, closed = scan_block_comment(
        text,
        pos,
        line,
        spec,
        allow_splice=profile.allow_backslash_line_continuation,
    )
    if not closed:
        err = make_scan_error(
            profile,
            NormalizationFallbackReason.UNCLOSED_COMMENT,
            f"{path_label}: {label} L{line} unclosed `{spec.open_delim}`.",
            "Close the block comment and re-run verification.",
            line=line,
            label=label,
            line_count=line_count,
        )
        return DelimiterMatch(end, end_ln, "err", error=err)
    chunk = text[pos:end]
    if profile.supports_go_asi and chunk.startswith("/*line "):
        return DelimiterMatch(end, end_ln, "opaque", "preprocessor", chunk)
    return DelimiterMatch(end, end_ln, "skip_block", lexeme=chunk)


def _scan_raw_string_delim(
    spec: DelimiterSpec,
    text: str,
    pos: int,
    line: int,
    profile: LanguageLexicalProfile,
    label: str,
    path_label: str,
    line_count: int,
) -> DelimiterMatch:
    n = len(text)
    if spec.open_delim == '"""':
        end, end_ln, err_r, lex = scan_kotlin_triple_raw(text, pos, line)
        if err_r is not None:
            detail_s, remed = _format_nested_literal_error(
                err_r,
                construct='Kotlin raw `"""` literal',
                max_depth=MAX_KOTLIN_TEMPLATE_DEPTH,
                unclosed_remediation="Close the triple-quoted raw string literal.",
            )
            err = make_scan_error(
                profile,
                err_r,
                f"{path_label}: {label} L{end_ln} {detail_s}",
                remed,
                line=end_ln,
                label=label,
                line_count=line_count,
            )
            return DelimiterMatch(n, end_ln, "err", error=err)
        action, tok_kind = _emit_kind_for_spec(spec,
                                               default_opaque="raw_string")
        return DelimiterMatch(end, end_ln, action, tok_kind, lex)
    close = text.find(spec.close_delim, pos + len(spec.open_delim))
    if close < 0:
        err = make_scan_error(
            profile,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
            f"{path_label}: {label} L{line} unclosed `{spec.open_delim}`.",
            "Close the raw string literal.",
            line=line,
            label=label,
            line_count=line_count,
        )
        return DelimiterMatch(n, line, "err", error=err)
    end = close + len(spec.close_delim)
    lex = text[pos:end]
    action, tok_kind = _emit_kind_for_spec(spec, default_opaque="raw_string")
    return DelimiterMatch(end, line + lex.count("\n"), action, tok_kind, lex)


def _scan_multiline_string_delim(
    _spec: DelimiterSpec,
    text: str,
    pos: int,
    line: int,
    profile: LanguageLexicalProfile,
    label: str,
    path_label: str,
    line_count: int,
) -> DelimiterMatch:
    n = len(text)
    res = scan_java_text_block(text, pos, line)
    if res is None:
        err = make_scan_error(
            profile,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
            f"{path_label}: {label} L{line} unclosed text block `\"\"\"`.",
            "Close the Java text block literal.",
            line=line,
            label=label,
            line_count=line_count,
        )
        return DelimiterMatch(n, line, "err", error=err)
    action, tok_kind = _emit_kind_for_spec(_spec,
                                           default_opaque="multiline_string")
    return DelimiterMatch(res[0], res[1], action, tok_kind, res[2])


def _scan_template_literal_delim(
    spec: DelimiterSpec,
    text: str,
    pos: int,
    line: int,
    profile: LanguageLexicalProfile,
    label: str,
    path_label: str,
    line_count: int,
) -> DelimiterMatch:
    n = len(text)
    end, end_ln, err_r, lex = scan_js_template_literal(text, pos, line)
    if err_r is not None:
        detail_s, remed = _format_nested_literal_error(
            err_r,
            construct="JS/TS template literal",
            max_depth=MAX_TEMPLATE_DEPTH,
            unclosed_remediation="Close the template literal or nested `${...}`.",
        )
        err = make_scan_error(
            profile,
            err_r,
            f"{path_label}: {label} L{end_ln} {detail_s}",
            remed,
            line=end_ln,
            label=label,
            line_count=line_count,
        )
        return DelimiterMatch(n, end_ln, "err", error=err)
    action, tok_kind = _emit_kind_for_spec(spec,
                                           default_opaque="template_literal")
    return DelimiterMatch(end, end_ln, action, tok_kind, lex)


def _scan_quoted_delim(
    spec: DelimiterSpec,
    text: str,
    pos: int,
    line: int,
    profile: LanguageLexicalProfile,
    label: str,
    path_label: str,
    line_count: int,
) -> DelimiterMatch:
    if (spec.kind == "string" and spec.open_delim == '"' and
            profile.supports_kotlin_string_templates):
        end, end_ln, err_r, lex, has_interp = scan_kotlin_dq_string(
            text, pos, line)
        if err_r is not None:
            detail_s, remed = _format_nested_literal_error(
                err_r,
                construct="Kotlin string literal",
                max_depth=MAX_KOTLIN_TEMPLATE_DEPTH,
                unclosed_remediation="Close the Kotlin string literal or "
                "`${...}` interpolation.",
            )
            err = make_scan_error(
                profile,
                err_r,
                f"{path_label}: {label} L{end_ln} {detail_s}",
                remed,
                line=end_ln,
                label=label,
                line_count=line_count,
            )
            return DelimiterMatch(end, end_ln, "err", error=err)
        if has_interp or spec.emits_opaque_token:
            return DelimiterMatch(end, end_ln, "opaque", "template_literal",
                                  lex)
        return DelimiterMatch(end, end_ln, "token", "string", lex)

    end, end_ln, closed, multi = scan_quoted_literal(
        text,
        pos,
        line,
        spec.open_delim,
        allow_backslash_escape=spec.allows_backslash_escape,
        allow_line_continuation=profile.allow_quoted_line_continuation,
    )
    if not closed:
        err = make_scan_error(
            profile,
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
            f"{path_label}: {label} L{line} unclosed {spec.kind} literal.",
            "Close the string or character literal on a valid line.",
            line=line,
            label=label,
            line_count=line_count,
        )
        return DelimiterMatch(end, end_ln, "err", error=err)
    lex = text[pos:end]
    if multi or spec.emits_opaque_token:
        return DelimiterMatch(end, end_ln, "opaque", "multiline_string", lex)
    return DelimiterMatch(end, end_ln, "token", spec.kind, lex)


_DelimHandler = Callable[
    [DelimiterSpec, str, int, int, LanguageLexicalProfile, str, str, int],
    DelimiterMatch,
]
_KIND_HANDLERS: Final[Mapping[str, _DelimHandler]] = MappingProxyType({
    "line_comment": _scan_line_comment_delim,
    "block_comment": _scan_block_comment_delim,
    "raw_string": _scan_raw_string_delim,
    "multiline_string": _scan_multiline_string_delim,
    "template_literal": _scan_template_literal_delim,
    "string": _scan_quoted_delim,
    "char": _scan_quoted_delim,
})


def dispatch_delimiter(
    spec: DelimiterSpec,
    text: str,
    pos: int,
    line: int,
    profile: LanguageLexicalProfile,
    label: str,
    path_label: str,
    *,
    line_count: int = 0,
) -> DelimiterMatch:
    """Scans one matched `DelimiterSpec` entry and returns `DelimiterMatch`."""
    handler = _KIND_HANDLERS[spec.kind]
    return handler(spec, text, pos, line, profile, label, path_label,
                   line_count)


__all__ = (
    "DelimiterMatch",
    "dispatch_delimiter",
)
