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
"""Unit tests for `lib.formal.dot_svg_codec` DOT parser and Mermaid emitter."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

from core import architecture_policies as ap
from core.architecture_validators import (
    validate_layer_imports,
    validate_pure_zero_io_module,
)
from core.errors import FormalGateError
from lib.formal import dot_svg_codec as codec

_TLC_DOT_SAMPLE = r'''
// Leading TLC state dump comment
/* Multi-line block
   comment */
# preprocessor hint line
strict digraph "DiskGraph" {
  nodesep = 0.35;
  rankdir = TB;
  graph [fontname="monospace"];
  node [shape=box];
  edge [fontsize=10];
  -9223372036854775808 [label="/\\ state = \"idle\"\n/\\ x <= 3\l/\\ f = [k |-> 1]", style = filled]
  42 [label="/\\ state = \"run\"\r\\/ tag = \"café_中文_🚀\"\t1", color="blue"];
  -1 [label=<<b>Fail</b><BR ALIGN="LEFT"/>y &lt;= 0 &amp; err>, class="breaks"];
  -9223372036854775808 -> 42 [label="Start [x < 3]"];
  42 -> -1 [label="Abort"];
  42 -> -9223372036854775808 [label="Reset"];
  42 -> 42 [label="Stutter"];
  {rank = same; -9223372036854775808; -1;}
};
'''


class CodecPolicyContractTest(unittest.TestCase):
    """Verifies zero-I/O, acyclic Layer3FormalPolicy, and `__all__` exports."""

    def test_pure_zero_io_and_layer3_policy_compliance(self) -> None:
        self.assertTrue(codec.__PURE_ZERO_IO__)
        formal_dir = Path(codec.__file__).parent
        src = (formal_dir / "dot_svg_codec.py").read_text(encoding="utf-8")
        self.assertEqual(
            validate_pure_zero_io_module(src,
                                         "src/lib/formal/dot_svg_codec.py"),
            [],
        )
        for name in codec.__all__:
            self.assertTrue(hasattr(codec, name), name)

        # Verify every formal SVG module passes `layer3_formal` directly.
        reports = {}
        names = (
            "dot_svg_types.py",
            "dot_svg_sanitize.py",
            "dot_svg_layout.py",
            "dot_svg_codec.py",
            "svg_render.py",
        )
        for fname in names:
            rel = f"src/lib/formal/{fname}"
            text = (formal_dir / fname).read_text(encoding="utf-8")
            reports[rel] = ap.analyze_python_source(text, rel_path=rel)
        layer3 = [
            p for p in ap.LAYER_IMPORT_POLICIES
            if p.policy_id == "layer3_formal"
        ]
        layer2 = [
            p for p in ap.LAYER_IMPORT_POLICIES if p.policy_id == "layer2_lib"
        ]
        # Exclude min_matched_files requirement on the unpopulated layer2 slice.
        policies = [
            ap.LayerImportPolicy(
                policy_id=layer2[0].policy_id,
                path_prefixes=layer2[0].path_prefixes,
                excluded_prefixes=layer2[0].excluded_prefixes,
                allow_empty_until_present=True,
            ),
            layer3[0],
        ]
        errs = validate_layer_imports(reports, policies,
                                      sys.stdlib_module_names)
        self.assertEqual(errs, [])


class DotEscapeAndParserTest(unittest.TestCase):
    """Covers `decode_dot_escapes`, DOT lexing, TLC IDs, and parser errors."""

    def test_decode_dot_escapes_single_pass(self) -> None:
        self.assertEqual(codec.decode_dot_escapes(r'a\"b\\c'), 'a"b\\c')
        self.assertEqual(codec.decode_dot_escapes(r'a\nb\lc\rd\te'),
                         "a\nb\nc\nd\te")
        self.assertEqual(codec.decode_dot_escapes(r"\\n"), r"\n")
        self.assertEqual(
            codec.decode_dot_escapes(r"/\\ x = 1\n\\/ y = 2"),
            "/\\ x = 1\n\\/ y = 2",
        )
        self.assertEqual(codec.decode_dot_escapes(r"\/ \q"), r"\/ \q")
        self.assertEqual(codec.decode_dot_escapes("tail\\"), "tail\\")
        self.assertEqual(codec.decode_dot_escapes("ab\\\ncd"), "abcd")
        self.assertEqual(codec.decode_dot_escapes("ab\\\r\ncd"), "abcd")

    def test_parse_tlc_dot_negative_64bit_ids_and_html_br_attrs(self) -> None:
        graph = codec.parse_dot("\ufeff# bom header comment\n" +
                                _TLC_DOT_SAMPLE)
        self.assertEqual(graph.name, "DiskGraph")
        self.assertTrue(graph.strict)
        self.assertTrue(graph.directed)
        self.assertEqual(graph.rankdir, "TB")
        self.assertEqual(graph.node_count, 3)
        self.assertEqual(graph.edge_count, 4)
        self.assertEqual(graph.initial_ids, frozenset({"-9223372036854775808"}))
        nmap = graph.node_map()
        init = nmap["-9223372036854775808"]
        self.assertTrue(init.is_initial)
        self.assertIn('/\\ state = "idle"', init.label)
        self.assertIn("f = [k |-> 1]", init.label)
        self.assertIn('"café_中文_🚀"\t1', nmap["42"].label)
        self.assertEqual(nmap["-1"].label, "Fail\ny <= 0 & err")
        self.assertEqual(graph.rank_groups, (("-9223372036854775808", "-1"),))
        self.assertEqual(graph.attributes["nodesep"], "0.35")
        self.assertEqual(graph.attributes["fontname"], "monospace")

    def test_parse_concat_ports_subgraphs_and_style_overwrite(self) -> None:
        dot = '''
        graph 无向 {
          rankdir = LR
          "a" + "b" [style="filled, rounded", flag; label="L1" + "\\nL2"]
          état:n:ne -- β:s -- γ [label="hop"]
          subgraph cluster_x { p; q [style = filled] } -- { r; s } [color="red"]
          a2 -- subgraph s2 { z }
          q [style=solid]
          p [label="updated_p"]
          subgraph cluster_attr { graph [rankdir=RL]; k }
        }
        '''
        g = codec.parse_dot(dot)
        self.assertFalse(g.directed)
        self.assertFalse(g.strict)
        self.assertEqual(g.name, "无向")
        # Subgraph `graph [rankdir=RL]` must NOT leak into root `rankdir`.
        self.assertEqual(g.rankdir, "LR")
        nmap = g.node_map()
        self.assertEqual(nmap["ab"].label, "L1\nL2")
        self.assertTrue(nmap["ab"].is_initial)
        self.assertEqual(nmap["ab"].attributes["flag"], "true")
        self.assertEqual(nmap["p"].label, "updated_p")
        # Redeclaring `q` with `style=solid` clears `is_initial`.
        self.assertFalse(nmap["q"].is_initial)
        self.assertNotIn("q", g.initial_ids)
        edges = [(e.source, e.target) for e in g.edges]
        self.assertIn(("état", "β"), edges)
        self.assertIn(("β", "γ"), edges)
        self.assertIn(("p", "r"), edges)
        self.assertIn(("q", "s"), edges)
        self.assertIn(("a2", "z"), edges)

    def test_rank_same_captures_edges_and_nested_subgraph_nodes(self) -> None:
        dot = """
        digraph G {
          { rank = same; a -> b; { c; } subgraph sub { d; } }
        }
        """
        g = codec.parse_dot(dot)
        self.assertEqual(g.rank_groups, (("a", "b", "c", "d"),))
        g_empty = codec.parse_dot("digraph { { rank = same; } }")
        self.assertEqual(g_empty.rank_groups, ())
        g_neg = codec.parse_dot('digraph { -5->-10 [label="e"] }')
        self.assertEqual([(e.source, e.target) for e in g_neg.edges],
                         [("-5", "-10")])
        g_eof = codec.parse_dot("digraph G {} // trailing eof")
        self.assertEqual(g_eof.name, "G")
        svg = codec.render_dot_to_svg("digraph S { a -> b }")
        self.assertIn("<svg ", svg)

    def test_parse_dot_errors_and_nesting_depth_limit(self) -> None:
        bad_inputs = [
            "",
            "   \n  ",
            "// only a comment",
            "# only preprocessor",
            "digraph G { /* unterminated",
            'digraph G { a [label="unterminated] }',
            'digraph G { a [label="trail\\',
            "digraph G { a [label=<<b>unterminated] }",
            "digraph G { @ }",
            "notagraph G {}",
            "digraph G",
            "digraph G { a -> b",
            'digraph G { a [label="x" }',
            'digraph G { a [label="x"',
            "digraph G { [a=1] }",
            "digraph G { a: }",
            "digraph G { a = }",
            "digraph G { a -> }",
            "digraph G {} extra",
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError):
                    codec.parse_dot(bad)
        with self.assertRaises(FormalGateError):
            codec.parse_dot(123)  # type: ignore[arg-type]

        depth = codec.MAX_SUBGRAPH_DEPTH + 2
        deep_dot = "digraph D " + ("{" * depth) + "a" + ("}" * depth)
        with self.assertRaises(FormalGateError):
            codec.parse_dot(deep_dot)


class MermaidEmitterTest(unittest.TestCase):
    """Covers safe Mermaid `stateDiagram-v2` emission & `%%` neutralization."""

    def test_escape_mermaid_neutralizes_comments_quotes_and_literal_nl(
            self) -> None:
        raw = '/\\ x = "ok"\r\n[a: b] (c)\x07'
        escaped = codec.escape_mermaid_label(raw, multiline=True)
        self.assertEqual(escaped, r"/\ x = 'ok'\n[a: b] (c)")
        for bad_ent in ("#34;", "#91;", "#93;", "#58;", "#40;", "#41;"):
            self.assertNotIn(bad_ent, escaped)
        # Pre-existing literal `\n` is kept distinct from real newline break.
        self.assertEqual(
            codec.escape_mermaid_label("/\\next\nline2", multiline=True),
            r"/\ next\nline2",
        )
        # `%%` comment / directive tokens are neutralized across arbitrary runs.
        self.assertNotIn(
            "%%", codec.escape_mermaid_label("a %%{init}%%% b", multiline=True))
        self.assertNotIn("%%",
                         codec.escape_mermaid_label("a %% b", multiline=False))
        self.assertEqual(codec.escape_mermaid_label("trail\\", multiline=True),
                         "trail\\ ")
        self.assertEqual(
            codec.escape_mermaid_label("line1\n\n line2 ", multiline=False),
            "line1 / line2",
        )

    def test_dot_to_mermaid_initial_ids_and_blank_label_fallback(self) -> None:
        mmd = codec.dot_to_mermaid(_TLC_DOT_SAMPLE)
        self.assertIn('title: "DiskGraph"', mmd)
        self.assertIn("stateDiagram-v2", mmd)
        self.assertIn("[*] --> S0", mmd)
        self.assertNotIn("-9223372036854775808", mmd)
        self.assertIn("S0 --> S1: Start [x < 3]", mmd)

        lr_mmd = codec.dot_to_mermaid(
            'digraph "A\\B" { rankdir=LR; 1 -> 2; }',
            title='Bad\n"Title"\\ %%dir',
        )
        self.assertIn("direction LR", lr_mmd)
        self.assertNotIn("%%", lr_mmd)
        self.assertIn("S0 --> S1\n", lr_mmd)

        self.assertTrue(
            codec.dot_to_mermaid("digraph { a -> b }",
                                 title="").startswith("stateDiagram-v2\n"))
        self.assertTrue(
            codec.dot_to_mermaid("digraph { a -> b }",
                                 title="  \n ").startswith("stateDiagram-v2\n"))

        # `initial_ids`-only node + blank label fallback + orphan edge skip.
        graph = codec.DotGraph(
            nodes=(
                codec.DotNode("n0", ""),
                codec.DotNode("   ", "   "),
            ),
            edges=(codec.DotEdge("n0", "missing", "drop"),),
            initial_ids=frozenset({"n0"}),
        )
        out = codec.emit_mermaid_state_diagram(graph)
        self.assertIn("[*] --> S0", out)
        self.assertIn('state "n0" as S0', out)
        self.assertIn('state " " as S1', out)
        self.assertNotIn("drop", out)


if __name__ == "__main__":
    unittest.main()
