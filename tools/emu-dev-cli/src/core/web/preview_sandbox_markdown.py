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
"""Zero-JS Markdown-to-HTML serializer with fail-closed link/image handling."""

from __future__ import annotations

from collections.abc import Callable
import re

from core.web.preview_sandbox_spec import (
    WhatwgSandboxSpec,
    ascii_lower,
    ascii_trim,
    classify_link_url,
    escape_html_text,
    normalize_html_input,
)

ImageResolver = Callable[[str], tuple[str | None, str]]

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`~]*)[ \t]*$")
_LANG_RE = re.compile(r"^[A-Za-z0-9_+-]+$")
# Require whitespace before optional closing ATX hashes (`## C#` stays `C#`).
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?)(?:[ \t]+#+)?)?[ \t]*$")
_HR_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_QUOTE_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_UL_RE = re.compile(r"^ {0,3}[-*+][ \t]+(.*)$")
_OL_RE = re.compile(r"^ {0,3}\d+[.)][ \t]+(.*)$")
_TABLE_SEP_RE = re.compile(r"^[ \t]*\|?(?:[ \t]*:?-{3,}:?[ \t]*\|)+"
                           r"[ \t]*(?::?-{3,}:?[ \t]*\|?)?[ \t]*$")
_MD_ESCAPE_CHARS: frozenset[str] = frozenset("\\`*_{}[]()#+-.!~|<>")


def _slugify_heading(text: str, seen: dict[str, int]) -> str:
    """Computes a deterministic ASCII heading anchor id (deduped)."""
    lowered = ascii_lower(text)
    tokens: list[str] = []
    in_dash = False
    for ch in lowered:
        if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            tokens.append(ch)
            in_dash = False
        elif tokens and not in_dash:
            tokens.append("-")
            in_dash = True
    base = "".join(tokens).strip("-")
    if not base:
        return ""
    count = seen.get(base, 0)
    seen[base] = count + 1
    return base if count == 0 else f"{base}-{count}"


def _split_table_row(line: str) -> list[str]:
    """Splits a Markdown pipe table row into trimmed cells."""
    stripped = ascii_trim(line)
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [ascii_trim(cell) for cell in stripped.split("|")]


def _precompute_bracket_pairs(
    text: str,) -> tuple[dict[int, int], dict[int, int]]:
    """Computes matching `[`/`]` and `(`/`)` index maps in one O(n) pass."""
    bracket_map: dict[int, int] = {}
    paren_map: dict[int, int] = {}
    bracket_stack: list[int] = []
    paren_stack: list[int] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            bracket_stack.append(i)
        elif ch == "]" and bracket_stack:
            bracket_map[bracket_stack.pop()] = i
        elif ch == "(":
            paren_stack.append(i)
        elif ch == ")" and paren_stack:
            paren_map[paren_stack.pop()] = i
        i += 1
    return bracket_map, paren_map


def _extract_dest(text: str, open_idx: int, close_idx: int) -> str:
    """Extracts a Markdown URL destination from `text[open_idx+1:close_idx]`."""
    inner = ascii_trim(text[open_idx + 1:close_idx])
    if inner.startswith("<") and ">" in inner:
        return ascii_trim(inner[1:inner.index(">")])
    if not inner:
        return ""
    for pos, ch in enumerate(inner):
        if ch in (" ", "\t", "\n", "\f", "\r"):
            return inner[:pos]
    return inner


def _format_inline_span(
    text: str,
    start: int,
    end: int,
    spec: WhatwgSandboxSpec,
    image_resolver: ImageResolver | None,
    bracket_map: dict[int, int],
    paren_map: dict[int, int],
) -> str:
    """Linear-time inline formatter reusing precomputed bracket/paren maps."""
    out: list[str] = []
    i = start
    while i < end:
        ch = text[i]
        if ch == "\\" and i + 1 < end and text[i + 1] in _MD_ESCAPE_CHARS:
            out.append(escape_html_text(text[i + 1]))
            i += 2
        elif ch == "`":
            close = text.find("`", i + 1, end)
            if close != -1:
                out.append(
                    f"<code>{escape_html_text(text[i + 1:close])}</code>")
                i = close + 1
            else:
                out.append("`")
                i += 1
        elif ch == "!" and i + 1 < end and text[i + 1] == "[":
            close_br = bracket_map.get(i + 1, -1)
            open_p = close_br + 1
            close_p = (paren_map.get(open_p, -1) if close_br != -1 and
                       open_p < end and text[open_p] == "(" else -1)
            if close_p != -1 and close_p < end:
                alt = text[i + 2:close_br]
                src_ref = _extract_dest(text, open_p, close_p)
                uri: str | None = None
                reason = "uninlined"
                if image_resolver is not None and src_ref:
                    uri, reason = image_resolver(src_ref)
                if uri is not None and spec.safe_data_image_uri_re.match(uri):
                    out.append(f'<img class="aemu-md-img" '
                               f'src="{escape_html_text(uri)}" '
                               f'alt="{escape_html_text(alt)}">')
                else:
                    badge_reason = ("invalid_data_uri"
                                    if uri is not None else reason)
                    label = alt or src_ref or "image"
                    out.append(
                        f'<span class="aemu-md-img-badge" '
                        f'data-reason="{escape_html_text(badge_reason)}">'
                        f"[image: {escape_html_text(label)}]</span>")
                i = close_p + 1
            else:
                out.append("!")
                i += 1
        elif ch == "[":
            close_br = bracket_map.get(i, -1)
            open_p = close_br + 1
            close_p = (paren_map.get(open_p, -1) if close_br != -1 and
                       open_p < end and text[open_p] == "(" else -1)
            if close_p != -1 and close_p < end:
                label = text[i + 1:close_br]
                href = _extract_dest(text, open_p, close_p)
                kind = classify_link_url(href, spec)
                esc_label = escape_html_text(label)
                esc_href = escape_html_text(href)
                if kind == "fragment":
                    out.append(f'<a href="{esc_href}">{esc_label}</a>')
                elif kind == "external":
                    out.append(
                        f'<a href="{esc_href}" '
                        f'target="{spec.external_link_target}" '
                        f'rel="{spec.external_link_rel}">{esc_label}</a>')
                else:
                    out.append(f'<span class="aemu-md-blocked-link">'
                               f"{esc_label} ({esc_href})</span>")
                i = close_p + 1
            else:
                out.append("[")
                i += 1
        elif ch == "*" and i + 1 < end and text[i + 1] == "*":
            close = text.find("**", i + 2, end)
            if close != -1 and close > i + 2:
                inner = _format_inline_span(text, i + 2, close, spec,
                                            image_resolver, bracket_map,
                                            paren_map)
                out.append(f"<strong>{inner}</strong>")
                i = close + 2
            else:
                out.append("*")
                i += 1
        elif ch == "~" and i + 1 < end and text[i + 1] == "~":
            close = text.find("~~", i + 2, end)
            if close != -1 and close > i + 2:
                inner = _format_inline_span(text, i + 2, close, spec,
                                            image_resolver, bracket_map,
                                            paren_map)
                out.append(f"<del>{inner}</del>")
                i = close + 2
            else:
                out.append("~")
                i += 1
        elif ch == "*":
            close = text.find("*", i + 1, end)
            if close != -1 and close > i + 1:
                inner = _format_inline_span(text, i + 1, close, spec,
                                            image_resolver, bracket_map,
                                            paren_map)
                out.append(f"<em>{inner}</em>")
                i = close + 1
            else:
                out.append("*")
                i += 1
        else:
            out.append(escape_html_text(ch))
            i += 1
    return "".join(out)


def format_markdown_inline(
    text: str,
    spec: WhatwgSandboxSpec,
    image_resolver: ImageResolver | None = None,
) -> str:
    """Formats inline Markdown in O(n) time, HTML-escaping plain text first."""
    bracket_map, paren_map = _precompute_bracket_pairs(text)
    return _format_inline_span(text, 0, len(text), spec, image_resolver,
                               bracket_map, paren_map)


def _is_block_starter(lines: list[str], idx: int) -> bool:
    """Returns True when `lines[idx]` starts a new non-paragraph block."""
    line = lines[idx]
    if not ascii_trim(line):
        return True
    if (_FENCE_RE.match(line) or _HEADING_RE.match(line) or
            _HR_RE.match(line) or _QUOTE_RE.match(line) or _UL_RE.match(line) or
            _OL_RE.match(line)):
        return True
    return ("|" in line and idx + 1 < len(lines) and
            bool(_TABLE_SEP_RE.match(lines[idx + 1])))


def _render_list_block(
    lines: list[str],
    start: int,
    pattern: re.Pattern[str],
    tag: str,
    spec: WhatwgSandboxSpec,
    image_resolver: ImageResolver | None,
) -> tuple[str, int]:
    """Consumes contiguous `<ul>`/`<ol>` items matching `pattern`."""
    items: list[str] = []
    i = start
    n = len(lines)
    while i < n:
        match = pattern.match(lines[i])
        if not match:
            break
        body = format_markdown_inline(match.group(1), spec, image_resolver)
        items.append(f"<li>{body}</li>")
        i += 1
    return f"<{tag}>{''.join(items)}</{tag}>", i


def render_markdown_body_html(
    raw_markdown: str,
    spec: WhatwgSandboxSpec,
    image_resolver: ImageResolver | None = None,
) -> str:
    """Renders Markdown into safe HTML fragments (zero raw HTML passthrough)."""
    lines = normalize_html_input(raw_markdown).split("\n")
    out: list[str] = []
    slug_counts: dict[str, int] = {}
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if not ascii_trim(line):
            i += 1
            continue

        fence_m = _FENCE_RE.match(line)
        if fence_m:
            marker, lang = fence_m.group(1), fence_m.group(2)
            fence_ch = marker[0]
            fence_len = len(marker)
            body_lines: list[str] = []
            i += 1
            while i < n:
                cand = ascii_trim(lines[i])
                if len(cand) >= fence_len and set(cand) == {fence_ch}:
                    i += 1
                    break
                body_lines.append(lines[i])
                i += 1
            cls = f' class="language-{lang}"' if _LANG_RE.match(lang) else ""
            code_html = escape_html_text("\n".join(body_lines))
            out.append(f"<pre><code{cls}>{code_html}</code></pre>")
            continue

        heading_m = _HEADING_RE.match(line)
        if heading_m:
            lvl = len(heading_m.group(1))
            raw_txt = ascii_trim(heading_m.group(2) or "")
            slug = _slugify_heading(raw_txt, slug_counts)
            id_attr = f' id="{slug}"' if slug else ""
            rendered = format_markdown_inline(raw_txt, spec, image_resolver)
            out.append(f"<h{lvl}{id_attr}>{rendered}</h{lvl}>")
            i += 1
            continue

        if _HR_RE.match(line):
            out.append("<hr>")
            i += 1
            continue

        if _QUOTE_RE.match(line):
            q_lines: list[str] = []
            while i < n:
                qm = _QUOTE_RE.match(lines[i])
                if not qm:
                    break
                q_lines.append(
                    format_markdown_inline(qm.group(1), spec, image_resolver))
                i += 1
            joined = "<br>".join(q_lines)
            out.append(f"<blockquote><p>{joined}</p></blockquote>")
            continue

        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and ascii_trim(lines[i]) and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            ths = "".join(
                f"<th>{format_markdown_inline(h, spec, image_resolver)}</th>"
                for h in headers)
            trs = "".join(
                "<tr>" +
                "".join(f"<td>{format_markdown_inline(c, spec, image_resolver)}"
                        "</td>" for c in row) + "</tr>" for row in rows)
            out.append(f"<table><thead><tr>{ths}</tr></thead>"
                       f"<tbody>{trs}</tbody></table>")
            continue

        if _UL_RE.match(line):
            block, i = _render_list_block(lines, i, _UL_RE, "ul", spec,
                                          image_resolver)
            out.append(block)
            continue

        if _OL_RE.match(line):
            block, i = _render_list_block(lines, i, _OL_RE, "ol", spec,
                                          image_resolver)
            out.append(block)
            continue

        para_lines: list[str] = [
            format_markdown_inline(line, spec, image_resolver)
        ]
        i += 1
        while i < n and not _is_block_starter(lines, i):
            para_lines.append(
                format_markdown_inline(lines[i], spec, image_resolver))
            i += 1
        out.append(f"<p>{'<br>'.join(para_lines)}</p>")

    return "".join(out)


__all__ = [
    "ImageResolver",
    "format_markdown_inline",
    "render_markdown_body_html",
]
