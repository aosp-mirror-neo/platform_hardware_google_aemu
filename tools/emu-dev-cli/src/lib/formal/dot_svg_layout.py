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
"""Pure zero-I/O layered `<svg>` synthesizer for parsed Graphviz DOT graphs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Final

from lib.formal.dot_svg_types import (DotGraph, DotNode, LayoutBox, SVG_XMLNS,
                                      SvgLayoutOptions, VALID_RANKDIRS,
                                      assign_layered_ranks, escape_xml_text,
                                      visual_text_width, wrap_label_lines)

__PURE_ZERO_IO__: Final[bool] = True

# Layout spacing defaults in pixels matching Boxflow/Graphviz SVG aesthetics.
_HEADER_BASE_HEIGHT: Final[float] = 34.0
_INIT_GUTTER_PX: Final[float] = 28.0
_INIT_BADGE_HEIGHT: Final[float] = 14.0
_LEGEND_HEIGHT: Final[float] = 34.0
_MIN_CANVAS_WIDTH: Final[float] = 400.0
_MIN_NODE_WIDTH: Final[float] = 96.0
_MIN_NODE_HEIGHT: Final[float] = 40.0
_ATTR_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[\s,;]+")

__all__ = ("render_dot_graph_to_svg",)


@dataclass(frozen=True)
class _NodePalette:
    """Safe hard-coded `(fill, stroke, text)` colors for rendered nodes."""

    fill: str
    stroke: str
    text: str


@dataclass(frozen=True)
class _EdgeStyle:
    """Safe visual styling descriptor for rendered SVG transition curves."""

    stroke: str
    dash_and_marker: str
    label_color: str


_SEMANTIC_PALETTES: Final[tuple[tuple[_NodePalette, frozenset[str]], ...]] = (
    (_NodePalette("#fef2f2", "#dc2626",
                  "#991b1b"), frozenset("red crimson error breaks".split())),
    (_NodePalette("#fff7ed", "#ea580c",
                  "#9a3412"), frozenset("orange amber warn maybreak".split())),
    (_NodePalette("#eff6ff", "#1a73e8",
                  "#0b57d0"), frozenset("blue bugpath".split())),
    (_NodePalette("#faf5ff", "#9333ea",
                  "#6b21a8"), frozenset("purple violet repeats".split())),
    (_NodePalette("#f0fdf4", "#16a34a",
                  "#166534"), frozenset("green pass verified".split())))
_INIT_PALETTE: Final[_NodePalette] = _NodePalette("#eff6ff", "#2563eb",
                                                  "#1e3a8a")
_DEFAULT_PALETTE: Final[_NodePalette] = _NodePalette("#ffffff", "#475569",
                                                     "#0f172a")


def _arrow_marker(marker_id: str, color: str, size: int = 7) -> str:
    orient = "auto" if marker_id == "arrow-init" else "auto-start-reverse"
    return (f'<marker id="{marker_id}" viewBox="0 0 10 10" refX="9" refY="5" '
            f'markerWidth="{size}" markerHeight="{size}" orient="{orient}">'
            f'<path d="M 0 1 L 10 5 L 0 9 z" fill="{color}"/></marker>')


def _semantic_palette(node: DotNode, is_initial: bool) -> _NodePalette:
    for key in ("class", "fillcolor", "color"):
        raw = node.attributes.get(key, "").lower()
        if not raw:
            continue
        tokens = set(_ATTR_SPLIT_RE.split(raw))
        for palette, names in _SEMANTIC_PALETTES:
            if tokens & names:
                return palette
    return _INIT_PALETTE if is_initial else _DEFAULT_PALETTE


def _place_boxes(graph: DotGraph, ranks: Mapping[str, int],
                 layers: Sequence[Sequence[str]],
                 sizes: Mapping[str, tuple[float, float,
                                           tuple[str,
                                                 ...]]], opts: SvgLayoutOptions,
                 rankdir: str) -> tuple[dict[str, LayoutBox], float, float]:
    is_horiz = rankdir in ("LR", "RL")
    is_rev = rankdir in ("BT", "RL")
    ordered = list(reversed(layers) if is_rev else layers)
    header_h = _HEADER_BASE_HEIGHT + opts.margin
    gap = opts.sibling_gap
    gutter = _INIT_GUTTER_PX if graph.initial_ids else 0.0
    boxes: dict[str, LayoutBox] = {}
    axis = 1 if is_horiz else 0
    spans = [
        sum(sizes[nid][axis]
            for nid in layer) + gap * max(0,
                                          len(layer) - 1)
        for layer in ordered
    ]
    max_span = max(spans, default=160.0)
    cursor = ((opts.margin if is_horiz else header_h) +
              (0.0 if is_rev else gutter))
    for layer, layer_span in zip(ordered, spans):
        cross = (header_h
                 if is_horiz else opts.margin) + (max_span - layer_span) / 2.0
        layer_thick = max(sizes[nid][1 - axis] for nid in layer)
        for nid in layer:
            box_w, box_h, lines = sizes[nid]
            bx = cursor + (layer_thick - box_w) / 2.0 if is_horiz else cross
            by = cross if is_horiz else cursor + (layer_thick - box_h) / 2.0
            boxes[nid] = LayoutBox(bx, by, box_w, box_h, lines, ranks[nid])
            cross += (box_h if is_horiz else box_w) + gap
        cursor += layer_thick + opts.layer_gap
    end_coord = (cursor - opts.layer_gap + opts.margin +
                 (gutter if is_rev else 0.0))
    if is_horiz:
        return boxes, end_coord, header_h + max_span + opts.margin
    return boxes, max_span + opts.margin * 2, end_coord


def _emit_edge_curve(parts: list[str], path_d: str, style: _EdgeStyle,
                     label: str, label_pt: tuple[float, float], label_font: int,
                     extents: list[float]) -> None:
    parts.append(f'<path d="{path_d}" fill="none" stroke="{style.stroke}" '
                 f'stroke-width="1.5"{style.dash_and_marker}/>')
    if not label:
        return
    lx, ly = label_pt
    pill_w = max(24.0, visual_text_width(label) * label_font * 0.58 + 10.0)
    pill_h = label_font + 6.0
    extents[0] = min(extents[0], lx - pill_w / 2.0)
    extents[1] = min(extents[1], ly - pill_h / 2.0)
    extents[2] = max(extents[2], lx + pill_w / 2.0)
    extents[3] = max(extents[3], ly + pill_h / 2.0)
    parts.append(
        f'<rect x="{lx - pill_w / 2:.1f}" y="{ly - pill_h / 2:.1f}" '
        f'width="{pill_w:.1f}" height="{pill_h:.1f}" rx="4" fill="#f8fafc" '
        'fill-opacity="0.92" stroke="#cbd5e1" stroke-width="0.75"/>'
        f'<text x="{lx:.1f}" y="{ly + label_font * 0.32:.1f}" '
        'text-anchor="middle" font-family="ui-monospace,monospace" '
        f'font-size="{label_font - 1}" fill="{style.label_color}">'
        f"{escape_xml_text(label)}</text>")


def _cubic(sx: float, sy: float, c1x: float, c1y: float, c2x: float, c2y: float,
           ex: float, ey: float) -> str:
    return (f"M {sx:.1f} {sy:.1f} C {c1x:.1f} {c1y:.1f} "
            f"{c2x:.1f} {c2y:.1f} {ex:.1f} {ey:.1f}")


def _render_edges(graph: DotGraph, boxes: Mapping[str, LayoutBox], rankdir: str,
                  font_size: int) -> tuple[list[str], list[float]]:
    is_horiz = rankdir in ("LR", "RL")
    is_rev = rankdir in ("BT", "RL")
    pair_slots: dict[tuple[str, str], int] = {}
    loop_slots: dict[str, int] = {}
    back_slot = 0
    label_font = max(9, font_size - 1)
    extents = [
        0.0, 0.0,
        max((b.x + b.width for b in boxes.values()), default=0.0),
        max((b.y + b.height for b in boxes.values()), default=0.0)
    ]
    fwd_mk = ' marker-end="url(#arrow-fwd)"' if graph.directed else ""
    back_mk = (' stroke-dasharray="5,3" marker-end="url(#arrow-back)"'
               if graph.directed else ' stroke-dasharray="5,3"')
    fwd_style = _EdgeStyle("#334155", fwd_mk, "#0f172a")
    loop_style = _EdgeStyle("#64748b", fwd_mk, "#334155")
    same_style = _EdgeStyle("#475569", fwd_mk, "#334155")
    back_style = _EdgeStyle("#7c3aed", back_mk, "#5b21b6")
    out: list[str] = []
    for edge in graph.edges:
        src_b = boxes.get(edge.source)
        dst_b = boxes.get(edge.target)
        if src_b is None or dst_b is None:
            continue
        label = edge.label.replace("\r\n", "\n").replace("\n", " / ").strip()
        if edge.source == edge.target:
            slot = loop_slots.get(edge.source, 0)
            loop_slots[edge.source] = slot + 1
            spread = 28.0 + slot * 22.0
            sx = src_b.x + src_b.width
            sy = src_b.cy - 8.0
            ey = src_b.cy + 8.0
            path_d = _cubic(sx, sy, sx + spread, sy - 22, sx + spread, ey + 22,
                            sx, ey)
            extents[2] = max(extents[2], sx + spread + 8.0)
            _emit_edge_curve(out, path_d, loop_style, label,
                             (sx + spread + 16.0, src_b.cy), label_font,
                             extents)
            continue
        # Undirected key separates opposing/parallel transitions symmetrically.
        pair_key = (min(edge.source, edge.target), max(edge.source,
                                                       edge.target))
        slot = pair_slots.get(pair_key, 0)
        pair_slots[pair_key] = slot + 1
        bow = slot * 20.0 * (1 if slot % 2 == 0 else -1)
        if dst_b.rank < src_b.rank:
            back_slot += 1
            offset = 30.0 + back_slot * 18.0
            if not is_horiz:
                sx = src_b.x + src_b.width
                ex = dst_b.x + dst_b.width
                rail_x = max(sx, ex) + offset
                path_d = _cubic(sx, src_b.cy, rail_x, src_b.cy, rail_x,
                                dst_b.cy, ex, dst_b.cy)
                lbl_pt = (rail_x, (src_b.cy + dst_b.cy) / 2.0)
                extents[2] = max(extents[2], rail_x + 12.0)
            else:
                sy = src_b.y + src_b.height
                ey = dst_b.y + dst_b.height
                rail_y = max(sy, ey) + offset
                path_d = _cubic(src_b.cx, sy, src_b.cx, rail_y, dst_b.cx,
                                rail_y, dst_b.cx, ey)
                lbl_pt = ((src_b.cx + dst_b.cx) / 2.0, rail_y)
                extents[3] = max(extents[3], rail_y + 12.0)
            _emit_edge_curve(out, path_d, back_style, label, lbl_pt, label_font,
                             extents)
        elif dst_b.rank == src_b.rank:
            arch = 24.0 + slot * 18.0
            if not is_horiz:
                mid_x = (src_b.cx + dst_b.cx) / 2.0
                ctrl_y = src_b.y - arch
                path_d = (f"M {src_b.cx:.1f} {src_b.y:.1f} "
                          f"Q {mid_x:.1f} {ctrl_y:.1f} "
                          f"{dst_b.cx:.1f} {dst_b.y:.1f}")
                extents[1] = min(extents[1], ctrl_y)
                lbl_pt = (mid_x, src_b.y - arch * 0.65)
            else:
                ctrl_x = src_b.x - arch
                mid_y = (src_b.cy + dst_b.cy) / 2.0
                path_d = (f"M {src_b.x:.1f} {src_b.cy:.1f} "
                          f"Q {ctrl_x:.1f} {mid_y:.1f} "
                          f"{dst_b.x:.1f} {dst_b.cy:.1f}")
                extents[0] = min(extents[0], ctrl_x)
                lbl_pt = (src_b.x - arch * 0.65, mid_y)
            _emit_edge_curve(out, path_d, same_style, label, lbl_pt, label_font,
                             extents)
        elif not is_horiz:
            sy = src_b.y if is_rev else src_b.y + src_b.height
            ey = dst_b.y + dst_b.height if is_rev else dst_b.y
            sx = src_b.cx + bow * 0.25
            ex = dst_b.cx + bow * 0.25
            mid_y = (sy + ey) / 2.0
            path_d = _cubic(sx, sy, sx + bow, mid_y, ex + bow, mid_y, ex, ey)
            lbl_pt = ((sx + ex) / 2.0 + bow * 0.75, mid_y)
            _emit_edge_curve(out, path_d, fwd_style, label, lbl_pt, label_font,
                             extents)
        else:
            sx = src_b.x if is_rev else src_b.x + src_b.width
            ex = dst_b.x + dst_b.width if is_rev else dst_b.x
            sy = src_b.cy + bow * 0.25
            ey = dst_b.cy + bow * 0.25
            mid_x = (sx + ex) / 2.0
            path_d = _cubic(sx, sy, mid_x, sy + bow, mid_x, ey + bow, ex, ey)
            lbl_pt = (mid_x, (sy + ey) / 2.0 + bow * 0.75)
            _emit_edge_curve(out, path_d, fwd_style, label, lbl_pt, label_font,
                             extents)
    return out, extents


def _render_node(node: DotNode, box: LayoutBox, is_initial: bool,
                 opts: SvgLayoutOptions, rankdir: str) -> str:
    pal = _semantic_palette(node, is_initial)
    stroke_w = "2.2" if is_initial else "1.4"
    esc_id = escape_xml_text(node.node_id)
    parts = [f'<g class="node" data-node-id="{esc_id}">']
    if is_initial:
        arrow_map = {
            "TB": (box.cx, box.y - 22.0, box.cx, box.y - 2.0),
            "BT": (box.cx, box.y + box.height + 22.0, box.cx,
                   box.y + box.height + 2.0),
            "LR": (box.x - 22.0, box.cy, box.x - 2.0, box.cy),
            "RL": (box.x + box.width + 22.0, box.cy, box.x + box.width + 2.0,
                   box.cy)
        }
        dx, dy, tx, ty = arrow_map[rankdir]
        parts.append(
            f'<circle cx="{dx:.1f}" cy="{dy:.1f}" r="4.5" fill="#2563eb"/>'
            f'<line x1="{dx:.1f}" y1="{dy:.1f}" x2="{tx:.1f}" y2="{ty:.1f}" '
            'stroke="#2563eb" stroke-width="1.6" '
            'marker-end="url(#arrow-init)"/>')
    parts.append(
        f'<rect x="{box.x:.1f}" y="{box.y:.1f}" width="{box.width:.1f}" '
        f'height="{box.height:.1f}" rx="8" ry="8" fill="{pal.fill}" '
        f'stroke="{pal.stroke}" stroke-width="{stroke_w}"/>')
    if is_initial:
        parts.append(
            f'<rect x="{box.x + 8:.1f}" y="{box.y + 5:.1f}" width="32" '
            'height="13" rx="3" fill="#2563eb"/>'
            f'<text x="{box.x + 24:.1f}" y="{box.y + 14.5:.1f}" '
            'text-anchor="middle" font-family="system-ui,sans-serif" '
            'font-size="8.5" font-weight="700" fill="#ffffff">INIT</text>')
    line_h = opts.font_size + 5.0
    extra = _INIT_BADGE_HEIGHT if is_initial else 0.0
    base_y = box.y + opts.node_padding_y + extra + opts.font_size * 0.85
    for idx, text_line in enumerate(box.lines):
        parts.append(
            f'<text x="{box.cx:.1f}" y="{base_y + idx * line_h:.1f}" '
            'text-anchor="middle" font-family="ui-monospace,monospace" '
            f'font-size="{opts.font_size}" fill="{pal.text}">'
            f"{escape_xml_text(text_line)}</text>")
    return "".join(parts) + "</g>"


def _render_legend(left_x: float, top_y: float, width: float,
                   summary: str) -> str:
    txt = 'font-family="system-ui,sans-serif" font-size="11"'
    rx = left_x + width
    return (
        f'<g class="legend"><line x1="{left_x + 16:.1f}" y1="{top_y:.1f}" '
        f'x2="{rx - 16:.1f}" y2="{top_y:.1f}" stroke="#e2e8f0" '
        'stroke-width="1"/>'
        f'<rect x="{left_x + 20:.1f}" y="{top_y + 9:.1f}" width="12" '
        'height="12" rx="3" fill="#eff6ff" stroke="#2563eb" '
        'stroke-width="1.6"/>'
        f'<text x="{left_x + 38:.1f}" y="{top_y + 19:.1f}" {txt} '
        'fill="#334155">Initial</text>'
        f'<rect x="{left_x + 86:.1f}" y="{top_y + 9:.1f}" width="12" '
        'height="12" rx="3" fill="#ffffff" stroke="#475569" '
        'stroke-width="1.3"/>'
        f'<text x="{left_x + 104:.1f}" y="{top_y + 19:.1f}" {txt} '
        'fill="#334155">State</text>'
        f'<line x1="{left_x + 146:.1f}" y1="{top_y + 15:.1f}" '
        f'x2="{left_x + 170:.1f}" y2="{top_y + 15:.1f}" stroke="#7c3aed" '
        'stroke-width="1.6" stroke-dasharray="4,2"/>'
        f'<text x="{left_x + 176:.1f}" y="{top_y + 19:.1f}" {txt} '
        'fill="#5b21b6">Back-edge</text>'
        f'<text x="{rx - 20:.1f}" y="{top_y + 19:.1f}" text-anchor="end" '
        'font-family="ui-monospace,monospace" font-size="10.5" fill="#64748b">'
        f"{summary}</text></g>")


def render_dot_graph_to_svg(graph: DotGraph,
                            *,
                            options: SvgLayoutOptions | None = None) -> str:
    """Synthesizes a standalone zero-JS layered `<svg>` from a `DotGraph`."""
    opts = options or SvgLayoutOptions()
    raw_dir = (opts.rankdir or graph.rankdir or "TB").upper()
    rankdir = raw_dir if raw_dir in VALID_RANKDIRS else "TB"
    title = opts.title if opts.title is not None else (graph.name or
                                                       "State Graph")
    esc_title = escape_xml_text(title)
    if not graph.nodes:
        return (
            f'<svg xmlns="{SVG_XMLNS}" width="360" height="120" '
            f'viewBox="0 0 360 120" role="img" aria-label="{esc_title}">'
            f"<title>{esc_title}</title>"
            '<rect width="360" height="120" rx="8" fill="#f8fafc" '
            'stroke="#cbd5e1"/>'
            '<text x="180" y="54" text-anchor="middle" font-family="system-ui,'
            'sans-serif" font-size="14" font-weight="600" fill="#334155">'
            f"{esc_title}</text>"
            '<text x="180" y="78" text-anchor="middle" '
            'font-family="ui-monospace,monospace" font-size="12" '
            'fill="#64748b">Empty state graph (0 states)</text></svg>')
    ranks, layers = assign_layered_ranks(graph)
    char_w = opts.font_size * 0.62
    line_h = opts.font_size + 5.0
    sizes: dict[str, tuple[float, float, tuple[str, ...]]] = {}
    for node in graph.nodes:
        is_init = node.node_id in graph.initial_ids
        wrapped = wrap_label_lines(node.label, opts.max_label_chars)
        bw = max(
            _MIN_NODE_WIDTH,
            max(visual_text_width(line) for line in wrapped) * char_w +
            opts.node_padding_x * 2)
        bh = max(
            _MIN_NODE_HEIGHT,
            len(wrapped) * line_h + opts.node_padding_y * 2 +
            (_INIT_BADGE_HEIGHT if is_init else 0.0))
        sizes[node.node_id] = (bw, bh, wrapped)
    boxes, cw_tot, ch_tot = _place_boxes(graph, ranks, layers, sizes, opts,
                                         rankdir)
    edge_svg, extents = _render_edges(graph, boxes, rankdir, opts.font_size)
    origin_x = min(0.0, extents[0] - 8.0)
    origin_y = min(0.0, extents[1] - 8.0)
    right_x = max(origin_x + _MIN_CANVAS_WIDTH, cw_tot,
                  extents[2] + opts.margin)
    bottom_y = max(ch_tot, extents[3] + opts.margin)
    canvas_w = right_x - origin_x
    canvas_h = bottom_y - origin_y + (_LEGEND_HEIGHT
                                      if opts.include_legend else 0.0)
    defs = ("<defs>" + _arrow_marker("arrow-fwd", "#334155") +
            _arrow_marker("arrow-back", "#7c3aed") +
            _arrow_marker("arrow-init", "#2563eb", 6) + "</defs>")
    nodes_svg = [
        _render_node(n, boxes[n.node_id], n.node_id in graph.initial_ids, opts,
                     rankdir) for n in graph.nodes
    ]
    summary = escape_xml_text(
        f"{len(graph.nodes)} states · {len(graph.edges)} edges · {rankdir}")
    legend = (_render_legend(origin_x, bottom_y + 2.0, canvas_w, summary)
              if opts.include_legend else "")
    vb = f"{origin_x:.0f} {origin_y:.0f} {canvas_w:.0f} {canvas_h:.0f}"
    bg = (f'<rect x="{origin_x:.0f}" y="{origin_y:.0f}" '
          f'width="{canvas_w:.0f}" height="{canvas_h:.0f}" fill="#f8fafc"/>')
    hdr = (f'<text x="{origin_x + 20:.0f}" y="{origin_y + 24:.0f}" '
           'font-family="system-ui,sans-serif" font-size="14" font-weight="700"'
           f' fill="#0f172a">{esc_title}</text>')
    svg_open = (f'<svg xmlns="{SVG_XMLNS}" width="{canvas_w:.0f}" '
                f'height="{canvas_h:.0f}" viewBox="{vb}" role="img" '
                f'aria-label="{esc_title}">')
    out = [
        svg_open, f"<title>{esc_title}</title>", defs, bg, hdr,
        '<g class="edges">', *edge_svg, "</g>", '<g class="nodes">', *nodes_svg,
        "</g>", legend, "</svg>"
    ]
    return "\n".join(part for part in out if part)
