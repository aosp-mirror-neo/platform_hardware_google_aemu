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
"""Unit tests for `state_surface_tokens` and `state_surface_py_tokens`."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import tokenize
import unittest
from unittest.mock import patch

from lib.formal import (
    state_surface_py_tokens as ss_py_tok,
    state_surface_tokens as ss_tok,
)
from lib.formal.state_surface import analyze_state_surface


@contextlib.contextmanager
def _patch_pre312_fstring_tokens(
    lit: str,
    end_pos: tuple[int, int],
) -> Iterator[None]:
    """Simulates pre-3.12 single-`STRING` f-string tokenization on `x = ...`."""
    real_gen = tokenize.generate_tokens

    def _fake_gen(readline):
        lines: list[str] = []
        try:
            while True:
                chunk = readline()
                if not chunk:
                    break
                lines.append(chunk)
        except StopIteration:
            pass
        text = "".join(lines)
        if text.startswith("x = f"):
            end_ln, end_col = end_pos
            return iter((
                tokenize.TokenInfo(tokenize.NAME, "x", (1, 0), (1, 1), text),
                tokenize.TokenInfo(tokenize.OP, "=", (1, 2), (1, 3), text),
                tokenize.TokenInfo(tokenize.STRING, lit, (1, 4), end_pos, text),
                tokenize.TokenInfo(tokenize.NEWLINE, "\n", end_pos,
                                   (end_ln, end_col + 1), text),
                tokenize.TokenInfo(tokenize.ENDMARKER, "", (end_ln + 1, 0),
                                   (end_ln + 1, 0), ""),
            ))
        return real_gen(iter(lines).__next__)

    with patch.object(ss_py_tok.tokenize,
                      "generate_tokens",
                      side_effect=_fake_gen):
        yield


class StateSurfaceTokensTest(unittest.TestCase):
    """Covers token projections, comment stripping, and f-string scanning."""

    def test_extract_non_comment_lines_rejects_nul_and_oversize(self) -> None:
        self.assertIsNone(ss_tok.extract_non_comment_lines("a\x00b", "a.py"))
        self.assertIsNone(
            ss_tok.extract_non_comment_lines("x" * 200, "a.py", max_bytes=10))

    def test_strip_comments_fallback_escaped_quote_before_hash(self) -> None:
        self.assertEqual(
            ss_tok.strip_comments_fallback('a = "x \\" # y" # real\n',
                                           rel_path="a.sh"),
            {1: 'a = "x \\" # y"'},
        )

    def test_fallback_cpp_digit_separator_and_nested_block_comments(
            self) -> None:
        cpp_map = ss_tok.strip_comments_fallback(
            "const int k = 1'000'000; // absl::Mutex\nint y = 2;\n",
            rel_path="a.cc",
        )
        self.assertEqual(cpp_map, {
            1: "const int k = 1'000'000;",
            2: "int y = 2;"
        })

        for ext in (".kt", ".rs"):
            with self.subTest(ext=ext):
                nested = ss_tok.strip_comments_fallback(
                    "/* outer /* inner */ absl::Mutex */\nval x = 1\n",
                    rel_path=f"a{ext}",
                )
                self.assertEqual(nested, {2: "val x = 1"})

    def test_kotlin_interpolation_and_multiline_opaque_projection(self) -> None:
        kt_src = ('val a = "s=$sessionState"\n'
                  'val b = """x=${mapOf("k" to 1).size + sessionEpoch}"""\n')
        kt_map = ss_tok.extract_non_comment_lines(kt_src, "pkg/A.kt")
        self.assertIsNotNone(kt_map)
        self.assertIn("sessionState", kt_map[1])
        self.assertIn("sessionEpoch", kt_map[2])

        js_src = "const s = `line1\nline2\n${sessionEpoch}`;\nconst ok = 1;\n"
        js_map = ss_tok.extract_non_comment_lines(js_src, "ui/a.ts")
        self.assertIsNotNone(js_map)
        self.assertNotIn("sessionEpoch", js_map.get(1, ""))
        self.assertIn("sessionEpoch", js_map.get(3, ""))

    def test_python_unicode_line_separator_and_yaml_apostrophe(self) -> None:
        py_src = 'msg = "hi\\u2028there"\n# pad\nlock = threading.Lock()\n'
        py_src = py_src.replace("\\u2028", "\u2028")
        py_map = ss_tok.extract_non_comment_lines(py_src, "src/a.py")
        self.assertIsNotNone(py_map)
        self.assertIn("threading.Lock", py_map.get(3, ""))

        wf_src = "steps:\n  - name: don't fail # next: 99\n"
        wf_map = ss_tok.extract_non_comment_lines(
            wf_src, "workflows/demo/workflow.yaml")
        self.assertIsNotNone(wf_map)
        self.assertIn("don't fail", wf_map[2])
        self.assertNotIn("99", wf_map[2])

    def test_scan_comment_line_strips_cpp_and_hash_comments(self) -> None:
        self.assertEqual(
            ss_tok.scan_comment_line(
                "int x = 1; // absl::Mutex",
                hash_comments=False,
            ),
            ("int x = 1; ", 0),
        )
        self.assertEqual(
            ss_tok.scan_comment_line(
                's = "a // b" /* c */ # not hash',
                hash_comments=False,
            ),
            ('s = "a // b"  # not hash', 0),
        )
        self.assertEqual(
            ss_tok.scan_comment_line(
                'v = "x # keep" # strip',
                hash_comments=True,
            ),
            ('v = "x # keep" ', 0),
        )

    def test_ts_template_interpolation_strips_comments(self) -> None:
        ts_src = ("const s = `${ /* absl::Mutex */ sessionEpoch "
                  "// std::mutex\n}`;\n")
        ts_map = ss_tok.extract_non_comment_lines(ts_src, "ui/a.ts")
        self.assertIsNotNone(ts_map)
        self.assertIn("sessionEpoch", ts_map[1])
        self.assertNotIn("absl::Mutex", ts_map[1])
        self.assertNotIn("std::mutex", ts_map[1])

    def test_ts_template_unclosed_block_comment_in_interpolation(self) -> None:
        ts_unclosed = "const s = `${sessionEpoch /* unclosed`;\n"
        ts_unclosed_map = ss_tok.extract_non_comment_lines(
            ts_unclosed, "ui/b.ts")
        self.assertIsNotNone(ts_unclosed_map)
        self.assertIn("sessionEpoch", ts_unclosed_map[1])

    def test_python_fstring_literal_masked_while_expr_projected(self) -> None:
        fstr_src = ('import threading\n'
                    'def fn(x):\n'
                    '    a = f"absl::Mutex {x}"\n'
                    '    b = f"ok {threading.Lock()!r:>10}"\n')
        fstr_map = ss_tok.extract_non_comment_lines(fstr_src, "src/f.py")
        self.assertIsNotNone(fstr_map)
        self.assertNotIn("absl::Mutex", fstr_map.get(3, ""))
        self.assertIn("threading.Lock", fstr_map.get(4, ""))

    def test_pre312_single_line_fstring_masks_lit_and_projects_expr(
            self) -> None:
        lit = 'f"absl::Mutex {{skip}} {threading.Lock()!r:>10}"'
        src = f"x = {lit}\n"
        with _patch_pre312_fstring_tokens(lit, (1, 4 + len(lit))):
            proj = ss_py_tok.project_python_lines(src)
        self.assertIsNotNone(proj)
        self.assertNotIn("absl::Mutex", proj[1])
        self.assertNotIn("skip", proj[1])
        self.assertIn("threading.Lock()", proj[1])

    def test_pre312_multiline_fstring_preserves_line_numbers(self) -> None:
        lit = ('f"""\n'
               '    {\n'
               '        threading.Lock()\n'
               '    }\n'
               '"""')
        src = f"x = {lit}\n"
        with _patch_pre312_fstring_tokens(lit, (5, 3)):
            proj = ss_py_tok.project_python_lines(src)
        self.assertIsNotNone(proj)
        self.assertNotIn("threading.Lock", proj.get(1, ""))
        self.assertNotIn("threading.Lock", proj.get(2, ""))
        self.assertIn("threading.Lock()", proj.get(3, ""))

    def test_parse_and_tokenize_python_and_scan_quoted_step(self) -> None:
        parsed = ss_py_tok.parse_and_tokenize_python("x = 1\r\ny = 2\r\n")
        self.assertIsNotNone(parsed)
        _, raw_lines, tokens = parsed
        self.assertEqual(raw_lines, ("x = 1", "y = 2"))
        self.assertTrue(any(t.string == "y" for t in tokens))
        self.assertIsNone(ss_py_tok.parse_and_tokenize_python("def broken(:"))

        nxt, ln, q, chunk = ss_py_tok.scan_quoted_step('"""hi"""',
                                                       0,
                                                       1,
                                                       None,
                                                       quotes=('"', "'"),
                                                       allow_triple=True)
        self.assertEqual((nxt, ln, q, chunk), (3, 1, '"""', '"""'))

    def test_tsx_multiline_template_with_block_comment_marker(self) -> None:
        pre_tsx = ("const banner = `line1\n"
                   "/* literal inside template */\n"
                   "line3`;\n"
                   "s.setState(0);\n")
        post_tsx = ("const banner = `line1\n"
                    "/* literal inside template */\n"
                    "line3`;\n"
                    "s.setState(n);\n")
        tsx_map = ss_tok.extract_non_comment_lines(post_tsx, "ui/App.tsx")
        self.assertIsNotNone(tsx_map)
        self.assertIn("s.setState(n);", tsx_map.get(4, ""))

        diff = ("diff --git a/ui/App.tsx b/ui/App.tsx\n"
                "--- a/ui/App.tsx\n"
                "+++ b/ui/App.tsx\n"
                "@@ -4 +4 @@\n"
                "-s.setState(0);\n"
                "+s.setState(n);\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"ui/App.tsx": pre_tsx},
            post_texts={"ui/App.tsx": post_tsx},
        )
        dec = verdict.decision_for("ui/App.tsx")
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.matched_ring, "ring1")
        self.assertIn("state_machine", dec.matched_tokens)

    def test_rust_raw_string_and_lifetime_with_block_comment_marker(
            self) -> None:
        pre_rs = ("fn apply<'a>(s: &'a mut State) {\n"
                  "  let banner = r##\"line1\n"
                  "/* literal inside rust raw string \"#\n"
                  "line3\"##;\n"
                  "  s.set_state(0);\n"
                  "}\n")
        post_rs = ("fn apply<'a>(s: &'a mut State) {\n"
                   "  let banner = r##\"line1\n"
                   "/* literal inside rust raw string \"#\n"
                   "line3\"##;\n"
                   "  s.set_state(n);\n"
                   "}\n")
        rs_map = ss_tok.extract_non_comment_lines(post_rs, "src/lib.rs")
        self.assertIsNotNone(rs_map)
        self.assertIn("s.set_state(n);", rs_map.get(5, ""))

        diff = ("diff --git a/src/lib.rs b/src/lib.rs\n"
                "--- a/src/lib.rs\n"
                "+++ b/src/lib.rs\n"
                "@@ -5 +5 @@\n"
                "-  s.set_state(0);\n"
                "+  s.set_state(n);\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"src/lib.rs": pre_rs},
            post_texts={"src/lib.rs": post_rs},
        )
        dec = verdict.decision_for("src/lib.rs")
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.matched_ring, "ring1")
        self.assertIn("state_machine", dec.matched_tokens)

    def test_unclosed_block_comment_at_eof_returns_none_and_fails_closed(
            self) -> None:
        self.assertIsNone(
            ss_tok.strip_comments_fallback("let x = 1;\n/* unclosed\n",
                                           rel_path="src/bad.rs"))
        self.assertIsNone(
            ss_tok.extract_non_comment_lines(
                "/* outer /* inner */ still open\nlet x = 1;\n",
                "src/nested.rs",
            ))
        diff = ("diff --git a/ui/bad.tsx b/ui/bad.tsx\n"
                "--- a/ui/bad.tsx\n"
                "+++ b/ui/bad.tsx\n"
                "@@ -1 +1 @@\n"
                "-const x = 1;\n"
                "+const x = 2;\n")
        verdict = analyze_state_surface(
            diff,
            pre_texts={"ui/bad.tsx": "const x = 1;\n/* unclosed\n"},
            post_texts={"ui/bad.tsx": "const x = 2;\n"},
        )
        dec = verdict.decision_for("ui/bad.tsx")
        self.assertEqual(dec.disposition, "stateful")
        self.assertEqual(dec.matched_ring, "ring2")
        self.assertEqual(dec.diff_tier, "tier_d")
        self.assertIn("unreadable_input_fail_closed", dec.matched_tokens)
        self.assertIn("INVALID_INPUT", dec.fail_closed_detail)


if __name__ == "__main__":
    unittest.main()
