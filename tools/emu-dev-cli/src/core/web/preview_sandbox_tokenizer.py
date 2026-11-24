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
"""Table-driven WHATWG HTML5 §13.2.4/5/6 open-element stack sanitizer."""

from __future__ import annotations

from core.web.preview_sandbox_css import (
    escape_foreign_style_text,
    harvest_root_html_attrs,
    sanitize_css_text,
    serialize_sanitized_attrs,
)
from core.web.preview_sandbox_scanners import (
    INT_HTML,
    INT_MATHML_TEXT,
    INT_NONE,
    NS_HTML,
    NS_SVG,
    StackFrame,
    consume_bogus_comment,
    consume_doctype,
    consume_html_comment,
    consume_matching_close_tag,
    consume_script_data,
    is_ascii_prefix_ci,
    is_effective_html_context,
    make_foreign_stack_frame,
    parse_tag_attrs,
    read_tag_name,
)
from core.web.preview_sandbox_spec import (
    WhatwgSandboxSpec,
    ascii_lower,
    decode_basic_char_refs,
    escape_attr_value_raw,
    escape_html_text,
    is_ascii_alpha,
    load_whatwg_sandbox_spec,
    normalize_html_input,
)


class Html5TagTokenizer:
    """Single-pass WHATWG HTML5 §13.2.4/5/6 sanitizer preserving SVG/MathML."""

    def __init__(self, spec: WhatwgSandboxSpec | None = None) -> None:
        self._spec = spec or load_whatwg_sandbox_spec()
        self._reset()

    def _reset(self) -> None:
        """Clears per-document accumulator state so instances are reusable."""
        self._stack: list[StackFrame] = []
        self._foreign_depth: int = 0
        self._suppress_text_depth: int = 0
        self._foreign_style_bufs: list[list[str]] = []
        self._head_parts: list[str] = []
        self._body_parts: list[str] = []
        self._body_opened: bool = False
        self._body_tag_seen: bool = False
        self._root_html_attrs: dict[str, str] = {}
        self._body_attrs_str: str = ""

    def _emit(self, chunk: str, *, head_safe: bool = False) -> None:
        if not chunk:
            return
        if not self._body_opened and head_safe:
            self._head_parts.append(chunk)
        else:
            self._body_opened = True
            self._body_parts.append(chunk)

    def _emit_comment_stub(self) -> None:
        # Emit an empty `<!---->` instead of dropping stripped tokens to keep
        # adjacent raw text from concatenating into a new tag or comment token.
        # Inside foreign `<style>`, discard stubs so CSS buffers stay whole.
        if self._foreign_style_bufs or self._suppress_text_depth > 0:
            return
        self._emit("<!---->", head_safe=not self._stack)

    def _push_frame(self, frame: StackFrame) -> None:
        self._stack.append(frame)
        if frame.namespace != NS_HTML:
            self._foreign_depth += 1
        if frame.suppress_text:
            self._suppress_text_depth += 1
        if frame.is_foreign_style:
            self._foreign_style_bufs.append([])

    def _pop_frame(self) -> StackFrame:
        frame = self._stack.pop()
        if frame.namespace != NS_HTML:
            self._foreign_depth -= 1
        if frame.suppress_text:
            self._suppress_text_depth -= 1
        if frame.is_foreign_style:
            raw_css = "".join(self._foreign_style_bufs.pop())
            if raw_css:
                safe_css = sanitize_css_text(raw_css, self._spec)
                self._emit(escape_foreign_style_text(safe_css))
        if frame.emitted:
            self._emit(f"</{frame.raw_name}>")
        return frame

    def _pop_down_to(self, idx: int) -> None:
        while len(self._stack) > idx:
            self._pop_frame()

    def _find_open_html_select(self) -> int:
        for idx in range(len(self._stack) - 1, -1, -1):
            frame = self._stack[idx]
            if frame.namespace != NS_HTML:
                return -1
            if frame.lower_name == "select":
                return idx
            if frame.is_scope_marker:
                return -1
        return -1

    def _pop_foreign_breakout(self) -> None:
        """Pops foreign frames LIFO back to HTML or an integration point."""
        while self._stack:
            top = self._stack[-1]
            if (top.namespace == NS_HTML or
                    top.integration_kind in (INT_HTML, INT_MATHML_TEXT)):
                break
            self._pop_frame()

    def _emit_text(self, text: str) -> None:
        if not text or self._suppress_text_depth > 0:
            return
        if self._foreign_style_bufs:
            # Foreign `<style>` is parsed in HTML5 Data state where character
            # references decode into CSS text; buffer raw decoded text until
            # the frame pops so tokens split across entities/CDATA/tags unify.
            decoded = decode_basic_char_refs(text, self._spec.named_char_refs)
            self._foreign_style_bufs[-1].append(decoded)
            return
        is_ws = all(ch in self._spec.whitespace_chars for ch in text)
        self._emit(text, head_safe=is_ws and not self._stack)

    def _handle_foreign_start(
        self,
        raw_name: str,
        tag_l: str,
        attrs: list[tuple[str, str | None]],
        self_closing: bool,
        attr_str: str,
    ) -> None:
        ns = self._stack[-1].namespace
        suppress_tag = (bool(self._foreign_style_bufs) or
                        self._suppress_text_depth > 0)
        if not suppress_tag:
            if self_closing and tag_l == "style":
                self._emit(f"<{raw_name}{attr_str}></{raw_name}>")
            else:
                self._emit(
                    f"<{raw_name}{attr_str}{'/>' if self_closing else '>'}")
        if self_closing:
            return
        self._push_frame(
            make_foreign_stack_frame(ns, raw_name, tag_l, attrs, suppress_tag,
                                     self._spec))

    def _handle_start_tag(
        self,
        src: str,
        raw_name: str,
        attrs: list[tuple[str, str | None]],
        self_closing: bool,
        pos_after_tag: int,
    ) -> int:
        tag_l = ascii_lower(raw_name)
        spec = self._spec
        ws = spec.whitespace_chars
        html_ctx = is_effective_html_context(self._stack, tag_l, spec)
        font_break = (tag_l == spec.foreign_breakout_font_tag and any(
            ascii_lower(n) in spec.foreign_breakout_font_attrs
            for n, _ in attrs))
        if not html_ctx and (tag_l in spec.foreign_breakout_start_tags or
                             font_break):
            self._pop_foreign_breakout()
            html_ctx = True

        if tag_l in spec.neutralized_tags:
            self._emit_comment_stub()
            return pos_after_tag

        if tag_l in spec.stripped_active_tags:
            self._emit_comment_stub()
            if html_ctx:
                if tag_l in spec.script_html_tags:
                    return consume_script_data(src, pos_after_tag, ws)
                if tag_l in spec.plaintext_html_tags:
                    return len(src)
                if tag_l in spec.raw_body_discarded_html_tags:
                    _, after, _ = consume_matching_close_tag(
                        src, pos_after_tag, tag_l, ws)
                    return after
                return pos_after_tag
            if not self_closing:
                parent_ns = (self._stack[-1].namespace
                             if self._stack else NS_SVG)
                self._push_frame(
                    StackFrame(
                        namespace=parent_ns,
                        lower_name=tag_l,
                        raw_name=raw_name,
                        emitted=False,
                        suppress_text=True,
                    ))
            return pos_after_tag

        if self._foreign_depth == 0:
            if tag_l == "html":
                harvest_root_html_attrs(attrs, self._root_html_attrs, spec)
                return pos_after_tag
            if tag_l == "head":
                return pos_after_tag
            if tag_l == "body":
                if not self._body_tag_seen:
                    self._body_attrs_str = serialize_sanitized_attrs(
                        "body", attrs, spec)
                    self._body_tag_seen = True
                self._body_opened = True
                return pos_after_tag

        attr_str = serialize_sanitized_attrs(tag_l, attrs, spec)
        if not html_ctx:
            self._handle_foreign_start(raw_name, tag_l, attrs, self_closing,
                                       attr_str)
            return pos_after_tag

        if tag_l in spec.foreign_root_tags:
            sel_idx = self._find_open_html_select()
            if sel_idx >= 0:
                self._emit_comment_stub()
                return pos_after_tag
            ns = spec.foreign_root_tags[tag_l]
            suppress = bool(
                self._foreign_style_bufs) or (self._suppress_text_depth > 0)
            if not suppress:
                self._emit(
                    f"<{raw_name}{attr_str}{'/>' if self_closing else '>'}")
            if not self_closing:
                self._push_frame(
                    StackFrame(
                        namespace=ns,
                        lower_name=tag_l,
                        raw_name=raw_name,
                        emitted=not suppress,
                    ))
            return pos_after_tag

        if tag_l in ("select", "input", "keygen", "textarea"):
            sel_idx = self._find_open_html_select()
            if sel_idx >= 0:
                self._pop_down_to(sel_idx)
                if tag_l == "select":
                    return pos_after_tag

        if tag_l in spec.rcdata_html_tags:
            head_ok = tag_l in spec.head_allowed_html_tags and not self._stack
            body, after, _ = consume_matching_close_tag(src, pos_after_tag,
                                                        tag_l, ws)
            if self._suppress_text_depth == 0:
                if self._foreign_style_bufs:
                    self._foreign_style_bufs[-1].append(
                        decode_basic_char_refs(body, spec.named_char_refs))
                else:
                    escaped = body.replace("<", "&lt;")
                    self._emit(f"<{raw_name}{attr_str}>{escaped}</{raw_name}>",
                               head_safe=head_ok)
            return after

        if tag_l == "style":
            body, after, _ = consume_matching_close_tag(src, pos_after_tag,
                                                        "style", ws)
            if self._suppress_text_depth == 0:
                if self._foreign_style_bufs:
                    self._foreign_style_bufs[-1].append(body)
                else:
                    safe_css = sanitize_css_text(body, spec)
                    self._emit(f"<{raw_name}{attr_str}>{safe_css}</{raw_name}>",
                               head_safe=not self._stack)
            return after

        suppress = bool(
            self._foreign_style_bufs) or self._suppress_text_depth > 0
        if not suppress:
            self._emit(f"<{raw_name}{attr_str}>")
        if tag_l not in spec.void_html_elements:
            self._push_frame(
                StackFrame(
                    namespace=NS_HTML,
                    lower_name=tag_l,
                    raw_name=raw_name,
                    is_scope_marker=tag_l in spec.html_scope_elements,
                    emitted=not suppress,
                ))
        return pos_after_tag

    def _handle_end_tag(self, raw_name: str) -> None:
        tag_l = ascii_lower(raw_name)
        spec = self._spec
        if (tag_l in spec.neutralized_tags or
                tag_l in spec.stripped_active_tags):
            for idx in range(len(self._stack) - 1, -1, -1):
                frame = self._stack[idx]
                if frame.namespace == NS_HTML:
                    break
                if frame.lower_name == tag_l:
                    self._pop_down_to(idx)
                    break
                if frame.is_scope_marker:
                    break
            self._emit_comment_stub()
            return

        if self._foreign_depth == 0:
            if tag_l == "head":
                self._body_opened = True
                return
            if tag_l in ("body", "html"):
                return

        if (self._stack and self._stack[-1].namespace != NS_HTML and
                self._stack[-1].integration_kind == INT_NONE and
                tag_l in spec.foreign_breakout_end_tags):
            self._pop_foreign_breakout()
            # Fall through so any open HTML `<p>` frame is popped once.

        for idx in range(len(self._stack) - 1, -1, -1):
            frame = self._stack[idx]
            if frame.lower_name == tag_l:
                self._pop_down_to(idx)
                return
            if frame.is_scope_marker:
                break

        in_html_or_integration = (not self._stack or
                                  self._stack[-1].namespace == NS_HTML or
                                  self._stack[-1].integration_kind
                                  in (INT_HTML, INT_MATHML_TEXT))
        if in_html_or_integration and tag_l in spec.foreign_breakout_end_tags:
            self._emit(f"</{raw_name}>")
            return
        self._emit_comment_stub()

    def _handle_bang_decl(self, src: str, lt: int, ws: frozenset[str]) -> int:
        if src.startswith("<!--", lt):
            self._emit_comment_stub()
            return consume_html_comment(src, lt + 4)
        if is_ascii_prefix_ci(src, lt + 2, "doctype"):
            self._emit_comment_stub()
            return consume_doctype(src, lt + 9, ws)
        if src.startswith("<![CDATA[", lt):
            if self._stack and self._stack[-1].namespace != NS_HTML:
                end_cd = src.find("]]>", lt + 9)
                cd_body = src[lt + 9:len(src) if end_cd == -1 else end_cd]
                if self._suppress_text_depth == 0:
                    if self._foreign_style_bufs:
                        # Literal characters inside CDATA are buffered raw
                        # (no entity decode) and sanitized when `<style>` pops.
                        self._foreign_style_bufs[-1].append(cd_body)
                    else:
                        self._emit(escape_html_text(cd_body))
                return len(src) if end_cd == -1 else end_cd + 3
        self._emit_comment_stub()
        return consume_bogus_comment(src, lt + 2)

    def _emit_bare_lt(self) -> None:
        if self._suppress_text_depth > 0:
            return
        if self._foreign_style_bufs:
            self._foreign_style_bufs[-1].append("<")
        else:
            self._emit("&lt;")

    def build_srcdoc(self, raw_html: str) -> str:
        """Sanitizes `raw_html` into a byte-0 CSP-prefixed `srcdoc`."""
        self._reset()
        src = normalize_html_input(raw_html)
        spec = self._spec
        ws = spec.whitespace_chars
        n, i, text_start = len(src), 0, 0
        while i < n:
            lt = src.find("<", i)
            if lt == -1:
                self._emit_text(src[text_start:n])
                break
            if lt > text_start:
                self._emit_text(src[text_start:lt])
            if lt + 1 >= n:
                self._emit_bare_lt()
                break
            nxt = src[lt + 1]
            if nxt == "!":
                i = self._handle_bang_decl(src, lt, ws)
            elif nxt == "?":
                i = consume_bogus_comment(src, lt + 2)
                self._emit_comment_stub()
            elif nxt == "/":
                if lt + 2 < n and is_ascii_alpha(src[lt + 2]):
                    raw_tag, j = read_tag_name(src, lt + 2, ws)
                    _, _, i, closed = parse_tag_attrs(src, j, ws)
                    if closed:
                        self._handle_end_tag(raw_tag)
                elif lt + 2 < n and src[lt + 2] == ">":
                    i = lt + 3
                    self._emit_comment_stub()
                else:
                    i = consume_bogus_comment(src, lt + 2)
                    self._emit_comment_stub()
            elif is_ascii_alpha(nxt):
                raw_tag, j = read_tag_name(src, lt + 1, ws)
                attrs, self_closing, after_end, closed = parse_tag_attrs(
                    src, j, ws)
                if not closed:
                    break
                i = self._handle_start_tag(src, raw_tag, attrs, self_closing,
                                           after_end)
            else:
                self._emit_bare_lt()
                i = lt + 1
            text_start = i

        while self._stack and self._foreign_depth > 0:
            self._pop_frame()

        root_attrs = "".join(
            f' {attr}="{escape_attr_value_raw(self._root_html_attrs[attr])}"'
            for attr in spec.root_html_theme_attributes
            if attr in self._root_html_attrs)
        return (f"<!DOCTYPE html><html{root_attrs}><head>"
                f'<meta charset="utf-8">'
                f'<meta http-equiv="Content-Security-Policy" '
                f'content="{spec.csp_policy}">' + "".join(self._head_parts) +
                f"</head><body{self._body_attrs_str}>" +
                "".join(self._body_parts) + "</body></html>")


def sanitize_html_to_srcdoc(
    raw_html: str,
    spec: WhatwgSandboxSpec | None = None,
) -> str:
    """Builds a byte-0 CSP-prefixed sandboxed `srcdoc` from raw HTML text."""
    return Html5TagTokenizer(spec).build_srcdoc(raw_html)


__all__ = [
    "Html5TagTokenizer",
    "StackFrame",
    "is_effective_html_context",
    "sanitize_html_to_srcdoc",
]
