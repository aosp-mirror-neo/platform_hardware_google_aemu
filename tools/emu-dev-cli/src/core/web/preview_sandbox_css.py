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
"""CSS and tag-attribute sanitizers driven by `whatwg_sandbox_spec.json`."""

from __future__ import annotations

from collections.abc import Sequence
import re

from core.web.preview_sandbox_spec import (
    WhatwgSandboxSpec,
    ascii_lower,
    ascii_trim,
    classify_link_url,
    decode_basic_char_refs,
    decode_code_point,
    escape_attr_value_raw,
    is_ascii_alpha,
    strip_control_ws,
)

_BAD_ATTR_NAME_CHARS: frozenset[str] = frozenset(
    {"\t", "\n", "\x0c", "\r", " ", '"', "'", "/", "=", "<", ">", "\x00"})
# CSS Syntax Level 3 §4.3.7: hex escape consumes one optional whitespace char
# (`\r\n`/`\r`/`\x0c` already preprocessed to `\n`). Non-hex escapes stop before
# newline so an unescaped `\\\n` cannot merge identifiers across lines.
_CSS_HEX_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\n]?|\\([^\n])")
_CSS_URL_PREFIX_RE = re.compile(r"url\s*\(", re.IGNORECASE)
_CSS_FUNC_RE = re.compile(r"([a-zA-Z_-][a-zA-Z0-9_-]*)\s*\(")
_HEX_DIGITS: str = "0123456789abcdefABCDEF"


def _preprocess_css_input(text: str) -> str:
    """CSS Syntax Level 3 §3.3 preprocessing (`CR`/`CRLF`/`FF` -> `LF`)."""
    return (text.replace("\r\n", "\n").replace("\r", "\n").replace(
        "\x0c", "\n").replace("\x00", "\ufffd"))


def _unescape_css_token(text: str) -> str:
    """Decodes CSS backslash escapes strictly for security checks."""
    pre = _preprocess_css_input(text)
    if "\\" not in pre:
        return pre

    def _repl(match: re.Match[str]) -> str:
        hex_part, lit = match.groups()
        if hex_part is not None:
            return decode_code_point(int(hex_part, 16))
        return lit or ""

    return _CSS_HEX_RE.sub(_repl, pre)


def _strip_css_comments(text: str) -> str:
    """Removes `/* ... */` blocks inside a checked `url(...)` value."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _consume_css_call(css: str, paren_idx: int) -> int:
    """Consumes balanced `(...)` skipping `/* ... */` and quoted strings."""
    i = paren_idx + 1
    n = len(css)
    depth = 1
    quote: str | None = None
    while i < n:
        ch = css[i]
        if quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote or ch == "\n":
                # CSS Syntax Level 3: unescaped newline ends a bad-string token.
                quote = None
            i += 1
            continue
        if ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _is_css_ident_char(ch: str) -> bool:
    """Returns True for ASCII letters/digits/`-`/`_` or `\\`."""
    return is_ascii_alpha(ch) or ("0" <= ch <= "9") or ch in ("-", "_", "\\")


def _read_css_ident(css: str, start: int) -> tuple[str, int]:
    """Reads one CSS identifier token, decoding valid backslash escapes."""
    i = start
    n = len(css)
    buf: list[str] = []
    while i < n:
        ch = css[i]
        if ch == "\\":
            if i + 1 >= n or css[i + 1] == "\n":
                # CSS Syntax Level 3 §4.3.7: `\` before newline/EOF is NOT a
                # valid escape inside an identifier token.
                break
            j = i + 1
            digits: list[str] = []
            while j < n and len(digits) < 6 and css[j] in _HEX_DIGITS:
                digits.append(css[j])
                j += 1
            if digits:
                buf.append(decode_code_point(int("".join(digits), 16)))
                if j < n and css[j] in (" ", "\t", "\n"):
                    j += 1
                i = j
            else:
                buf.append(css[i + 1])
                i += 2
        elif is_ascii_alpha(ch) or ("0" <= ch <= "9") or ch in ("-", "_"):
            buf.append(ch)
            i += 1
        else:
            break
    return "".join(buf), i


def _skip_css_ws_and_comments(css: str, start: int) -> int:
    """Skips ASCII whitespace and `/* ... */` comments between CSS tokens."""
    i = start
    n = len(css)
    while i < n:
        if css[i] in (" ", "\t", "\n"):
            i += 1
        elif css[i] == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            break
    return i


def _consume_css_quoted(css: str, start: int) -> int:
    """Consumes a CSS string token; stops before unescaped newlines."""
    quote = css[start]
    i = start + 1
    n = len(css)
    while i < n:
        ch = css[i]
        if ch == "\\" and i + 1 < n:
            # Valid escape (including `\\\n` line continuation).
            i += 2
            continue
        if ch == "\n":
            # Bad-string token ends right before the unescaped newline so
            # subsequent rules such as `@import` remain scannable.
            return i
        if ch == quote:
            return i + 1
        i += 1
    return n


def _consume_import_rule(css: str, start: int) -> int:
    """Consumes the remainder of an `@import ...;` at-rule."""
    i = start
    n = len(css)
    quote: str | None = None
    while i < n:
        ch = css[i]
        if quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "\n":
                return i + 1
            if ch == quote:
                quote = None
        elif ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        elif ch in ('"', "'"):
            quote = ch
        elif ch in (";", "\n"):
            return i + 1
        i += 1
    return n


def sanitize_css_text(css_text: str, spec: WhatwgSandboxSpec) -> str:
    """Sanitizes CSS bodies inside `<style>` elements and `style` attributes.

    Preserves safe same-document `url(#fragment)` references matching
    `spec.svg_safe_url_func_re`, neutralizes external/scheme `url(...)`,
    `image-set(...)`, `-webkit-image-set(...)`, `src(...)`, `expression(...)`,
    `@import`, `-moz-binding`, and `behavior:`, and escapes every literal `<`
    to `\\3c ` so CSS RAWTEXT can never break out.
    """
    src = _preprocess_css_input(css_text)
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            end = src.find("*/", i + 2)
            out.append(src[i:] if end == -1 else src[i:end + 2])
            i = n if end == -1 else end + 2
        elif ch in ('"', "'"):
            end = _consume_css_quoted(src, i)
            out.append(src[i:end])
            i = end
        elif ch == "@":
            ident, after = _read_css_ident(src, i + 1)
            if ascii_lower(ident) == "import":
                out.append("/* blocked-import */")
                i = _consume_import_rule(src, after)
            else:
                out.append(ch)
                i += 1
        elif _is_css_ident_char(ch) and (i == 0 or
                                         not _is_css_ident_char(src[i - 1])):
            ident, after = _read_css_ident(src, i)
            if after == i:
                out.append(ch)
                i += 1
                continue
            ident_l = ascii_lower(ident)
            ws = _skip_css_ws_and_comments(src, after)
            if ident_l == "url" and ws < n and src[ws] == "(":
                call_end = _consume_css_call(src, ws)
                clean = ascii_trim(
                    _unescape_css_token(_strip_css_comments(src[i:call_end])))
                out.append(
                    clean if spec.svg_safe_url_func_re.match(clean) else "none")
                i = call_end
            elif (ident_l in spec.blocked_css_functions and ws < n and
                  src[ws] == "("):
                out.append("none")
                i = _consume_css_call(src, ws)
            elif (ident_l in spec.blocked_css_properties and ws < n and
                  src[ws] == ":"):
                j = ws + 1
                while j < n and src[j] not in (";", "}", "\n"):
                    j += 1
                out.append("/* blocked-prop */")
                i = j + 1 if j < n and src[j] == ";" else j
            else:
                out.append(src[i:after])
                i = after
        else:
            out.append(ch)
            i += 1
    return "".join(out).replace("<", "\\3c ")


def is_valid_attr_name(name: str) -> bool:
    """Returns True when `name` contains no delimiter or control characters."""
    if not name:
        return False
    return not any(c in _BAD_ATTR_NAME_CHARS or ord(c) < 0x20 for c in name)


def serialize_sanitized_attrs(
    tag_lower: str,
    attrs: Sequence[tuple[str, str | None]],
    spec: WhatwgSandboxSpec,
) -> str:
    """Filters, deduplicates (first-wins), and double-quotes tag attributes."""
    seen: set[str] = set()
    kept: list[tuple[str, str | None]] = []
    is_link = tag_lower in spec.link_elements
    inject_external_link = False

    for raw_name, raw_val in attrs:
        if not is_valid_attr_name(raw_name):
            continue
        name_l = ascii_lower(raw_name)
        if name_l in seen:
            continue
        seen.add(name_l)
        if name_l.startswith("on") or name_l in spec.dropped_attributes:
            continue
        if raw_val is None:
            if (name_l in spec.svg_fragment_url_attributes or
                    name_l in spec.media_src_attributes):
                continue
            kept.append((raw_name, None))
            continue

        decoded = decode_basic_char_refs(raw_val, spec.named_char_refs)
        if name_l == "style":
            kept.append((raw_name, sanitize_css_text(decoded, spec)))
        elif is_link and name_l in ("href", "xlink:href"):
            kind = classify_link_url(raw_val, spec)
            if kind != "blocked":
                if kind == "external":
                    inject_external_link = True
                kept.append((raw_name, ascii_trim(raw_val)))
        elif is_link and name_l in ("target", "rel"):
            continue
        elif name_l in spec.svg_fragment_url_attributes:
            trimmed = ascii_trim(decoded)
            if spec.svg_safe_fragment_re.match(trimmed):
                kept.append((raw_name, trimmed))
            elif (tag_lower == "image" and
                  spec.safe_data_image_uri_re.match(trimmed)):
                kept.append((raw_name, strip_control_ws(trimmed)))
        elif name_l in spec.svg_presentation_url_attributes:
            inspected = ascii_trim(
                _unescape_css_token(_strip_css_comments(decoded)))
            has_blocked_fn = any(
                ascii_lower(m.group(1)) in spec.blocked_css_functions
                for m in _CSS_FUNC_RE.finditer(inspected))
            if has_blocked_fn:
                continue
            if _CSS_URL_PREFIX_RE.search(inspected):
                if spec.svg_safe_url_func_re.match(inspected):
                    kept.append((raw_name, inspected))
            else:
                kept.append((raw_name, raw_val))
        elif name_l in spec.media_src_attributes:
            trimmed = ascii_trim(decoded)
            if (tag_lower in ("img", "image") and name_l == "src" and
                    spec.safe_data_image_uri_re.match(trimmed)):
                kept.append((raw_name, strip_control_ws(trimmed)))
        else:
            kept.append((raw_name, raw_val))

    if inject_external_link:
        kept.append(("target", spec.external_link_target))
        kept.append(("rel", spec.external_link_rel))

    return "".join(
        f" {k}" if v is None else f' {k}="{escape_attr_value_raw(v)}"'
        for k, v in kept)


def escape_foreign_style_text(css_text: str) -> str:
    """Re-encodes `&` and `<` after CSS sanitization in foreign `<style>`."""
    return css_text.replace("&", "&amp;").replace("<", "&lt;")


def harvest_root_html_attrs(
    attrs: Sequence[tuple[str, str | None]],
    target: dict[str, str],
    spec: WhatwgSandboxSpec,
) -> None:
    """Merges allowlisted root `<html>` theme/lang attributes (first-wins)."""
    seen: set[str] = set()
    for raw_name, raw_val in attrs:
        name_l = ascii_lower(raw_name)
        if name_l in seen:
            continue
        seen.add(name_l)
        if (name_l in spec.root_html_theme_attributes and
                raw_val is not None and name_l not in target):
            dec = decode_basic_char_refs(raw_val, spec.named_char_refs)
            trimmed = ascii_trim(dec)
            if trimmed and spec.root_html_theme_attr_re.match(trimmed):
                target[name_l] = trimmed


__all__ = [
    "escape_foreign_style_text",
    "harvest_root_html_attrs",
    "is_valid_attr_name",
    "sanitize_css_text",
    "serialize_sanitized_attrs",
]
