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
"""Zero-JS sandboxed HTML5/SVG/Markdown preview builders (`sandbox=""`)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from core.web.asset_inliner import (
    DEFAULT_MAX_ASSET_BYTES,
    MAX_INLINED_ASSET_TOTAL_BYTES,
    MemoizedAssetInliner,
)
from core.web.preview_sandbox_markdown import (
    ImageResolver,
    render_markdown_body_html,
)
from core.web.preview_sandbox_spec import (
    WhatwgSandboxSpec,
    ascii_lower,
    ascii_trim,
    encode_utf8_base64,
    escape_html_text,
    escape_json_for_inline_script,
    load_preview_sandbox_client_js,
    load_whatwg_sandbox_spec,
    load_whatwg_sandbox_spec_dict,
    normalize_html_input,
)
from core.web.preview_sandbox_tokenizer import (
    Html5TagTokenizer,
    sanitize_html_to_srcdoc,
)

PREVIEW_SANDBOX_SCRIPT_TAG: str = '<script src="/preview_sandbox.js"></script>'

# Single source of truth sourced directly from `whatwg_sandbox_spec.json`.
SANDBOX_CSP_POLICY: str = load_whatwg_sandbox_spec().csp_policy

_HTML_EXTS: frozenset[str] = frozenset({".html", ".htm", ".xhtml"})
_SVG_EXTS: frozenset[str] = frozenset({".svg"})
_MD_EXTS: frozenset[str] = frozenset({".md", ".markdown", ".mdown"})

InlinedImageEntry = str | Mapping[str, Any]


def _head_prefix(csp_policy: str, extra_style: str = "") -> str:
    """Returns canonical byte-0 `<!DOCTYPE html><html><head>...` preamble."""
    style_tag = f"<style>{extra_style}</style>" if extra_style else ""
    return (
        "<!DOCTYPE html><html><head>"
        '<meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{csp_policy}">'
        f"{style_tag}</head><body>")


def render_preview_sandbox_js() -> str:
    """Serializes `WHATWG_SANDBOX_SPEC` + client runtime JS safely scoped.

    Wraps the payload in a block scope (`{ ... }`) so duplicate `<script>`
    inclusion neither pollutes global lexical scope nor raises a redeclaration
    `SyntaxError`, and encodes JSON via RFC 8259 Unicode escapes (`\\u003c`,
    `\\u003e`, `\\u0026`) so live or static-exported `<script>` blocks can
    never close or enter `ScriptDataEscaped` prematurely.
    """
    spec_literal = escape_json_for_inline_script(
        load_whatwg_sandbox_spec_dict())
    client_js = load_preview_sandbox_client_js()
    return f"{{\nconst WHATWG_SANDBOX_SPEC = {spec_literal};\n{client_js}\n}}"


def build_sandboxed_html_srcdoc(
    raw_html: str,
    *,
    spec: WhatwgSandboxSpec | None = None,
) -> str:
    """Sanitizes untrusted HTML into a byte-0 CSP-prefixed `srcdoc` string."""
    return sanitize_html_to_srcdoc(raw_html, spec=spec)


def build_sandboxed_svg_srcdoc(
    raw_svg: str,
    *,
    truncated: bool = False,
    filename: str = "image.svg",
    size_bytes: int | None = None,
    spec: WhatwgSandboxSpec | None = None,
) -> str:
    """Builds an inert UTF-8-Base64 `<img>` or truncation notice for `.svg`.

    When `truncated=True`, avoids feeding partial XML into an image decoder and
    emits a zero-JS notice card advising the user to view Raw Source instead.
    """
    active_spec = spec or load_whatwg_sandbox_spec()
    safe_name = escape_html_text(filename or "image.svg")
    prefix = _head_prefix(active_spec.csp_policy, active_spec.svg_preview_css)
    if truncated:
        size_note = (f" ({int(size_bytes):,} bytes)"
                     if size_bytes is not None else "")
        return (
            f"{prefix}"
            '<section class="aemu-trunc-card" role="status">'
            "<h2>SVG preview truncated</h2>"
            f"<p><strong>{safe_name}</strong>{size_note} exceeds the bounded "
            "preview byte limit, so the image cannot be decoded safely.</p>"
            "<p>Switch to <strong>Raw Source</strong> to inspect the bounded "
            "UTF-8 file text.</p>"
            "</section></body></html>")
    encoded = encode_utf8_base64(raw_svg)
    return (f"{prefix}"
            f'<img class="aemu-svg-preview" '
            f'src="data:image/svg+xml;base64,{encoded}" '
            f'alt="{safe_name}">'
            "</body></html>")


def _extract_inlined_image_entry(
    entry: InlinedImageEntry,) -> tuple[str | None, str]:
    """Normalizes string or `{dataUri/data_uri, reason}` map entry to tuple."""
    if isinstance(entry, str):
        return (entry, "ok") if entry else (None, "uninlined")
    if isinstance(entry, Mapping):
        raw_uri = entry.get("dataUri")
        if raw_uri is None:
            raw_uri = entry.get("data_uri")
        uri = raw_uri if isinstance(raw_uri, str) and raw_uri else None
        raw_reason = entry.get("reason")
        reason = (str(raw_reason) if raw_reason else
                  ("ok" if uri is not None else "uninlined"))
        return uri, reason
    return None, "uninlined"


def _make_markdown_image_resolver(
    *,
    inlined_images: Mapping[str, InlinedImageEntry] | None,
    base_dir: str | Path | None,
    allowed_roots: Iterable[str | Path] | None,
    inliner: MemoizedAssetInliner | None,
    max_asset_bytes: int,
    max_total_bytes: int,
) -> ImageResolver | None:
    """Builds the image resolver callback for Markdown preview rendering."""
    active_inliner = inliner
    if (active_inliner is None and base_dir is not None and
            allowed_roots is not None):
        roots = tuple(allowed_roots)
        if roots:
            active_inliner = MemoizedAssetInliner(
                roots,
                max_asset_bytes=max_asset_bytes,
                max_total_bytes=max_total_bytes,
            )

    if inlined_images is None and (active_inliner is None or base_dir is None):
        return None

    def _resolve(ref: str) -> tuple[str | None, str]:
        if inlined_images is not None and ref in inlined_images:
            return _extract_inlined_image_entry(inlined_images[ref])
        if active_inliner is not None and base_dir is not None:
            result = active_inliner.inline_asset(ref, base_dir)
            return result.data_uri, result.reason
        return None, "uninlined"

    return _resolve


def build_sandboxed_markdown_srcdoc(
    raw_markdown: str,
    *,
    base_dir: str | Path | None = None,
    allowed_roots: Iterable[str | Path] | None = None,
    inliner: MemoizedAssetInliner | None = None,
    inlined_images: Mapping[str, InlinedImageEntry] | None = None,
    max_asset_bytes: int = DEFAULT_MAX_ASSET_BYTES,
    max_total_bytes: int = MAX_INLINED_ASSET_TOTAL_BYTES,
    spec: WhatwgSandboxSpec | None = None,
) -> str:
    """Builds a zero-JS sandboxed `srcdoc` preview for Markdown content."""
    active_spec = spec or load_whatwg_sandbox_spec()
    resolver = _make_markdown_image_resolver(
        inlined_images=inlined_images,
        base_dir=base_dir,
        allowed_roots=allowed_roots,
        inliner=inliner,
        max_asset_bytes=max_asset_bytes,
        max_total_bytes=max_total_bytes,
    )
    body = render_markdown_body_html(raw_markdown, active_spec, resolver)
    prefix = _head_prefix(active_spec.csp_policy,
                          active_spec.markdown_preview_css)
    return f"{prefix}{body}</body></html>"


def _filename_suffix_posix(filename: str) -> str:
    """Extracts ASCII-lowercased `.ext`, returning `''` on trailing slashes."""
    if not filename or filename.endswith(("/", "\\")):
        return ""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    dot = base.rfind(".")
    return ascii_lower(base[dot:]) if dot > 0 else ""


def _resolve_preview_kind(filename: str, media_type: str | None) -> str:
    """Resolves canonical kind (`'html'`, `'svg'`, `'markdown'`, `'text'`)."""
    if media_type is not None:
        mt = ascii_lower(ascii_trim(media_type.split(";", 1)[0]))
        if mt in ("html", "text/html", "application/xhtml+xml"):
            return "html"
        if mt in ("svg", "image/svg+xml"):
            return "svg"
        if mt in ("md", "markdown", "text/markdown", "text/x-markdown"):
            return "markdown"
        if mt in ("text", "txt", "text/plain"):
            return "text"
        raise ValueError(
            f"Unsupported preview media_type {media_type!r}; expected one of "
            "'text/html', 'application/xhtml+xml', 'image/svg+xml', "
            "'text/markdown', or 'text/plain', or omit media_type to infer "
            "from filename."
        )
    suffix = _filename_suffix_posix(filename)
    if suffix in _HTML_EXTS:
        return "html"
    if suffix in _SVG_EXTS:
        return "svg"
    if suffix in _MD_EXTS:
        return "markdown"
    return "text"


def build_sandboxed_preview_srcdoc(
    content: str,
    *,
    filename: str = "",
    media_type: str | None = None,
    truncated: bool = False,
    size_bytes: int | None = None,
    base_dir: str | Path | None = None,
    allowed_roots: Iterable[str | Path] | None = None,
    inliner: MemoizedAssetInliner | None = None,
    inlined_images: Mapping[str, InlinedImageEntry] | None = None,
    spec: WhatwgSandboxSpec | None = None,
) -> str:
    """Dispatches `.html`, `.svg`, `.md`, or text into a byte-0 CSP `srcdoc`."""
    active_spec = spec or load_whatwg_sandbox_spec()
    kind = _resolve_preview_kind(filename, media_type)
    if kind == "html":
        return build_sandboxed_html_srcdoc(content, spec=active_spec)
    if kind == "svg":
        return build_sandboxed_svg_srcdoc(
            content,
            truncated=truncated,
            filename=filename or "image.svg",
            size_bytes=size_bytes,
            spec=active_spec,
        )
    if kind == "markdown":
        return build_sandboxed_markdown_srcdoc(
            content,
            base_dir=base_dir,
            allowed_roots=allowed_roots,
            inliner=inliner,
            inlined_images=inlined_images,
            spec=active_spec,
        )
    escaped = escape_html_text(normalize_html_input(content))
    prefix = _head_prefix(active_spec.csp_policy, active_spec.text_preview_css)
    return f"{prefix}<pre>{escaped}</pre></body></html>"


__all__ = [
    "Html5TagTokenizer",
    "InlinedImageEntry",
    "PREVIEW_SANDBOX_SCRIPT_TAG",
    "SANDBOX_CSP_POLICY",
    "WhatwgSandboxSpec",
    "build_sandboxed_html_srcdoc",
    "build_sandboxed_markdown_srcdoc",
    "build_sandboxed_preview_srcdoc",
    "build_sandboxed_svg_srcdoc",
    "encode_utf8_base64",
    "escape_json_for_inline_script",
    "load_preview_sandbox_client_js",
    "load_whatwg_sandbox_spec",
    "load_whatwg_sandbox_spec_dict",
    "render_preview_sandbox_js",
]
