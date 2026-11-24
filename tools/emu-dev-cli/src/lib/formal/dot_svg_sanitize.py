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
"""Pure zero-I/O SVG prolog slicer, security sanitizer, and HTML wrapper."""

from __future__ import annotations

import re
from typing import Final
from xml.etree import ElementTree as ET

from core.errors import FormalGateError
from lib.formal.dot_svg_types import SVG_XMLNS, XLINK_XMLNS, escape_xml_text

__PURE_ZERO_IO__: Final[bool] = True

# Register standard SVG/XLink namespace prefixes once at module load time.
ET.register_namespace("", SVG_XMLNS)
ET.register_namespace("xlink", XLINK_XMLNS)

HTML_CSP_META: Final[str] = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
    "base-uri 'none'; form-action 'none'")

_VALID_BADGE_KINDS: Final[frozenset[str]] = frozenset(
    "pass fail warn neutral".split())

ALLOWED_SVG_TAGS: Final[frozenset[str]] = frozenset(
    "a circle clippath defs desc ellipse feblend fecolormatrix "
    "fecomponenttransfer fecomposite feconvolvematrix fediffuselighting "
    "fedisplacementmap fedistantlight fedropshadow feflood fefunca fefuncb "
    "fefuncg fefuncr fegaussianblur femerge femergenode femorphology feoffset "
    "fepointlight fespecularlighting fespotlight fetile feturbulence filter "
    "g line lineargradient marker mask metadata path pattern polygon polyline "
    "radialgradient rect stop style svg switch symbol text textpath title "
    "tspan use".split())

FORBIDDEN_SVG_TAGS: Final[frozenset[str]] = frozenset(
    "animate animatecolor animatemotion animatetransform applet audio base "
    "button discard div embed feimage foreignobject form frame frameset "
    "handler iframe image img input link listener math meta noscript object "
    "p picture script set source template textarea video".split())

_URI_ATTR_NAMES: Final[frozenset[str]] = frozenset(
    "action archive background base cite codebase data formaction href "
    "longdesc manifest ping poster src srcset usemap".split())

_CSS_URL_ATTR_NAMES: Final[frozenset[str]] = frozenset(
    "clip-path cursor fill filter marker marker-end marker-mid marker-start "
    "mask stroke style".split())

_TEXT_METADATA_ATTRS: Final[frozenset[str]] = frozenset(
    "aria-description aria-label data-edge-id data-node-id "
    "data-node-type".split())

_UNSAFE_SCHEMES: Final[tuple[str, ...]] = ("javascript:", "vbscript:", "data:")
_EVENT_ATTR_RE: Final[re.Pattern[str]] = re.compile(r"^on[a-z][a-z0-9_-]*$")
_SAFE_FRAG_RE: Final[re.Pattern[str]] = re.compile(r"^#[A-Za-z0-9_.:-]+$")
_CSS_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"url\s*\(\s*(['\"]?)([^()'\"]*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_CSS_URL_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![a-z0-9_-])url\s*\(", re.IGNORECASE)
_CSS_HAZARD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:@import\b|expression\s*\(|behavior\s*:|-moz-binding\s*:|"
    r"javascript\s*:|vbscript\s*:|data\s*:|-webkit-image-set\s*\(|"
    r"image-set\s*\(|cross-fade\s*\(|"
    r"(?<![a-z0-9_-])image\s*\(|(?<![a-z0-9_-])src\s*\()", re.IGNORECASE)
_XML_DECL_HAZARD_RE: Final[re.Pattern[str]] = re.compile(
    r"<!(?:doctype|entity)\b", re.IGNORECASE)
_SVG_CLOSE_RE: Final[re.Pattern[str]] = re.compile(r"</svg\s*>", re.IGNORECASE)
_SVG_OPEN_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^<(?:([A-Za-z_][\w.-]*):)?svg(?=[\s/>])", re.IGNORECASE)
_CTRL_WS_RE: Final[re.Pattern[str]] = re.compile(r"[\s\x00-\x1f\x7f]+")

_HTML_CSS: Final[str] = (
    ":root{color-scheme:light dark}"
    "body{margin:0;padding:20px;font-family:system-ui,-apple-system,sans-serif;"
    "background:#f1f5f9;color:#0f172a}"
    ".card{max-width:1200px;margin:0 auto;background:#fff;"
    "border:1px solid #cbd5e1;border-radius:12px;padding:18px 22px}"
    "header{display:flex;align-items:center;justify-content:space-between;"
    "gap:12px;flex-wrap:wrap;margin-bottom:12px}"
    "h1{margin:0;font-size:18px;line-height:1.3}"
    ".subtitle{margin:4px 0 0;color:#475569;font-size:13px}"
    ".badge{padding:3px 10px;border-radius:999px;font-size:11px;"
    "font-weight:700;letter-spacing:0.04em}"
    ".badge-pass{background:#dcfce7;color:#166534}"
    ".badge-fail{background:#fee2e2;color:#991b1b}"
    ".badge-warn{background:#ffedd5;color:#9a3412}"
    ".badge-neutral{background:#e2e8f0;color:#334155}"
    ".canvas{overflow-x:auto;border:1px solid #e2e8f0;border-radius:8px;"
    "padding:8px;background:#f8fafc}"
    ".canvas svg{display:block;max-width:100%;height:auto;margin:0 auto}"
    "@media(prefers-color-scheme:dark){body{background:#0f172a;color:#e2e8f0}"
    ".card{background:#1e293b;border-color:#334155}"
    ".subtitle{color:#94a3b8}.canvas{border-color:#334155;background:#f8fafc}}")

__all__ = ("ALLOWED_SVG_TAGS", "FORBIDDEN_SVG_TAGS", "HTML_CSP_META",
           "audit_svg_safety", "extract_svg_fragment", "render_chart_html",
           "sanitize_svg")


def _split_ns_tag(name: str) -> tuple[str | None, str]:
    """Splits `{namespace}local` into `(namespace_or_none, lower_local)`."""
    if name.startswith("{") and "}" in name:
        ns_uri, local = name[1:].split("}", 1)
        return ns_uri, local.lower()
    return None, name.lower()


def _skip_delim(text: str, pos: int, close_tok: str, skip_head: int,
                err_msg: str) -> int:
    end = text.find(close_tok, pos + skip_head)
    if end < 0:
        raise FormalGateError(err_msg)
    return end + len(close_tok)


def _skip_doctype(text: str, pos: int) -> int:
    """Advances `pos` past a single/multi-line `<!DOCTYPE ...>` header."""
    depth = 0
    quote: str | None = None
    in_subset = False
    idx = pos
    length = len(text)
    while idx < length:
        if quote is None and in_subset:
            if text.startswith("<!--", idx):
                idx = _skip_delim(text, idx, "-->", 4,
                                  "Unterminated comment in <!DOCTYPE>.")
                continue
            if text.startswith("<?", idx):
                idx = _skip_delim(text, idx, "?>", 2,
                                  "Unterminated PI in <!DOCTYPE>.")
                continue
        ch = text[idx]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "[" and depth == 1:
            in_subset = True
        elif ch == "]" and in_subset:
            in_subset = False
        elif ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
            if depth == 0 and not in_subset:
                return idx + 1
        idx += 1
    raise FormalGateError("Unterminated <!DOCTYPE ...> declaration in SVG.")


def _consume_leading_prolog(text: str) -> int:
    """Skips BOM, whitespace, XML declarations, PIs, comments, and DOCTYPE."""
    idx = 1 if text.startswith("\ufeff") else 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if text.startswith("<!--", idx):
            idx = _skip_delim(text, idx, "-->", 4,
                              "Unterminated XML comment in SVG prolog.")
        elif text.startswith("<?", idx):
            idx = _skip_delim(text, idx, "?>", 2,
                              "Unterminated XML PI in SVG prolog.")
        elif text[idx:idx + 9].upper() == "<!DOCTYPE":
            idx = _skip_doctype(text, idx)
        else:
            break
    return idx


def _check_trailing_prolog(tail: str) -> None:
    """Verifies only whitespace, XML comments, and PIs follow `</svg>`."""
    idx = 0
    length = len(tail)
    while idx < length:
        while idx < length and tail[idx].isspace():
            idx += 1
        if idx >= length:
            return
        if tail.startswith("<!--", idx):
            idx = _skip_delim(tail, idx, "-->", 4,
                              "Unterminated trailing XML comment.")
        elif tail.startswith("<?", idx):
            idx = _skip_delim(tail, idx, "?>", 2,
                              "Unterminated trailing XML PI.")
        else:
            raise FormalGateError(
                "Unexpected trailing content after closing </svg> tag.")


def _find_svg_close_end(rest: str, prefix: str | None = None) -> int:
    """Finds the closing index of the root `</svg>`, skipping comments/PIs."""
    open_tag = f"<{prefix}:svg" if prefix else "<svg"
    open_len = len(open_tag)
    close_re = (re.compile(rf"</{re.escape(prefix)}:svg\s*>", re.IGNORECASE)
                if prefix else _SVG_CLOSE_RE)
    idx, length, depth = 0, len(rest), 0
    while idx < length:
        if rest.startswith("<!--", idx):
            idx = _skip_delim(rest, idx, "-->", 4,
                              "Unterminated XML comment inside SVG.")
        elif rest.startswith("<![CDATA[", idx):
            idx = _skip_delim(rest, idx, "]]>", 9,
                              "Unterminated CDATA section inside SVG.")
        elif rest.startswith("<?", idx):
            idx = _skip_delim(rest, idx, "?>", 2,
                              "Unterminated XML PI inside SVG.")
        elif (rest[idx:idx + open_len].lower() == open_tag.lower() and
              idx + open_len < length and rest[idx + open_len] in " \t\r\n/>"):
            quote: str | None = None
            j = idx + open_len
            while j < length:
                ch = rest[j]
                if quote is not None:
                    quote = None if ch == quote else quote
                elif ch in ('"', "'"):
                    quote = ch
                elif ch == ">":
                    break
                j += 1
            if j >= length:
                raise FormalGateError("Unterminated <svg> opening tag.")
            if rest[j - 1] == "/":
                if depth == 0:
                    return j + 1
            else:
                depth += 1
            idx = j + 1
        elif rest[idx] == "<":
            match = close_re.match(rest, idx)
            if match is not None:
                depth -= 1
                if depth == 0:
                    return match.end()
                idx = match.end()
            else:
                idx += 1
        else:
            idx += 1
    raise FormalGateError("Missing closing </svg> tag.")


def extract_svg_fragment(raw_markup: str) -> str:
    """Extracts `<svg ...>...</svg>` after slicing XML/DOCTYPE/comments."""
    if not isinstance(raw_markup, str) or not raw_markup.strip():
        raise FormalGateError("Empty SVG markup.")
    rest = raw_markup[_consume_leading_prolog(raw_markup):]
    open_m = _SVG_OPEN_PREFIX_RE.match(rest)
    if open_m is None:
        raise FormalGateError("Missing root <svg> element after XML prolog.")
    end_idx = _find_svg_close_end(rest, open_m.group(1))
    fragment = rest[:end_idx]
    _check_trailing_prolog(rest[end_idx:])
    if _XML_DECL_HAZARD_RE.search(fragment):
        raise FormalGateError(
            "Embedded <!DOCTYPE> or <!ENTITY> declaration inside <svg> body.")
    return fragment


def _strip_css_comments(css_text: str, location: str) -> tuple[str, list[str]]:
    """String-aware CSS comment stripper blocking escapes and unclosed state."""
    out: list[str] = []
    hits: list[str] = []
    quote: str | None = None
    has_escape = False
    idx = 0
    length = len(css_text)
    while idx < length:
        ch = css_text[idx]
        if quote is not None:
            if ch == "\\":
                has_escape = True
                out.append(css_text[idx:idx + 2])
                idx += 2
                continue
            if ch == quote:
                quote = None
            out.append(ch)
            idx += 1
        elif css_text.startswith("/*", idx):
            end = css_text.find("*/", idx + 2)
            if end < 0:
                hits.append(f"{location}: unterminated CSS comment")
                break
            out.append(" ")
            idx = end + 2
        elif ch in ('"', "'"):
            quote = ch
            out.append(ch)
            idx += 1
        else:
            if ch == "\\":
                has_escape = True
            out.append(ch)
            idx += 1
    if quote is not None:
        hits.append(f"{location}: unterminated CSS string literal")
    if has_escape:
        hits.append(f"{location}: CSS backslash escape disallowed")
    return "".join(out), hits


def _find_css_hazards(css_text: str, location: str) -> list[str]:
    """Scans CSS declarations or `<style>` bodies for unsafe directives/URLs."""
    stripped, hits = _strip_css_comments(css_text, location)
    if _CSS_HAZARD_RE.search(stripped):
        hits.append(f"{location}: forbidden CSS directive or URI scheme")
    prefixes = _CSS_URL_PREFIX_RE.findall(stripped)
    matches = list(_CSS_URL_RE.finditer(stripped))
    if len(prefixes) != len(matches):
        hits.append(f"{location}: malformed or unclosed CSS url() token")
    for match in matches:
        target = _CTRL_WS_RE.sub("", match.group(2))
        if not _SAFE_FRAG_RE.match(target):
            hits.append(f"{location}: unsafe CSS url({target!r})")
    return hits


def _audit_attr(tag: str, raw_attr: str, val: str) -> list[str]:
    """Single source of truth for auditing and sanitizing SVG attributes."""
    ns_uri, attr = _split_ns_tag(raw_attr)
    if ns_uri not in (None, XLINK_XMLNS, "http://www.w3.org/XML/1998/namespace"):
        return [f"forbidden attribute namespace {ns_uri!r} on <{tag}>"]
    if _EVENT_ATTR_RE.match(attr):
        return [f"forbidden event handler {attr!r} on <{tag}>"]
    if attr in _URI_ATTR_NAMES:
        compact_uri = _CTRL_WS_RE.sub("", val)
        return [] if _SAFE_FRAG_RE.match(compact_uri) else [
            f"unsafe URI in {attr!r} on <{tag}>: {val[:48]!r}"]
    if attr == "style" or attr in _CSS_URL_ATTR_NAMES:
        return _find_css_hazards(val, f"<{tag}> {attr}")
    if attr in _TEXT_METADATA_ATTRS:
        return []
    if _CTRL_WS_RE.sub("", val).lower().startswith(_UNSAFE_SCHEMES):
        return [f"unsafe scheme in {attr!r} on <{tag}>"]
    if _CSS_URL_PREFIX_RE.search(val) or _CSS_HAZARD_RE.search(val):
        return _find_css_hazards(val, f"<{tag}> {attr}")
    return []


def _is_allowed_element(el: ET.Element) -> str | None:
    ns_uri, tag = _split_ns_tag(el.tag)
    if ns_uri not in (None, SVG_XMLNS):
        return f"forbidden namespace {ns_uri!r} on <{tag}>"
    if tag in FORBIDDEN_SVG_TAGS or tag not in ALLOWED_SVG_TAGS:
        return f"disallowed SVG element <{tag}>"
    return None


def _audit_element_tree(root: ET.Element) -> list[str]:
    hits: list[str] = []
    root_ns, root_tag = _split_ns_tag(root.tag)
    if root_tag != "svg" or root_ns not in (None, SVG_XMLNS):
        hits.append(f"root tag must be SVG <svg>, got <{root.tag}>")
    for el in root.iter():
        _, tag = _split_ns_tag(el.tag)
        tag_err = _is_allowed_element(el)
        if tag_err is not None:
            hits.append(tag_err)
        for raw_attr, val in el.attrib.items():
            hits.extend(_audit_attr(tag, raw_attr, val))
        if tag == "style":
            css_body = "".join(el.itertext())
            if css_body:
                hits.extend(_find_css_hazards(css_body, "<style>"))
    return hits


def audit_svg_safety(svg_markup: str) -> tuple[str, ...]:
    """Audits SVG markup and returns any zero-JS/security violations."""
    try:
        root = ET.fromstring(extract_svg_fragment(svg_markup))
    except FormalGateError as exc:
        return (exc.message,)
    except ET.ParseError as exc:
        return (f"malformed SVG XML: {exc}",)
    return tuple(_audit_element_tree(root))


def _clean_attrs(el: ET.Element) -> None:
    _, tag = _split_ns_tag(el.tag)
    for raw_attr in list(el.attrib):
        if _audit_attr(tag, raw_attr, el.attrib[raw_attr]):
            del el.attrib[raw_attr]


def _append_tail(parent: ET.Element, keep: list[ET.Element],
                 tail: str | None) -> None:
    if not tail:
        return
    if keep:
        keep[-1].tail = (keep[-1].tail or "") + tail
    else:
        parent.text = (parent.text or "") + tail


def _prune_unsafe_elements(parent: ET.Element) -> None:
    keep: list[ET.Element] = []
    for child in list(parent):
        _, tag = _split_ns_tag(child.tag)
        if _is_allowed_element(child) is not None:
            _append_tail(parent, keep, child.tail)
            continue
        css_body = "".join(child.itertext()) if tag == "style" else ""
        if css_body and _find_css_hazards(css_body, "<style>"):
            _append_tail(parent, keep, child.tail)
            continue
        _clean_attrs(child)
        _prune_unsafe_elements(child)
        keep.append(child)
    parent[:] = keep


def sanitize_svg(raw_markup: str, *, strict: bool = False) -> str:
    """Slices XML prolog/DOCTYPE and validates or sanitizes an `<svg>` tree."""
    fragment = extract_svg_fragment(raw_markup)
    try:
        root = ET.fromstring(fragment)
    except ET.ParseError as exc:
        raise FormalGateError(f"Malformed SVG XML: {exc}") from exc
    root_ns, root_tag = _split_ns_tag(root.tag)
    if root_tag != "svg" or root_ns not in (None, SVG_XMLNS):
        raise FormalGateError(f"Root <svg> namespace rejected: {root.tag!r}.")
    violations = _audit_element_tree(root)
    if strict and violations:
        raise FormalGateError("Unsafe SVG rejected: " +
                              "; ".join(violations[:4]),
                              details={"violations": list(violations)})
    if not strict and violations:
        _clean_attrs(root)
        _prune_unsafe_elements(root)
    for el in root.iter():
        if not el.tag.startswith("{"):
            el.tag = f"{{{SVG_XMLNS}}}{el.tag}"
    return ET.tostring(root, encoding="unicode")


def render_chart_html(svg_markup: str,
                      *,
                      title: str = "State Graph",
                      subtitle: str = "",
                      badge: str = "",
                      badge_kind: str = "neutral",
                      strict_svg: bool = True) -> str:
    """Builds a self-contained zero-JS HTML5 page wrapping an inline `<svg>`."""
    kind = badge_kind if badge_kind in _VALID_BADGE_KINDS else "neutral"
    clean_svg = sanitize_svg(svg_markup, strict=strict_svg)
    esc_title = escape_xml_text(title or "State Graph")
    sub = (f'<p class="subtitle">{escape_xml_text(subtitle)}</p>'
           if subtitle else "")
    bdg = (f'<span class="badge badge-{kind}">{escape_xml_text(badge)}</span>'
           if badge else "")
    csp = f'content="{HTML_CSP_META}"'
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width,initial-scale=1">'
        f'\n  <meta http-equiv="Content-Security-Policy" {csp}>\n'
        f"  <title>{esc_title}</title>\n"
        f"  <style>{_HTML_CSS}</style>\n"
        '</head>\n<body>\n  <main class="card">\n    <header>\n'
        f"      <div><h1>{esc_title}</h1>{sub}</div>\n      {bdg}\n"
        f'    </header>\n    <div class="canvas">{clean_svg}</div>\n'
        "  </main>\n</body>\n</html>\n")
