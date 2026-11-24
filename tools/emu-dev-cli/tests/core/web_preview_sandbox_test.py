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
"""Hermetic tests & Node-vs-Python differential parity for `preview_sandbox`."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from core.web.asset_inliner import MemoizedAssetInliner
from core.web.preview_sandbox import (
    PREVIEW_SANDBOX_SCRIPT_TAG,
    SANDBOX_CSP_POLICY,
    build_sandboxed_html_srcdoc,
    build_sandboxed_markdown_srcdoc,
    build_sandboxed_preview_srcdoc,
    build_sandboxed_svg_srcdoc,
    encode_utf8_base64,
    escape_json_for_inline_script,
    load_preview_sandbox_client_js,
    load_whatwg_sandbox_spec,
    load_whatwg_sandbox_spec_dict,
    render_preview_sandbox_js,
)
from core.web.preview_sandbox_css import (
    is_valid_attr_name,
    sanitize_css_text,
    serialize_sanitized_attrs,
)
from core.web.preview_sandbox_markdown import (
    format_markdown_inline,
    render_markdown_body_html,
)
from core.web.preview_sandbox_scanners import (
    INT_HTML,
    INT_MATHML_TEXT,
    INT_NONE,
    NS_HTML,
    NS_MATHML,
    NS_SVG,
    StackFrame,
    consume_bogus_comment,
    consume_doctype,
    consume_html_comment,
    consume_matching_close_tag,
    consume_script_data,
    is_effective_html_context,
    parse_tag_attrs,
)
from core.web.preview_sandbox_spec import (
    ascii_lower,
    ascii_trim,
    classify_link_url,
    decode_basic_char_refs,
    decode_code_point,
    escape_attr_value_raw,
    escape_html_text,
    get_client_js_path,
    get_spec_path,
    is_ascii_alpha,
    normalize_html_input,
    sanitize_lone_surrogates,
)
from core.web.preview_sandbox_tokenizer import Html5TagTokenizer

EXPECTED_BREAKOUT_TAGS: tuple[str, ...] = (
    "b",
    "big",
    "blockquote",
    "body",
    "br",
    "center",
    "code",
    "dd",
    "div",
    "dl",
    "dt",
    "em",
    "embed",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "head",
    "hr",
    "i",
    "img",
    "li",
    "listing",
    "menu",
    "meta",
    "nobr",
    "ol",
    "p",
    "pre",
    "ruby",
    "s",
    "small",
    "span",
    "strike",
    "strong",
    "sub",
    "sup",
    "table",
    "tt",
    "u",
    "ul",
    "var",
)

EXPECTED_BYTE0_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; "
    "img-src data:; font-src data:; style-src 'unsafe-inline'")

_NODE_PARITY_DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const scriptBundle = payload.bundle;

const windowObj = { TextEncoder: TextEncoder };
const sandbox = {
  window: windowObj,
  globalThis: windowObj,
  TextEncoder: TextEncoder,
};
// Run bundle twice in the same lexical context to prove block-scoped
// `WHATWG_SANDBOX_SPEC` never throws `SyntaxError` on duplicate injection.
vm.runInNewContext(scriptBundle + "\n" + scriptBundle, sandbox, {
  filename: "preview_bundle.js",
});
const api = windowObj.aemuPreview;
if (!api || typeof api.buildSandboxedHtmlSrcdoc !== "function") {
  throw new Error("window.aemuPreview not initialized");
}

// Verify standalone CommonJS `createPreviewApi` matches the injected bundle
// across EVERY operation type (`html`, `svg`, `md`, `preview`, `css`, `b64`).
const modExports = require(payload.clientJsPath);
const api2 = modExports.createPreviewApi(payload.specDict);

function runOp(targetApi, tc) {
  if (tc.op === "html") {
    return targetApi.buildSandboxedHtmlSrcdoc(tc.input);
  }
  if (tc.op === "svg") {
    return targetApi.buildSandboxedSvgSrcdoc(tc.input, tc.options || {});
  }
  if (tc.op === "md") {
    return targetApi.buildSandboxedMarkdownSrcdoc(tc.input, tc.options || {});
  }
  if (tc.op === "preview") {
    return targetApi.buildSandboxedPreviewSrcdoc(tc.input, tc.options || {});
  }
  if (tc.op === "css") {
    return targetApi.sanitizeCssText(tc.input);
  }
  if (tc.op === "b64") {
    return targetApi.encodeUtf8Base64(tc.input);
  }
  throw new Error("unknown op: " + tc.op);
}

const results = payload.cases.map((tc) => {
  const a = runOp(api, tc);
  const b = runOp(api2, tc);
  if (a !== b) {
    throw new Error("bundle vs module drift on " + tc.op + ":" + tc.name);
  }
  return a;
});
process.stdout.write(JSON.stringify(results));
"""


def _strip_style_bodies(html_lower: str) -> str:
    """Strips `<style>...</style>` CSS text when checking HTML-level attrs."""
    return re.sub(r"<style[^>]*>.*?</style>", "", html_lower, flags=re.DOTALL)


def _resolve_node_bin(test_case: unittest.TestCase) -> str:
    node_env = os.environ.get("NODE_BIN", "").strip()
    test_srcdir = os.environ.get("TEST_SRCDIR", "").strip()
    if node_env:
        candidates = [node_env]
        if test_srcdir:
            rel = (node_env[len("external/"):]
                   if node_env.startswith("external/") else node_env)
            candidates.insert(0, os.path.join(test_srcdir, rel))
            candidates.append(os.path.join(test_srcdir, "_main", node_env))
        for cand in candidates:
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        test_case.fail(
            f"Failed to resolve Node binary from NODE_BIN={node_env!r} "
            f"(TEST_SRCDIR={test_srcdir!r}).")
    found = shutil.which("node") or ("/usr/bin/node" if
                                     os.path.exists("/usr/bin/node") else None)
    if not found:
        test_case.fail("Node.js binary unavailable for parity verification.")
    return found


def _build_adversarial_html_corpus() -> list[tuple[str, str]]:
    """Returns named `(case_name, raw_html)` pairs covering WHATWG quirks."""
    cases: list[tuple[str, str]] = [
        ("empty", ""),
        ("whitespace_only", "  \t\n\f  "),
        ("crlf_cr_nul", "a\r\nb\rc\x00d"),
        ("lone_surrogate", "hi\ud800x\udfffend"),
        ("math_unicode_astral",
         "<p>∀x ∈ 𝔸: 𝑥 → y ∧ (a ≤ b ∨ c ↦ d) 🚀 测试_é</p>"),
        ("headless_fragment", "<div class='card'>Hello</div>"),
        ("pre_head_text_then_tag", "lead text<p>para</p>"),
        ("full_doc_safe_root_attrs",
         '<!DOCTYPE html><html class="boxflow v2" data-theme="dark-hc" '
         'lang="en-US" dir="ltr" onclick="evil()">'
         "<head><title>T &amp; A</title><style>.n{fill:url(#arr)}</style>"
         "</head><body class='b' onload='evil()'><p>ok</p></body></html>"),
        ("unsafe_root_html_attrs",
         '<html class="bad<script>" data-theme="ok" lang="en;drop" dir="rtl">'
         "<p>x</p></html>"),
        ("duplicate_html_head_body",
         "<html lang='en'><html lang='fr' class='c'><head><head>"
         "<title>A</title></head><body class='one'><body class='two'>"
         "ok</body></html>after"),
        ("meta_refresh_html", '<head><meta http-equiv="refresh" '
         'content="0;url=https://evil.example">'
         "</head><p>ok</p>"),
        ("link_dns_prefetch_and_base",
         '<link rel="dns-prefetch" href="https://evil.example">'
         '<link rel="preconnect" href="https://evil.example">'
         '<link rel="preload" href="https://evil.example/a.js">'
         '<base href="https://evil.example/"><p>safe</p>'),
        ("noscript_style_differential", "<noscript><style></noscript>"
         '<meta http-equiv="refresh" content="0;url=https://evil.example">'),
        ("noscript_closed_style_then_meta",
         "<noscript><style>.a{color:red}</style></noscript>"
         '<meta http-equiv="refresh" content="0;url=https://evil.example">'),
        ("script_html_stripped", "<p>a</p><script>alert('x')</script><p>b</p>"),
        ("script_double_escaped_nested",
         "<script><!--<script></script><title></script>"
         '<meta http-equiv="refresh" content="0;url=https://evil.example">'
         "<p>ok</p>"),
        ("script_double_escaped_comment_close",
         "<script><!--<script>--></script>"
         '<meta http-equiv="refresh" content="0;url=https://evil.example">'
         "<p>ok</p>"),
        ("script_escaped_immediate_close", "<script><!--><script></script>"
         '<meta http-equiv="refresh" content="0;url=https://evil.example">'
         "<p>ok</p>"),
        ("script_double_escaped_dash_dash_bang",
         "<script><!--<script></script-->x</script><meta><p>ok</p>"),
        ("script_triple_dash_close",
         "<script><!--a---></script><meta><p>end</p>"),
        ("script_unclosed_eof", "<p>hi</p><script>alert(1)"),
        ("rawtext_iframe_noembed_noframes_xmp",
         "<iframe srcdoc='<script>1</script>'>bad</iframe>"
         "<noembed><b>bad</b></noembed>"
         "<noframes><meta></noframes>"
         "<xmp><script>bad</script></xmp><p>ok</p>"),
        ("plaintext_consumes_to_eof",
         "<p>before</p><plaintext>tail</plaintext><meta><p>ignored</p>"),
        ("object_embed_applet_stripped",
         "<object data='https://evil.example'>inside</object>"
         "<embed src='https://evil.example'><applet code='X'>in</applet>"),
        ("rcdata_title_quote_smuggling",
         '<title><a alt="</title><meta http-equiv=refresh content=0>'
         '"></title><p>ok</p>'),
        ("rcdata_textarea_escapes_lt",
         "<textarea><b>not tag</b> < </textarea>"),
        ("rcdata_unclosed_eof", "<title>unclosed <meta>"),
        ("style_self_closing_canonicalized",
         "<style type='text/css'/><p>css < body</p></style><p>after</p>"),
        ("style_unclosed_eof", "<style>.x{content:'<meta>'}"),
        ("svg_meta_style_srcdoc_breakout",
         "<svg><meta><style /><p><iframe srcdoc='<script>1</script>'>"),
        ("svg_g_embed_style_breakout", "<svg><g><embed><style /></g></svg>"),
        ("svg_style_foreign_data_state",
         "<svg><style>.a > path { fill: url(#grad); "
         "stroke: url(https://evil.example); }"
         '<meta http-equiv="refresh" content="0;url=https://evil.example">'
         "</style></svg>"),
        ("svg_style_cdata_split_import",
         "<svg><style>@im<![CDATA[port 'https://evil.example/c.css';]]>"
         ".ok{color:red}</style></svg>"),
        ("svg_style_comment_split_import",
         "<svg><style>@imp<!--x-->ort 'https://evil.example/c.css';</style>"
         "</svg>"),
        ("svg_style_entity_encoded_css",
         "<svg><style>&#x40;im&#112;ort 'https://evil.example/e.css'; "
         "a{bg:u&#114;l(https://evil.example/p.png);"
         "content:'&amp;#x40;&lt;script&gt;'}</style></svg>"),
        ("svg_style_empty_tag_splice",
         "<svg><style>@imp<g/>ort 'https://evil.example/t.css';</style></svg>"),
        ("svg_style_nested_tag_and_fo_splice",
         "<svg><style>@imp<g>ort 'https://evil.example/n.css';</g>"
         "a{bg:u<foreignObject><b>rl(https://evil.example/f.png)</b>"
         "<title>t</title><style>.z{color:blue}</style></foreignObject>}"
         "<style>@import 'https://evil.example/s.css';</style></style></svg>"),
        ("svg_style_unclosed_eof",
         "<svg><style>@import 'https://evil.example/eof.css';"),
        ("math_style_cdata_split_import",
         "<math><style>@im<![CDATA[port 'https://evil.example/m.css';]]>"
         "</style></math>"),
        ("svg_style_bare_lt_inside",
         "<svg><style>a{content:'<'}<x</style></svg>"),
        ("svg_smil_stripped_active_tags", '<svg><a href="https://example.com">'
         '<set attributeName="href" to="javascript:alert(1)">smil-text</set>'
         '<animate attributeName="href" values="javascript:alert(1)"/>'
         '<animateColor attributeName="fill" from="red" to="blue"/>'
         '<animateMotion path="M0,0 L10,10"/>'
         '<animateTransform type="rotate" from="0" to="90"/>'
         '<discard begin="1s"/>'
         "</a></svg>"),
        ("svg_script_text_suppressed",
         "<svg><text><script>alert(1) < 2</script>safe</text></svg>"),
        ("svg_empty_cdata_and_scope_close",
         "<svg><![CDATA[]]><script><desc></script></desc></svg>"),
        ("svg_cursor_marker_and_attributionsrc",
         '<svg><path cursor="url(#cur-1)" marker="url(#m-1)"/>'
         '<path cursor="url(https://evil.example/c.cur)" '
         'marker="url(https://evil.example/m.svg#x)"/>'
         '<path cursor="pointer" fill="u\\72&#13;l(https://evil.example/x)"/>'
         '<a href="https://example.com" '
         'attributionsrc="https://evil.example/beacon">ad</a></svg>'),
        ("math_annotation_xml_nested_svg",
         "<math><annotation-xml><svg><foreignObject><p>ok</p></foreignObject>"
         "</svg></annotation-xml></math>"),
        ("leading_equals_attr_name",
         '<div =foo="bar" id="ok">hi</div><div ==="x">y</div>'),
        ("open_p_svg_breakout_close_no_dup",
         "<p><svg></p><svg><foreignObject></p></foreignObject></svg>"),
        ("case_sensitive_char_refs", '<a href="java&Tab;script:alert(1)">t</a>'
         '<a href="https&Colon;//example.com">c</a>'
         '<div title="&AMP;&LT;&GT;&QUOT;&NewLine;">x</div>'),
        ("huge_numeric_char_ref", f'<a href="&#{"9" * 5000};">a</a>'
         f'<a href="&#x{"f" * 5000};">b</a>'
         f'<div title="&#{"0" * 5000}65;">c</div>'),
        ("svg_style_self_closing", '<svg><style /><circle r="5" /></svg>'),
        ("svg_script_self_closing_no_trap",
         '<svg><script /><rect width="10" /></svg>'),
        ("svg_script_foreign_meta_breakout",
         '<svg><script><meta http-equiv="refresh" content="0"></script></svg>'),
        ("svg_script_nested_g_close", "<svg><script><g></script><rect/></svg>"),
        ("svg_font_stay_vs_breakout",
         '<svg><font id="stay"><rect/></font></svg>'
         "<svg><font color><meta></svg>"
         '<svg><font COLOR="red"><meta></svg>'
         "<svg><font face><meta></svg>"
         "<svg><font sIzE=3><meta></svg>"),
        ("svg_breakout_end_tags_br_p",
         "<svg></br><meta></svg><svg></p><meta></svg>"),
        ("scope_barrier_div_svg_close",
         "<div><svg></div><title><a id=\"</title>"
         '<meta http-equiv=refresh content=0>"></title>'),
        ("scope_barrier_table_blocks_div",
         "<div><table><svg></div><p>after</p></table></div>"),
        ("scope_barrier_math_mi_blocks_div",
         "<div><math><mi><mglyph></div><p>ok</p></math></div>"),
        ("scope_barrier_svg_foreignobject",
         "<div><svg><foreignObject><p></div><span>in</span></foreignObject>"
         "</svg></div>"),
        ("mathml_text_integration_points",
         "<math><mi><mglyph src='x'/><malignmark/><title>"
         '<a id="</title><meta>"></title></mi></math>'),
        ("mathml_annotation_xml_html_ci",
         '<math><annotation-xml encoding="TEXT/HTML">'
         '<title><a id="</title><meta>"></title></annotation-xml></math>'),
        ("mathml_annotation_xml_xhtml_ref",
         '<math><annotation-xml encoding="&#x74;ext/html">'
         "<style>.a{color:blue}</style></annotation-xml></math>"),
        ("mathml_annotation_xml_non_html",
         '<math><annotation-xml encoding="application/mathml-presentation+xml">'
         "<style><meta></style></annotation-xml></math>"),
        ("svg_desc_and_title_integration", "<svg><desc><meta><p>txt</p></desc>"
         "<title><meta>label</title></svg>"),
        ("cdata_inside_html_after_breakout",
         '<svg><p><![CDATA[><meta http-equiv="refresh" content="0">]]>'
         "</svg>"),
        ("cdata_inside_foreign_svg",
         "<svg><![CDATA[<script>alert(1)</script>]]></svg>"),
        ("cdata_inside_foreign_style",
         "<svg><style><![CDATA[.x{color:red} <meta>]]></style></svg>"),
        ("cdata_unclosed_eof", "<svg><![CDATA[<meta>"),
        ("comments_degenerate_and_bang",
         "<!--><meta><!---><meta><!----><meta><!-- a --!><meta>"
         "<!-- a ---><meta><!-- a --!-> inside --><meta><!-- unclosed"),
        ("bogus_comments_first_gt", '<?xml version="1.0" encoding=">"?><meta>'
         "<!foo 'quoted >'><meta></1 bad><meta></><meta>"),
        ("doctype_and_bogus_doctype",
         '<!DOCTYPE html><!DOCTYPE html PUBLIC "-//W3C//EN" '
         '"http://test.example">'
         '<!DOCTYPE html SYSTEM "foo><meta http-equiv=refresh>">'
         "<!DOCTYPE html PUBLIC 'foo><script>1</script>'>"
         "<!DOCTYPE html [<meta http-equiv='refresh' content='0'>]>"
         '<!DOCTYPE html [<!ENTITY x ">"><meta http-equiv="refresh">]>'
         "<!DOCTYPE html PUBLICx><meta>"),
        ("attr_quoting_and_escaping",
         "<div data-d=\"a<b'c>d\" data-s='x\"y<z>w' data-u=foo<bar "
         "data-empty=>ok</div>"),
        ("duplicate_attr_first_wins",
         '<a href="javascript:alert(1)" href="https://good.example">x</a>'
         '<a href="https://good.example" href="javascript:alert(1)">y</a>'),
        ("links_and_obfuscated_schemes",
         '<a href="https://example.com/p?a=1&b=2" target="_self">ext</a>'
         '<a href="http://example.com">h</a>'
         '<a href="mailto:test@example.com">m</a>'
         '<a href="#sec-1" target="_top">frag</a>'
         '<a href="java&#x73;cript:alert(1)">js1</a>'
         '<a href="java&#x09;script:alert(1)">js2</a>'
         '<a href="&#106;avascript:alert(1)">js3</a>'
         '<a href="data:text/html,<script>1</script>">d</a>'
         '<a href="vbscript:msgbox(1)">v</a>'
         '<a href="file:///etc/passwd">f</a>'
         '<a href="//evil.example.com">pr</a>'),
        ("svg_fragment_and_presentation_attrs",
         '<svg><defs><marker id="arr-1.a:b_2"/></defs>'
         '<use href="#arr-1.a:b_2"/>'
         '<use xlink:href="https://evil.com/x.svg#a"/>'
         '<path marker-start="url(#arr-1.a:b_2)" '
         'marker-mid="url(\'#arr-1.a:b_2\')" '
         'marker-end=\'url("#arr-1.a:b_2")\' '
         'clip-path="url(#c1)" mask="url(#m1)" fill="url(#g1)" '
         'stroke="currentColor" filter="url(https://evil.com/f#x)"/>'
         '<image href="data:image/png;base64,AAAA"/>'
         '<img src="data:image/svg+xml;base64,PHN2Zy8+"/>'
         '<img src="https://evil.example/track.png" '
         'srcset="https://evil.example/2x.png 2x"/>'
         "</svg>"),
        ("css_obfuscation_and_rules",
         "<style>@import 'https://evil.example/a.css'; "
         "@\\69 mport url(https://evil.example/b.css); "
         ".a{background:url(https://evil.example/c.png);"
         "mask:url(#ok-1);clip-path:u\\72 l(https://evil.example/d);"
         "x:e\\78 pression(alert(1));"
         "-moz-binding:url(https://evil.example);"
         "behavior:url(x.htc);content:'<tag>';}</style>"),
        ("css_level3_token_bypasses", "<style>a{content:\"unclosed\n"
         "@import 'https://evil.example/nl.css';\n"
         "b:image-set('https://evil.example/i.png' 1x);"
         "c:-webkit-image-set(url(https://evil.example/w.png) 1x);"
         "d:url(/* ' */ https://evil.example/q.png);"
         "e:expression(alert(1));"
         "behavior/*c*/:url(https://evil.example/b.htc);"
         "-moz-binding/*c*/:url(https://evil.example/m.xml);"
         "f:u\\\nrl(https://evil.example/bs.png);"
         "g:src('https://evil.example/f.woff2');}</style>"),
        ("dropped_attrs_and_events",
         '<form action="https://evil.example" ping="https://evil.example">'
         '<button formaction="https://evil.example" ONCLICK="evil()">go'
         "</button></form>"),
        ("bare_lt_and_eof_tag",
         "a < b <<script>bad</script> end <div class='unclosed"),
        ("trailing_lone_lt", "hello <"),
        ("css_edge_escapes_and_at_media",
         "<style>@media screen { .k\\:v { content: 'a\\'b'; } } "
         "a{clip:url(/*c*/'#arr');b:url(a\\)b;c:url('x');}"
         "@import 'a\\'b.css'"),
        ("css_unclosed_string_at_eof", "<style>.a{content:'unclosed"),
        ("duplicate_html_root_attr_dedup",
         '<html class="ok" class="second"><head></head>'
         '<body class="dark"><p>x</p></body></html>'),
        ("stray_end_tags_in_html_and_foreign", "</br></p><div></script></div>"
         "<svg><desc><g></script></desc></svg>"),
        ("doctype_state_transitions", "<!DOCTYPE><!DOCTYPE >"
         "<!DOCTYPE html PUBLIC>"
         "<!DOCTYPE html PUBLIC 'x'>"
         "<!DOCTYPE html PUBLIC 'a' >"
         "<!DOCTYPE html PUBLIC 'a' bogus>"
         "<!DOCTYPE html PUBLIC 'a' 'b' bogus>"
         '<!DOCTYPE html PUBLIC "unclosed'),
        ("doctype_eof_cases", "<!DOCTYPE html PUBLIC 'a' \"b"),
        ("comment_nested_dash_bang", "<!--a--x--><!---a-->"),
        ("eof_after_attr_and_equals", "<div data-a><span data-x"),
        ("eof_after_attr_equals_ws", "<div a =  "),
        ("eof_after_unclosed_end_tag", "<b>hi</b class="),
        ("mathml_annotation_xml_no_encoding",
         "<math><annotation-xml><p>x</p></annotation-xml></math>"),
        ("svg_self_closing_root", '<svg width="10" height="10"/>'),
        ("void_html_slash_dropped", '<p>a<br/>b<hr class="x"/></p>'),
    ]
    # Add all 44 §13.2.6.5 foreign breakout start tags inside `<svg>`/`<math>`.
    for tag in EXPECTED_BREAKOUT_TAGS:
        cases.append((
            f"svg_breakout_{tag}",
            f"<svg><{tag}>x<style/>body</style></svg>",
        ))
        cases.append((
            f"math_breakout_{tag}",
            f"<math><{tag}>x</math>",
        ))
    return cases


class SpecAndAssetBundleTest(unittest.TestCase):
    """Verifies `whatwg_sandbox_spec.json` completeness and JS bundling."""

    def test_spec_json_tables_and_paths(self) -> None:
        self.assertTrue(get_spec_path().is_file())
        self.assertTrue(get_client_js_path().is_file())
        raw = load_whatwg_sandbox_spec_dict()
        spec = load_whatwg_sandbox_spec()
        self.assertEqual(raw["version"], 1)
        self.assertEqual(spec.csp_policy, EXPECTED_BYTE0_CSP)
        self.assertEqual(SANDBOX_CSP_POLICY, EXPECTED_BYTE0_CSP)
        self.assertEqual(
            PREVIEW_SANDBOX_SCRIPT_TAG,
            '<script src="/preview_sandbox.js"></script>',
        )
        self.assertEqual(
            tuple(sorted(spec.foreign_breakout_start_tags)),
            EXPECTED_BREAKOUT_TAGS,
        )
        self.assertEqual(len(spec.foreign_breakout_start_tags), 44)
        self.assertEqual(
            spec.html_scope_elements,
            frozenset({
                "applet",
                "caption",
                "html",
                "marquee",
                "object",
                "select",
                "table",
                "td",
                "template",
                "th",
            }),
        )
        self.assertEqual(
            spec.svg_scope_elements,
            frozenset({"desc", "foreignobject", "title"}),
        )
        self.assertEqual(
            spec.mathml_scope_elements,
            frozenset({"annotation-xml", "mi", "mn", "mo", "ms", "mtext"}),
        )
        self.assertEqual(spec.foreign_breakout_end_tags, frozenset({"br", "p"}))
        self.assertEqual(
            spec.neutralized_tags,
            frozenset({"base", "link", "meta", "noscript"}),
        )
        self.assertEqual(
            spec.stripped_active_tags,
            frozenset({
                "animate",
                "animatecolor",
                "animatemotion",
                "animatetransform",
                "applet",
                "discard",
                "embed",
                "iframe",
                "noembed",
                "noframes",
                "object",
                "plaintext",
                "script",
                "set",
                "xmp",
            }),
        )
        self.assertIn("cursor", spec.svg_presentation_url_attributes)
        self.assertIn("marker", spec.svg_presentation_url_attributes)
        self.assertIn("attributionsrc", spec.dropped_attributes)
        self.assertEqual(
            spec.blocked_css_functions,
            frozenset({"-webkit-image-set", "expression", "image-set", "src"}),
        )
        self.assertEqual(
            spec.blocked_css_properties,
            frozenset({"-moz-binding", "behavior"}),
        )
        self.assertTrue(spec.text_preview_css)

        # `[169]` Callers must receive an isolated copy each time so mutating
        # the returned dict cannot corrupt subsequent calls or JS bundling.
        baseline_csp = raw["cspPolicy"]
        raw["cspPolicy"] = "poisoned"
        raw["strippedActiveTags"].append("div")
        fresh = load_whatwg_sandbox_spec_dict()
        self.assertEqual(fresh["cspPolicy"], baseline_csp)
        self.assertNotIn("div", fresh["strippedActiveTags"])
        self.assertNotIn("poisoned", render_preview_sandbox_js())

    def test_render_preview_sandbox_js_passes_node_check_and_script_safe(
        self,) -> None:
        node_bin = _resolve_node_bin(self)
        client_path = get_client_js_path()
        proc_client = subprocess.run(
            [node_bin, "--check", str(client_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        self.assertEqual(proc_client.returncode, 0, proc_client.stderr)

        bundle = render_preview_sandbox_js()
        self.assertTrue(bundle.startswith("{\nconst WHATWG_SANDBOX_SPEC = "))
        self.assertTrue(bundle.rstrip().endswith("}"))
        self.assertIn("aemuPreview", bundle)
        # Embedding in `<script>...</script>` must NEVER risk early close
        # or `ScriptDataEscaped` transitions.
        self.assertNotIn("</", bundle)
        self.assertNotIn("<!--", bundle)
        self.assertNotIn("-->", bundle)
        self.assertEqual(load_preview_sandbox_client_js().count("</"), 0)

        with tempfile.TemporaryDirectory() as tmp:
            bundle_path = Path(tmp) / "bundle.js"
            bundle_path.write_text(bundle, encoding="utf-8")
            proc_bundle = subprocess.run(
                [node_bin, "--check", str(bundle_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=30,
            )
            self.assertEqual(proc_bundle.returncode, 0, proc_bundle.stderr)

    def test_escape_json_for_inline_script_escapes_script_breakers(
        self,) -> None:
        payload = {
            "a": "</script>",
            "b": "<!-- comment -->",
            "c": "\u2028\u2029",
            "d": "x&y",
        }
        escaped = escape_json_for_inline_script(payload)
        self.assertIn(r"\u003c/script\u003e", escaped)
        self.assertIn(r"\u003c!-- comment --\u003e", escaped)
        self.assertIn(r"x\u0026y", escaped)
        self.assertNotIn("</", escaped)
        self.assertNotIn("<!--", escaped)
        self.assertNotIn("-->", escaped)
        self.assertEqual(json.loads(escaped), payload)
        # Also verify `ensure_ascii=False, compact=False` round-trips cleanly.
        pretty = escape_json_for_inline_script(
            {
                **payload, "u": "测试_🚀_é"
            },
            ensure_ascii=False,
            compact=False,
        )
        self.assertIn("测试_🚀_é", pretty)
        self.assertIn(r"\u2028\u2029", pretty)
        self.assertEqual(json.loads(pretty), {**payload, "u": "测试_🚀_é"})


class LowLevelHelpersUnitTest(unittest.TestCase):
    """Covers `spec`, `css`, `scanners`, and `markdown` helper modules."""

    def test_unicode_and_char_ref_helpers(self) -> None:
        spec = load_whatwg_sandbox_spec()
        self.assertEqual(sanitize_lone_surrogates(""), "")
        self.assertEqual(sanitize_lone_surrogates("abc"), "abc")
        self.assertEqual(sanitize_lone_surrogates("x\ud800y"), "x\ufffdy")
        self.assertEqual(normalize_html_input(""), "")
        self.assertEqual(normalize_html_input("a\r\nb\rc\x00"), "a\nb\nc\ufffd")
        self.assertEqual(ascii_lower("TeSt_Σ"), "test_Σ")
        self.assertTrue(is_ascii_alpha("Z"))
        self.assertFalse(is_ascii_alpha("9"))
        self.assertFalse(is_ascii_alpha(""))
        self.assertFalse(is_ascii_alpha("A9"))
        self.assertEqual(ascii_trim(" \t\n\r\fhi\x85 "), "hi\x85")
        self.assertEqual(decode_code_point(0), "\ufffd")
        self.assertEqual(decode_code_point(0x110000), "\ufffd")
        self.assertEqual(decode_code_point(0xD800), "\ufffd")
        self.assertEqual(decode_code_point(0x41), "A")
        self.assertEqual(escape_html_text("<&>\"'"), "&lt;&amp;&gt;&quot;&#39;")
        self.assertEqual(escape_attr_value_raw('a<b>"c"'),
                         "a&lt;b&gt;&quot;c&quot;")
        self.assertEqual(decode_basic_char_refs("plain", spec.named_char_refs),
                         "plain")
        self.assertEqual(
            decode_basic_char_refs(
                "&#x74;&#101;&amp;&unknown;&#0;&#x110000;&#55296;"
                "&Colon;&colon;&Tab;&NewLine;&AMP;",
                spec.named_char_refs,
            ),
            "te&&unknown;\ufffd\ufffd\ufffd\u2237:\t\n&",
        )
        # `[172]` Overlong numeric character refs never trigger Python 3.11+
        # `int_max_str_digits` `ValueError`.
        self.assertEqual(
            decode_basic_char_refs(f"&#{'9' * 5000};", spec.named_char_refs),
            "\ufffd",
        )
        self.assertEqual(
            decode_basic_char_refs(f"&#x{'f' * 5000};", spec.named_char_refs),
            "\ufffd",
        )
        self.assertEqual(
            decode_basic_char_refs(f"&#{'0' * 5000}65;", spec.named_char_refs),
            "A",
        )
        self.assertEqual(classify_link_url("https://example.com", spec),
                         "external")
        self.assertEqual(classify_link_url("#sec", spec), "fragment")
        self.assertEqual(classify_link_url("", spec), "blocked")
        self.assertEqual(classify_link_url("//evil.com", spec), "blocked")
        self.assertEqual(classify_link_url("java&#x73;cript:alert(1)", spec),
                         "blocked")
        math_text = "∀x ∈ 𝔸: 𝑥 → y ∧ (a ≤ b ∨ c ↦ d) 🚀"
        self.assertEqual(
            base64.b64decode(encode_utf8_base64(math_text)).decode("utf-8"),
            math_text,
        )

    def test_css_and_attr_helpers(self) -> None:
        spec = load_whatwg_sandbox_spec()
        self.assertFalse(is_valid_attr_name(""))
        self.assertFalse(is_valid_attr_name("a=b"))
        self.assertFalse(is_valid_attr_name("a\x01b"))
        self.assertTrue(is_valid_attr_name("data-theme"))
        # Comment-wrapped / escaped CSS tokens.
        css_out = sanitize_css_text("/* unclosed comment <", spec)
        self.assertNotIn("<", css_out)
        self.assertIn("\\3c ", css_out)
        self.assertEqual(
            sanitize_css_text('a{marker-end:url("#arr_1");}', spec),
            'a{marker-end:url("#arr_1");}',
        )
        self.assertEqual(
            sanitize_css_text("a{bg:url(https://evil.com/x.png);}", spec),
            "a{bg:none;}",
        )
        self.assertEqual(
            sanitize_css_text('a{x:url(/*c*/ "#arr");}', spec),
            'a{x:url( "#arr");}',
        )
        self.assertEqual(
            sanitize_css_text("a{x:url(\\)https://evil.example);}", spec),
            "a{x:none;}",
        )
        self.assertEqual(
            sanitize_css_text("a{x:url(unclosed", spec),
            "a{x:none",
        )
        self.assertEqual(
            sanitize_css_text("a{x:\\g;y:@media{}}", spec),
            "a{x:\\g;y:@media{}}",
        )
        self.assertEqual(
            sanitize_css_text("@import 'a\\'b", spec),
            "/* blocked-import */",
        )
        self.assertEqual(
            sanitize_css_text("a{content:'a\\'b", spec),
            "a{content:'a\\'b",
        )
        self.assertEqual(
            sanitize_css_text("a{x:u\\rl(https://evil.example);}", spec),
            "a{x:none;}",
        )
        # `[167]` & `[184]` CSS Syntax Level 3 bypass regressions.
        self.assertEqual(
            sanitize_css_text(
                "a{content:'unclosed\n@import 'https://evil.example';}",
                spec,
            ),
            "a{content:'unclosed\n/* blocked-import */}",
        )
        self.assertEqual(
            sanitize_css_text(
                "a{b:image-set('https://evil.example/a.png' 1x);"
                "c:-webkit-image-set(url(https://evil.example/b.png) 1x);"
                "d:src('https://evil.example/c.woff2');}",
                spec,
            ),
            "a{b:none;c:none;d:none;}",
        )
        self.assertEqual(
            sanitize_css_text("a{x:expression(alert(1));color:red}", spec),
            "a{x:none;color:red}",
        )
        self.assertEqual(
            sanitize_css_text(
                "a{behavior/*c*/:url(https://evil.example/x.htc);color:blue}",
                spec,
            ),
            "a{/* blocked-prop */color:blue}",
        )
        self.assertEqual(
            sanitize_css_text("a{bg:u\\72\rl(https://evil.example/r.png);}",
                              spec),
            "a{bg:none;}",
        )
        self.assertEqual(
            sanitize_css_text(
                "@import /*c*/ 'https://evil.example/c.css'; "
                "@import \"unclosed\n.ok{color:red}",
                spec,
            ),
            "/* blocked-import */ /* blocked-import */.ok{color:red}",
        )
        # Drop bad names, valueless `src`/`href`, event handlers, `style` attr.
        attrs = serialize_sanitized_attrs(
            "div",
            [
                ("", "x"),
                ("bad=name", "x"),
                ("href", None),
                ("src", None),
                ("attributionsrc", "https://evil.example/beacon"),
                ("hidden", None),
                ("hidden", "dup"),
                ("onclick", "evil()"),
                ("style", "background: url(https://evil.example); "
                 "content: '<'"),
                ("id", "a<b"),
            ],
            spec,
        )
        self.assertEqual(
            attrs,
            ' hidden style="background: none; content: \'\\3c \'" id="a&lt;b"',
        )

    def test_low_level_scanners_edge_cases(self) -> None:
        spec = load_whatwg_sandbox_spec()
        ws = spec.whitespace_chars
        self.assertEqual(consume_bogus_comment("abc>def", 0), 4)
        self.assertEqual(consume_bogus_comment("eof", 0), 3)
        self.assertEqual(consume_html_comment(">", 0), 1)
        self.assertEqual(consume_html_comment("->", 0), 2)
        self.assertEqual(consume_html_comment("a--!>b", 0), 5)
        self.assertEqual(consume_html_comment("a--!-b-->c", 0), 9)
        self.assertEqual(consume_doctype(" html>", 0, ws), 6)
        self.assertEqual(consume_doctype("   html  >", 0, ws), 10)
        self.assertEqual(consume_doctype(" html PUBLIC 'a' 'b' >x", 0, ws), 22)
        self.assertEqual(consume_doctype(" html SYSTEM \"a\">x", 0, ws), 17)
        self.assertEqual(consume_doctype(" html [foo>bar]>", 0, ws), 11)
        self.assertEqual(consume_doctype(">", 0, ws), 1)
        self.assertEqual(consume_doctype(" >", 0, ws), 2)
        self.assertEqual(consume_doctype(" html", 0, ws), 5)
        self.assertEqual(consume_doctype(" html PUBLIC", 0, ws), 12)
        self.assertEqual(consume_doctype(" html PUBLIC >", 0, ws), 14)
        self.assertEqual(consume_doctype(" html PUBLIC 'a'>", 0, ws), 17)
        self.assertEqual(consume_doctype(" html PUBLIC 'a' >", 0, ws), 18)
        self.assertEqual(consume_doctype(" html PUBLIC \"a>\" ", 0, ws), 16)
        self.assertEqual(consume_doctype(" html PUBLIC 'a>' ", 0, ws), 16)
        self.assertEqual(consume_doctype(" html SYSTEM 'a'>", 0, ws), 17)
        self.assertEqual(consume_doctype(" html SYSTEM 'a>' ", 0, ws), 16)
        self.assertEqual(consume_doctype(" html SYSTEM \"a>\" ", 0, ws), 16)
        self.assertEqual(consume_doctype(" html PUBLIC 'a' \"b\" x>", 0, ws),
                         23)
        self.assertEqual(consume_doctype(" html PUBLIC 'a' x>", 0, ws), 19)
        self.assertEqual(consume_matching_close_tag("hi</titl", 0, "title", ws),
                         ("hi</titl", 8, False))
        self.assertFalse(consume_matching_close_tag("<", 0, "title", ws)[2])
        attrs, sc, end, closed = parse_tag_attrs(" a / b='1' c=2/>", 0, ws)
        self.assertTrue(closed)
        self.assertFalse(sc)
        self.assertEqual(end, 16)
        self.assertEqual(attrs, [("a", None), ("b", "1"), ("c", "2/")])
        attrs2, sc2, end2, closed2 = parse_tag_attrs(" a / b='1' c=2 />", 0, ws)
        self.assertTrue(closed2 and sc2)
        self.assertEqual(end2, 17)
        self.assertEqual(attrs2, [("a", None), ("b", "1"), ("c", "2")])
        self.assertFalse(parse_tag_attrs(" a='unclosed", 0, ws)[3])
        self.assertEqual(
            consume_matching_close_tag("hi</title>x", 0, "title", ws)[0], "hi")
        self.assertEqual(consume_script_data("x</script>y", 0, ws), 10)
        self.assertTrue(is_effective_html_context([], "div", spec))
        self.assertTrue(
            is_effective_html_context([StackFrame(NS_HTML, "div", "div")], "p",
                                      spec))
        self.assertTrue(
            is_effective_html_context(
                [StackFrame(NS_SVG, "desc", "desc", INT_HTML)], "p", spec))
        self.assertFalse(
            is_effective_html_context(
                [StackFrame(NS_MATHML, "mi", "mi", INT_MATHML_TEXT)],
                "mglyph",
                spec,
            ))
        self.assertTrue(
            is_effective_html_context(
                [StackFrame(NS_MATHML, "mi", "mi", INT_MATHML_TEXT)],
                "svg",
                spec,
            ))
        self.assertFalse(
            is_effective_html_context([StackFrame(NS_SVG, "g", "g", INT_NONE)],
                                      "p", spec))
        # `[173]` WHATWG §13.2.6.2: `<svg>` inside MathML `<annotation-xml>`.
        self.assertTrue(
            is_effective_html_context(
                [StackFrame(NS_MATHML, "annotation-xml", "annotation-xml")],
                "svg",
                spec,
            ))
        self.assertFalse(
            is_effective_html_context(
                [StackFrame(NS_MATHML, "annotation-xml", "annotation-xml")],
                "p",
                spec,
            ))
        # `[174]` Leading `=` starts the attribute name.
        eq_attrs, _, _, eq_closed = parse_tag_attrs(' =foo="bar" id="ok">', 0,
                                                    ws)
        self.assertTrue(eq_closed)
        self.assertEqual(eq_attrs, [("=foo", "bar"), ("id", "ok")])
        self.assertFalse(parse_tag_attrs(" a=b", 0, ws)[3])
        self.assertIn("<!---->", build_sandboxed_html_srcdoc("<!d"))


class SecurityInvariantsAndPreviewKindsTest(unittest.TestCase):
    """Validates HTML, SVG, Markdown, text preview rendering & inlining."""

    def test_html_security_invariants_across_adversarial_corpus(self) -> None:
        corpus = _build_adversarial_html_corpus()
        csp_meta = ('<meta http-equiv="Content-Security-Policy" '
                    f'content="{EXPECTED_BYTE0_CSP}">')
        for name, raw in corpus:
            with self.subTest(case=name):
                out = build_sandboxed_html_srcdoc(raw)
                self.assertTrue(out.startswith("<!DOCTYPE html><html"))
                self.assertIn('<meta charset="utf-8">', out)
                self.assertIn(csp_meta, out)
                self.assertTrue(out.endswith("</body></html>"))
                # Strip our exact 2 safe byte-0 `<meta>` tags, then verify ZERO
                # active/neutralized tags survive anywhere outside `<meta>`.
                body_check = out.replace('<meta charset="utf-8">', "", 1)
                body_check = body_check.replace(csp_meta, "", 1)
                lower = body_check.lower()
                for forbidden in (
                        "<script",
                        "<meta",
                        "<noscript",
                        "<link",
                        "<base",
                        "<iframe",
                        "<noembed",
                        "<noframes",
                        "<xmp",
                        "<plaintext",
                        "<object",
                        "<embed",
                        "<applet",
                        "<animate",
                        "<discard",
                        "<set",
                        "<![cdata[",
                ):
                    self.assertNotIn(forbidden, lower, f"Leak in {name}: {out}")
                # Unconditional no-`javascript:` in href/xlink:href.
                self.assertNotIn("javascript:", lower)
                self.assertNotIn("vbscript:", lower)
                self.assertNotIn("onclick=", lower)
                self.assertNotIn("onload=", lower)
                self.assertNotIn("attributionsrc=", lower)
                # Confirm no live `srcdoc=` attribute exists outside escaped
                # `<style>` CSS bodies (`<` inside `<style>` is `\3c `).
                body_no_style = _strip_style_bodies(lower)
                self.assertNotIn("srcdoc=", body_no_style)

    def test_qa_regression_invariants_and_tokenizer_reuse(self) -> None:
        # `[166]` Foreign `<style>` buffers across CDATA/comment/entity/tag
        # splits and prevents double-decode on re-parse.
        cdata_svg = build_sandboxed_html_srcdoc(
            "<svg><style>@im<![CDATA[port 'https://evil.example/c.css';]]>"
            ".ok{color:red}</style></svg>")
        self.assertIn("/* blocked-import */", cdata_svg)
        self.assertNotIn("evil.example", cdata_svg)
        self.assertIn(".ok{color:red}", cdata_svg)

        comment_svg = build_sandboxed_html_srcdoc(
            "<svg><style>@imp<!--x-->ort 'https://evil.example/a.css';</style>"
            "</svg>")
        self.assertIn("/* blocked-import */", comment_svg)
        self.assertNotIn("evil.example", comment_svg)

        ent_svg = build_sandboxed_html_srcdoc(
            "<svg><style>&#x40;im&#112;ort 'https://evil.example/e.css'; "
            "a{bg:u&#114;l(https://evil.example/p.png); "
            "c:'&amp;#x40;'}</style></svg>")
        self.assertIn("/* blocked-import */", ent_svg)
        self.assertIn("bg:none;", ent_svg)
        self.assertIn("c:'&amp;#x40;'", ent_svg)
        self.assertNotIn("evil.example", ent_svg)

        tag_svg = build_sandboxed_html_srcdoc(
            "<svg><style>@imp<g/>ort 'https://evil.example/t.css';</style>"
            "</svg>")
        self.assertIn("/* blocked-import */", tag_svg)
        self.assertNotIn("<g", tag_svg)

        # `[168]` SVG `cursor` / `marker` presentation attrs & `attributionsrc`.
        pres = build_sandboxed_html_srcdoc(
            '<svg><path cursor="url(#c1)" marker="url(#m1)"/>'
            '<path cursor="url(https://evil.example/c.cur)" '
            'marker="url(https://evil.example/m.svg#x)"/>'
            '<path fill="u\\72&#13;l(https://evil.example/r.png)"/>'
            '<a href="https://example.com" '
            'attributionsrc="https://evil.example/log">x</a></svg>')
        self.assertIn('cursor="url(#c1)"', pres)
        self.assertIn('marker="url(#m1)"', pres)
        self.assertNotIn("evil.example", pres)
        self.assertNotIn("attributionsrc", pres)

        # `[170]` `Html5TagTokenizer` resets per-document state on reuse.
        tok = Html5TagTokenizer()
        first = tok.build_srcdoc(
            '<html lang="en" class="theme-a"><head><title>First</title></head>'
            '<body class="dark"><svg><p>first-doc-marker</p></body></html>')
        second = tok.build_srcdoc("<p>second-doc-marker</p>")
        self.assertIn('lang="en"', first)
        self.assertIn('class="dark"', first)
        self.assertNotIn('lang="en"', second)
        self.assertNotIn("theme-a", second)
        self.assertNotIn("First", second)
        self.assertNotIn('class="dark"', second)
        self.assertNotIn("first-doc-marker", second)
        self.assertEqual(
            second, build_sandboxed_html_srcdoc("<p>second-doc-marker</p>"))

        # `[175]` Single `</p>` on open HTML `<p>` followed by `<svg></p>`.
        no_dup_p = build_sandboxed_html_srcdoc("<p><svg></p>")
        self.assertEqual(no_dup_p.count("</p>"), 1)
        self.assertIn("<p><svg></svg></p>", no_dup_p)

        # `[187]` Text inside stripped foreign active tags is suppressed.
        no_script_txt = build_sandboxed_html_srcdoc(
            "<svg><text><script>alert(1)</script>safe</text></svg>")
        self.assertNotIn("alert(1)", no_script_txt)
        self.assertIn("safe", no_script_txt)

        # `[177]` Unclosed Markdown brackets execute in linear O(n) time.
        spec = load_whatwg_sandbox_spec()
        start = time.monotonic()
        _ = format_markdown_inline("[" * 40000, spec)
        _ = format_markdown_inline("![" * 20000, spec)
        _ = format_markdown_inline("[a](" * 20000, spec)
        elapsed = time.monotonic() - start
        limit = 15.0 if sys.gettrace() is not None else 10.0
        self.assertLess(elapsed, limit, f"Quadratic stall: {elapsed:.2f}s")

    def test_svg_synthetic_close_parity_and_marker_preservation(self) -> None:
        out = build_sandboxed_html_srcdoc(
            "<svg><meta><style /><p><iframe srcdoc='<script>1</script>'>")
        self.assertIn("<svg></svg><!----><style>", out)
        self.assertTrue(out.endswith("</style></body></html>"))

        # Inline SVG marker-end arrow and gradient refs survive!
        graph_html = (
            '<svg><defs><marker id="arrow-0:1_a"></marker></defs>'
            '<path marker-end="url(#arrow-0:1_a)" fill="url(\'#grad\')" '
            'stroke="url(https://evil.com/s)" />'
            '<use href="#arrow-0:1_a"/><use xlink:href="https://evil.com#x"/>'
            "</svg>")
        out_g = build_sandboxed_html_srcdoc(graph_html)
        self.assertIn('marker-end="url(#arrow-0:1_a)"', out_g)
        self.assertIn('fill="url(\'#grad\')"', out_g)
        self.assertIn('href="#arrow-0:1_a"', out_g)
        self.assertNotIn("https://evil.com", out_g)

    def test_svg_preview_complete_and_truncated_notice(self) -> None:
        svg = ('<svg xmlns="http://www.w3.org/2000/svg">'
               "<foreignObject><script>alert(1)</script></foreignObject>"
               "<text>∀x → ↦ ∧ ∨ ≤ 🚀</text></svg>")
        rendered = build_sandboxed_svg_srcdoc(svg, filename="flow_🚀.svg")
        self.assertTrue(rendered.startswith("<!DOCTYPE html><html><head>"))
        self.assertIn(EXPECTED_BYTE0_CSP, rendered)
        self.assertIn(
            '<img class="aemu-svg-preview" '
            'src="data:image/svg+xml;base64,', rendered)
        self.assertNotIn("<svg", rendered)
        self.assertNotIn("<foreignObject", rendered)
        self.assertNotIn("<script", rendered)

        trunc = build_sandboxed_svg_srcdoc("<svg>partial",
                                           truncated=True,
                                           filename="big<1>.svg",
                                           size_bytes=1234567)
        self.assertIn("SVG preview truncated", trunc)
        self.assertIn("big&lt;1&gt;.svg", trunc)
        self.assertIn("(1,234,567 bytes)", trunc)
        self.assertNotIn("data:image/svg+xml", trunc)

    def test_markdown_inlines_sibling_assets_and_handles_overflow_badge(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "arch.svg").write_text("<svg><text>A → B</text></svg>",
                                           encoding="utf-8")
            (root / "shot.png").write_bytes(b"\x89PNG" + b"0" * 20)
            (root / "huge.png").write_bytes(b"\x89PNG" + b"1" * 200)
            md = ("# Title\n\n"
                  "![arch](./arch.svg)\n"
                  "![dup](./arch.svg)\n"
                  "![shot](./shot.png)\n"
                  "![huge](./huge.png)\n"
                  "![remote](https://evil.com/track.png)\n"
                  "[ok](https://example.com/doc) [frag](#title) "
                  "[bad](javascript:alert(1))\n"
                  "<script>alert(1)</script>\n")
            inliner = MemoizedAssetInliner([root],
                                           max_asset_bytes=100,
                                           max_total_bytes=120)
            out = build_sandboxed_markdown_srcdoc(md,
                                                  base_dir=root,
                                                  inliner=inliner)
            self.assertIn('src="data:image/svg+xml;base64,', out)
            self.assertIn('src="data:image/png;base64,', out)
            self.assertIn('data-reason="asset_too_large"', out)
            self.assertIn("[image: huge]", out)
            self.assertIn('data-reason="unsupported_scheme"', out)
            self.assertIn(
                '<a href="https://example.com/doc" target="_blank" '
                'rel="noopener noreferrer">ok</a>',
                out,
            )
            self.assertIn('<a href="#title">frag</a>', out)
            self.assertIn(
                '<span class="aemu-md-blocked-link">bad (javascript:alert(1))'
                "</span>",
                out,
            )
            self.assertNotIn("<script>", out)
            self.assertIn("&lt;script&gt;", out)
            # `arch.svg` was referenced twice -> cached deduplication applied.
            self.assertEqual(inliner.cached_count, 2)

            # Verify fallback construction via `allowed_roots` + empty helper.
            out_auto = build_sandboxed_preview_srcdoc(
                "![arch](./arch.svg)",
                filename="readme.md",
                base_dir=root,
                allowed_roots=[root],
            )
            self.assertIn('src="data:image/svg+xml;base64,', out_auto)

    def test_preview_dispatch_and_error_handling(self) -> None:
        self.assertIn(
            "<p>hi</p>",
            build_sandboxed_preview_srcdoc("<p>hi</p>", filename="a.html"),
        )
        self.assertIn(
            "data:image/svg+xml;base64,",
            build_sandboxed_preview_srcdoc("<svg/>",
                                           media_type="image/svg+xml"),
        )
        self.assertIn(
            "<h1 id=\"hi\">hi</h1>",
            build_sandboxed_preview_srcdoc("# hi", media_type="text/markdown"),
        )
        self.assertIn(
            "<pre>a &lt; b</pre>",
            build_sandboxed_preview_srcdoc("a < b", filename="notes.txt"),
        )
        with self.assertRaises(ValueError):
            build_sandboxed_preview_srcdoc("x", media_type="application/pdf")

        spec = load_whatwg_sandbox_spec()
        self.assertEqual(
            format_markdown_inline("`a` **b** *c* ~~d~~ \\* [x", spec),
            "<code>a</code> <strong>b</strong> <em>c</em> <del>d</del> * [x",
        )
        self.assertIn(
            "<table>",
            render_markdown_body_html("| A | B |\n| --- | --- |\n| 1 | 2 |\n",
                                      spec))
        md_edges = ("# 🚀\n"
                    "para line\n"
                    "| H1 | H2 |\n"
                    "| --- | --- |\n"
                    "| v1 | v2 |\n"
                    "unclosed `code !notimg ![a](x) **star ~~tilde *em "
                    "[a\\[b\\]](<https://ex.com/a\\)b>) "
                    "[a[b]](https://ok.com) ![img](unclosed\n"
                    "para\n> quote\n")
        edge_out = build_sandboxed_markdown_srcdoc(
            md_edges, inlined_images={"./empty.png": ""})
        self.assertIn("<h1>🚀</h1>", edge_out)
        self.assertIn("<table>", edge_out)
        self.assertIn("https://ok.com", edge_out)
        self.assertIn(
            'data-reason="uninlined"',
            build_sandboxed_markdown_srcdoc("![e](./empty.png)",
                                            inlined_images={"./empty.png": ""}),
        )
        # `[171]`/`[185]` `inlined_images` object entries (`dataUri`/`data_uri`
        # + `reason`) and `invalid_data_uri` fallback reason.
        obj_out = build_sandboxed_markdown_srcdoc(
            "![a](./a.png) ![b](./b.png) ![c](./c.png) ![d](./d.png) "
            "![e](./e.png) ![f](./f.png) "
            "[empty]() [titled](https://example.com \"t\") *lone",
            inlined_images={
                "./a.png": {
                    "dataUri": "data:image/png;base64,iVBORw0KGgo=",
                },
                "./b.png": {
                    "data_uri": "javascript:alert(1)",
                    "reason": "ok",
                },
                "./c.png": {
                    "dataUri": "",
                    "reason": "budget_exceeded",
                },
                "./d.png": "data:image/png;base64,",
                "./e.png": {},
                "./f.png": None,  # type: ignore[dict-item]
            },
        )
        self.assertIn('src="data:image/png;base64,iVBORw0KGgo="', obj_out)
        self.assertIn('data-reason="invalid_data_uri"', obj_out)
        self.assertIn('data-reason="budget_exceeded"', obj_out)
        self.assertNotIn('data-reason="ok"', obj_out)
        # `[186]` ATX closing `#` requires preceding horizontal whitespace.
        self.assertIn('<h2 id="c">C#</h2>',
                      render_markdown_body_html("## C#", spec))
        self.assertIn('<h2 id="c">C</h2>',
                      render_markdown_body_html("## C #", spec))
        # `[171]` / `[186]` Trailing-slash directory names resolve as `text`.
        self.assertIn(
            "<pre>&lt;p&gt;raw&lt;/p&gt;</pre>",
            build_sandboxed_preview_srcdoc("<p>raw</p>", filename="dir.html/"),
        )
        self.assertIn(
            "<p>html</p>",
            build_sandboxed_preview_srcdoc("<p>html</p>",
                                           media_type="text/html"),
        )
        self.assertIn(
            "<pre>plain</pre>",
            build_sandboxed_preview_srcdoc("plain", media_type="text/plain"),
        )
        full_doc = build_sandboxed_html_srcdoc(
            '<!DOCTYPE html><html class="t"><head><title>T</title></head>'
            '<body class="dark-theme" onload="evil()"><p>hi</p></body></html>')
        self.assertIn('<body class="dark-theme">', full_doc)
        self.assertNotIn("onload", full_doc)


class NodeVsPythonDifferentialParityTest(unittest.TestCase):
    """Checks byte-for-byte parity vs `preview_sandbox_client.js`."""

    def test_byte_for_byte_differential_parity_corpus(self) -> None:
        node_bin = _resolve_node_bin(self)
        bundle = render_preview_sandbox_js()
        spec_dict = load_whatwg_sandbox_spec_dict()
        spec = load_whatwg_sandbox_spec()

        parity_cases: list[dict[str, object]] = []
        py_expected: list[tuple[str, str]] = []

        # 1. Complete adversarial HTML5/SVG/MathML/RCDATA/RAWTEXT/Script corpus.
        for name, raw_html in _build_adversarial_html_corpus():
            parity_cases.append({"op": "html", "name": name, "input": raw_html})
            py_expected.append(
                (f"html:{name}", build_sandboxed_html_srcdoc(raw_html)))

        # 2. SVG Base64 UTF-8 + math Unicode + astral + truncation notice card.
        svg_cases = [
            ("svg_ascii", "<svg><circle r='5'/></svg>", {
                "filename": "c.svg"
            }),
            ("svg_math_astral",
             "<svg><text>∀x ∈ 𝔸: 𝑥 → y ∧ ∨ ≤ ↦ 测试_🚀_é</text></svg>", {
                 "filename": "math_🚀.svg"
             }),
            ("svg_surrogate", "<svg>\ud800</svg>", {
                "filename": "sur.svg"
            }),
            ("svg_truncated", "<svg>partial", {
                "truncated": True,
                "filename": "big<1>.svg",
                "sizeBytes": 1234567
            }),
            ("svg_truncated_no_size", "<svg>x", {
                "truncated": True,
                "filename": "t.svg"
            }),
        ]
        for name, raw_svg, opts in svg_cases:
            parity_cases.append({
                "op": "svg",
                "name": name,
                "input": raw_svg,
                "options": opts
            })
            py_expected.append((
                f"svg:{name}",
                build_sandboxed_svg_srcdoc(
                    raw_svg,
                    truncated=bool(opts.get("truncated", False)),
                    filename=str(opts.get("filename", "image.svg")),
                    size_bytes=opts.get("sizeBytes"),
                ),
            ))

        # 3. Markdown corpus (links, images, tables, headings, escapes).
        sample_img_uri = "data:image/png;base64,iVBORw0KGgo="
        md_doc = ("# Intro → 𝔸 🚀\n"
                  "## Intro → 𝔸 🚀\n\n"
                  "Paragraph **bold** *em* ~~del~~ `code` \\* !x [u\n"
                  "line 2 with <script>alert(1)</script> & math ∀x ≤ y.\n\n"
                  "---\n\n"
                  "> quote 1\n> quote 2\n\n"
                  "- bullet a\n- bullet b\n\n"
                  "1. num one\n2. num two\n\n"
                  "```tla\nNext == x' = x + 1 /\\ a < b\n```\n\n"
                  "| State | Action |\n"
                  "| :--- | ---: |\n"
                  "| S0 | **go** |\n\n"
                  "[safe](https://example.com/a?x=1&y=2)\n"
                  "[http](http://example.com)\n"
                  "[mail](mailto:dev@example.com)\n"
                  "[anchor](#intro-1)\n"
                  "[js](javascript:alert(1))\n"
                  "[data](data:text/html,<script>1</script>)\n"
                  "[vb](vbscript:msgbox(1))\n"
                  "[file](file:///etc/passwd)\n"
                  "![ok](./ok.png)\n"
                  "![missing](./missing.svg)\n")
        inlined_map = {"./ok.png": sample_img_uri}
        parity_cases.append({
            "op": "md",
            "name": "full_md",
            "input": md_doc,
            "options": {
                "inlinedImages": inlined_map
            },
        })
        py_expected.append((
            "md:full_md",
            build_sandboxed_markdown_srcdoc(md_doc, inlined_images=inlined_map),
        ))
        md_edge = ("# 🚀\npara line\n| H1 | H2 |\n| --- | --- |\n| v1 | v2 |\n"
                   "unclosed `code !notimg **star ~~tilde *em "
                   "[a\\[b\\]](<https://ex.com/a\\)b>) "
                   "[a[b]](https://ok.com) ![img](unclosed\n"
                   "![empty](./empty.png)\n")
        parity_cases.append({
            "op": "md",
            "name": "md_edges",
            "input": md_edge,
            "options": {
                "inlinedImages": {
                    "./empty.png": ""
                }
            },
        })
        py_expected.append((
            "md:md_edges",
            build_sandboxed_markdown_srcdoc(md_edge,
                                            inlined_images={"./empty.png": ""}),
        ))

        # 4. Markdown object-entry `inlinedImages`, invalid data URIs & `## C#`.
        md_obj_input = (
            "## C#\n\n## C #\n\n"
            "[empty]() [titled](https://example.com \"t\") *lone\n\n"
            "![ok](./a.png) ![bad](./b.png) ![cap](./c.png) ![empty](./d.png)\n"
        )
        md_obj_map = {
            "./a.png": {
                "dataUri": sample_img_uri,
                "reason": "ok",
            },
            "./b.png": {
                "data_uri": "javascript:alert(1)",
                "reason": "ok",
            },
            "./c.png": {
                "dataUri": "",
                "reason": "budget_exceeded",
            },
            "./d.png": "data:image/png;base64,",
        }
        parity_cases.append({
            "op": "md",
            "name": "md_object_entries_and_headings",
            "input": md_obj_input,
            "options": {
                "inlinedImages": md_obj_map
            },
        })
        py_expected.append((
            "md:md_object_entries_and_headings",
            build_sandboxed_markdown_srcdoc(md_obj_input,
                                            inlined_images=md_obj_map),
        ))

        # 5. Generic preview dispatch (`filename`, trailing slash, `mediaType`).
        for fname, txt in (("a.html", "<p>hi</p>"), ("b.svg", "<svg/>"),
                           ("c.md", "# Hi"), ("d.log", "x < y 🚀"),
                           ("dir.html/", "<p>raw</p>"), ("dir.svg\\",
                                                         "<svg/>")):
            parity_cases.append({
                "op": "preview",
                "name": f"prev_{fname}",
                "input": txt,
                "options": {
                    "filename": fname
                },
            })
            py_expected.append((
                f"preview:{fname}",
                build_sandboxed_preview_srcdoc(txt, filename=fname),
            ))
        for mtype, txt in (
            ("text/html", "<p>typed</p>"),
            ("image/svg+xml", "<svg><circle r='2'/></svg>"),
            ("text/markdown", "## C#\n"),
            ("text/plain", "<tag>"),
        ):
            parity_cases.append({
                "op": "preview",
                "name": f"prev_mt_{mtype}",
                "input": txt,
                "options": {
                    "mediaType": mtype
                },
            })
            py_expected.append((
                f"preview_mt:{mtype}",
                build_sandboxed_preview_srcdoc(txt, media_type=mtype),
            ))

        # 6. Direct CSS & UTF-8 Base64 parity.
        for cname, css in (
            ("safe_frag", "path{marker-end:url(#arr);fill:url('#g');}"),
            ("evil_url", "a{bg:url(https://evil.example/x);"
             "y:u\\72 l(http://evil.example);}"),
            ("import_escape", "@\\69 mport 'x.css'; .a{content:'<';}"),
            ("nl_bad_string",
             "a{content:'unclosed\n@import 'https://evil.example/nl.css';}"),
            ("cr_hex_term", "a{bg:u\\72\rl(https://evil.example/r.png);}"),
            ("image_set_and_src",
             "a{b:image-set('https://evil.example/a.png' 1x);"
             "c:-webkit-image-set(url(https://evil.example/b.png) 1x);"
             "d:src('https://evil.example/c.woff2');}"),
            ("nested_expr_and_comment_prop", "a{x:expression(alert(1));"
             "behavior/*c*/:url(https://evil.example/x.htc);"
             "-moz-binding/*c*/:url(https://evil.example/m.xml);color:red}"),
            ("backslash_nl", "a{b:u\\\nrl(https://evil.example/x);}\\\n"
             "@import 'https://evil.example/y.css';"),
        ):
            parity_cases.append({"op": "css", "name": cname, "input": css})
            py_expected.append((f"css:{cname}", sanitize_css_text(css, spec)))

        for bname, txt in (
            ("empty", ""),
            ("ascii", "hello"),
            ("math", "∀x ∈ 𝔸: 𝑥 → y ∧ ∨ ≤ ↦ 测试_🚀_é"),
            ("lone_sur", "a\ud800x\udfffb"),
        ):
            parity_cases.append({"op": "b64", "name": bname, "input": txt})
            py_expected.append((f"b64:{bname}", encode_utf8_base64(txt)))

        req_payload = json.dumps(
            {
                "bundle": bundle,
                "clientJsPath": str(get_client_js_path().absolute()),
                "specDict": spec_dict,
                "cases": parity_cases,
            },
            ensure_ascii=True,
        )
        proc = subprocess.run(
            [node_bin, "-e", _NODE_PARITY_DRIVER],
            input=req_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node parity runner failed (rc={proc.returncode}):\n{proc.stderr}",
        )
        js_outputs = json.loads(proc.stdout)
        self.assertEqual(len(js_outputs), len(py_expected))
        self.assertGreaterEqual(len(py_expected), 130)

        for (label, py_out), js_out in zip(py_expected, js_outputs):
            self.assertEqual(
                js_out,
                py_out,
                f"Python vs JS parity mismatch for {label}:\n"
                f"PY: {py_out!r}\nJS: {js_out!r}",
            )

    def test_svg_presentation_comments_blocked_funcs_and_select_mode(
        self,) -> None:
        # Comment-split url() and CSS image functions must be dropped.
        for name, html in (
            ("filter_comment",
             '<svg><rect filter="url/**/(https://evil.example/f.svg#x)"/></svg>'
            ),
            ("cursor_imageset",
             "<svg><rect cursor=\"image-set('https://evil.example/c.cur' 1x), pointer\"/></svg>"
            ),
            ("stroke_webkit",
             "<svg><path stroke=\"-webkit-image-set('https://evil.example/s.png' 1x)\"/></svg>"
            ),
            ("fill_src",
             "<svg><path fill=\"src('https://evil.example/p.svg#g')\"/></svg>"
            ),
        ):
            with self.subTest(case=name):
                out = build_sandboxed_html_srcdoc(html)
                self.assertNotIn("evil.example", out)

        # Self-closing foreign <style/> canonicalizes to <style></style>.
        out_sc = build_sandboxed_html_srcdoc("<svg><style/></svg>")
        self.assertIn("<svg><style></style></svg>", out_sc)

        # WHATWG §13.2.6.4.16 "in select": ignore <svg>/<math>, pop <select> on
        # <input>/<select>/<keygen>/<textarea> so following <style/> sanitizes CSS.
        payload = (
            "<select><svg><input><style/>"
            '@import "https://evil.example/leak.css"; '
            "body{background:url(https://evil.example/bg.png);}"
            "</style></svg></select>"
        )
        out_sel = build_sandboxed_html_srcdoc(payload)
        self.assertNotIn("evil.example", out_sel)
        self.assertIn("blocked-import", out_sel)
        self.assertIn("</select>", out_sel)

        # Nested <select> inside <select> closes the open <select> cleanly.
        nested_sel = build_sandboxed_html_srcdoc(
            "<select><select><svg><rect/></svg>")
        self.assertIn("<select></select><svg><rect/></svg>", nested_sel)

        # Rich error message for unsupported media_type lists allowed types.
        with self.assertRaises(ValueError) as err_ctx:
            build_sandboxed_preview_srcdoc("x", media_type="application/pdf")
        self.assertIn("text/html", str(err_ctx.exception))
        self.assertIn("omit media_type", str(err_ctx.exception))

        # Verify byte-for-byte Python-vs-JS parity on the new edge cases.
        node_bin = shutil.which("node")
        if node_bin is None:
            return
        bundle = render_preview_sandbox_js()
        spec_dict = load_whatwg_sandbox_spec_dict()
        cases = [
            {"op": "html", "name": "sel_svg", "input": payload},
            {"op": "html", "name": "sc_style", "input": "<svg><style/></svg>"},
            {
                "op": "html",
                "name": "filter_cmt",
                "input": '<svg><rect filter="url/**/(https://evil.example/f.svg#x)"/></svg>',
            },
            {
                "op": "html",
                "name": "cursor_imgset",
                "input": "<svg><rect cursor=\"image-set('https://evil.example/c.cur' 1x), pointer\"/></svg>",
            },
            {
                "op": "html",
                "name": "nested_sel",
                "input": "<select><select><svg><rect/></svg>",
            },
        ]
        req = json.dumps({
            "bundle": bundle,
            "clientJsPath": str(get_client_js_path().absolute()),
            "specDict": spec_dict,
            "cases": cases,
        })
        proc = subprocess.run(
            [node_bin, "-e", _NODE_PARITY_DRIVER],
            input=req,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        js_out = json.loads(proc.stdout)
        for c, got in zip(cases, js_out):
            self.assertEqual(got, build_sandboxed_html_srcdoc(c["input"]))


if __name__ == "__main__":
    unittest.main()
