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
"""Unit tests for `lib.formal.dot_svg_layout` layered SVG synthesizer."""

from __future__ import annotations

from pathlib import Path
import unittest
from xml.etree import ElementTree as ET

from core.architecture_validators import validate_pure_zero_io_module
from lib.formal import dot_svg_codec as codec
from lib.formal import dot_svg_layout as layout
from lib.formal.dot_svg_sanitize import audit_svg_safety
from lib.formal.dot_svg_types import DotEdge, DotGraph, DotNode, SVG_XMLNS, SvgLayoutOptions


def _node_rect_by_id(root: ET.Element, node_id: str) -> ET.Element:
    for elem in root.iter(f"{{{SVG_XMLNS}}}g"):
        if elem.attrib.get("data-node-id") == node_id:
            for child in elem:
                if child.tag.endswith("rect") and child.attrib.get("rx") == "8":
                    return child
    raise AssertionError(f"Missing node rect for {node_id!r}")


class DotSvgLayoutTest(unittest.TestCase):
    """Covers pure-Python layered layout coordinates, styling, and edges."""

    def test_pure_zero_io_contract_and_all_exports(self) -> None:
        self.assertTrue(layout.__PURE_ZERO_IO__)
        src = Path(layout.__file__).read_text(encoding="utf-8")
        self.assertEqual(
            validate_pure_zero_io_module(src,
                                         "src/lib/formal/dot_svg_layout.py"),
            [],
        )
        self.assertEqual(layout.__all__, ("render_dot_graph_to_svg",))

    def test_empty_graph_synthesizes_safe_placeholder(self) -> None:
        svg = layout.render_dot_graph_to_svg(DotGraph(name="Empty"))
        self.assertIn("Empty state graph (0 states)", svg)
        self.assertEqual(audit_svg_safety(svg), ())
        root = ET.fromstring(svg)
        self.assertEqual(root.attrib["aria-label"], "Empty")

    def test_semantic_palette_hex_colors_and_rank_same_alignment(self) -> None:
        dot = r'''
        digraph "Palette" {
          init [label="Start", style=filled]
          err [label="Err", color="red"]
          warn [label="Warn", fillcolor="amber"]
          rep [label="Rep", class="purple"]
          ok [label="Ok", class="verified"]
          bug [label="Bug", color="blue"]
          plain [label="Plain"]
          init -> err -> ok
          init -> warn -> bug
          init -> rep -> plain
          {rank = same; err; warn; rep;}
        }
        '''
        graph = codec.parse_dot(dot)
        svg = layout.render_dot_graph_to_svg(graph)
        self.assertEqual(audit_svg_safety(svg), ())
        root = ET.fromstring(svg)
        expected = {
            "init": ("#eff6ff", "#2563eb"),
            "err": ("#fef2f2", "#dc2626"),
            "warn": ("#fff7ed", "#ea580c"),
            "rep": ("#faf5ff", "#9333ea"),
            "ok": ("#f0fdf4", "#16a34a"),
            "bug": ("#eff6ff", "#1a73e8"),
            "plain": ("#ffffff", "#475569"),
        }
        for nid, (fill, stroke) in expected.items():
            rect = _node_rect_by_id(root, nid)
            self.assertEqual(rect.attrib["fill"], fill, nid)
            self.assertEqual(rect.attrib["stroke"], stroke, nid)

        # Nodes in `rank = same` must share the same vertical layer coordinate.
        err_y = float(_node_rect_by_id(root, "err").attrib["y"])
        warn_y = float(_node_rect_by_id(root, "warn").attrib["y"])
        rep_y = float(_node_rect_by_id(root, "rep").attrib["y"])
        self.assertAlmostEqual(err_y, warn_y, places=1)
        self.assertAlmostEqual(warn_y, rep_y, places=1)

    def test_all_rankdirs_loops_cycles_and_opposing_edges(self) -> None:
        dot = r'''
        digraph "Data: States" {
          "data:0" [label="init long label wrapping /\\ x <= 1", style=filled]
          "url(x)" [label="break <script> 中文_🚀", color="red"]
          n2 [label="peer", fillcolor="amber"]
          "data:0" -> "url(x)" [label="e1"]
          "data:0" -> "url(x)" [label="e1_dup"]
          "data:0" -> "url(x)" [label="e1_tri"]
          "data:0" -> n2 [label="e2"]
          "url(x)" -> n2 [label="same_ab"]
          n2 -> "url(x)" [label="same_ba"]
          n2 -> "data:0" [label="back"]
          "url(x)" -> "url(x)" [label="loop1"]
          "url(x)" -> "url(x)" [label="loop2"]
          {rank = same; "url(x)"; n2;}
        }
        '''
        graph = codec.parse_dot(dot)
        for rd in ("TB", "BT", "LR", "RL", "INVALID"):
            with self.subTest(rankdir=rd):
                opts = SvgLayoutOptions(rankdir=rd,
                                        max_label_chars=18,
                                        include_legend=(rd != "BT"))
                svg = layout.render_dot_graph_to_svg(graph, options=opts)
                self.assertEqual(audit_svg_safety(svg), ())
                root = ET.fromstring(svg)
                self.assertIn("INIT", svg)
                self.assertIn("stroke-dasharray", svg)
                self.assertIn("&lt;script&gt;", svg)
                self.assertNotIn("<script>", svg)
                if rd == "BT":
                    self.assertNotIn('class="legend"', svg)
                else:
                    self.assertIn('class="legend"', svg)
                # Opposite-direction edges share an undirected key so paths
                # must NOT be identical overlapping coordinates.
                edge_paths = [
                    p.attrib["d"] for g in root.iter(f"{{{SVG_XMLNS}}}g")
                    if g.attrib.get("class") == "edges"
                    for p in g.iter(f"{{{SVG_XMLNS}}}path")
                ]
                self.assertEqual(len(edge_paths), len(set(edge_paths)))

                # All edge arches and label pills stay within viewBox bounds.
                vx, vy, vw, vh = (
                    float(tok) for tok in root.attrib["viewBox"].split())
                for elem in root.iter(f"{{{SVG_XMLNS}}}rect"):
                    rx = float(elem.attrib.get("x", "0"))
                    ry = float(elem.attrib.get("y", "0"))
                    rw = float(elem.attrib["width"])
                    rh = float(elem.attrib["height"])
                    self.assertGreaterEqual(rx, vx - 1.0)
                    self.assertGreaterEqual(ry, vy - 1.0)
                    self.assertLessEqual(rx + rw, vx + vw + 1.0)
                    self.assertLessEqual(ry + rh, vy + vh + 1.0)

    def test_initial_ids_without_node_flag_and_undirected_edges(self) -> None:
        graph = DotGraph(
            name="Undir",
            directed=False,
            nodes=(
                DotNode("u0", "start"),
                DotNode("u1", "peer"),
            ),
            edges=(
                DotEdge("u0", "u1", "link"),
                DotEdge("u1", "u0", "back_link"),
                DotEdge("u0", "ghost", "ignored"),
            ),
            initial_ids=frozenset({"u0"}),
        )
        svg = layout.render_dot_graph_to_svg(graph)
        self.assertEqual(audit_svg_safety(svg), ())
        root = ET.fromstring(svg)
        self.assertEqual(_node_rect_by_id(root, "u0").attrib["fill"], "#eff6ff")
        self.assertIn("INIT", svg)
        self.assertNotIn("arrow-fwd", svg.split("</defs>", 1)[1])
        self.assertNotIn("ignored", svg)

    def test_same_rank_lr_negative_arch_expands_viewbox_left(self) -> None:
        nodes = (DotNode("a", "A"), DotNode("b", "B"))
        edges = tuple(
            DotEdge("a", "b", f"very_long_edge_label_{i}") for i in range(4))
        graph = DotGraph(
            rankdir="LR",
            nodes=nodes,
            edges=edges,
            rank_groups=(("a", "b"),),
        )
        svg = layout.render_dot_graph_to_svg(graph)
        root = ET.fromstring(svg)
        vx, _, _, _ = (float(tok) for tok in root.attrib["viewBox"].split())
        self.assertLess(vx, 0.0)


if __name__ == "__main__":
    unittest.main()
