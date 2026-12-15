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
"""Pure zero-I/O linear C-like lexical masker reusing formal delimiter helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from lib.formal.clike_lexical_delimiters import (
    CPP_RAW_PREFIXES,
    scan_block_comment,
    scan_cpp_raw_string,
    scan_java_text_block,
    scan_number,
)
from lib.formal.clike_lexical_types import DelimiterSpec
from lib.formal.skip_sleep_js_tracker import JsRegexTracker, scan_js_template_segment
from lib.formal.skip_sleep_jsx_scan import JsxStateTracker

__PURE_ZERO_IO__: Final[bool] = True

_RAW_DELIM_INVALID: Final[frozenset[str]] = frozenset(" \t\r\n\v\f()\\")
_MAX_CPP_RAW_DELIM_LEN: Final[int] = 16
_FLAT_BLOCK_SPEC: Final[DelimiterSpec] = DelimiterSpec(
    "/*", "*/", "block_comment", allows_nested_open=False,
)
_NESTED_BLOCK_SPEC: Final[DelimiterSpec] = DelimiterSpec(
    "/*", "*/", "block_comment", allows_nested_open=True,
)


@dataclass(slots=True)
class _TemplateFrame:
    """Tracks one active JS/TS template interpolation `${...}` brace depth."""

    brace_depth: int
    jsx_depth: int


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def scan_line_comment(
    text: str, start: int, *, allow_splice: bool = False,
) -> tuple[int, int]:
    """Scans a `//` comment, optionally consuming C/C++ line continuations."""
    n = len(text)
    cur = start + 2
    newlines = 0
    while True:
        end = text.find("\n", cur)
        if end < 0 or not allow_splice:
            return (n if end < 0 else end), newlines
        tail_idx = end - 1
        if tail_idx >= cur and text[tail_idx] == "\r":
            tail_idx -= 1
        if tail_idx < cur or text[tail_idx] != "\\":
            return end, newlines
        newlines += 1
        cur = end + 1


def _find_unclosed_cpp_raw_eof(text: str, pos: int, prefix_len: int) -> int | None:
    """Distinguishes valid unclosed `R\"delim(` (mask through EOF) from `R\"x\"`."""
    delim_start = pos + prefix_len + 1
    end = delim_start
    n = len(text)
    while end < n and text[end] != "(":
        if text[end] in _RAW_DELIM_INVALID or (end - delim_start) >= _MAX_CPP_RAW_DELIM_LEN:
            return None
        end += 1
    return n if end < n and text[end] == "(" else None


def _scan_cpp_raw_or_eof(text: str, pos: int) -> int | None:
    if pos > 0 and _is_ident_char(text[pos - 1]):
        return None
    for prefix in CPP_RAW_PREFIXES:
        if not text.startswith(f'{prefix}"', pos):
            continue
        hit = scan_cpp_raw_string(text, pos, 1, len(prefix))
        if hit is not None:
            return hit[0]
        return _find_unclosed_cpp_raw_eof(text, pos, len(prefix))
    return None


def _skip_rust_raw_string(text: str, pos: int) -> int | None:
    """Matches Rust `r\"...\"`, `r#\"...\"#`, `br\"...\"`, and `cr\"...\"` literals."""
    n = len(text)
    if text[pos] in ("b", "c"):
        if pos + 1 >= n or text[pos + 1] != "r":
            return None
        r_pos = pos + 1
    elif text[pos] == "r":
        r_pos = pos
    else:
        return None
    if pos > 0 and _is_ident_char(text[pos - 1]):
        return None
    j = r_pos + 1
    hashes = 0
    while j < n and text[j] == "#":
        hashes += 1
        j += 1
    if j >= n or text[j] != '"':
        return None
    end_marker = '"' + "#" * hashes
    close = text.find(end_marker, j + 1)
    return n if close < 0 else close + len(end_marker)


def _is_rust_lifetime(text: str, pos: int) -> bool:
    n = len(text)
    if pos + 1 >= n or text[pos] != "'" or text[pos + 1] == "\\":
        return False
    if pos + 2 < n and text[pos + 2] == "'":
        return False
    return text[pos + 1].isalpha() or text[pos + 1] == "_"


def _mask_quoted(
    text: str, start: int, quote: str, *, allow_multiline: bool,
) -> tuple[int, str]:
    n = len(text)
    i = start + 1
    parts: list[str] = [quote]
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                parts.append("\n")
            i += 2
            continue
        if ch == quote:
            i += 1
            break
        if ch == "\n" and not allow_multiline:
            parts.append(quote)
            parts.append("\n")
            return i + 1, "".join(parts)
        if ch == "\n":
            parts.append("\n")
        i += 1
    parts.append(quote)
    return i, "".join(parts)


def _mask_triple_dq(text: str, start: int, *, escaped: bool) -> tuple[int, str]:
    n = len(text)
    if escaped:
        hit = scan_java_text_block(text, start, 1)
        end = n if hit is None else hit[0]
    else:
        close = text.find('"""', start + 3)
        end = n if close < 0 else close + 3
        max_end = min(n, end + 2)
        while end < max_end and text[end] == '"':
            end += 1
    newlines = text[start:end].count("\n")
    return end, '""' + "\n" * newlines


def _mask_raw_backtick(text: str, start: int) -> tuple[int, str]:
    close = text.find("`", start + 1)
    end = len(text) if close < 0 else close + 1
    return end, '""' + "\n" * text[start:end].count("\n")


def _consume_line_comment(
    source_text: str, pos: int, *, is_cpp: bool, out: list[str],
    js_tracker: JsRegexTracker | None,
) -> int:
    nxt, newlines = scan_line_comment(source_text, pos, allow_splice=is_cpp)
    if newlines > 0:
        out.append("\n" * newlines)
        if js_tracker is not None:
            js_tracker.on_newline()
    return nxt


def _consume_block_comment(
    source_text: str, pos: int, *, block_spec: DelimiterSpec, is_cpp: bool,
    out: list[str], js_tracker: JsRegexTracker | None,
) -> int:
    end, _, _ = scan_block_comment(source_text, pos, 1, block_spec, allow_splice=is_cpp)
    newlines = source_text[pos:end].count("\n")
    if newlines > 0 and js_tracker is not None:
        js_tracker.on_newline()
    out.append("\n" * newlines + " ")
    return end


def _enter_js_template(
    source_text: str, pos: int, raw_backtick: bool, tpl_stack: list[_TemplateFrame],
    out: list[str], js_tracker: JsRegexTracker | None,
) -> int:
    if raw_backtick:
        nxt, masked = _mask_raw_backtick(source_text, pos)
        out.append(masked)
        return nxt
    nxt, masked, entered = scan_js_template_segment(source_text, pos + 1)
    out.append(masked)
    if entered:
        jsx_depth = js_tracker.jsx_depth() if js_tracker is not None else 0
        tpl_stack.append(_TemplateFrame(brace_depth=1, jsx_depth=jsx_depth))
        if js_tracker is not None:
            js_tracker.on_interp_brace("{")
    elif js_tracker is not None:
        js_tracker.on_literal(masked)
    return nxt


def _advance_tpl_brace(
    source_text: str, pos: int, ch: str, tpl_stack: list[_TemplateFrame],
    out: list[str], js_tracker: JsRegexTracker | None,
) -> int:
    frame = tpl_stack[-1]
    if ch == "{":
        frame.brace_depth += 1
        out.append(ch)
        if js_tracker is not None:
            js_tracker.on_interp_brace(ch)
        return pos + 1
    frame.brace_depth -= 1
    out.append("}")
    if frame.brace_depth > 0:
        if js_tracker is not None:
            js_tracker.on_interp_brace("}")
        return pos + 1
    popped = tpl_stack.pop()
    nxt, masked, entered = scan_js_template_segment(source_text, pos + 1)
    out.append(masked)
    if entered:
        tpl_stack.append(_TemplateFrame(brace_depth=1, jsx_depth=popped.jsx_depth))
        if js_tracker is not None:
            js_tracker.on_interp_brace("{")
    elif js_tracker is not None:
        js_tracker.on_literal(masked)
    return nxt


def _is_tpl_brace_active(
    ch: str, tpl_stack: list[_TemplateFrame], js_tracker: JsRegexTracker | None,
) -> bool:
    if not tpl_stack or ch not in ("{", "}"):
        return False
    return js_tracker is None or js_tracker.jsx_depth() == tpl_stack[-1].jsx_depth


def mask_clike_linear(
    source_text: str,
    *,
    is_rust: bool = False,
    is_cpp: bool = False,
    nested_block: bool = False,
    supports_backtick: bool = False,
    supports_jsx: bool = False,
    raw_backtick: bool = False,
    supports_triple_dq: bool = False,
    triple_dq_escape: bool = False,
) -> str:
    """Linear O(N) comment & literal masker preserving line breaks."""
    n = len(source_text)
    out: list[str] = []
    i = 0
    block_spec = _NESTED_BLOCK_SPEC if nested_block else _FLAT_BLOCK_SPEC
    js_tracker: JsRegexTracker | None = None
    if supports_backtick or supports_jsx:
        jsx_state = JsxStateTracker(source_text) if supports_jsx else None
        js_tracker = JsRegexTracker(jsx_state=jsx_state)
    tpl_stack: list[_TemplateFrame] = []
    while i < n:
        ch = source_text[i]
        if js_tracker is not None and js_tracker.in_jsx_text():
            i = js_tracker.consume_non_delimiter(source_text, i, out)
        elif _is_tpl_brace_active(ch, tpl_stack, js_tracker):
            i = _advance_tpl_brace(source_text, i, ch, tpl_stack, out, js_tracker)
        elif ch == "/" and i + 1 < n and source_text[i + 1] == "/":
            i = _consume_line_comment(
                source_text, i, is_cpp=is_cpp, out=out, js_tracker=js_tracker,
            )
        elif ch == "/" and i + 1 < n and source_text[i + 1] == "*":
            i = _consume_block_comment(
                source_text, i, block_spec=block_spec, is_cpp=is_cpp,
                out=out, js_tracker=js_tracker,
            )
        elif (
            ch == "/"
            and js_tracker is not None
            and (end_rx := js_tracker.try_scan_regex(source_text, i)) is not None
        ):
            out.append('""')
            i = end_rx
        elif is_cpp and ch.isdigit() and not (i > 0 and _is_ident_char(source_text[i - 1])):
            end = scan_number(source_text, i, allow_cpp_sep=True)
            out.append(source_text[i:end])
            i = end
        elif (
            is_cpp
            and ch in ("R", "L", "U", "u")
            and (pos := _scan_cpp_raw_or_eof(source_text, i)) is not None
        ):
            out.append('""' + "\n" * source_text[i:pos].count("\n"))
            i = pos
        elif (
            is_rust
            and ch in ("r", "b", "c")
            and (pos := _skip_rust_raw_string(source_text, i)) is not None
        ):
            out.append('""' + "\n" * source_text[i:pos].count("\n"))
            i = pos
        elif supports_triple_dq and source_text.startswith('"""', i):
            i, masked = _mask_triple_dq(source_text, i, escaped=triple_dq_escape)
            out.append(masked)
        elif ch == '"' or (ch == "'" and not (is_rust and _is_rust_lifetime(source_text, i))):
            i, masked = _mask_quoted(
                source_text, i, ch, allow_multiline=(is_rust and ch == '"'),
            )
            out.append(masked)
            if js_tracker is not None:
                js_tracker.on_literal(masked)
        elif ch == "`" and (raw_backtick or supports_backtick):
            i = _enter_js_template(
                source_text, i, raw_backtick, tpl_stack, out, js_tracker,
            )
        elif js_tracker is not None:
            i = js_tracker.consume_non_delimiter(source_text, i, out)
        else:
            out.append(ch)
            i += 1
    return "".join(out)


__all__ = ["mask_clike_linear", "scan_line_comment"]
