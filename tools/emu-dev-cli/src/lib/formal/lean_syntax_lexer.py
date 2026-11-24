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
"""Pure zero-I/O Lean 4 lexer (comments, literals, raw/interp strings)."""

from __future__ import annotations

from bisect import bisect_right
from typing import Final

from lib.formal.lean_syntax_types import LeanLexerResult, LeanViolation

__PURE_ZERO_IO__: Final[bool] = True

MAX_INTERP_DEPTH: Final[int] = 64
_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")
_FORBIDDEN_GUILLEMET_DELIMS: Final[frozenset[str]] = frozenset("()[]{}⦃⦄⟨⟩;")


def line_starts(text: str) -> list[int]:
    """Builds 0-based start offsets for each line in `text`."""
    return [0, *(i + 1 for i, c in enumerate(text) if c == "\n")]


def offset_to_line_col(starts: list[int], offset: int) -> tuple[int, int]:
    """Converts a 0-based character offset into 1-based `(line, column)`."""
    clamped = max(0, offset)
    row = max(0, bisect_right(starts, clamped) - 1)
    return row + 1, (clamped - starts[row]) + 1


def _is_ident_char(ch: str) -> bool:
    return bool(ch) and (ch.isalnum() or ch in ("_", "'"))


def strip_guillemets(text: str) -> str:
    """Strips Lean guillemet quote delimiters while preventing token glue."""
    if "«" not in text and "»" not in text:
        return text
    out: list[str] = []
    n = len(text)
    for i, ch in enumerate(text):
        if ch == "«":
            if out and _is_ident_char(out[-1]):
                out.append(" ")
        elif ch == "»":
            if i + 1 < n and (_is_ident_char(text[i + 1]) or
                              text[i + 1] == "«"):
                out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def _match_raw_header(src: str, idx: int) -> int | None:
    if src[idx] != "r" or (idx > 0 and _is_ident_char(src[idx - 1])):
        return None
    pos = idx + 1
    while pos < len(src) and src[pos] == "#":
        pos += 1
    if pos < len(src) and src[pos] == '"':
        return pos - (idx + 1)
    return None


def _blank(out: list[str], ch: str) -> None:
    out.append("\n" if ch == "\n" else " ")


def _preceded_by_dbg_trace(out: list[str]) -> bool:
    """Returns True if the immediately preceding token is `dbg_trace`."""
    end = len(out) - 1
    while end >= 0 and out[end].isspace():
        end -= 1
    if end >= 0 and out[end] == "»":
        end -= 1
    start = end
    while start >= 0 and _is_ident_char(out[start]):
        start -= 1
    return end >= 0 and "".join(out[start + 1:end + 1]) == "dbg_trace"


class _Lexer:
    """Stateful character cursor backing `lex_lean_source`."""

    def __init__(self, source: str) -> None:
        self.src = source
        self.n = len(source)
        self.starts = line_starts(source)
        self.out: list[str] = []
        self.comments: list[tuple[int, int]] = []
        self.holes: list[tuple[int, int]] = []
        self.errors: list[LeanViolation] = []
        self.raw_count = 0
        self.guill_count = 0

    def _err(self, code: str, off: int, msg: str, hint: str) -> None:
        ln, col = offset_to_line_col(self.starts, off)
        self.errors.append(
            LeanViolation(code, msg, line=ln, column=col, remediation=hint))

    def _scan_guillemet(self, i: int) -> int:
        start = i
        self.out.append("«")
        i += 1
        flagged_delim = False
        while i < self.n:
            c = self.src[i]
            if c == "»":
                self.out.append("»")
                self.guill_count += 1
                return i + 1
            if c in ("«", "\n"):
                self._err("UNTERMINATED_GUILLEMET", start,
                          "Unclosed or nested guillemet identifier.",
                          "Close each identifier with a matching ».")
                return i + (1 if c == "«" else 0)
            if c in _FORBIDDEN_GUILLEMET_DELIMS:
                if not flagged_delim:
                    self._err(
                        "FORBIDDEN_GUILLEMET_DELIM",
                        i,
                        f"Guillemet identifier contains delimiter {c!r}.",
                        "Avoid structural delimiters inside guillemet names.",
                    )
                    flagged_delim = True
                # Neutralize delimiter so depth-0 scanners never desynchronize.
                self.out.append("_")
            else:
                self.out.append(c)
            i += 1
        self._err("UNTERMINATED_GUILLEMET", start,
                  "Unterminated guillemet identifier at EOF.",
                  "Close each identifier with a matching ».")
        return i

    def _scan_line_comment(self, i: int) -> int:
        start = i
        while i < self.n and self.src[i] != "\n":
            self.out.append(" ")
            i += 1
        self.comments.append((start, i))
        return i

    def _scan_block_comment(self, i: int) -> int:
        start, depth = i, 1
        self.out.extend((" ", " "))
        i += 2
        while i < self.n and depth > 0:
            pair = self.src[i:i + 2]
            if pair == "/-":
                depth += 1
                self.out.extend((" ", " "))
                i += 2
            elif pair == "-/":
                depth -= 1
                self.out.extend((" ", " "))
                i += 2
            else:
                _blank(self.out, self.src[i])
                i += 1
        self.comments.append((start, i))
        if depth > 0:
            self._err("UNTERMINATED_BLOCK_COMMENT", start,
                      "Unterminated nested block comment at EOF.",
                      "Close every opening block comment delimiter.")
        return i

    def _scan_raw_string(self, i: int, hashes: int) -> int:
        start = i
        closing = '"' + ("#" * hashes)
        head = hashes + 2
        self.out.extend([" "] * head)
        i += head
        while i < self.n:
            if self.src.startswith(closing, i):
                self.out.extend([" "] * len(closing))
                self.raw_count += 1
                return i + len(closing)
            _blank(self.out, self.src[i])
            i += 1
        self._err("UNTERMINATED_RAW_STRING", start,
                  "Unterminated raw string literal at EOF.",
                  "Terminate the raw string with matching quote and # count.")
        return i

    def _scan_string(self, i: int) -> int:
        start = i
        self.out.append(" ")
        i += 1
        while i < self.n:
            c = self.src[i]
            if c == "\\":
                self.out.append(" ")
                i += 1
                if i >= self.n:
                    break
                _blank(self.out, self.src[i])
                i += 1
                continue
            if c == '"':
                self.out.append(" ")
                return i + 1
            _blank(self.out, c)
            i += 1
        self._err("UNTERMINATED_STRING", start,
                  "Unterminated string literal at EOF.",
                  "Close every double-quoted string literal.")
        return i

    def _scan_interp(self, i: int, prefix_len: int, depth: int) -> int:
        start = i
        self.out.extend([" "] * prefix_len)
        i += prefix_len
        while i < self.n:
            c = self.src[i]
            if c == "\\":
                self.out.append(" ")
                i += 1
                if i >= self.n:
                    break
                _blank(self.out, self.src[i])
                i += 1
                continue
            if c == '"':
                self.out.append(" ")
                return i + 1
            if c == "{":
                h_start = i
                self.out.append("{")
                if depth >= MAX_INTERP_DEPTH:
                    self._err(
                        "INTERP_DEPTH_EXCEEDED",
                        h_start,
                        "Interpolated string nesting exceeds safe depth.",
                        "Reduce nested interpolated string depth.",
                    )
                    return self.n
                i, ok = self.scan(i + 1, stop_rbrace=True, depth=depth + 1)
                self.holes.append((h_start, i))
                if not ok:
                    if not any(e.code == "INTERP_DEPTH_EXCEEDED"
                               for e in self.errors):
                        self._err(
                            "UNTERMINATED_INTERP_HOLE",
                            h_start,
                            "Unterminated interpolation hole inside string.",
                            "Close the hole with a matching right brace.",
                        )
                    return i
                continue
            _blank(self.out, c)
            i += 1
        self._err("UNTERMINATED_STRING", start,
                  "Unterminated interpolated string literal at EOF.",
                  "Close the interpolated string with a double quote.")
        return i

    def _scan_char(self, i: int) -> int:
        start = i
        i += 1
        if i >= self.n or self.src[i] in ("\n", "'"):
            self._err("UNTERMINATED_CHAR_LITERAL", start,
                      "Malformed or empty character literal.",
                      "Provide a valid single-quoted Lean character literal.")
            self.out.append(" ")
            return i + (1 if i < self.n and self.src[i] == "'" else 0)
        if self.src[i] == "\\":
            i += 1
            if i >= self.n:
                self._err("UNTERMINATED_CHAR_LITERAL", start,
                          "Unterminated escaped character literal at EOF.",
                          "Close the character literal with a single quote.")
                self.out.extend([" "] * (i - start))
                return i
            esc = self.src[i]
            if esc in ("x", "u"):
                want = 2 if esc == "x" else 4
                chunk = self.src[i + 1:i + 1 + want]
                if len(chunk) != want or not all(ch in _HEX_DIGITS
                                                 for ch in chunk):
                    self._err(
                        "UNTERMINATED_CHAR_LITERAL", start,
                        "Invalid hex/unicode escape in character literal.",
                        "Supply exact hex digits for the escape.")
                    self.out.extend([" "] * (i - start + 1))
                    return i + 1
                i += 1 + want
            else:
                i += 1
        else:
            i += 1
        if i < self.n and self.src[i] == "'":
            self.out.extend([" "] * (i + 1 - start))
            return i + 1
        self._err("UNTERMINATED_CHAR_LITERAL", start,
                  "Unterminated character literal missing closing quote.",
                  "Close the character literal with a single quote.")
        for p in range(start, min(i, self.n)):
            _blank(self.out, self.src[p])
        return i

    def scan(
        self,
        i: int,
        *,
        stop_rbrace: bool = False,
        depth: int = 0,
    ) -> tuple[int, bool]:
        """Scans tokens starting at `i`; returns `(next_idx, closed_brace)`."""
        bdepth = 0
        while i < self.n:
            c = self.src[i]
            if c == "«":
                i = self._scan_guillemet(i)
            elif c == "»":
                self._err("UNMATCHED_GUILLEMET", i,
                          "Unmatched closing guillemet delimiter.",
                          "Pair every closing guillemet with an opener.")
                self.out.append(" ")
                i += 1
            elif self.src[i:i + 2] == "--":
                i = self._scan_line_comment(i)
            elif self.src[i:i + 2] == "/-":
                i = self._scan_block_comment(i)
            elif self.src[i:i + 2] == "-/":
                self._err("UNMATCHED_BLOCK_COMMENT_CLOSE", i,
                          "Unexpected closing block comment delimiter.",
                          "Remove the unmatched closing delimiter.")
                self.out.extend((" ", " "))
                i += 2
            elif (raw_k := _match_raw_header(self.src, i)) is not None:
                i = self._scan_raw_string(i, raw_k)
            elif (c in ("s", "m", "f") and
                  (i == 0 or not _is_ident_char(self.src[i - 1])) and
                  self.src[i + 1:i + 3] == '!"'):
                i = self._scan_interp(i, 3, depth)
            elif c == '"':
                if _preceded_by_dbg_trace(self.out):
                    i = self._scan_interp(i, 1, depth)
                else:
                    i = self._scan_string(i)
            elif c == "'" and (i == 0 or not _is_ident_char(self.src[i - 1])):
                i = self._scan_char(i)
            elif stop_rbrace and c == "{":
                bdepth += 1
                self.out.append(c)
                i += 1
            elif stop_rbrace and c == "}":
                if bdepth == 0:
                    self.out.append("}")
                    return i + 1, True
                bdepth -= 1
                self.out.append(c)
                i += 1
            else:
                self.out.append(c)
                i += 1
        return i, False


def lex_lean_source(source: str) -> LeanLexerResult:
    """Blanks comments and literals while keeping `{...}` holes intact."""
    norm = source.replace("\r\n", "\n").replace("\r", "\n")
    lex = _Lexer(norm)
    lex.scan(0, stop_rbrace=False, depth=0)
    sanitized = "".join(lex.out)
    lines = norm.count("\n") + (1 if norm else 0)
    return LeanLexerResult(
        sanitized_source=sanitized,
        stripped_source=strip_guillemets(sanitized),
        line_count=lines,
        comment_spans=tuple(lex.comments),
        interpolation_hole_spans=tuple(lex.holes),
        raw_string_count=lex.raw_count,
        guillemet_count=lex.guill_count,
        errors=tuple(lex.errors),
    )
