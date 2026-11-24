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
"""Pure zero-I/O cursor and token-dispatch steps for `scan_clike_tokens`."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from lib.formal.clike_js_template import (
    CTRL_HEADER_KEYWORDS,
    scan_quoted_literal,
)
from lib.formal.clike_lexical_delimiters import (
    CPP_RAW_PREFIXES,
    scan_cpp_raw_string,
)
from lib.formal.clike_lexical_dispatch import dispatch_delimiter
from lib.formal.clike_lexical_rules import (
    LexicalScanResult,
    is_go_statement_block_open,
    make_scan_error,
    should_insert_asi_semi,
)
from lib.formal.clike_lexical_types import (
    ASI_SEMI_LEXEME,
    LanguageLexicalProfile,
    LexToken,
    OpaqueConstructToken,
)
from lib.formal.normalizer_types import NormalizationFallbackReason

__PURE_ZERO_IO__: Final[bool] = True

HSPACE: Final[frozenset[str]] = frozenset({" ", "\t", "\f", "\v"})


def consume_udl_suffix(text: str, end: int) -> int:
    """Extends `end` across a C++11+ user-defined literal `ud-suffix`."""
    n = len(text)
    if end < n and (text[end] == "_" or text[end].isalpha()):
        j = end + 1
        while j < n and (text[j] == "_" or text[j].isalnum()):
            j += 1
        return j
    return end


@dataclass
class ScanCursor:
    """Mutable cursor encapsulating lexer state for `scan_clike_tokens`."""

    text: str
    profile: LanguageLexicalProfile
    label: str
    path_label: str
    total_lines: int
    pos: int = 0
    line: int = 1
    line_start: int = 0
    at_line_start: bool = True
    tokens: list[LexToken] = field(default_factory=list)
    opaque: list[OpaqueConstructToken] = field(default_factory=list)
    paren_stack: list[bool] = field(default_factory=list)
    scope_stack: list[str] = field(default_factory=list)
    last_paren_ctrl: bool = False
    # Adjacent Go comments retained solely to detect a `cgo` preamble directly
    # before `import "C"` (`(start_ln, end_ln, col, raw_lexeme)`).
    pending_go_comments: list[tuple[int, int, int,
                                    str]] = field(default_factory=list)
    consecutive_newlines: int = 0

    def col_at(self, offset: int) -> int:
        return max(1, offset - self.line_start + 1)

    def advance_to(self, end: int, end_line: int) -> None:
        if end_line > self.line:
            last_nl = self.text.rfind("\n", self.pos, end)
            if last_nl >= 0:
                self.line_start = last_nl + 1
        self.line = end_line
        self.pos = end

    def emit(self, tok: LexToken) -> None:
        if (self.profile.supports_go_asi and self.pending_go_comments and
                tok.value in ('"C"', "`C`") and self.tokens and
                self.tokens[-1].kind == "ident" and
                self.tokens[-1].value == "import"):
            # Flush the Go `cgo` preamble directly before `import "C"` as an
            # opaque preprocessor token so C preamble edits fail closed.
            import_tok = self.tokens.pop()
            for s_ln, e_ln, col, lex in self.pending_go_comments:
                self.opaque.append(
                    OpaqueConstructToken("preprocessor", lex, s_ln, e_ln, col))
                self.tokens.append(
                    LexToken("opaque",
                             lex,
                             s_ln,
                             e_ln,
                             opaque_kind="preprocessor"))
            self.tokens.append(import_tok)
            self.pending_go_comments.clear()
        elif (self.profile.supports_go_asi and self.pending_go_comments and
              not (tok.kind == "ident" and tok.value == "import")):
            self.pending_go_comments.clear()

        if self.tokens and should_insert_asi_semi(
                self.profile,
                self.tokens,
                tok,
                self.scope_stack,
                last_paren_ctrl=self.last_paren_ctrl):
            self.tokens.append(
                LexToken("asi_semi", ASI_SEMI_LEXEME, self.tokens[-1].end_line,
                         self.tokens[-1].end_line))
        self.tokens.append(tok)
        self.at_line_start = False
        self.consecutive_newlines = 0
        if tok.value != ")":
            self.last_paren_ctrl = False

    def emit_opaque(self, kind: str, lex: str, start_ln: int, end_ln: int,
                    col: int) -> None:
        self.opaque.append(
            OpaqueConstructToken(kind, lex, start_ln, end_ln, col))
        self.emit(LexToken("opaque", lex, start_ln, end_ln, opaque_kind=kind))

    def fail(
        self,
        reason: NormalizationFallbackReason,
        detail: str,
        remediation: str,
        *,
        line: int | None = None,
    ) -> LexicalScanResult:
        return make_scan_error(
            self.profile,
            reason,
            detail,
            remediation,
            line=self.line if line is None else line,
            label=self.label,
            line_count=self.total_lines,
        )


def _match_string_prefix(
    text: str,
    pos: int,
    prefixes: tuple[str, ...],
) -> tuple[str, str] | None:
    for pref in prefixes:
        for quote in ('"', "'"):
            if text.startswith(pref + quote, pos):
                return (pref, quote)
    return None


def handle_backslash_splice(cur: ScanCursor) -> LexicalScanResult | None:
    """Handles C/C++ phase-2 `\\\\\\n` splicing, failing closed on joins."""
    text = cur.text
    n = len(text)
    i = cur.pos
    prev_is_tok = i > 0 and text[i - 1] not in HSPACE and text[i - 1] != "\n"
    j = i
    lines_jumped = 0
    while j + 1 < n and text[j] == "\\" and text[j + 1] == "\n":
        lines_jumped += 1
        j += 2
    next_is_tok = j < n and text[j] not in HSPACE and text[j] != "\n"
    if prev_is_tok and next_is_tok:
        return cur.fail(
            NormalizationFallbackReason.OPAQUE_CONSTRUCT_DELTA,
            f"{cur.path_label}: {cur.label} L{cur.line} splices adjacent "
            "tokens across `\\\\\\n`.",
            "Remove mid-token line splicing or run full verification.",
        )
    cur.line += lines_jumped
    cur.line_start = j
    cur.pos = j
    return None


def handle_delimiter(cur: ScanCursor) -> tuple[bool, LexicalScanResult | None]:
    """Dispatches the longest matching `DelimiterSpec` at `cur.pos`."""
    delims = cur.profile.sorted_delimiters()
    spec = next(
        (d for d in delims if cur.text.startswith(d.open_delim, cur.pos)), None)
    if spec is None:
        return False, None
    start_pos, start_ln = cur.pos, cur.line
    start_col = cur.col_at(start_pos)
    match = dispatch_delimiter(spec,
                               cur.text,
                               start_pos,
                               start_ln,
                               cur.profile,
                               cur.label,
                               cur.path_label,
                               line_count=cur.total_lines)
    if match.error is not None:
        return True, match.error
    end, end_ln = match.end, match.end_line
    lex = match.lexeme
    if cur.profile.supports_cpp_udl_suffix and spec.kind in ("string", "char"):
        new_end = consume_udl_suffix(cur.text, end)
        if new_end != end:
            lex = cur.text[start_pos:new_end]
            end = new_end
    if match.action == "skip":
        if cur.profile.supports_go_asi:
            cur.pending_go_comments.append((start_ln, end_ln, start_col, lex))
            cur.consecutive_newlines = 0
    elif match.action == "skip_block":
        if cur.profile.supports_go_asi:
            cur.pending_go_comments.append((start_ln, end_ln, start_col, lex))
            cur.consecutive_newlines = 0
        # A multi-line block comment ending right before `#` leaves `pos` at
        # the start of the directive's line for preprocessor dispatch.
        if end_ln > start_ln:
            cur.at_line_start = True
    elif match.action == "opaque":
        cur.emit_opaque(match.token_kind, lex, start_ln, end_ln, start_col)
    else:
        cur.emit(LexToken(match.token_kind, lex, start_ln, end_ln))
    cur.advance_to(end, end_ln)
    return True, None


def handle_prefixed_literal(
    cur: ScanCursor,) -> tuple[bool, LexicalScanResult | None]:
    """Handles C/C++ raw string prefixes and wide/UTF literal prefixes."""
    text = cur.text
    start_pos, start_ln = cur.pos, cur.line
    if cur.profile.supports_cpp_raw_string:
        raw_p = next((
            p for p in CPP_RAW_PREFIXES if text.startswith(p + '"', start_pos)),
                     None)
        if raw_p is not None:
            res = scan_cpp_raw_string(text, start_pos, start_ln, len(raw_p))
            if res is None:
                return True, cur.fail(
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                    f"{cur.path_label}: {cur.label} L{start_ln} unclosed "
                    f"`{raw_p}\"`.",
                    'Close the C++ raw string literal `R"d(...)d"`.',
                )
            end, end_ln, lex = res
            if cur.profile.supports_cpp_udl_suffix:
                new_end = consume_udl_suffix(text, end)
                if new_end != end:
                    lex, end = text[start_pos:new_end], new_end
            cur.emit_opaque("raw_string", lex, start_ln, end_ln,
                            cur.col_at(start_pos))
            cur.advance_to(end, end_ln)
            return True, None
    prefs = cur.profile.sorted_string_prefixes()
    if not prefs:
        return False, None
    hit = _match_string_prefix(text, start_pos, prefs)
    if hit is None:
        return False, None
    pref, quote = hit
    end, end_ln, closed, multi = scan_quoted_literal(
        text,
        start_pos + len(pref),
        start_ln,
        quote,
        allow_backslash_escape=True,
        allow_line_continuation=cur.profile.allow_quoted_line_continuation)
    if not closed:
        return True, cur.fail(
            NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
            f"{cur.path_label}: {cur.label} L{start_ln} unclosed "
            f"`{pref}{quote}`.",
            "Close the prefixed string/char literal.",
            line=start_ln,
        )
    if cur.profile.supports_cpp_udl_suffix:
        end = consume_udl_suffix(text, end)
    lex = text[start_pos:end]
    if multi:
        cur.emit_opaque("multiline_string", lex, start_ln, end_ln,
                        cur.col_at(start_pos))
    else:
        kind = "string" if quote == '"' else "char"
        cur.emit(LexToken(kind, lex, start_ln, end_ln))
    cur.advance_to(end, end_ln)
    return True, None


def handle_punct_and_brackets(cur: ScanCursor, ch: str) -> None:
    """Tracks delimiter stacks for regex headers and ASI suppression rules."""
    toks = cur.tokens
    if ch == "(":
        is_hdr = bool(toks and (
            (toks[-1].kind == "ident" and
             toks[-1].value in CTRL_HEADER_KEYWORDS) or
            (len(toks) >= 2 and toks[-2].kind == "ident" and
             toks[-2].value == "for" and toks[-1].kind == "ident" and
             toks[-1].value == "await")))
        cur.emit(LexToken("punct", ch, cur.line, cur.line))
        cur.paren_stack.append(is_hdr)
        cur.scope_stack.append("(")
        cur.pos += 1
        return
    if ch == ")":
        if cur.scope_stack and cur.scope_stack[-1] == "(":
            cur.scope_stack.pop()
        cur.last_paren_ctrl = cur.paren_stack.pop(
        ) if cur.paren_stack else False
    elif ch == "[":
        cur.emit(LexToken("punct", ch, cur.line, cur.line))
        cur.scope_stack.append("[")
        cur.pos += 1
        return
    elif ch == "]":
        if cur.scope_stack and cur.scope_stack[-1] == "[":
            cur.scope_stack.pop()
    elif ch == "{":
        tag = ("go_block" if cur.profile.supports_go_asi and
               is_go_statement_block_open(toks, cur.scope_stack) else
               "go_lit" if cur.profile.supports_go_asi else "{")
        cur.emit(LexToken("punct", ch, cur.line, cur.line))
        cur.scope_stack.append(tag)
        cur.pos += 1
        return
    elif ch == "}":
        cur.emit(LexToken("punct", ch, cur.line, cur.line))
        if cur.scope_stack and cur.scope_stack[-1] in ("{", "go_block",
                                                       "go_lit"):
            cur.scope_stack.pop()
        cur.pos += 1
        return
    cur.emit(LexToken("punct", ch, cur.line, cur.line))
    cur.pos += 1


__all__ = (
    "HSPACE",
    "ScanCursor",
    "consume_udl_suffix",
    "handle_backslash_splice",
    "handle_delimiter",
    "handle_prefixed_literal",
    "handle_punct_and_brackets",
)
