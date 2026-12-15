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
"""Pure zero-I/O JSX closing-tag scanner and tag/element stack tracker."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Final

from lib.formal.clike_js_template import INTERP_REGEX_KEYWORDS, scan_js_regex_literal
from lib.formal.skip_sleep_js_tracker import (
    is_js_ident_start, read_js_ident_end, read_js_number_end,
    scan_template_chunk, scan_ts_generic_arrow_after,
    skip_ts_literal_or_comment, step_js_boundary_punct,
)

__PURE_ZERO_IO__: Final[bool] = True

_JSX_CLOSE_RE: Final[re.Pattern[str]] = re.compile(r"</\s*(?:([A-Za-z_$][\w$.-]*)\s*>|>)")
_MIN_SCAN_BUDGET: Final[int] = 4096
_MAX_SCAN_DEPTH: Final[int] = 32

_MODE_JSX_TEXT: Final[int] = 0
_MODE_JS_IN_JSX: Final[int] = 1
_MODE_TEMPLATE: Final[int] = 2
_MODE_ATTR_BRACE: Final[int] = 3

_JSX_TAG: Final[int] = 0
_JSX_ELEM: Final[int] = 1


@dataclass(slots=True)
class _ScanBudgets:
    """Shared linear-time step budgets for TSX generic-arrow and header scans."""

    arrow_steps: int
    header_chars: int


@dataclass(slots=True)
class _JsxModeFrame:
    """One active lexical mode on the JSX/template scanner stack."""

    kind: int
    brace_depth: int = 0


@dataclass(slots=True)
class _JsxFrame:
    """Tracks one open JSX tag header (`_JSX_TAG`) or element body (`_JSX_ELEM`)."""

    kind: int
    brace_depth: int = 0
    angle_depth: int = 0
    is_ts_generic: bool = False
    tag_name: str = ""
    ident_count: int = 0


@dataclass(slots=True)
class _JsxScanState:
    """Mutable token-boundary state inside `_JsxCloseScanner.scan_range`."""

    modes: list[_JsxModeFrame] = field(default_factory=list)
    paren_stack: list[bool] = field(default_factory=list)
    jsx_ok: bool = True
    regex_ok: bool = True
    after_dot: bool = False
    after_newline: bool = False
    regex_fail_until: int = -1
    prev_ident: str = ""
    last_ident: str = ""
    done: bool = False

    def in_jsx_text(self) -> bool:
        return bool(self.modes) and self.modes[-1].kind == _MODE_JSX_TEXT

    def reset_after_token(
        self,
        *,
        jsx_ok: bool,
        regex_ok: bool | None = None,
        after_newline: bool = False,
    ) -> None:
        self.jsx_ok = jsx_ok
        self.regex_ok = jsx_ok if regex_ok is None else regex_ok
        self.after_dot = False
        self.after_newline = after_newline
        self.prev_ident = ""
        self.last_ident = ""


def _read_jsx_tag_name(text: str, pos: int) -> str:
    n = len(text)
    start = pos + 1
    if start >= n or not is_js_ident_start(text[start]):
        return ""
    end = start + 1
    while end < n and (text[end] in ("_", "$", ".", "-") or text[end].isalnum()):
        end += 1
    return text[start:end]


class _JsxCloseScanner:
    """Linear-time scanner that records closing JSX tag positions."""

    __slots__ = ("_budgets", "_last_arrow", "_text", "close_positions")

    def __init__(self, text: str) -> None:
        self._text = text
        self.close_positions: dict[str, int] = {}
        self._last_arrow = text.rfind("=>")
        budget = max(_MIN_SCAN_BUDGET, 4 * len(text))
        self._budgets = _ScanBudgets(arrow_steps=budget, header_chars=budget)

    def _resolve_header_close(
        self, close_pos: int, *, is_gen: bool, last: str, idents: int,
    ) -> tuple[int, bool]:
        if is_gen or last == "/":
            return close_pos + 1, False
        if idents > 2 or self._budgets.arrow_steps <= 0:
            return close_pos + 1, True
        matched, steps = scan_ts_generic_arrow_after(
            self._text, close_pos, self._last_arrow, self._budgets.arrow_steps,
        )
        self._budgets.arrow_steps -= steps
        return close_pos + 1, not matched

    def _scan_open_header(self, pos: int, depth: int = 0) -> tuple[int, bool]:
        text = self._text
        n = len(text)
        if pos + 1 < n and text[pos + 1] == ">":
            return pos + 2, True
        if self._budgets.header_chars <= 0 or depth >= _MAX_SCAN_DEPTH:
            return pos + 1, False
        limit = min(n, pos + 1 + self._budgets.header_chars)
        i = pos + 1
        angle = 0
        idents = 0
        is_gen = False
        last = "<"
        while i < limit:
            nxt = skip_ts_literal_or_comment(text, i, limit)
            if nxt > i:
                if text[i] in ('"', "'", "`"):
                    last = '"'
                i = nxt
                continue
            ch = text[i]
            if ch == "{":
                i = self.scan_range(i + 1, limit, stop_brace=True, depth=depth + 1)
                last = "}"
            elif ch == "<":
                if i + 1 < limit and text[i + 1] == "/":
                    self._budgets.header_chars -= i - pos
                    return pos + 1, False
                angle += 1
                last = ch
                i += 1
            elif ch == ">" and (last == "=" or angle > 0):
                if last != "=":
                    angle -= 1
                last = ch
                i += 1
            elif ch == ">":
                return self._resolve_header_close(i, is_gen=is_gen, last=last, idents=idents)
            elif angle == 0 and is_js_ident_start(ch):
                end = read_js_ident_end(text, i, limit)
                idents += 1
                is_gen = is_gen or text[i:end] == "extends"
                last = text[end - 1]
                i = end
            else:
                is_gen = is_gen or (angle == 0 and (ch == "," or (ch == "=" and idents == 1)))
                if ch not in " \t\r\n":
                    last = ch
                i += 1
        self._budgets.header_chars -= i - pos
        return pos + 1, False

    def _step_angle_tag(
        self, pos: int, limit: int, modes: list[_JsxModeFrame], depth: int,
        *, in_text: bool, allow_open: bool,
    ) -> int | None:
        text = self._text
        if pos + 1 >= limit:
            return None
        nxt_ch = text[pos + 1]
        if nxt_ch == "/":
            match = _JSX_CLOSE_RE.match(text, pos)
            if match is None:
                return None
            self.close_positions[match.group(1) or ""] = pos
            if in_text:
                modes.pop()
            return match.end()
        if allow_open and (nxt_ch == ">" or is_js_ident_start(nxt_ch)):
            nxt, entered = self._scan_open_header(pos, depth)
            if entered:
                modes.append(_JsxModeFrame(_MODE_JSX_TEXT))
            return nxt
        return None

    def _step_text_mode(
        self, pos: int, limit: int, modes: list[_JsxModeFrame], depth: int,
    ) -> tuple[int, bool]:
        ch = self._text[pos]
        if ch == "{":
            modes.append(_JsxModeFrame(_MODE_JS_IN_JSX, brace_depth=1))
            return pos + 1, True
        if ch == "}":
            modes.pop()
            return pos + 1, True
        if ch == "<":
            tag_nxt = self._step_angle_tag(
                pos, limit, modes, depth, in_text=True, allow_open=True,
            )
            if tag_nxt is not None:
                return tag_nxt, False
        return pos + 1, False

    def _enter_template(self, state: _JsxScanState, start: int) -> int:
        nxt, entered = scan_template_chunk(self._text, start, len(self._text))
        if entered:
            state.modes.append(_JsxModeFrame(_MODE_TEMPLATE, brace_depth=1))
        state.reset_after_token(jsx_ok=entered)
        return nxt

    def _step_close_brace(self, state: _JsxScanState, pos: int) -> int:
        frame = state.modes[-1]
        frame.brace_depth -= 1
        popped = state.modes.pop().kind if frame.brace_depth == 0 else -1
        if popped == _MODE_ATTR_BRACE:
            state.done = True
            return pos + 1
        if popped == _MODE_TEMPLATE:
            return self._enter_template(state, pos + 1)
        state.reset_after_token(jsx_ok=True)
        return pos + 1

    def _step_punctuation(self, state: _JsxScanState, pos: int) -> int:
        ch = self._text[pos]
        was_nl = state.after_newline
        prev_regex_ok = state.regex_ok
        state.after_newline = False
        state.after_dot = ch == "."
        state.jsx_ok, step = step_js_boundary_punct(
            self._text, pos, state.paren_stack, state.prev_ident, state.last_ident,
            was_newline=was_nl, cur_ok=state.jsx_ok, jsx_mode=True,
        )
        state.regex_ok = state.jsx_ok or ch in ("<", ">") or (ch == "!" and prev_regex_ok)
        state.prev_ident = ""
        state.last_ident = ""
        return pos + step

    def _step_code_char(self, state: _JsxScanState, pos: int, limit: int, depth: int) -> int:
        text = self._text
        ch = text[pos]
        is_comment = ch == "/" and pos + 1 < limit and text[pos + 1] in ("/", "*")
        if ch in ('"', "'") or is_comment:
            nxt = skip_ts_literal_or_comment(text, pos, limit)
            if ch in ('"', "'"):
                state.reset_after_token(
                    jsx_ok=False, after_newline=text[pos:nxt].endswith("\n"),
                )
            elif "\n" in text[pos:nxt]:
                state.after_newline = True
            return nxt
        if ch == "`":
            return self._enter_template(state, pos + 1)
        if ch == "/" and state.regex_ok and pos >= state.regex_fail_until:
            rx_end = scan_js_regex_literal(text, pos)
            if rx_end is not None:
                state.reset_after_token(jsx_ok=False)
                return rx_end
            nl = text.find("\n", pos + 1)
            state.regex_fail_until = limit if nl < 0 else nl
            state.reset_after_token(jsx_ok=True)
            return pos + 1
        if ch == "<":
            tag_nxt = self._step_angle_tag(
                pos, limit, state.modes, depth, in_text=False, allow_open=state.jsx_ok,
            )
            if tag_nxt is not None:
                state.reset_after_token(jsx_ok=False)
                return tag_nxt
        if ch == "{" and state.modes:
            state.modes[-1].brace_depth += 1
            state.reset_after_token(jsx_ok=True)
            return pos + 1
        if ch == "}" and state.modes:
            return self._step_close_brace(state, pos)
        if is_js_ident_start(ch):
            end = read_js_ident_end(text, pos, limit)
            ident = text[pos:end]
            if state.after_dot:
                state.reset_after_token(jsx_ok=False)
            else:
                is_kw = ident in INTERP_REGEX_KEYWORDS
                state.jsx_ok = is_kw
                state.regex_ok = is_kw
                state.prev_ident = state.last_ident
                state.last_ident = ident
                state.after_dot = False
                state.after_newline = False
            return end
        if ch.isdigit():
            state.reset_after_token(jsx_ok=False)
            return read_js_number_end(text, pos, limit)
        if ch in ("\r", "\n"):
            state.after_newline = True
            return pos + 1
        if ch in (" ", "\t", "\f", "\v"):
            return pos + 1
        return self._step_punctuation(state, pos)

    def scan_range(
        self, start: int, limit: int, *, stop_brace: bool = False, depth: int = 0,
    ) -> int:
        initial = [_JsxModeFrame(_MODE_ATTR_BRACE, brace_depth=1)] if stop_brace else []
        state = _JsxScanState(modes=initial)
        i = start
        while i < limit and not state.done:
            if stop_brace and self._budgets.header_chars <= 0:
                return limit
            prev_i = i
            if state.in_jsx_text():
                i, jsx_ok = self._step_text_mode(i, limit, state.modes, depth)
                state.reset_after_token(jsx_ok=jsx_ok)
            else:
                i = self._step_code_char(state, i, limit, depth)
            if stop_brace:
                self._budgets.header_chars -= i - prev_i
        return i


def scan_jsx_close_positions(text: str) -> dict[str, int]:
    """O(N) lexical scan of closing JSX tags excluding comments and literals."""
    scanner = _JsxCloseScanner(text)
    scanner.scan_range(0, len(text))
    return scanner.close_positions


class JsxStateTracker:
    """Tracks open JSX tag headers and element bodies for `JsRegexTracker`."""

    __slots__ = (
        "_arrow_budget", "_closing_tag", "_last_arrow_pos", "_last_close_pos", "_stack",
    )

    def __init__(self, source_text: str) -> None:
        self._closing_tag = False
        self._last_arrow_pos = source_text.rfind("=>")
        self._arrow_budget = max(_MIN_SCAN_BUDGET, 4 * len(source_text))
        self._last_close_pos = (
            scan_jsx_close_positions(source_text) if "</" in source_text else {}
        )
        self._stack: list[_JsxFrame] = []

    def depth(self) -> int:
        return len(self._stack)

    def in_text(self) -> bool:
        if self._closing_tag or not self._stack:
            return False
        top = self._stack[-1]
        return top.kind == _JSX_ELEM and top.brace_depth == 0

    def _in_tag_header(self) -> bool:
        if not self._stack:
            return False
        top = self._stack[-1]
        return top.kind == _JSX_TAG and top.brace_depth == 0

    def blocks_regex(self) -> bool:
        return self._closing_tag or self.in_text() or self._in_tag_header()

    def _is_open_tag(self, frame: _JsxFrame, text: str, pos: int, last_char: str) -> bool:
        if frame.is_ts_generic or last_char == "/":
            return False
        if self._last_close_pos.get(frame.tag_name, -1) <= pos:
            return False
        if frame.ident_count > 2 or self._arrow_budget <= 0:
            return True
        matched, steps = scan_ts_generic_arrow_after(
            text, pos, self._last_arrow_pos, self._arrow_budget,
        )
        self._arrow_budget -= steps
        return not matched

    def on_ident(self, ident: str) -> bool:
        if self._closing_tag or self.in_text():
            return True
        if self._in_tag_header():
            frame = self._stack[-1]
            if frame.angle_depth == 0:
                frame.ident_count += 1
                if ident == "extends":
                    frame.is_ts_generic = True
            return True
        return False

    def _step_tag_header(self, ch: str, text: str, pos: int, last_char: str) -> bool | None:
        frame = self._stack[-1]
        if ch == "<":
            frame.angle_depth += 1
        elif ch == ">" and last_char == "=":
            pass  # Ignore `=>` inside generic type args (`<Comp<() => void>>`).
        elif ch == ">" and frame.angle_depth > 0:
            frame.angle_depth -= 1
        elif ch == ">":
            self._stack.pop()
            if self._is_open_tag(frame, text, pos, last_char):
                self._stack.append(_JsxFrame(_JSX_ELEM))
            return False
        elif frame.angle_depth == 0 and (ch == "," or (ch == "=" and frame.ident_count == 1)):
            frame.is_ts_generic = True
        elif ch == "{" and frame.angle_depth == 0:
            frame.brace_depth += 1
            return True
        return None

    def update_char(
        self, ch: str, next_ch: str, text: str, pos: int,
        *, last_char: str, regex_capable: bool,
    ) -> tuple[bool, bool | None]:
        """Advances JSX tag/element stack; returns `(handled, next_regex_capable)`."""
        if self._closing_tag:
            if ch != ">":
                return True, None
            self._closing_tag = False
            if self._stack and self._stack[-1].kind == _JSX_ELEM:
                self._stack.pop()
            return True, False
        if self._in_tag_header():
            return True, self._step_tag_header(ch, text, pos, last_char)
        if self.in_text():
            if ch == "{":
                self._stack[-1].brace_depth += 1
                return True, True
            if ch == "}":
                self._stack.pop()
                return True, True
            if ch == "<" and next_ch == "/":
                self._closing_tag = True
            elif ch == "<" and (next_ch == ">" or is_js_ident_start(next_ch)):
                self._stack.append(_JsxFrame(_JSX_TAG, tag_name=_read_jsx_tag_name(text, pos)))
            return True, None
        if ch == "<" and regex_capable and (next_ch == ">" or is_js_ident_start(next_ch)):
            self._stack.append(_JsxFrame(_JSX_TAG, tag_name=_read_jsx_tag_name(text, pos)))
            return True, None
        if ch == "{" and self._stack:
            self._stack[-1].brace_depth += 1
        elif ch == "}" and self._stack and self._stack[-1].brace_depth > 0:
            self._stack[-1].brace_depth -= 1
        return False, None


__all__ = ["JsxStateTracker", "scan_jsx_close_positions"]
