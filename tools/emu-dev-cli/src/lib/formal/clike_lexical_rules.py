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
"""Pure zero-I/O ASI rules, Go-block heuristics, and scan result builders."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from lib.formal.clike_js_template import INTERP_REGEX_KEYWORDS
from lib.formal.clike_lexical_types import (
    LanguageLexicalProfile,
    LexToken,
    OpaqueConstructToken,
)
from lib.formal.normalizer_types import (
    NormalizationFallbackReason,
    NormalizedTokenResult,
    require_non_bool_int,
)
from lib.formal.normalizer_validation import make_fallback_result

__PURE_ZERO_IO__: Final[bool] = True

_REGEX_PREV_OPS: Final[frozenset[str]] = frozenset(
    "! != !== % %= & && &&= &= ( * ** **= *= + += , - -= ... / /= : ; "
    "< << <<= <= = == === => > >= >> >>= >>> >>>= ? ?? ??= [ ^ ^= { "
    "| |= || ||= } ~".split())
_GO_ASI_KINDS: Final[frozenset[str]] = frozenset(
    {"char", "ident", "number", "string"})
_GO_ASI_VALUES: Final[frozenset[str]] = frozenset({"++", "--", ")", "]", "}"})
_GO_BLOCK_HEADER_KEYWORDS: Final[frozenset[str]] = frozenset({
    "case",
    "default",
    "else",
    "for",
    "func",
    "if",
    "interface",
    "select",
    "struct",
    "switch",
})
_GO_FUNC_LIT_PREV_VALUES: Final[frozenset[str]] = frozenset({
    ";",
    "{",
    "}",
    "=",
    ":=",
    ":",
    "(",
    ",",
    "return",
    "go",
    "defer",
})
_GO_TYPE_MOD_TOKENS: Final[frozenset[str]] = frozenset(
    {"*", "chan", "<-", "map"})
_GO_NON_SIG_IDENT_KEYWORDS: Final[frozenset[str]] = frozenset({
    "break",
    "case",
    "const",
    "continue",
    "default",
    "defer",
    "else",
    "fallthrough",
    "for",
    "go",
    "goto",
    "if",
    "import",
    "interface",
    "package",
    "range",
    "return",
    "select",
    "struct",
    "switch",
    "type",
    "var",
})
_KOTLIN_ASI_CONTINUATION_KEYWORDS: Final[frozenset[str]] = frozenset({
    "catch",
    "else",
    "finally",
    "where",
    "while",
})
_KOTLIN_NON_EXPR_END_KEYWORDS: Final[frozenset[str]] = frozenset({
    "as",
    "class",
    "do",
    "else",
    "for",
    "fun",
    "if",
    "in",
    "interface",
    "is",
    "object",
    "package",
    "try",
    "typealias",
    "val",
    "var",
    "when",
    "while",
})
_KOTLIN_EXPR_END_KINDS: Final[frozenset[str]] = frozenset(
    {"char", "ident", "number", "opaque", "string"})
_KOTLIN_EXPR_END_VALUES: Final[frozenset[str]] = frozenset(
    {")", "]", "}", "++", "--", "!!"})


@dataclass(frozen=True)
class LexicalScanResult:
    """Deep-frozen outcome produced by `scan_clike_tokens`."""

    tokens: tuple[LexToken, ...]
    opaque_tokens: tuple[OpaqueConstructToken, ...]
    line_count: int
    error: NormalizedTokenResult | None = None

    def __post_init__(self) -> None:
        toks = tuple(self.tokens)
        opaques = tuple(self.opaque_tokens)
        for tok in toks:
            if not isinstance(tok, LexToken):
                raise TypeError(
                    f"tokens must hold LexToken, got {type(tok).__name__}.")
        for otok in opaques:
            if not isinstance(otok, OpaqueConstructToken):
                raise TypeError("opaque_tokens must hold OpaqueConstructToken, "
                                f"got {type(otok).__name__}.")
        lc = require_non_bool_int(self.line_count,
                                  label="line_count",
                                  minimum=0)
        if self.error is not None and not isinstance(self.error,
                                                     NormalizedTokenResult):
            raise TypeError("error must be NormalizedTokenResult | None, got "
                            f"{type(self.error).__name__}.")
        object.__setattr__(self, "tokens", toks)
        object.__setattr__(self, "opaque_tokens", opaques)
        object.__setattr__(self, "line_count", lc)


def make_scan_error(
    profile: LanguageLexicalProfile,
    reason: NormalizationFallbackReason,
    detail: str,
    remediation: str,
    *,
    line: int,
    label: str,
    line_count: int = 0,
) -> LexicalScanResult:
    """Builds a fail-closed `LexicalScanResult` carrying structured error."""
    return LexicalScanResult(
        tokens=(),
        opaque_tokens=(),
        line_count=line_count,
        error=make_fallback_result(
            language=profile.name,
            reason=reason,
            detail=detail,
            remediation=remediation,
            origin_line=line if label == "pre_text" else None,
            candidate_line=line if label == "post_text" else None,
        ),
    )


def _is_after_asi_terminated_stmt(tokens: Sequence[LexToken]) -> bool:
    """Returns True when `tokens` ends in an ASI-terminable statement."""
    if (len(tokens) >= 2 and tokens[-1].kind == "ident" and
            tokens[-2].kind == "ident" and
            tokens[-2].value in ("break", "continue") and
            tokens[-2].end_line == tokens[-1].line and
            (len(tokens) < 3 or tokens[-3].value not in (".", "?."))):
        return True
    depth = 0
    rev_stmt: list[tuple[int, LexToken]] = []
    for idx in range(len(tokens) - 1, -1, -1):
        tok = tokens[idx]
        if tok.value in (")", "]", "}"):
            depth += 1
        elif tok.value in ("(", "[", "{"):
            if depth == 0:
                if tok.value == "{":
                    break
                return False
            depth -= 1
        elif depth == 0:
            if tok.value in (";", "}") or tok.kind == "asi_semi":
                break
            rev_stmt.append((idx, tok))
    if not rev_stmt:
        return False
    stmt = list(reversed(rev_stmt))
    k = 0
    while k + 1 < len(stmt) and stmt[k][1].kind == "ident" and (
            stmt[k + 1][1].value == ":"):
        k += 2
    if k >= len(stmt):
        return False
    head_idx, head = stmt[k]
    if head.kind != "ident":
        return False
    if head.value in ("break", "continue"):
        return True
    if head.value == "import":
        return (head_idx + 1 < len(tokens) and
                tokens[head_idx + 1].value not in ("(", "."))
    if head.value == "type":
        return (head_idx + 1 < len(tokens) and
                tokens[head_idx + 1].kind == "ident")
    if head.value == "declare":
        return len(stmt) - k >= 2
    if head.value == "export":
        tail = stmt[k + 1:]
        if not tail:
            return False
        if tail[0][1].kind == "ident" and tail[0][1].value in ("declare",
                                                               "import"):
            return True
        if (len(tail) >= 2 and tail[0][1].kind == "ident" and
                tail[0][1].value == "type" and tail[1][1].kind == "ident"):
            return True
        return (len(tail) >= 2 and tail[-1][1].kind == "string" and
                any(t.kind == "ident" and t.value == "from"
                    for _, t in tail[:-1]))
    return False


def is_regex_capable(
    tokens: Sequence[LexToken],
    paren_was_control: bool,
) -> bool:
    """Returns True when `/` after `tokens` can begin a JS/TS regex literal."""
    if not tokens:
        return True
    prev = tokens[-1]
    if prev.kind == "asi_semi":
        return True
    if prev.kind == "ident" and prev.value in INTERP_REGEX_KEYWORDS:
        return True
    if prev.value in _REGEX_PREV_OPS:
        return True
    if prev.value == ")" and paren_was_control:
        return True
    return _is_after_asi_terminated_stmt(tokens)


def _is_go_block_after_rbrace(tokens: Sequence[LexToken]) -> bool:
    """Distinguishes `{` after `struct{...}`/`interface{...}` vs block `}`."""
    brace_depth = 0
    open_idx = -1
    for idx in range(len(tokens) - 1, -1, -1):
        val = tokens[idx].value
        if val == "}":
            brace_depth += 1
        elif val == "{":
            brace_depth -= 1
            if brace_depth == 0:
                open_idx = idx
                break
    if open_idx <= 0 or tokens[open_idx - 1].value not in ("struct",
                                                          "interface"):
        return True
    depth = 0
    for idx in range(open_idx - 2, -1, -1):
        tok = tokens[idx]
        if tok.value in (")", "]"):
            depth += 1
        elif tok.value in ("(", "["):
            if depth == 0:
                return False
            depth -= 1
        elif depth == 0:
            if tok.kind == "ident" and tok.value == "func":
                if idx == 0:
                    return True
                prev_tok = tokens[idx - 1]
                if (prev_tok.kind == "asi_semi" or
                        prev_tok.value in _GO_FUNC_LIT_PREV_VALUES or
                    (prev_tok.value == "<-" and
                     (idx < 2 or tokens[idx - 2].value != "chan"))):
                    return True
                continue
            if tok.value in _GO_TYPE_MOD_TOKENS:
                continue
            if (tok.kind == "ident" and
                    tok.value not in _GO_NON_SIG_IDENT_KEYWORDS):
                continue
            return False
    return False


def is_go_statement_block_open(
    tokens: Sequence[LexToken],
    scope_stack: Sequence[str] = (),
) -> bool:
    """Estimates whether a Go `{` opens a statement block (vs composite)."""
    if not tokens:
        return True
    prev = tokens[-1]
    if scope_stack and scope_stack[-1] == "go_lit" and prev.value in (
            "{", ",", ":"):
        return False
    if prev.value == "}":
        return _is_go_block_after_rbrace(tokens)
    if prev.value in (";", "{", ":") or prev.kind == "asi_semi":
        return True
    # Walk back inside the current statement (same paren/bracket depth).
    depth = 0
    for idx in range(len(tokens) - 1, -1, -1):
        tok = tokens[idx]
        if tok.value in (")", "]"):
            depth += 1
        elif tok.value in ("(", "["):
            if depth == 0:
                return False
            depth -= 1
        elif depth == 0:
            if tok.value in (";", "{", "}") or tok.kind == "asi_semi":
                break
            if tok.kind == "ident" and tok.value in _GO_BLOCK_HEADER_KEYWORDS:
                return True
            if tok.value in ("=", ":=", ",", "return", "<-", "&"):
                return False
    return False


def should_insert_asi_semi(
    profile: LanguageLexicalProfile,
    tokens: Sequence[LexToken],
    curr: LexToken,
    scope_stack: Sequence[str],
    *,
    last_paren_ctrl: bool = False,
) -> bool:
    """Decides whether a virtual `<ASI_SEMI>` separates `tokens[-1]` & `curr`."""
    prev = tokens[-1]
    if curr.line <= prev.end_line or prev.value == ";" or prev.kind == "asi_semi":
        return False
    if profile.supports_go_asi:
        if curr.value in profile.asi_suppressing_next_tokens:
            return False
        # Per Go spec, semicolons are omitted before `}` of a statement block,
        # NOT before `}` inside a composite literal like `[]int{1, 2\n}`.
        if curr.value == "}" and (not scope_stack or
                                  scope_stack[-1] == "go_block"):
            return False
        if prev.kind in _GO_ASI_KINDS:
            return True
        if prev.kind == "opaque" and prev.opaque_kind == "raw_string":
            return True
        return prev.value in _GO_ASI_VALUES
    if prev.kind == "ident" and prev.value in profile.asi_restricted_keywords:
        return (curr.value not in (";", ",", ")", "]", "}") and
                curr.value not in profile.asi_suppressing_next_tokens)
    if (profile.supports_kotlin_signed_newline_asi and len(tokens) >= 3 and
            prev.kind == "ident" and tokens[-2].value == "@" and
            tokens[-3].kind == "ident" and
            tokens[-3].value in profile.asi_restricted_keywords):
        return curr.value != ";"
    if curr.value in profile.asi_before_unary_ops and (
            prev.kind in ("ident", "number", "string", "char", "opaque") or
            prev.value in (")", "]", "!")):
        return True
    if profile.supports_arrow_newline_asi and curr.value == "=>":
        return True
    in_grouping = bool(scope_stack and scope_stack[-1] in ("(", "["))
    prev_ends_kotlin_expr = (
        (prev.kind in _KOTLIN_EXPR_END_KINDS and
         not (prev.kind == "ident" and
              prev.value in _KOTLIN_NON_EXPR_END_KEYWORDS)) or
        prev.value in _KOTLIN_EXPR_END_VALUES)
    if (profile.supports_kotlin_signed_newline_asi and not in_grouping and
            prev_ends_kotlin_expr):
        if curr.value in ("+", "-"):
            return curr.value not in profile.asi_suppressing_next_tokens
        if curr.value in ("(", "[") or (
                curr.kind == "ident" and
                curr.value not in _KOTLIN_ASI_CONTINUATION_KEYWORDS):
            if prev.value == ")" and last_paren_ctrl:
                return False
            if (len(tokens) >= 2 and tokens[-2].value == "@" and
                (len(tokens) < 3 or tokens[-3].kind != "ident")):
                return False
            return True
    return False


__all__ = (
    "LexicalScanResult",
    "is_go_statement_block_open",
    "is_regex_capable",
    "make_scan_error",
    "should_insert_asi_semi",
)
