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
"""Stateless WHATWG HTML5 §13.2.5 lexical state scanners."""

from __future__ import annotations

from dataclasses import dataclass

from core.web.preview_sandbox_spec import (
    WhatwgSandboxSpec,
    ascii_lower,
    decode_basic_char_refs,
)

NS_HTML: str = "HTML"
NS_SVG: str = "SVG"
NS_MATHML: str = "MATHML"
INT_NONE: str = "NONE"
INT_HTML: str = "HTML_INTEGRATION"
INT_MATHML_TEXT: str = "MATHML_TEXT_INTEGRATION"

TAG_TERM_CHARS: frozenset[str] = frozenset({"\t", "\n", "\x0c", " ", "/", ">"})


@dataclass(frozen=True)
class StackFrame:
    """One open element on the WHATWG §13.2.4.2 stack of open elements."""

    namespace: str
    lower_name: str
    raw_name: str
    integration_kind: str = INT_NONE
    is_scope_marker: bool = False
    emitted: bool = True
    suppress_text: bool = False
    is_foreign_style: bool = False


def is_effective_html_context(
    stack: list[StackFrame],
    tag_lower: str,
    spec: WhatwgSandboxSpec,
) -> bool:
    """Returns True when WHATWG §13.2.6.2/4 uses HTML insertion mode for tag."""
    if not stack:
        return True
    top = stack[-1]
    if top.namespace == NS_HTML or top.integration_kind == INT_HTML:
        return True
    if top.integration_kind == INT_MATHML_TEXT:
        return tag_lower not in spec.mathml_integration_excluded_tags
    # WHATWG §13.2.6.2 tree-construction dispatcher: `<svg>` inside MathML
    # `<annotation-xml>` uses HTML insertion rules regardless of `encoding`.
    if (top.namespace == NS_MATHML and
            top.lower_name == spec.mathml_html_integration_tag and
            tag_lower == "svg"):
        return True
    return False


def first_attr_value(
    attrs: list[tuple[str, str | None]],
    target_lower: str,
) -> str | None:
    """Returns first ASCII-case-insensitive value matching `target_lower`."""
    for name, val in attrs:
        if ascii_lower(name) == target_lower:
            return val
    return None


def read_tag_name(src: str, start: int, ws: frozenset[str]) -> tuple[str, int]:
    """Reads a raw start/end tag name starting at `start` up to terminator."""
    j = start
    n = len(src)
    while j < n and src[j] not in ws and src[j] not in ("/", ">"):
        j += 1
    return src[start:j], j


def is_ascii_prefix_ci(text: str, start: int, literal_lower: str) -> bool:
    """Case-insensitive ASCII literal prefix check starting at `start`."""
    end = start + len(literal_lower)
    if end > len(text):
        return False
    return ascii_lower(text[start:end]) == literal_lower


def consume_bogus_comment(src: str, start: int) -> int:
    """WHATWG §13.2.5.41 Bogus comment: terminates at the very first `>`."""
    end = src.find(">", start)
    return len(src) if end == -1 else end + 1


def consume_html_comment(src: str, start_after_open: int) -> int:
    """WHATWG §13.2.5.45-52 comment scanner (`<!-->`, `<!--->`, `--!>`)."""
    i = start_after_open
    n = len(src)
    state = "COMMENT_START"
    while i < n:
        ch = src[i]
        i += 1
        if state == "COMMENT_START":
            if ch == ">":
                return i
            state = "COMMENT_START_DASH" if ch == "-" else "COMMENT"
        elif state == "COMMENT_START_DASH":
            if ch == ">":
                return i
            state = "COMMENT_END" if ch == "-" else "COMMENT"
        elif state == "COMMENT":
            if ch == "-":
                state = "COMMENT_END_DASH"
        elif state == "COMMENT_END_DASH":
            state = "COMMENT_END" if ch == "-" else "COMMENT"
        elif state == "COMMENT_END":
            if ch == ">":
                return i
            if ch == "!":
                state = "COMMENT_END_BANG"
            elif ch != "-":
                state = "COMMENT"
        else:  # COMMENT_END_BANG
            if ch == ">":
                return i
            state = "COMMENT_END_DASH" if ch == "-" else "COMMENT"
    return n


def consume_doctype(
    src: str,
    start_after_keyword: int,
    ws: frozenset[str],
) -> int:
    """WHATWG §13.2.5.53-67 DOCTYPE & Bogus DOCTYPE (first-`>`, no `[...]`)."""
    i = start_after_keyword
    n = len(src)
    state = "DOCTYPE"
    while i < n:
        ch = src[i]
        if state == "DOCTYPE":
            if ch == ">":
                return i + 1
            if ch in ws:
                i += 1
            state = "BEFORE_DOCTYPE_NAME"
        elif state == "BEFORE_DOCTYPE_NAME":
            if ch in ws:
                i += 1
            elif ch == ">":
                return i + 1
            else:
                i += 1
                state = "DOCTYPE_NAME"
        elif state == "DOCTYPE_NAME":
            if ch == ">":
                return i + 1
            if ch in ws:
                state = "AFTER_DOCTYPE_NAME"
            i += 1
        elif state == "AFTER_DOCTYPE_NAME":
            if ch in ws:
                i += 1
            elif ch == ">":
                return i + 1
            elif is_ascii_prefix_ci(src, i, "public"):
                i += 6
                state = "AFTER_DOCTYPE_PUBLIC_KEYWORD"
            elif is_ascii_prefix_ci(src, i, "system"):
                i += 6
                state = "AFTER_DOCTYPE_SYSTEM_KEYWORD"
            else:
                state = "BOGUS_DOCTYPE"
        elif state in ("AFTER_DOCTYPE_PUBLIC_KEYWORD",
                       "BEFORE_DOCTYPE_PUBLIC_ID"):
            if ch in ws:
                i += 1
                state = "BEFORE_DOCTYPE_PUBLIC_ID"
            elif ch == ">":
                return i + 1
            elif ch == '"':
                i += 1
                state = "DOCTYPE_PUBLIC_ID_DOUBLE"
            elif ch == "'":
                i += 1
                state = "DOCTYPE_PUBLIC_ID_SINGLE"
            else:
                state = "BOGUS_DOCTYPE"
        elif state == "DOCTYPE_PUBLIC_ID_DOUBLE":
            i += 1
            if ch == ">":
                return i
            if ch == '"':
                state = "AFTER_DOCTYPE_PUBLIC_ID"
        elif state == "DOCTYPE_PUBLIC_ID_SINGLE":
            i += 1
            if ch == ">":
                return i
            if ch == "'":
                state = "AFTER_DOCTYPE_PUBLIC_ID"
        elif state in ("AFTER_DOCTYPE_PUBLIC_ID",
                       "AFTER_DOCTYPE_SYSTEM_KEYWORD"):
            if ch in ws:
                i += 1
            elif ch == ">":
                return i + 1
            elif ch == '"':
                i += 1
                state = "DOCTYPE_SYSTEM_ID_DOUBLE"
            elif ch == "'":
                i += 1
                state = "DOCTYPE_SYSTEM_ID_SINGLE"
            else:
                state = "BOGUS_DOCTYPE"
        elif state == "DOCTYPE_SYSTEM_ID_DOUBLE":
            i += 1
            if ch == ">":
                return i
            if ch == '"':
                state = "AFTER_DOCTYPE_SYSTEM_ID"
        elif state == "DOCTYPE_SYSTEM_ID_SINGLE":
            i += 1
            if ch == ">":
                return i
            if ch == "'":
                state = "AFTER_DOCTYPE_SYSTEM_ID"
        elif state == "AFTER_DOCTYPE_SYSTEM_ID":
            if ch in ws:
                i += 1
            elif ch == ">":
                return i + 1
            else:
                state = "BOGUS_DOCTYPE"
        else:  # BOGUS_DOCTYPE: ignores quotes and `[`, stops at first `>`.
            return consume_bogus_comment(src, i)
    return n


def parse_tag_attrs(
    src: str,
    start: int,
    ws: frozenset[str],
) -> tuple[list[tuple[str, str | None]], bool, int, bool]:
    """Parses WHATWG §13.2.5.32-40 tag attributes starting after tag name."""
    attrs: list[tuple[str, str | None]] = []
    i = start
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in ws:
            i += 1
            continue
        if ch == ">":
            return attrs, False, i + 1, True
        if ch == "/":
            if i + 1 < n and src[i + 1] == ">":
                return attrs, True, i + 2, True
            i += 1
            continue
        name_start = i
        # WHATWG §13.2.5.32: a leading `=` in before-attribute-name state starts
        # a new attribute name with `=` rather than acting as a value delimiter.
        i += 1
        while i < n and src[i] not in ws and src[i] not in ("/", "=", ">"):
            i += 1
        attr_name = src[name_start:i]
        while i < n and src[i] in ws:
            i += 1
        if i >= n:
            return attrs, False, n, False
        if src[i] != "=":
            attrs.append((attr_name, None))
            continue
        i += 1
        while i < n and src[i] in ws:
            i += 1
        if i >= n:
            return attrs, False, n, False
        q = src[i]
        if q in ('"', "'"):
            i += 1
            val_start = i
            while i < n and src[i] != q:
                i += 1
            if i >= n:
                return attrs, False, n, False
            attrs.append((attr_name, src[val_start:i]))
            i += 1
        elif q == ">":
            attrs.append((attr_name, ""))
            return attrs, False, i + 1, True
        else:
            val_start = i
            while i < n and src[i] not in ws and src[i] != ">":
                i += 1
            attrs.append((attr_name, src[val_start:i]))
    return attrs, False, n, False


def consume_matching_close_tag(
    src: str,
    start: int,
    tag_lower: str,
    ws: frozenset[str],
) -> tuple[str, int, bool]:
    """Scans RCDATA/RAWTEXT body until matching `</tag_lower[\\t\\n\\f />]`."""
    i = start
    n = len(src)
    tlen = len(tag_lower)
    while i < n:
        lt = src.find("<", i)
        if lt == -1:
            return src[start:n], n, False
        if (lt + 2 + tlen < n and src[lt + 1] == "/" and
                is_ascii_prefix_ci(src, lt + 2, tag_lower) and
                src[lt + 2 + tlen] in TAG_TERM_CHARS):
            body = src[start:lt]
            _, _, after_end, closed = parse_tag_attrs(src, lt + 2 + tlen, ws)
            return body, after_end, closed
        i = lt + 1
    return src[start:n], n, False


def consume_script_data(
    src: str,
    start: int,
    ws: frozenset[str],
) -> int:
    """WHATWG §13.2.5.4/17/20/25 4-substate `<script>` scanner."""
    i = start
    n = len(src)
    state = "SCRIPT_DATA"
    dashes = 0
    while i < n:
        ch = src[i]
        if state == "SCRIPT_DATA":
            if ch == "<":
                if src.startswith("<!--", i):
                    state = "SCRIPT_DATA_ESCAPED"
                    dashes = 2
                    i += 4
                    continue
                if (i + 8 < n and src[i + 1] == "/" and
                        is_ascii_prefix_ci(src, i + 2, "script") and
                        src[i + 8] in TAG_TERM_CHARS):
                    _, _, after_end, _ = parse_tag_attrs(src, i + 8, ws)
                    return after_end
            i += 1
        elif state == "SCRIPT_DATA_ESCAPED":
            if ch == "-":
                dashes = 2 if dashes >= 1 else 1
                i += 1
            elif ch == ">" and dashes >= 2:
                state = "SCRIPT_DATA"
                dashes = 0
                i += 1
            elif ch == "<":
                dashes = 0
                if (i + 8 < n and src[i + 1] == "/" and
                        is_ascii_prefix_ci(src, i + 2, "script") and
                        src[i + 8] in TAG_TERM_CHARS):
                    _, _, after_end, _ = parse_tag_attrs(src, i + 8, ws)
                    return after_end
                if (i + 7 < n and is_ascii_prefix_ci(src, i + 1, "script") and
                        src[i + 7] in TAG_TERM_CHARS):
                    state = "SCRIPT_DATA_DOUBLE_ESCAPED"
                    i += 8
                    continue
                i += 1
            else:
                dashes = 0
                i += 1
        else:  # SCRIPT_DATA_DOUBLE_ESCAPED
            if ch == "-":
                dashes = 2 if dashes >= 1 else 1
                i += 1
            elif ch == ">" and dashes >= 2:
                state = "SCRIPT_DATA"
                dashes = 0
                i += 1
            elif ch == "<":
                dashes = 0
                if (i + 8 < n and src[i + 1] == "/" and
                        is_ascii_prefix_ci(src, i + 2, "script") and
                        src[i + 8] in TAG_TERM_CHARS):
                    state = "SCRIPT_DATA_ESCAPED"
                    i += 9
                    continue
                i += 1
            else:
                dashes = 0
                i += 1
    return n


def make_foreign_stack_frame(
    ns: str,
    raw_name: str,
    tag_l: str,
    attrs: list[tuple[str, str | None]],
    suppress_tag: bool,
    spec: WhatwgSandboxSpec,
) -> StackFrame:
    """Classifies integration point and scope flags for a foreign element."""
    kind = INT_NONE
    is_scope = False
    if ns == NS_SVG:
        if tag_l in spec.svg_html_integration_points:
            kind = INT_HTML
        is_scope = tag_l in spec.svg_scope_elements
    elif ns == NS_MATHML:
        if tag_l in spec.mathml_text_integration_points:
            kind = INT_MATHML_TEXT
        elif tag_l == spec.mathml_html_integration_tag:
            enc = first_attr_value(attrs, "encoding")
            if enc is not None:
                dec = decode_basic_char_refs(enc, spec.named_char_refs)
                if ascii_lower(dec) in spec.mathml_html_integration_encodings:
                    kind = INT_HTML
        is_scope = tag_l in spec.mathml_scope_elements
    return StackFrame(
        namespace=ns,
        lower_name=tag_l,
        raw_name=raw_name,
        integration_kind=kind,
        is_scope_marker=is_scope,
        emitted=not suppress_tag,
        is_foreign_style=(not suppress_tag and tag_l == "style"),
    )


__all__ = [
    "INT_HTML",
    "INT_MATHML_TEXT",
    "INT_NONE",
    "NS_HTML",
    "NS_MATHML",
    "NS_SVG",
    "StackFrame",
    "TAG_TERM_CHARS",
    "consume_bogus_comment",
    "consume_doctype",
    "consume_html_comment",
    "consume_matching_close_tag",
    "consume_script_data",
    "first_attr_value",
    "is_ascii_prefix_ci",
    "is_effective_html_context",
    "make_foreign_stack_frame",
    "parse_tag_attrs",
    "read_tag_name",
]
