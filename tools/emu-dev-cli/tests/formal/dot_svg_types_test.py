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
"""Unit tests for `lib.formal.dot_svg_types` leaf models and ranking."""

from __future__ import annotations

import dataclasses
from pathlib import Path
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from lib.formal import dot_svg_types as types


class DotSvgTypesTest(unittest.TestCase):
    """Covers zero-I/O marker, immutability, XML escaping, and ranking."""

    def test_pure_zero_io_contract_and_all_exports(self) -> None:
        self.assertTrue(types.__PURE_ZERO_IO__)
        src = Path(types.__file__).read_text(encoding="utf-8")
        self.assertEqual(
            validate_pure_zero_io_module(src,
                                         "src/lib/formal/dot_svg_types.py"),
            [],
        )
        for name in types.__all__:
            self.assertTrue(hasattr(types, name), name)

    def test_escape_xml_text_strips_controls_and_nonchars(self) -> None:
        raw = ("/\\ \\/ a <= b |-> \"q\" 's' & <tag>"
               "\x00\x07\x0b\x0c\x1f\x7f\ufffe\uffff café 🚀")
        self.assertEqual(
            types.escape_xml_text(raw),
            "/\\ \\/ a &lt;= b |-&gt; &quot;q&quot; &#39;s&#39; &amp; "
            "&lt;tag&gt; café 🚀",
        )

    def test_visual_text_width_and_wrap_label_lines(self) -> None:
        self.assertAlmostEqual(types.visual_text_width("abc"), 3.0)
        self.assertGreater(types.visual_text_width("中文"), 3.0)
        self.assertEqual(types.wrap_label_lines("a\r\nb\rc", 10),
                         ("a", "b", "c"))
        self.assertEqual(types.wrap_label_lines("one two three four", 10),
                         ("one two", "three four"))
        self.assertEqual(types.wrap_label_lines("abcdefghijkl", 5),
                         ("abcde", "fghij", "kl"))
        self.assertEqual(types.wrap_label_lines("", 8), ("",))

    def test_models_are_deep_frozen(self) -> None:
        raw_attrs = {"color": "red"}
        node = types.DotNode("-1", "lbl", is_initial=True, attributes=raw_attrs)
        raw_attrs["color"] = "mutated"
        self.assertEqual(node.attributes["color"], "red")
        with self.assertRaises(TypeError):
            node.attributes["x"] = "y"  # type: ignore[index]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            node.label = "nope"  # type: ignore[misc]

        edge = types.DotEdge("-1", "2", "go", attributes={"w": "1"})
        with self.assertRaises(TypeError):
            edge.attributes["w"] = "2"  # type: ignore[index]

        graph = types.DotGraph(
            name="G",
            rankdir="invalid",
            nodes=[node],  # type: ignore[arg-type]
            edges=[edge],  # type: ignore[arg-type]
            initial_ids=frozenset({"extra"}),
            attributes={"k": "v"},
            rank_groups=[["-1", "2"]],  # type: ignore[arg-type]
        )
        self.assertEqual(graph.rankdir, "TB")
        self.assertEqual(graph.node_count, 1)
        self.assertEqual(graph.edge_count, 1)
        self.assertEqual(graph.initial_ids, frozenset({"-1", "extra"}))
        self.assertIsInstance(graph.nodes, tuple)
        self.assertIsInstance(graph.edges, tuple)
        self.assertEqual(graph.rank_groups, (("-1", "2"),))
        nmap = graph.node_map()
        self.assertIs(nmap["-1"], node)
        with self.assertRaises(TypeError):
            nmap["z"] = node  # type: ignore[index]

    def test_layout_options_and_box_centers(self) -> None:
        box = types.LayoutBox(10.0, 20.0, 30.0, 40.0, ("a",), 1)
        self.assertEqual((box.cx, box.cy), (25.0, 40.0))
        for bad in (
            {
                "node_padding_x": 2
            },
            {
                "node_padding_y": 3
            },
            {
                "layer_gap": 4
            },
            {
                "sibling_gap": 2
            },
            {
                "margin": 2
            },
            {
                "font_size": 4
            },
            {
                "max_label_chars": 4
            },
        ):
            with self.assertRaises(ValueError):
                types.SvgLayoutOptions(**bad)

    def test_assign_layered_ranks_initial_roots_cycles_and_rank_groups(
            self) -> None:
        nodes = tuple(types.DotNode(k, k) for k in ("a", "b", "c", "d", "e"))
        edges = (
            types.DotEdge("a", "b"),
            types.DotEdge("b", "c"),
            types.DotEdge("d", "e"),
            types.DotEdge("e", "d"),
            types.DotEdge("a", "a"),
        )
        graph = types.DotGraph(
            nodes=nodes,
            edges=edges,
            initial_ids=frozenset({"a"}),
            rank_groups=(("b", "c"), ("a", "missing")),
        )
        ranks, layers = types.assign_layered_ranks(graph)
        self.assertEqual(ranks["b"], ranks["c"])
        self.assertEqual(ranks["a"], 0)
        self.assertIn("d", ranks)
        self.assertIn("e", ranks)
        flat = [nid for layer in layers for nid in layer]
        self.assertEqual(set(flat), {"a", "b", "c", "d", "e"})

        # Graph without initial_ids seeds from zero-in-degree roots.
        dag = types.DotGraph(
            nodes=(types.DotNode("x", "x"), types.DotNode("y", "y")),
            edges=(types.DotEdge("x", "y"),),
        )
        dag_ranks, _ = types.assign_layered_ranks(dag)
        self.assertEqual(dag_ranks, {"x": 0, "y": 1})

    def test_wrap_label_lines_and_layout_option_bounds_messages(self) -> None:
        with self.assertRaisesRegex(ValueError, r"max_chars must be >= 1.*0"):
            types.wrap_label_lines("abc", 0)
        with self.assertRaisesRegex(ValueError, r"node_padding_x=2"):
            types.SvgLayoutOptions(node_padding_x=2)
        with self.assertRaisesRegex(ValueError,
                                    r"layer_gap >= 16.*layer_gap=10"):
            types.SvgLayoutOptions(layer_gap=10)
        with self.assertRaisesRegex(ValueError,
                                    r"font_size and max_label_chars must be >= 8.*font_size=4"):
            types.SvgLayoutOptions(font_size=4)


if __name__ == "__main__":
    unittest.main()
