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
"""Pure zero-I/O JS/TS regex tracker, template scanner, and generic-arrow checks."""

from __future__ import annotations

from typing import Final, Protocol

from lib.formal.clike_js_template import (
    CTRL_HEADER_KEYWORDS, INTERP_REGEX_KEYWORDS, scan_js_regex_literal,
)

__PURE_ZERO_IO__: Final[bool] = True

_TS_ARROW_LOOKAHEAD: Final[int] = 4096
_MAX_SCAN_DEPTH: Final[int] = 32
_JS_JSX_PUNCT: Final[frozenset[str]] = frozenset("=([{:;,?&|+-*/%^~")


def step_js_boundary_punct(
    text: str, pos: int, paren_stack: list[bool], prev_ident: str, last_ident: str,
    *, was_newline: bool, cur_ok: bool, jsx_mode: bool = False,
) -> tuple[bool, int]:
    """Updates regex/JSX-capable state on a JS/TS punctuation char; returns `(ok, step)`."""
    ch = text[pos]
    if ch == "(":
        is_ctrl = (
            last_ident in CTRL_HEADER_KEYWORDS
            or (prev_ident == "for" and last_ident == "await")
        )
        paren_stack.append(is_ctrl)
        return True, 1
    if ch == ")":
        return (paren_stack.pop() if paren_stack else False), 1
    if ch == "!":
        # After a newline, `!` is prefix logical NOT (TS forbids a line break
        # before postfix non-null `!`).
        return (True if was_newline else cur_ok), 1
    if ch in (".", "]"):
        return False, 1
    if text.startswith(("++", "--"), pos):
        return False, 2
    if jsx_mode:
        is_arrow_end = ch == ">" and pos > 0 and text[pos - 1] == "="
        return (ch in _JS_JSX_PUNCT or ch == "}" or is_arrow_end), 1
    return (ch in ("{", "}") or ch != "."), 1


class JsxStateDelegate(Protocol):
    """Protocol for optional JSX tag/element state tracking."""

    def depth(self) -> int: ...
    def in_text(self) -> bool: ...
    def blocks_regex(self) -> bool: ...
    def on_ident(self, ident: str) -> bool: ...

    def update_char(
        self, ch: str, next_ch: str, text: str, pos: int,
        *, last_char: str, regex_capable: bool,
    ) -> tuple[bool, bool | None]: ...


def is_js_ident_start(ch: str) -> bool:
    """Returns True when `ch` can start a JS/TS identifier."""
    return bool(ch) and (ch in ("_", "$") or ch.isalpha())


def read_js_ident_end(text: str, start: int, limit: int) -> int:
    """Returns exclusive end index of a JS/TS identifier starting at `start`."""
    end = start + 1
    while end < limit and (text[end] in ("_", "$") or text[end].isalnum()):
        end += 1
    return end


def read_js_number_end(text: str, start: int, limit: int) -> int:
    """Returns exclusive end index of a JS/TS numeric literal starting at `start`."""
    end = start + 1
    while end < limit and (text[end].isalnum() or text[end] in ("_", ".")):
        end += 1
    return end


def _skip_single_line_quoted(
    text: str, start: int, quote: str, limit: int | None = None,
) -> int:
    end_limit = len(text) if limit is None else min(len(text), limit)
    i = start + 1
    while i < end_limit:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote or ch == "\n":
            return i + 1
        i += 1
    return end_limit


def scan_template_chunk(text: str, start: int, limit: int) -> tuple[int, bool]:
    """Scans static JS/TS template text up to `limit`; returns `(end, entered_interp)`."""
    i = start
    while i < limit:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            return i + 1, False
        if ch == "$" and i + 1 < limit and text[i + 1] == "{":
            return i + 2, True
        i += 1
    return limit, False


def scan_js_template_segment(text: str, start: int) -> tuple[int, str, bool]:
    """Scans one static JS/TS template segment, returning `(pos, masked, entered)`."""
    end, entered = scan_template_chunk(text, start, len(text))
    newlines = text[start:end].count("\n")
    suffix = "${" if entered else ""
    return end, "\n" * newlines + '""' + suffix, entered


def _skip_ts_template(text: str, start: int, limit: int, depth: int = 0) -> int:
    if depth >= _MAX_SCAN_DEPTH:
        return limit
    i = start + 1
    interp = 0
    while i < limit:
        if interp == 0:
            i, entered = scan_template_chunk(text, i, limit)
            if not entered:
                return i
            interp = 1
            continue
        nxt = skip_ts_literal_or_comment(text, i, limit, depth + 1)
        if nxt > i:
            i = nxt
            continue
        if text[i] == "{":
            interp += 1
        elif text[i] == "}":
            interp -= 1
        i += 1
    return limit


def skip_ts_literal_or_comment(text: str, pos: int, limit: int, depth: int = 0) -> int:
    """Skips quoted/template literal or `//`/`/* */` comment at `pos`."""
    ch = text[pos]
    if ch in ('"', "'"):
        return _skip_single_line_quoted(text, pos, ch, limit)
    if ch == "`":
        return _skip_ts_template(text, pos, limit, depth)
    if ch == "/" and pos + 1 < limit and text[pos + 1] == "/":
        nl = text.find("\n", pos + 2, limit)
        return limit if nl < 0 else nl + 1
    if ch == "/" and pos + 1 < limit and text[pos + 1] == "*":
        end = text.find("*/", pos + 2, limit)
        return limit if end < 0 else end + 2
    return pos


def _skip_ts_ws_and_comments(text: str, pos: int, limit: int) -> int:
    i = pos
    while i < limit:
        if text[i] in " \t\r\n":
            i += 1
        elif text[i] == "/" and (nxt := skip_ts_literal_or_comment(text, i, limit)) > i:
            i = nxt
        else:
            break
    return i


def _skip_balanced_parens(text: str, start: int, limit: int) -> tuple[int, bool]:
    depth = 1
    i = start
    while i < limit and depth > 0:
        nxt = skip_ts_literal_or_comment(text, i, limit)
        if nxt > i:
            i = nxt
            continue
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
        i += 1
    return i, depth == 0


def _scan_return_type_for_arrow(text: str, start: int, limit: int) -> tuple[bool, int]:
    nest = 0
    i = start
    while i < limit:
        nxt = skip_ts_literal_or_comment(text, i, limit)
        if nxt > i:
            i = nxt
            continue
        if text.startswith("=>", i):
            if nest == 0:
                return True, i
            i += 2
            continue
        ch = text[i]
        if nest == 0 and ch in (";", "="):
            return False, i
        if ch in "([{<":
            nest += 1
        elif ch in ")]}>" and nest > 0:
            nest -= 1
        i += 1
    return False, i


def scan_ts_generic_arrow_after(
    text: str, pos: int, last_arrow: int, max_steps: int = _TS_ARROW_LOOKAHEAD,
) -> tuple[bool, int]:
    """Bounded check for TS generic `(args)[: Ret] =>`; returns `(matched, steps)`."""
    if pos >= last_arrow or max_steps <= 0:
        return False, 0
    limit = min(len(text), last_arrow + 2, pos + min(_TS_ARROW_LOOKAHEAD, max_steps))
    i = _skip_ts_ws_and_comments(text, pos + 1, limit)
    if i >= limit or text[i] != "(":
        return False, i - pos
    i, balanced = _skip_balanced_parens(text, i + 1, limit)
    if not balanced:
        return False, i - pos
    i = _skip_ts_ws_and_comments(text, i, limit)
    if text.startswith("=>", i):
        return True, i - pos
    if i >= limit or text[i] != ":":
        return False, i - pos
    matched, end_pos = _scan_return_type_for_arrow(text, i + 1, limit)
    return matched, end_pos - pos


def is_ts_generic_arrow_after(text: str, pos: int, last_arrow: int) -> bool:
    """Bounded linear check for single- or multiline TS generic `(args)[: Ret] =>`."""
    return scan_ts_generic_arrow_after(text, pos, last_arrow)[0]


class JsRegexTracker:
    """Tracks JS/TS regex-start vs division state with optional JSX delegation."""

    __slots__ = (
        "_after_dot", "_after_newline", "_jsx", "_last_char", "_last_ident",
        "_paren_stack", "_prev_ident", "_regex_capable", "_regex_fail_until",
    )

    def __init__(self, *, jsx_state: JsxStateDelegate | None = None) -> None:
        self._jsx = jsx_state
        self._regex_capable = True
        self._regex_fail_until = -1
        self._after_dot = False
        self._after_newline = False
        self._last_char = ""
        self._last_ident = ""
        self._prev_ident = ""
        self._paren_stack: list[bool] = []

    def on_newline(self) -> None:
        self._after_newline = True

    def _on_value(self, last_char: str = "") -> None:
        self._regex_capable = False
        self._after_dot = False
        self._after_newline = False
        if last_char:
            self._last_char = last_char
        self._prev_ident = ""
        self._last_ident = ""

    def on_literal(self, masked: str) -> None:
        self._on_value('"')
        self._after_newline = masked.endswith("\n")

    def on_interp_brace(self, ch: str) -> None:
        self._regex_capable = True
        self._after_dot = False
        self._after_newline = False
        self._last_char = ch
        self._prev_ident = ""
        self._last_ident = ""

    def jsx_depth(self) -> int:
        return self._jsx.depth() if self._jsx is not None else 0

    def in_jsx_text(self) -> bool:
        """Returns True inside a JSX element body outside `{...}` and `</...>`."""
        return self._jsx is not None and self._jsx.in_text()

    def _on_ident(self, ident: str) -> None:
        self._last_char = ident[-1]
        if self._jsx is not None and self._jsx.on_ident(ident):
            return
        # Member names after `.` (e.g. `foo.return / 2`) are not regex keywords.
        if self._after_dot:
            self._on_value()
            return
        self._after_newline = False
        self._prev_ident = self._last_ident
        self._last_ident = ident
        self._regex_capable = ident in INTERP_REGEX_KEYWORDS

    def _on_char(self, ch: str, next_ch: str, text: str, pos: int) -> None:
        if ch in ("\r", "\n"):
            self._after_newline = True
            return
        if ch in (" ", "\t", "\f", "\v"):
            return
        was_newline = self._after_newline
        self._after_newline = False
        self._after_dot = ch == "."
        if self._jsx is not None:
            handled, next_regex = self._jsx.update_char(
                ch, next_ch, text, pos,
                last_char=self._last_char, regex_capable=self._regex_capable,
            )
            if next_regex is not None:
                self._regex_capable = next_regex
            if handled:
                self._last_char = ch
                self._prev_ident = ""
                self._last_ident = ""
                return
        self._last_char = ch
        self._regex_capable, _ = step_js_boundary_punct(
            text, pos, self._paren_stack, self._prev_ident, self._last_ident,
            was_newline=was_newline, cur_ok=self._regex_capable, jsx_mode=False,
        )
        self._prev_ident = ""
        self._last_ident = ""

    def try_scan_regex(self, text: str, pos: int) -> int | None:
        """Scans a JS/TS regex literal at `pos` when not in JSX tag/text mode."""
        if pos < self._regex_fail_until or not self._regex_capable:
            return None
        if self._jsx is not None and (
            self._jsx.blocks_regex() or (pos > 0 and text[pos - 1] == "<")
        ):
            return None
        end_rx = scan_js_regex_literal(text, pos)
        if end_rx is not None:
            self._on_value("/")
        else:
            nl = text.find("\n", pos + 1)
            self._regex_fail_until = len(text) if nl < 0 else nl
        return end_rx

    def consume_non_delimiter(self, text: str, pos: int, out: list[str]) -> int:
        """Consumes one non-delimiter token or character and updates tracker state."""
        n = len(text)
        ch = text[pos]
        if is_js_ident_start(ch):
            end = read_js_ident_end(text, pos, n)
            ident = text[pos:end]
            out.append(ident)
            self._on_ident(ident)
            return end
        if ch.isdigit():
            end = read_js_number_end(text, pos, n)
            out.append(text[pos:end])
            self._on_value(text[end - 1])
            return end
        if text.startswith("++", pos) or text.startswith("--", pos):
            out.append(text[pos:pos + 2])
            self._on_value(ch)
            return pos + 2
        out.append(ch)
        nxt = text[pos + 1] if pos + 1 < n else ""
        self._on_char(ch, nxt, text, pos)
        return pos + 1


__all__ = [
    "JsRegexTracker", "JsxStateDelegate", "is_js_ident_start",
    "is_ts_generic_arrow_after", "read_js_ident_end", "read_js_number_end",
    "scan_js_template_segment", "scan_template_chunk",
    "scan_ts_generic_arrow_after", "skip_ts_literal_or_comment",
    "step_js_boundary_punct",
]
