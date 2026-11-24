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
"""Unit tests for `lib.formal.dot_svg_sanitize` security & slicing boundary."""

from __future__ import annotations

from pathlib import Path
import re
import unittest
from xml.etree import ElementTree as ET

from core.architecture_validators import validate_pure_zero_io_module
from core.errors import FormalGateError
from lib.formal import dot_svg_sanitize as sanitize
from lib.formal.dot_svg_types import SVG_XMLNS


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


class SvgPrologSlicingTest(unittest.TestCase):
    """Covers XML prolog, DOCTYPE/DTD subset, PI, and comment slicing."""

    def test_pure_zero_io_contract_and_all_exports(self) -> None:
        self.assertTrue(sanitize.__PURE_ZERO_IO__)
        src = Path(sanitize.__file__).read_text(encoding="utf-8")
        self.assertEqual(
            validate_pure_zero_io_module(src,
                                         "src/lib/formal/dot_svg_sanitize.py"),
            [],
        )
        for name in sanitize.__all__:
            self.assertTrue(hasattr(sanitize, name), name)

    def test_extract_strips_multiline_doctype_subset_comments_and_pis(
            self) -> None:
        raw = (
            '\ufeff<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
            '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN"\n'
            ' "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd" [\n'
            "   <!-- don't let unmatched ' quote or ]> break skipping -->\n"
            "   <?app-hint [ ] > ?>\n"
            '   <!ENTITY quote ">">\n'
            "]>\n"
            "<!-- multi-line\n  comment -->\n"
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" '
            'data-note="a>b">\n'
            "  <!-- comment with fake </svg> inside -->\n"
            "  <?pi ignore </svg> inside pi?>\n"
            '  <svg width="5" height="5"><rect width="5" height="5"/></svg>\n'
            "  <title><![CDATA[ok > ]]></title>\n"
            "</svg>\n"
            "<!-- trailing comment -->\n"
            "<?trailing-pi ok?>\n")
        frag = sanitize.extract_svg_fragment(raw)
        self.assertTrue(frag.startswith("<svg "))
        self.assertTrue(frag.endswith("</svg>"))
        self.assertNotIn("DOCTYPE", frag)
        self.assertEqual(sanitize.audit_svg_safety(raw), ())

        self_close = '<svg xmlns="http://www.w3.org/2000/svg" width="4"/>'
        self.assertEqual(sanitize.extract_svg_fragment(self_close), self_close)
        nested_self = '<svg><svg width="1"/></svg>'
        self.assertEqual(sanitize.extract_svg_fragment(nested_self),
                         nested_self)

    def test_prefixed_svg_namespace_serializes_without_duplicate_xmlns(
            self) -> None:
        prefixed_root = ('<s:svg xmlns:s="http://www.w3.org/2000/svg">'
                         '<s:rect width="4" height="4"/></s:svg>')
        cleaned = sanitize.sanitize_svg(prefixed_root, strict=True)
        root = ET.fromstring(cleaned)
        self.assertEqual(root.tag, f"{{{SVG_XMLNS}}}svg")
        self.assertEqual(len(list(root)), 1)
        self.assertEqual(root[0].tag, f"{{{SVG_XMLNS}}}rect")
        self.assertEqual(cleaned.count('xmlns="'), 1)

        mixed_ns = ('<svg xmlns:s="http://www.w3.org/2000/svg">'
                    '<s:rect width="2" height="2"/></svg>')
        cleaned_mix = sanitize.sanitize_svg(mixed_ns, strict=True)
        root_mix = ET.fromstring(cleaned_mix)
        self.assertEqual(root_mix.tag, f"{{{SVG_XMLNS}}}svg")
        self.assertEqual(root_mix[0].tag, f"{{{SVG_XMLNS}}}rect")

    def test_extract_rejects_malformed_and_foreign_roots(self) -> None:
        bad_cases = [
            "",
            "   ",
            "<!-- unterminated",
            "<?xml version='1.0'",
            '<!DOCTYPE svg PUBLIC "unterminated',
            "<!DOCTYPE svg [ <!-- unterminated",
            "<!DOCTYPE svg [ <?pi unterminated",
            "<html><body/></html>",
            "<svg width='1'",
            "<svg><!-- unterminated</svg>",
            "<svg><![CDATA[unterminated</svg>",
            "<svg><?pi unterminated</svg>",
            "<svg><rect/>",
            "<svg></svg> trailing garbage",
            "<svg></svg> <!-- unterminated tail",
            "<svg></svg> <?pi unterminated tail",
            "<svg><!DOCTYPE evil></svg>",
            "<svg><!ENTITY x 'y'></svg>",
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError):
                    sanitize.extract_svg_fragment(bad)
        with self.assertRaises(FormalGateError):
            sanitize.extract_svg_fragment(None)  # type: ignore[arg-type]
        self.assertEqual(sanitize.audit_svg_safety(""), ("Empty SVG markup.",))
        self.assertTrue(sanitize.audit_svg_safety("<svg><unclosed></svg>"))
        with self.assertRaises(FormalGateError):
            sanitize.sanitize_svg("<svg><unclosed></svg>")

        # Foreign XML namespace on root or descendant must be rejected.
        foreign_root = (
            '<svg xmlns="http://www.w3.org/1999/xhtml"><rect/></svg>')
        self.assertTrue(sanitize.audit_svg_safety(foreign_root))
        with self.assertRaises(FormalGateError):
            sanitize.sanitize_svg(foreign_root, strict=False)
        foreign_child = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<x:rect xmlns:x="http://www.w3.org/1999/xhtml"/></svg>')
        with self.assertRaises(FormalGateError):
            sanitize.sanitize_svg(foreign_child, strict=True)
        stripped = ET.fromstring(
            sanitize.sanitize_svg(foreign_child, strict=False))
        self.assertEqual(list(stripped), [])


class SvgSecurityAuditAndSanitizeTest(unittest.TestCase):
    """Tests CSS scanner, allowlist/denylist, URI checks, and tail safety."""

    def test_all_forbidden_svg_tags_are_rejected_and_stripped(self) -> None:
        for tag in sorted(sanitize.FORBIDDEN_SVG_TAGS):
            payload = (f'<svg xmlns="http://www.w3.org/2000/svg">'
                       f'<g><{tag}>x</{tag}><rect id="ok"/></g></svg>')
            with self.subTest(tag=tag):
                violations = sanitize.audit_svg_safety(payload)
                self.assertTrue(violations, f"Failed to flag <{tag}>")
                with self.assertRaises(FormalGateError):
                    sanitize.sanitize_svg(payload, strict=True)
                out_tree = ET.fromstring(
                    sanitize.sanitize_svg(payload, strict=False))
                child_tags = [_local(el.tag) for el in out_tree.iter()]
                self.assertNotIn(tag, child_tags)
                self.assertIn("rect", child_tags)

        # Unlisted / unknown element tag fails closed under allowlist.
        unknown = '<svg xmlns="http://www.w3.org/2000/svg"><customtag/></svg>'
        self.assertTrue(sanitize.audit_svg_safety(unknown))
        with self.assertRaises(FormalGateError):
            sanitize.sanitize_svg(unknown, strict=True)
        self.assertEqual(
            list(ET.fromstring(sanitize.sanitize_svg(unknown, strict=False))),
            [],
        )

    def test_mixed_case_tags_attrs_and_uri_attributes(self) -> None:
        vectors = [
            '<svg xmlns="http://www.w3.org/2000/svg"><ScRiPt>1</ScRiPt></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg" ONLOAD="x()"><rect/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><rect onClick="x()"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<a xlink:href="&#106;avascript:alert(1)"><rect/></a></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<a href="java\tscript:alert(1)"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<a href="data:text/html,hi"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<a href="https://example.org/x"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<a ping="https://example.org/beacon"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect srcset="https://example.org/a.png 2x"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect data-x="vbscript:msg"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect fill="url(https://example.org/x)"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect fill="url (https://example.org/x)"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect style="behavior:url(#default#VML)"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect style="-moz-binding:url(#x)"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect style="fill:expression(1)"/></svg>',
        ]
        for vec in vectors:
            with self.subTest(vec=vec):
                with self.assertRaises(FormalGateError):
                    sanitize.sanitize_svg(vec, strict=True)
                cleaned = sanitize.sanitize_svg(vec, strict=False)
                tree = ET.fromstring(cleaned)
                for el in tree.iter():
                    self.assertIn(_local(el.tag), sanitize.ALLOWED_SVG_TAGS)
                    for attr in el.attrib:
                        self.assertFalse(_local(attr).startswith("on"))
                        self.assertNotIn("javascript:", el.attrib[attr].lower())
                        self.assertNotIn("vbscript:", el.attrib[attr].lower())

    def test_string_aware_css_scanner_blocks_smuggling_and_alt_funcs(
            self) -> None:
        css_payloads = [
            # Comment delimiters inside quoted strings MUST NOT hide `@import`.
            'a{content:"/*"} @import "evil.css"; b{content:"*/"}',
            "a{content:'/*'} b{background:url(https://example.org/a)} c{content:'*/'}",
            # Unterminated CSS comment and string literal.
            "text { fill: red; /* unclosed",
            'text { font-family: "unclosed; }',
            # Backslash escapes both outside and inside quoted strings.
            r"a{color:\72ed}",
            'a{content:"foo\\"bar"}',
            # Unclosed CSS url( at EOF and nested parens.
            "rect { fill: url(https://example.org/x",
            "rect { fill: url(https://example.org/a(1)) }",
            # Alternative CSS resource-fetching functions.
            'rect { fill: image-set("a.png" 1x); }',
            'rect { fill: -webkit-image-set("a.png" 1x); }',
            'rect { fill: image("a.png"); }',
            'rect { fill: cross-fade(a.png, b.png); }',
            'rect { fill: src("a.png"); }',
            # Classic directives/schemes with comments interleaved.
            "/* ok */ @import /* x */ 'a.css';",
            "rect { behavior: url(#x); }",
            "rect { -moz-binding: url(#x); }",
        ]
        for css in css_payloads:
            payload = (f'<svg xmlns="http://www.w3.org/2000/svg">'
                       f"<style>{css}</style><rect id=\"keep\"/></svg>")
            with self.subTest(css=css):
                self.assertTrue(sanitize.audit_svg_safety(payload))
                with self.assertRaises(FormalGateError):
                    sanitize.sanitize_svg(payload, strict=True)
                tree = ET.fromstring(
                    sanitize.sanitize_svg(payload, strict=False))
                self.assertEqual([_local(el.tag) for el in tree], ["rect"])

        # Safe benign CSS comment and local fragment reference pass strict.
        safe_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<style>/* safe comment with unmatched \' quote */ '
            'text { font-family: "Inter"; fill: #111; }</style>'
            '<a href="#node1"><path marker-end="url(#arrow-fwd)"/></a></svg>')
        cleaned = sanitize.sanitize_svg(safe_svg, strict=True)
        self.assertIn("url(#arrow-fwd)", cleaned)
        self.assertIn("font-family", cleaned)

    def test_benign_text_metadata_attributes_not_falsely_rejected(self) -> None:
        safe = ('<svg xmlns="http://www.w3.org/2000/svg" '
                'aria-label="Data: State Graph url(example)">'
                '<g data-node-id="data:0" data-edge-id="url(x)">'
                '<rect width="10" height="10"/></g></svg>')
        self.assertEqual(sanitize.audit_svg_safety(safe), ())
        cleaned = sanitize.sanitize_svg(safe, strict=True)
        self.assertIn('data-node-id="data:0"', cleaned)

    def test_pruning_unsafe_element_preserves_sibling_tail_text(self) -> None:
        with_head = ('<svg xmlns="http://www.w3.org/2000/svg">'
                     "<text>before<script>x</script>after</text></svg>")
        res_head = ET.fromstring(sanitize.sanitize_svg(with_head, strict=False))
        self.assertEqual(res_head[0].text, "beforeafter")

        after_sibling = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            "<text><tspan>A</tspan><script>x</script>B</text></svg>")
        res_sib = ET.fromstring(
            sanitize.sanitize_svg(after_sibling, strict=False))
        self.assertEqual(res_sib[0][0].text, "A")
        self.assertEqual(res_sib[0][0].tail, "B")

        bad_style_tail = ('<svg xmlns="http://www.w3.org/2000/svg">'
                          '<g><rect/><style>@import "x";</style>kept</g></svg>')
        res_style = ET.fromstring(
            sanitize.sanitize_svg(bad_style_tail, strict=False))
        self.assertEqual(res_style[0][0].tail, "kept")

    def test_render_chart_html_csp_and_zero_js(self) -> None:
        svg = ('<?xml version="1.0"?>\n'
               '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN"\n'
               ' "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">\n'
               '<svg xmlns="http://www.w3.org/2000/svg"><text>hi</text></svg>')
        page = sanitize.render_chart_html(
            svg,
            title='Spec <script>"&\'',
            subtitle="x <= y",
            badge="PASS <0>",
            badge_kind="pass",
        )
        self.assertIn("base-uri 'none'", sanitize.HTML_CSP_META)
        self.assertIn("form-action 'none'", sanitize.HTML_CSP_META)
        self.assertIn(sanitize.HTML_CSP_META, page)
        self.assertNotIn("<script", page.lower())
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", page, re.IGNORECASE))
        self.assertIn("Spec &lt;script&gt;&quot;&amp;&#39;", page)
        self.assertIn("x &lt;= y", page)
        self.assertIn("badge-pass", page)

        dirty = ('<svg xmlns="http://www.w3.org/2000/svg">'
                 "<script>x</script><rect/></svg>")
        with self.assertRaises(FormalGateError):
            sanitize.render_chart_html(dirty, strict_svg=True)
        out = sanitize.render_chart_html(dirty,
                                         badge="NOTE",
                                         badge_kind="invalid",
                                         strict_svg=False)
        self.assertIn("badge-neutral", out)
        self.assertNotIn("<script", out.lower())

    def test_audit_attr_namespaces_and_unconditional_css_hazards(self) -> None:
        # Allowed xml:space="preserve" stays clean.
        ok = ('<svg xmlns="http://www.w3.org/2000/svg">'
              '<text xml:space="preserve">hi</text></svg>')
        self.assertEqual(sanitize.audit_svg_safety(ok), ())
        # Foreign-namespaced attribute, CSS escape/image-set, unlisted URL attr.
        for bad in (
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:ev="http://www.w3.org/2001/xml-events">'
            '<rect ev:event="click"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect fill="image-set(\'https://evil.example/x.png\', 1x)"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect cursor="url\\28 https://evil.example/a\\29, auto"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect offset-path="url(https://evil.example/p)"/></svg>',
        ):
            with self.subTest(bad=bad):
                hits = sanitize.audit_svg_safety(bad)
                self.assertTrue(hits, f"expected hazard for {bad!r}")
                with self.assertRaises(FormalGateError):
                    sanitize.sanitize_svg(bad, strict=True)


if __name__ == "__main__":
    unittest.main()
