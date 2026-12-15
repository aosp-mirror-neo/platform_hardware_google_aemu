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
"""Declarative WHATWG spec loader, Unicode/HTML escaping, and URL helpers."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any

SPEC_FILENAME: str = "whatwg_sandbox_spec.json"
CLIENT_JS_FILENAME: str = "preview_sandbox_client.js"

ASCII_WHITESPACE_CHARS: str = " \t\n\f\r"

_CHAR_REF_RE = re.compile(
    r"&(?:#[xX]([0-9a-fA-F]+);?|#([0-9]+);?|([a-zA-Z]+);)")
_CONTROL_WS_RE = re.compile(r"[\x00-\x20]+")


@dataclass(frozen=True)
class WhatwgSandboxSpec:
    """Typed immutable view over `whatwg_sandbox_spec.json`."""

    csp_policy: str
    whitespace_chars: frozenset[str]
    foreign_root_tags: Mapping[str, str]
    void_html_elements: frozenset[str]
    html_scope_elements: frozenset[str]
    svg_scope_elements: frozenset[str]
    svg_html_integration_points: frozenset[str]
    mathml_scope_elements: frozenset[str]
    mathml_text_integration_points: frozenset[str]
    mathml_integration_excluded_tags: frozenset[str]
    mathml_html_integration_tag: str
    mathml_html_integration_encodings: frozenset[str]
    foreign_breakout_start_tags: frozenset[str]
    foreign_breakout_font_tag: str
    foreign_breakout_font_attrs: frozenset[str]
    foreign_breakout_end_tags: frozenset[str]
    rcdata_html_tags: frozenset[str]
    plaintext_html_tags: frozenset[str]
    script_html_tags: frozenset[str]
    neutralized_tags: frozenset[str]
    stripped_active_tags: frozenset[str]
    raw_body_discarded_html_tags: frozenset[str]
    head_allowed_html_tags: frozenset[str]
    root_html_theme_attributes: tuple[str, ...]
    root_html_theme_attr_re: re.Pattern[str]
    link_elements: frozenset[str]
    allowed_link_schemes: tuple[str, ...]
    external_link_target: str
    external_link_rel: str
    svg_fragment_url_attributes: frozenset[str]
    svg_safe_fragment_re: re.Pattern[str]
    svg_presentation_url_attributes: frozenset[str]
    svg_safe_url_func_re: re.Pattern[str]
    dropped_attributes: frozenset[str]
    media_src_attributes: frozenset[str]
    safe_data_image_uri_re: re.Pattern[str]
    blocked_css_functions: frozenset[str]
    blocked_css_properties: frozenset[str]
    named_char_refs: Mapping[str, str]
    svg_preview_css: str
    markdown_preview_css: str
    text_preview_css: str


def _asset_dir() -> Path:
    """Returns `src/core/web` without dereferencing Bazel runfiles symlinks."""
    return Path(__file__).absolute().parent


def get_spec_path() -> Path:
    """Returns the path to `whatwg_sandbox_spec.json`."""
    return _asset_dir() / SPEC_FILENAME


def get_client_js_path() -> Path:
    """Returns the path to standalone `preview_sandbox_client.js`."""
    return _asset_dir() / CLIENT_JS_FILENAME


def _spec_cache_key(spec_path: Path) -> tuple[str, int, int, int]:
    """Returns `(path, mtime_ns, size, inode)` to invalidate spec cache on edits."""
    st = spec_path.stat()
    return (str(spec_path), st.st_mtime_ns, st.st_size, st.st_ino)


def _read_spec_json_text() -> str:
    """Reads the raw `whatwg_sandbox_spec.json` text fresh from disk."""
    return get_spec_path().read_text(encoding="utf-8")


def _build_spec(data: dict[str, Any]) -> WhatwgSandboxSpec:
    """Constructs a frozen `WhatwgSandboxSpec` from parsed JSON tables."""
    return WhatwgSandboxSpec(
        csp_policy=str(data["cspPolicy"]),
        whitespace_chars=frozenset(data["whitespaceChars"]),
        foreign_root_tags=MappingProxyType(dict(data["foreignRootTags"])),
        void_html_elements=frozenset(data["voidHtmlElements"]),
        html_scope_elements=frozenset(data["htmlScopeElements"]),
        svg_scope_elements=frozenset(data["svgScopeElements"]),
        svg_html_integration_points=frozenset(data["svgHtmlIntegrationPoints"]),
        mathml_scope_elements=frozenset(data["mathmlScopeElements"]),
        mathml_text_integration_points=frozenset(
            data["mathmlTextIntegrationPoints"]),
        mathml_integration_excluded_tags=frozenset(
            data["mathmlIntegrationExcludedTags"]),
        mathml_html_integration_tag=str(data["mathmlHtmlIntegrationTag"]),
        mathml_html_integration_encodings=frozenset(
            data["mathmlHtmlIntegrationEncodings"]),
        foreign_breakout_start_tags=frozenset(data["foreignBreakoutStartTags"]),
        foreign_breakout_font_tag=str(data["foreignBreakoutFontTag"]),
        foreign_breakout_font_attrs=frozenset(data["foreignBreakoutFontAttrs"]),
        foreign_breakout_end_tags=frozenset(data["foreignBreakoutEndTags"]),
        rcdata_html_tags=frozenset(data["rcdataHtmlTags"]),
        plaintext_html_tags=frozenset(data["plaintextHtmlTags"]),
        script_html_tags=frozenset(data["scriptHtmlTags"]),
        neutralized_tags=frozenset(data["neutralizedTags"]),
        stripped_active_tags=frozenset(data["strippedActiveTags"]),
        raw_body_discarded_html_tags=frozenset(
            data["rawBodyDiscardedHtmlTags"]),
        head_allowed_html_tags=frozenset(data["headAllowedHtmlTags"]),
        root_html_theme_attributes=tuple(data["rootHtmlThemeAttributes"]),
        root_html_theme_attr_re=re.compile(data["rootHtmlThemeAttrPattern"]),
        link_elements=frozenset(data["linkElements"]),
        allowed_link_schemes=tuple(data["allowedLinkSchemes"]),
        external_link_target=str(data["externalLinkTarget"]),
        external_link_rel=str(data["externalLinkRel"]),
        svg_fragment_url_attributes=frozenset(data["svgFragmentUrlAttributes"]),
        svg_safe_fragment_re=re.compile(data["svgSafeFragmentPattern"]),
        svg_presentation_url_attributes=frozenset(
            data["svgPresentationUrlAttributes"]),
        svg_safe_url_func_re=re.compile(data["svgSafeUrlFuncPattern"],
                                        re.IGNORECASE),
        dropped_attributes=frozenset(data["droppedAttributes"]),
        media_src_attributes=frozenset(data["mediaSrcAttributes"]),
        safe_data_image_uri_re=re.compile(data["safeDataImageUriPattern"],
                                          re.IGNORECASE),
        blocked_css_functions=frozenset(data["blockedCssFunctions"]),
        blocked_css_properties=frozenset(data["blockedCssProperties"]),
        named_char_refs=MappingProxyType(dict(data["namedCharRefs"])),
        svg_preview_css=str(data["svgPreviewCss"]),
        markdown_preview_css=str(data["markdownPreviewCss"]),
        text_preview_css=str(data["textPreviewCss"]),
    )


@lru_cache(maxsize=1)
def _load_whatwg_sandbox_spec_cached(
    path_str: str,
    mtime_ns: int,
    size: int,
    inode: int,
) -> WhatwgSandboxSpec:
    """Builds and caches `WhatwgSandboxSpec` keyed by file stat identity."""
    del mtime_ns, size, inode
    return _build_spec(json.loads(Path(path_str).read_text(encoding="utf-8")))


def load_whatwg_sandbox_spec() -> WhatwgSandboxSpec:
    """Loads and caches `WhatwgSandboxSpec`, refreshing on file changes."""
    return _load_whatwg_sandbox_spec_cached(*_spec_cache_key(get_spec_path()))


def load_whatwg_sandbox_spec_dict() -> dict[str, Any]:
    """Returns a fresh mutable `dict` parsed from `whatwg_sandbox_spec.json`."""
    return json.loads(_read_spec_json_text())


def load_preview_sandbox_client_js() -> str:
    """Reads standalone `preview_sandbox_client.js` as UTF-8 text."""
    return get_client_js_path().read_text(encoding="utf-8")


def decode_code_point(cp: int) -> str:
    """Clamps a numeric code point to valid Unicode scalar or U+FFFD."""
    if cp <= 0 or cp > 0x10FFFF or (0xD800 <= cp <= 0xDFFF):
        return "\ufffd"
    return chr(cp)


def sanitize_lone_surrogates(text: str) -> str:
    """Replaces lone UTF-16 surrogate code units with U+FFFD."""
    if not text:
        return ""
    for ch in text:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            return "".join(
                "\ufffd" if 0xD800 <= ord(c) <= 0xDFFF else c for c in text)
    return text


def normalize_html_input(text: str) -> str:
    """Normalizes CRLF/CR to LF and NUL/lone surrogates to U+FFFD."""
    if not text:
        return ""
    out = sanitize_lone_surrogates(text)
    return (out.replace("\r\n", "\n").replace("\r",
                                              "\n").replace("\x00", "\ufffd"))


def encode_utf8_base64(text: str) -> str:
    """Encodes `text` as UTF-8 bytes then standard RFC 4648 Base64."""
    return base64.b64encode(
        sanitize_lone_surrogates(text).encode("utf-8")).decode("ascii")


def escape_html_text(text: str) -> str:
    """Escapes `&`, `<`, `>`, `"`, and `'` for safe HTML interpolation."""
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(
        ">", "&gt;").replace('"', "&quot;").replace("'", "&#39;"))


def escape_attr_value_raw(value: str) -> str:
    """Unconditionally escapes `"`, `<`, and `>` inside double-quoted attrs."""
    return (value.replace('"', "&quot;").replace("<",
                                                 "&lt;").replace(">", "&gt;"))


def escape_json_for_inline_script(
    payload: Any,
    *,
    ensure_ascii: bool = True,
    compact: bool = True,
) -> str:
    """Serializes RFC 8259 JSON safe for inline `<script>` embedding.

    Uses standard Unicode escapes (`\\u003c`, `\\u003e`, `\\u0026`) so the
    output remains valid JSON while preventing `</script>`, `<!--`, `-->`,
    and entity smuggling inside `<script>` tags.
    """
    seps = (",", ":") if compact else None
    raw = json.dumps(payload, ensure_ascii=ensure_ascii, separators=seps)
    escaped = (raw.replace("<", "\\u003c").replace(">", "\\u003e").replace(
        "&", "\\u0026"))
    if not ensure_ascii:
        escaped = escaped.replace("\u2028",
                                  "\\u2028").replace("\u2029", "\\u2029")
    return escaped


def ascii_lower(text: str) -> str:
    """Lowercases only ASCII letters `A-Z` (matches WHATWG case folding)."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def ascii_trim(text: str) -> str:
    """Trims leading and trailing ASCII whitespace (` \\t\\n\\f\\r`)."""
    return text.strip(ASCII_WHITESPACE_CHARS)


def is_ascii_alpha(ch: str) -> bool:
    """Returns True when `ch` is a single ASCII letter `A-Z` or `a-z`."""
    return len(ch) == 1 and (("A" <= ch <= "Z") or ("a" <= ch <= "z"))


def decode_basic_char_refs(text: str, named_refs: Mapping[str, str]) -> str:
    """Decodes numeric and case-sensitive core named HTML character refs."""
    if "&" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        hex_d, dec_d, named = match.groups()
        if hex_d is not None:
            trimmed = hex_d.lstrip("0")
            if not trimmed or len(trimmed) > 6:
                return "\ufffd"
            return decode_code_point(int(trimmed, 16))
        if dec_d is not None:
            trimmed = dec_d.lstrip("0")
            if not trimmed or len(trimmed) > 7:
                return "\ufffd"
            return decode_code_point(int(trimmed, 10))
        assert named is not None
        found = named_refs.get(named)
        return found if found is not None else match.group(0)

    return _CHAR_REF_RE.sub(_replace, text)


def strip_control_ws(text: str) -> str:
    """Removes ASCII control/space characters (`\\x00-\\x20`) from `text`."""
    return _CONTROL_WS_RE.sub("", text)


def classify_link_url(raw_url: str, spec: WhatwgSandboxSpec) -> str:
    """Returns `'fragment'`, `'external'`, or `'blocked'` for a link URL."""
    decoded = decode_basic_char_refs(raw_url, spec.named_char_refs)
    compact = strip_control_ws(decoded)
    if not compact or compact.startswith("//"):
        return "blocked"
    if compact.startswith("#"):
        return "fragment"
    lowered = ascii_lower(compact)
    for scheme in spec.allowed_link_schemes:
        if lowered.startswith(scheme):
            return "external"
    return "blocked"


__all__ = [
    "ASCII_WHITESPACE_CHARS",
    "CLIENT_JS_FILENAME",
    "SPEC_FILENAME",
    "WhatwgSandboxSpec",
    "ascii_lower",
    "ascii_trim",
    "classify_link_url",
    "decode_basic_char_refs",
    "decode_code_point",
    "encode_utf8_base64",
    "escape_attr_value_raw",
    "escape_html_text",
    "escape_json_for_inline_script",
    "get_client_js_path",
    "get_spec_path",
    "is_ascii_alpha",
    "load_preview_sandbox_client_js",
    "load_whatwg_sandbox_spec",
    "load_whatwg_sandbox_spec_dict",
    "normalize_html_input",
    "sanitize_lone_surrogates",
    "strip_control_ws",
]
