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
"""Pure zero-I/O Graphviz DOT codec, Mermaid emitter, and SVG facade."""

from __future__ import annotations

from collections.abc import Mapping
import html
import re
from typing import Final

from core.errors import FormalGateError
from lib.formal.dot_svg_layout import render_dot_graph_to_svg
from lib.formal.dot_svg_sanitize import (
    ALLOWED_SVG_TAGS,
    FORBIDDEN_SVG_TAGS,
    HTML_CSP_META,
    audit_svg_safety,
    extract_svg_fragment,
    render_chart_html,
    sanitize_svg,
)
from lib.formal.dot_svg_types import (
    DotEdge,
    DotGraph,
    DotNode,
    SVG_XMLNS,
    SvgLayoutOptions,
    VALID_RANKDIRS,
    XLINK_XMLNS,
    XML_CTRL_RE,
    escape_xml_text,
)

__PURE_ZERO_IO__: Final[bool] = True

MAX_SUBGRAPH_DEPTH: Final[int] = 64

_ID_KINDS: Final[frozenset[str]] = frozenset(("ID", "STR", "HTML"))
_STYLE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[\s,]+")
_HTML_BR_RE: Final[re.Pattern[str]] = re.compile(r"<br\b[^>]*>", re.IGNORECASE)
_HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
_NUM_RE: Final[re.Pattern[str]] = re.compile(r"-?(?:\d+(?:\.\d*)?|\.\d+)")
_TITLE_WS_RE: Final[re.Pattern[str]] = re.compile(r"[\r\n\t]+")

__all__ = (
    "ALLOWED_SVG_TAGS",
    "DotEdge",
    "DotGraph",
    "DotNode",
    "FORBIDDEN_SVG_TAGS",
    "HTML_CSP_META",
    "MAX_SUBGRAPH_DEPTH",
    "SVG_XMLNS",
    "SvgLayoutOptions",
    "VALID_RANKDIRS",
    "XLINK_XMLNS",
    "XML_CTRL_RE",
    "audit_svg_safety",
    "decode_dot_escapes",
    "dot_to_mermaid",
    "emit_mermaid_state_diagram",
    "escape_mermaid_label",
    "escape_xml_text",
    "extract_svg_fragment",
    "parse_dot",
    "render_chart_html",
    "render_dot_graph_to_svg",
    "render_dot_to_svg",
    "sanitize_svg",
)


def _is_filled_style(attrs: Mapping[str, str]) -> bool:
    raw = attrs.get("style", "")
    return "filled" in {t.lower() for t in _STYLE_SPLIT_RE.split(raw) if t}


def decode_dot_escapes(text: str) -> str:
    """Single-pass decoder for Graphviz DOT double-quoted escape sequences."""
    out: list[str] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch != "\\" or idx + 1 >= length:
            out.append(ch)
            idx += 1
            continue
        nxt = text[idx + 1]
        if nxt == "\r" and idx + 2 < length and text[idx + 2] == "\n":
            idx += 3
        elif nxt == "\n":
            idx += 2
        elif nxt in ('"', "\\"):
            out.append(nxt)
            idx += 2
        elif nxt in ("n", "l", "r"):
            out.append("\n")
            idx += 2
        elif nxt == "t":
            out.append("\t")
            idx += 2
        else:
            out.append("\\" + nxt)
            idx += 2
    return "".join(out)


def _decode_html_label(raw: str) -> str:
    with_breaks = _HTML_BR_RE.sub("\n", raw)
    return html.unescape(_HTML_TAG_RE.sub("", with_breaks)).strip()


def _tokenize_dot(source: str) -> list[tuple[str, str]]:
    """Lexes DOT source text into `(kind, value)` tokens with zero I/O."""
    tokens: list[tuple[str, str]] = []
    start_idx = 1 if source.startswith("\ufeff") else 0
    idx = start_idx
    length = len(source)
    while idx < length:
        ch = source[idx]
        if ch.isspace():
            idx += 1
        elif source.startswith(
                "//", idx) or (ch == "#" and
                               (idx == start_idx or source[idx - 1] == "\n")):
            nl = source.find("\n", idx + 1)
            idx = length if nl < 0 else nl + 1
        elif source.startswith("/*", idx):
            end = source.find("*/", idx + 2)
            if end < 0:
                raise FormalGateError("Unterminated /* comment in DOT input.")
            idx = end + 2
        elif source.startswith("->", idx) or source.startswith("--", idx):
            tokens.append(("EDGE", source[idx:idx + 2]))
            idx += 2
        elif ch in "{}[];,:=+":
            tokens.append(("PUNCT", ch))
            idx += 1
        elif ch == '"':
            j = idx + 1
            while j < length and source[j] != '"':
                j += 2 if source[j] == "\\" else 1
            if j >= length or source[j] != '"':
                raise FormalGateError(
                    "Unterminated quoted string in DOT input.")
            tokens.append(("STR", decode_dot_escapes(source[idx + 1:j])))
            idx = j + 1
        elif ch == "<":
            depth = 1
            j = idx + 1
            while j < length and depth > 0:
                if source[j] == "<":
                    depth += 1
                elif source[j] == ">":
                    depth -= 1
                j += 1
            if depth != 0:
                raise FormalGateError(
                    "Unterminated HTML-like <...> label in DOT input.")
            tokens.append(("HTML", _decode_html_label(source[idx + 1:j - 1])))
            idx = j
        elif (num_m := _NUM_RE.match(source, idx)) is not None:
            tokens.append(("ID", num_m.group(0)))
            idx = num_m.end()
        elif ch == "_" or ch.isalpha() or ord(ch) >= 0x80:
            j = idx + 1
            while j < length and (source[j] == "_" or source[j].isalnum() or
                                  ord(source[j]) >= 0x80):
                j += 1
            tokens.append(("ID", source[idx:j]))
            idx = j
        else:
            raise FormalGateError(
                f"Unexpected character {ch!r} at offset {idx} in DOT input.")
    return tokens


class _DotParser:
    """Recursive-descent DOT graph parser supporting TLC `-dump dot` quirks."""

    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self._toks = tokens
        self._pos = 0
        self.nodes: dict[str, dict[str, str]] = {}
        self.node_order: list[str] = []
        self.initial_flags: dict[str, bool] = {}
        self.edges: list[tuple[str, str, dict[str, str]]] = []
        self.graph_attrs: dict[str, str] = {}
        self.rank_groups: list[tuple[str, ...]] = []

    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        idx = self._pos + offset
        return self._toks[idx] if idx < len(self._toks) else None

    def next_tok(self) -> tuple[str, str]:
        tok = self._toks[self._pos]
        self._pos += 1
        return tok

    def read_value(self) -> str:
        tok = self.peek()
        if tok is None or tok[0] not in _ID_KINDS:
            raise FormalGateError("Expected DOT identifier or string value.")
        kind, val = self.next_tok()
        if kind != "STR":
            return val
        parts = [val]
        while (self.peek() == ("PUNCT", "+") and (self.peek(1) or
                                                  ("", ""))[0] == "STR"):
            self.next_tok()
            parts.append(self.next_tok()[1])
        return "".join(parts)

    def _skip_port(self) -> None:
        for _ in range(2):
            if self.peek() != ("PUNCT", ":"):
                return
            self.next_tok()
            if (self.peek() or ("", ""))[0] not in _ID_KINDS:
                raise FormalGateError("Expected port name after ':' in DOT.")
            self.next_tok()

    def _read_subgraph(self, depth: int) -> list[str]:
        self.next_tok()
        if (self.peek() or ("", ""))[0] in _ID_KINDS:
            self.read_value()
        return self.parse_block(is_subgraph=True, depth=depth)

    def _read_attr_lists(self) -> dict[str, str]:
        attrs: dict[str, str] = {}
        while self.peek() == ("PUNCT", "["):
            self.next_tok()
            while (tok := self.peek()) != ("PUNCT", "]"):
                if tok is None:
                    raise FormalGateError("Unterminated '[' in DOT attrs.")
                if tok in (("PUNCT", ","), ("PUNCT", ";")):
                    self.next_tok()
                else:
                    key = self.read_value().lower()
                    if self.peek() == ("PUNCT", "="):
                        self.next_tok()
                        attrs[key] = self.read_value()
                    else:
                        attrs[key] = "true"
            self.next_tok()
        return attrs

    def _record_node(self, nid: str, attrs: Mapping[str, str] | None) -> None:
        if nid not in self.nodes:
            self.nodes[nid] = {}
            self.initial_flags[nid] = False
            self.node_order.append(nid)
        if attrs:
            self.nodes[nid].update(attrs)
            self.initial_flags[nid] = _is_filled_style(self.nodes[nid])

    def parse_block(self,
                    is_subgraph: bool = False,
                    depth: int = 0) -> list[str]:
        if depth > MAX_SUBGRAPH_DEPTH:
            raise FormalGateError(
                f"DOT subgraph nesting exceeds max depth {MAX_SUBGRAPH_DEPTH}.")
        if self.peek() != ("PUNCT", "{"):
            raise FormalGateError("Expected '{' opening DOT graph block.")
        self.next_tok()
        local_nodes: list[str] = []
        local_attrs: dict[str, str] = {}
        while (tok := self.peek()) is not None:
            if tok == ("PUNCT", "}"):
                self.next_tok()
                if is_subgraph and local_attrs.get("rank",
                                                   "").lower() == "same":
                    dedup = tuple(dict.fromkeys(local_nodes))
                    if dedup:
                        self.rank_groups.append(dedup)
                return local_nodes
            if tok == ("PUNCT", ";"):
                self.next_tok()
            elif (tok[0] == "ID" and
                  tok[1].lower() in ("graph", "node", "edge") and
                  self.peek(1) == ("PUNCT", "[")):
                kw = self.next_tok()[1].lower()
                vals = self._read_attr_lists()
                if kw == "graph":
                    target_attrs = (local_attrs
                                    if is_subgraph else self.graph_attrs)
                    target_attrs.update(vals)
            elif tok[0] == "ID" and tok[1].lower() == "subgraph":
                sub_nodes = self._read_subgraph(depth + 1)
                local_nodes.extend(sub_nodes)
                local_nodes.extend(self._maybe_edge_chain(sub_nodes, depth + 1))
            elif tok == ("PUNCT", "{"):
                sub_nodes = self.parse_block(is_subgraph=True, depth=depth + 1)
                local_nodes.extend(sub_nodes)
                local_nodes.extend(self._maybe_edge_chain(sub_nodes, depth + 1))
            elif tok[0] not in _ID_KINDS:
                raise FormalGateError(f"Unexpected DOT token {tok[1]!r}.")
            else:
                first = self.read_value()
                if self.peek() == ("PUNCT", "="):
                    self.next_tok()
                    tgt = local_attrs if is_subgraph else self.graph_attrs
                    tgt[first.lower()] = self.read_value()
                else:
                    self._skip_port()
                    local_nodes.append(first)
                    if (self.peek() or ("", ""))[0] == "EDGE":
                        local_nodes.extend(
                            self._maybe_edge_chain([first], depth))
                    else:
                        self._record_node(first, self._read_attr_lists())
        raise FormalGateError("Unterminated '{' block in DOT input.")

    def _maybe_edge_chain(self, first_group: list[str],
                          depth: int) -> list[str]:
        if (self.peek() or ("", ""))[0] != "EDGE":
            return []
        chain: list[list[str]] = [first_group]
        added: list[str] = []
        while (self.peek() or ("", ""))[0] == "EDGE":
            self.next_tok()
            tok = self.peek()
            if tok == ("PUNCT", "{"):
                grp = self.parse_block(is_subgraph=True, depth=depth + 1)
            elif tok and tok[0] == "ID" and tok[1].lower() == "subgraph":
                grp = self._read_subgraph(depth + 1)
            else:
                target = self.read_value()
                self._skip_port()
                grp = [target]
            chain.append(grp)
            added.extend(grp)
        attrs = self._read_attr_lists()
        for src_g, dst_g in zip(chain, chain[1:]):
            for src in src_g:
                self._record_node(src, None)
                for dst in dst_g:
                    self._record_node(dst, None)
                    self.edges.append((src, dst, dict(attrs)))
        return added


def parse_dot(dot_source: str) -> DotGraph:
    """Parses a Graphviz DOT graph string into a deep-frozen `DotGraph`."""
    if not isinstance(dot_source, str) or not dot_source.strip():
        raise FormalGateError("DOT source cannot be empty.")
    tokens = _tokenize_dot(dot_source)
    if not tokens:
        raise FormalGateError("DOT source contains no graph tokens.")
    parser = _DotParser(tokens)
    strict = False
    first = parser.peek()
    if first is not None and first[0] == "ID" and first[1].lower() == "strict":
        strict = True
        parser.next_tok()
    kind_tok = parser.peek()
    if (kind_tok is None or kind_tok[0] != "ID" or
            kind_tok[1].lower() not in ("digraph", "graph")):
        raise FormalGateError(
            "Expected 'digraph' or 'graph' header in DOT input.")
    directed = parser.next_tok()[1].lower() == "digraph"
    name = (parser.read_value() if (parser.peek() or
                                    ("", ""))[0] in _ID_KINDS else "")
    parser.parse_block(is_subgraph=False)
    while parser.peek() == ("PUNCT", ";"):
        parser.next_tok()
    extra = parser.peek()
    if extra is not None:
        raise FormalGateError(
            f"Unexpected trailing token {extra[1]!r} after DOT graph.")
    nodes = tuple(
        DotNode(nid, parser.nodes[nid].get("label", nid),
                parser.initial_flags[nid], parser.nodes[nid])
        for nid in parser.node_order)
    edges = tuple(
        DotEdge(src, dst, edge_attrs.get("label", ""), edge_attrs)
        for src, dst, edge_attrs in parser.edges)
    return DotGraph(
        name=name,
        directed=directed,
        strict=strict,
        rankdir=parser.graph_attrs.get("rankdir", "TB"),
        nodes=nodes,
        edges=edges,
        attributes=parser.graph_attrs,
        rank_groups=tuple(parser.rank_groups),
    )


def _neutralize_mermaid_comments(text: str) -> str:
    """Breaks any `%%` sequences so Mermaid never parses labels as comments."""
    while "%%" in text:
        text = text.replace("%%", "% %")
    return text


def escape_mermaid_label(text: str, *, multiline: bool = True) -> str:
    """Escapes labels for Mermaid `stateDiagram-v2` using `'` over `#34;`."""
    cleaned = XML_CTRL_RE.sub("", text).replace("\r\n",
                                                "\n").replace("\r", "\n")
    cleaned = _neutralize_mermaid_comments(cleaned.replace('"', "'"))
    if multiline:
        # Boxflow splits literal `\n` substrings into `<tspan>` breaks; insert
        # a space inside pre-existing literal `\n` tokens (e.g. TLA+ `/\next`)
        # before encoding true line breaks as `\n`.
        safe = cleaned.replace("\\n", "\\ n").replace("\n", "\\n")
        return safe + " " if safe.endswith("\\") else safe
    return " / ".join(ln.strip() for ln in cleaned.split("\n") if ln.strip())


def emit_mermaid_state_diagram(
    graph: DotGraph,
    *,
    title: str | None = None,
) -> str:
    """Emits a safe Mermaid `stateDiagram-v2` compatible with Boxflow CLI."""
    lines: list[str] = []
    heading = title if title is not None else graph.name
    if heading:
        raw_h = _neutralize_mermaid_comments(XML_CTRL_RE.sub("", heading))
        safe_h = (_TITLE_WS_RE.sub(" ",
                                   raw_h).replace("\\",
                                                  "\\\\").replace('"',
                                                                  "'").strip())
        if safe_h:
            lines.extend(("---", f'title: "{safe_h}"', "---"))
    lines.append("stateDiagram-v2")
    if graph.rankdir in ("LR", "RL", "BT"):
        lines.append(f"    direction {graph.rankdir}")
    alias = {node.node_id: f"S{idx}" for idx, node in enumerate(graph.nodes)}
    for node in graph.nodes:
        if node.node_id in graph.initial_ids:
            lines.append(f"    [*] --> {alias[node.node_id]}")
    for node in graph.nodes:
        lbl = escape_mermaid_label(node.label, multiline=True)
        if not lbl.strip():
            fallback = escape_mermaid_label(node.node_id, multiline=True)
            lbl = fallback if fallback.strip() else " "
        lines.append(f'    state "{lbl}" as {alias[node.node_id]}')
    for edge in graph.edges:
        src = alias.get(edge.source)
        dst = alias.get(edge.target)
        if src is None or dst is None:
            continue
        lbl = escape_mermaid_label(edge.label, multiline=False)
        row = f"    {src} --> {dst}: {lbl}" if lbl else f"    {src} --> {dst}"
        lines.append(row)
    return "\n".join(lines) + "\n"


def dot_to_mermaid(dot_source: str, *, title: str | None = None) -> str:
    """Parses DOT source and returns safe Mermaid `stateDiagram-v2` text."""
    return emit_mermaid_state_diagram(parse_dot(dot_source), title=title)


def render_dot_to_svg(
    dot_source: str,
    *,
    options: SvgLayoutOptions | None = None,
) -> str:
    """Parses DOT source and synthesizes a pure-Python zero-JS `<svg>`."""
    return render_dot_graph_to_svg(parse_dot(dot_source), options=options)
