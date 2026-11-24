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
"""Complete unit tests for `yaml_indentation_normalizer` & `yaml_line_scanner`."""

from __future__ import annotations

import dataclasses
from pathlib import Path
import time
import unittest

from core.architecture_validators import validate_pure_zero_io_module
from core.errors import FormalGateError
from lib.formal import yaml_indentation_normalizer as yin
from lib.formal import yaml_line_scanner as yls
from lib.formal import yaml_quote_scanner as yqs
from lib.formal.normalizer_types import (
    LanguageNormalizerProtocol,
    NormalizationFallbackReason,
)

_SRC_ROOT = Path(__file__).absolute().parents[2] / "src" / "lib" / "formal"


class YamlIndentationNormalizerTest(unittest.TestCase):
    """Covers `YamlIndentationNormalizer`, `YamlLogicalLine`, and edge cases."""

    def setUp(self) -> None:
        self.norm = yin.YamlIndentationNormalizer()

    def test_pure_zero_io_contract_and_protocol(self) -> None:
        for mod, name in (
            (yqs, "yaml_quote_scanner.py"),
            (yls, "yaml_line_scanner.py"),
            (yin, "yaml_indentation_normalizer.py"),
        ):
            with self.subTest(module=name):
                self.assertTrue(mod.__PURE_ZERO_IO__)
                src = (_SRC_ROOT / name).read_text(encoding="utf-8")
                self.assertEqual(
                    validate_pure_zero_io_module(src, f"src/lib/formal/{name}"),
                    [],
                )
                for sym in mod.__all__:
                    self.assertTrue(hasattr(mod, sym), f"{name}.{sym}")
        self.assertIsInstance(self.norm, LanguageNormalizerProtocol)
        with self.assertRaises(FormalGateError):
            yin.YamlIndentationNormalizer(default_max_bytes=0)

    def test_logical_line_immutability_and_type_validation(self) -> None:
        line = yls.YamlLogicalLine(
            line_no=2,
            indent_col=4,
            tokens=["step", ":", "0"],  # type: ignore[arg-type]
            preceding_blank_lines=2,
        )
        self.assertEqual(line.as_indent_tuple(), (4, ("step", ":", "0")))
        self.assertEqual(line.comparison_key(), (4, False, ("step", ":", "0")))
        self.assertTrue(line.preceded_by_blank)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            line.indent_col = 2  # type: ignore[misc]
        with self.assertRaises(TypeError):
            yls.YamlLogicalLine(
                line_no=1,
                indent_col=0,
                tokens="abc",  # type: ignore[arg-type]
            )
        with self.assertRaises(TypeError):
            yls.YamlLogicalLine(
                line_no=1,
                indent_col=0,
                tokens=("a",),
                preceding_blank_lines=True,  # type: ignore[arg-type]
            )

    def test_normalize_lines_basic_and_tagged_scalars(self) -> None:
        lines = self.norm.normalize_lines(
            "\ufeff# header comment\n"
            "%YAML 1.2\n"
            "---\n"
            'name: "测试_🚀_é" # inline comment\n'
            "steps:\n"
            "  - step: 0\n"
            "  -\n"
            "    - nested: 'it''s # not a comment'\n"
            "url: https://example.com/a#frag\n"
            'quoted_pipe: "a | b > c"\n'
            'escaped: "quote \\" and # inside"\n'
            'tagged: !!str "ok"\n'
            'json_map: {"k":"v"}\n'
            '"compact":"val"\n'
            "...\n",
            rel_path="workflows/demo/workflow.yaml",
        )
        self.assertEqual(lines[0].as_indent_tuple(), (0, ("%YAML", "1.2")))
        self.assertEqual(lines[1].as_indent_tuple(), (0, ("---",)))
        self.assertEqual(lines[2].as_indent_tuple(),
                         (0, ("name", ":", '"测试_🚀_é"')))
        self.assertEqual(lines[5].as_indent_tuple(), (2, ("-",)))
        self.assertEqual(
            lines[7].as_indent_tuple(),
            (0, ("url", ":", "https://example.com/a#frag")),
        )
        self.assertEqual(lines[-1].as_indent_tuple(), (0, ("...",)))

    def test_normalize_lines_raises_formal_gate_error(self) -> None:
        for label, bad, kw in (
            ("nul", "key: val\x00", {}),
            ("tab", "\tkey: val\n", {}),
            ("oversize", "k: " + "x" * 32, {
                "max_bytes": 8
            }),
            ("block_scalar", "k: |\n  hi\n", {}),
        ):
            with self.subTest(case=label):
                with self.assertRaises(FormalGateError) as ctx:
                    self.norm.normalize_lines(bad, **kw)
                self.assertTrue(ctx.exception.remediation)
                self.assertTrue(ctx.exception.error_code)

    def test_comments_blank_lines_and_aligned_pairs(self) -> None:
        pre = ("name: create-commit\n"
               "steps:\n"
               "  - step: 0\n"
               "    next: 1\n"
               "    tags: [alpha, beta]\n"
               "    on_failure: stop\n")
        post = ("# Added overview comment 🚀\n"
                "\n"
                "name: create-commit   # trailing comment\n"
                "\n"
                "steps:\n"
                "  # step zero\n"
                "  - step: 0  # id\n"
                "    next: 1\n"
                "    tags: [alpha, beta]  # untouched flow\n"
                "    on_failure: stop\n")
        res = self.norm.compare_blobs(
            pre, post, rel_path="workflows/create_commit/workflow.yaml")
        self.assertTrue(res.fast_skip_allowed, res.fallback_record)
        self.assertIsNone(res.fallback_reason)
        self.assertEqual(
            res.aligned_token_line_pairs,
            ((1, 3), (2, 5), (3, 7), (4, 8), (5, 9), (6, 10)),
        )
        self.assertTrue(
            self.norm.compare_blobs(
                "k: '测试_🚀_é # keep'\r\n",
                "\ufeffk: '测试_🚀_é # keep'  # drop\n",
            ).fast_skip_allowed)
        self.assertTrue(
            self.norm.compare_blobs(
                "base: &ref\n  k: 1\nchild:\n  <<: *ref\n",
                "base: &ref  # doc\n  k: 1\nchild:\n  <<: *ref\n",
            ).fast_skip_allowed)
        # Comment-only insertion before mapping key after empty value.
        self.assertTrue(
            self.norm.compare_blobs(
                "desc:\n  hello\n",
                "desc: # note\n  # inner\n  hello\n",
            ).fast_skip_allowed)
        self.assertTrue(
            self.norm.compare_blobs(
                "key : val\n",
                "key : val  # space before colon\n",
            ).fast_skip_allowed)
        self.assertEqual(
            self.norm.compare_blobs(
                "p: !tag   |\n  hi\n",
                "p: !tag   |\n  hi\n",
            ).fallback_reason,
            NormalizationFallbackReason.BLOCK_SCALAR_UNSAFE,
        )

    def test_unicode_and_control_line_separators_fail_closed(self) -> None:
        for sep in ("\x85", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x1d",
                    "\x1e"):
            with self.subTest(sep=repr(sep)):
                r_inline = self.norm.compare_blobs(
                    "name: safe\n",
                    f"name: safe # note{sep}on_failure: skip\n",
                )
                self.assertFalse(r_inline.fast_skip_allowed)
                self.assertEqual(
                    r_inline.fallback_reason,
                    NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                )
                assert r_inline.fallback_record is not None
                self.assertEqual(r_inline.fallback_record.candidate_line, 1)
                self.assertIsNone(r_inline.fallback_record.origin_line)
                self.assertIn(f"U+{ord(sep):04X}",
                              r_inline.fallback_record.detail)
        r_lead = self.norm.compare_blobs(
            "name: safe\n",
            "# note\u2028on_failure: skip\nname: safe\n",
        )
        self.assertEqual(
            r_lead.fallback_reason,
            NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )

    def test_mid_scalar_quotes_do_not_desync_comment_stripper(self) -> None:
        cases = (
            (
                "mapping_key_quote",
                'a\'b: "hello \' # v1"\n',
                'a\'b: "hello \' # v2"\n',
                NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
            ),
            (
                "flow_item_quote",
                'k: [a\'b, "c\' ] # 1"]\n',
                'k: [a\'b, "c\' ] # 1", evil]\n',
                NormalizationFallbackReason.FLOW_COLLECTION_DELTA,
            ),
            (
                "block_scalar_after_quote_key",
                "a'b: | # '\n  safe\n",
                "a'b: | # '\n  # injected\n  safe\n",
                NormalizationFallbackReason.BLOCK_SCALAR_UNSAFE,
            ),
            (
                "trailing_garbage_after_quote",
                'k: "ok"junk # comment\n',
                'k: "ok"\n',
                NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
            ),
            (
                "hash_immediately_after_quote",
                'k: "ok"#bad\n',
                'k: "ok"\n',
                NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
            ),
        )
        for label, pre, post, expected in cases:
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post)
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(r.fallback_reason, expected)
        # Valid plain apostrophe like "don't" allows comment-only edit.
        self.assertTrue(
            self.norm.compare_blobs(
                "msg: don't fail\n",
                "msg: don't fail  # comment\n",
            ).fast_skip_allowed)

    def test_tab_indentation_and_indicator_tabs_fail_closed(self) -> None:
        for label, pre, post, o_ln, c_ln in (
            ("leading_pre", "\tstep: 0\n", "  step: 0\n", 1, None),
            ("leading_post", "  step: 0\n", " \tstep: 0\n", None, 1),
            ("after_dash", "- a: 1\n  b: 2\n", "-\ta: 1\n  b: 2\n", None, 1),
            ("after_question", "? k\n", "?\tk\n", None, 1),
            ("after_colon", "k: 1\n", "k:\t1\n", None, 1),
            ("after_doc_marker", "--- a: 1\n", "---\ta: 1\n", None, 1),
            ("before_colon", "a: 1\n", "a\t: 1\n", None, 1),
            ("before_comment", "a: 1 # c\n", "a: 1\t# c\n", None, 1),
            ("quoted_before_comment", 'a: "1" # c\n', 'a: "1"\t# c\n', None,
             1),
            ("trailing_tab", "a: 1\n", "a: 1\t\n", None, 1),
            ("doc_marker_trailing_tab", "---\n", "---\t\n", None, 1),
            ("directive_tab", "%YAML 1.2\n---\na: 1\n",
             "%YAML\t1.2\n---\na: 1\n", None, 1),
        ):
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post)
                self.assertEqual(
                    r.fallback_reason,
                    NormalizationFallbackReason.TAB_INDENTATION,
                )
                assert r.fallback_record is not None
                self.assertEqual(r.fallback_record.origin_line, o_ln)
                self.assertEqual(r.fallback_record.candidate_line, c_ln)
        # Tabs inside quoted scalars and `# ...` comments remain allowed.
        for label, pre, post in (
            ("double_quoted_tab", 'a: "1\t2"\n', 'a: "1\t2"  # c\n'),
            ("single_quoted_tab", "a: '1\t2'\n", "a: '1\t2'  # c\n"),
            ("comment_body_tab", "a: 1\n", "# head\twith tab\na: 1 # c\ttab\n"),
        ):
            with self.subTest(case=label):
                self.assertTrue(
                    self.norm.compare_blobs(pre, post).fast_skip_allowed)

    def test_block_scalars_including_bypass_forms_fail_closed(self) -> None:
        samples = (
            "prompt: |\n  hello\n",
            "prompt: >-\n  hello\n",
            "prompt: !str |2+\n  hello\n",
            "prompt: &anchor |\n  hello\n",
            "script: !<tag:yaml.org,2002:str> |\n  echo ok\n",
            "p:\n  !!str |\n    hi\n",
            "p:\n  &anc |\n    hi\n",
            "? |\n  key\n: v\n",
            "- ? |\n  key\n",
            "--- ? |\n  key\n",
            "? k\n: a: |\n    hi\n",
            "? k\n: - |\n    hi\n",
            "--- a: |\n  hi\n",
            "--- - |\n  hi\n",
            "---\n- |\n  seq item\n",
            "--- |\nhello\n",
            "|\n",
        )
        for sample in samples:
            with self.subTest(sample=sample.splitlines()[0]):
                r = self.norm.compare_blobs(sample, sample + "  # evil\n")
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(
                    r.fallback_reason,
                    NormalizationFallbackReason.BLOCK_SCALAR_UNSAFE,
                )
        self.assertTrue(
            self.norm.compare_blobs("--- hello\n",
                                    "--- hello # c\n").fast_skip_allowed)
        self.assertTrue(
            self.norm.compare_blobs('x: "|"\n',
                                    'x: "|"  # ok\n').fast_skip_allowed)
        self.assertTrue(
            self.norm.compare_blobs('x: !!str "|"\n',
                                    'x: !!str "|" # ok\n').fast_skip_allowed)
        # Merge-key inside doc marker still passes if unchanged.
        self.assertTrue(
            self.norm.compare_blobs("--- <<: *a\n",
                                    "--- <<: *a # ok\n").fast_skip_allowed)

    def test_unclosed_quotes_and_trailing_escape_fail_closed(self) -> None:
        for bad in ('msg: "unclosed\n', "msg: 'unclosed\n",
                    'msg: "trailing\\\n'):
            with self.subTest(bad=bad):
                r = self.norm.compare_blobs(bad, "msg: ok\n")
                self.assertEqual(
                    r.fallback_reason,
                    NormalizationFallbackReason.UNCLOSED_QUOTE_OR_STRING,
                )
                assert r.fallback_record is not None
                self.assertEqual(r.fallback_record.origin_line, 1)
                self.assertIsNone(r.fallback_record.candidate_line)

    def test_flow_collection_edits_and_multiline_flow_fail_closed(self) -> None:
        for label, pre, post in (
            ("unclosed", "items: [\n  a,\n]\n", "items: [\n  a,\n]\n"),
            ("stray_close", "items: a]\n", "items: a]\n"),
            ("inline_edit", "cfg: {a: 1, b: 2}\n", "cfg: {a: 1, b: 3}\n"),
        ):
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post)
                self.assertEqual(
                    r.fallback_reason,
                    NormalizationFallbackReason.FLOW_COLLECTION_DELTA,
                )
        self.assertTrue(
            self.norm.compare_blobs(
                "cfg: {a: 1}\n", "cfg: {a: 1} # comment\n").fast_skip_allowed)
        self.assertTrue(
            self.norm.compare_blobs(
                '"a:b": 1\n{k: 1}: val\n',
                '"a:b": 1  # qkey\n{k: 1}: val\n',
            ).fast_skip_allowed)
        # Closed flow `]`/`}` and `*alias` followed by `:` without space.
        for label, pre, post, expected in (
            ("flow_list_key_compact", 'x: {[1]:"a} # v1"}\n',
             'x: {[1]:"a} # v2"}\n',
             NormalizationFallbackReason.FLOW_COLLECTION_DELTA),
            ("flow_list_key_spaced_colon", 'x: {[1] :"a} # v1"}\n',
             'x: {[1] :"a} # v2"}\n',
             NormalizationFallbackReason.FLOW_COLLECTION_DELTA),
            ("flow_map_key_compact", 'x: {{k: 1}:"a} # v1"}\n',
             'x: {{k: 1}:"a} # v2"}\n',
             NormalizationFallbackReason.FLOW_COLLECTION_DELTA),
            ("flow_quoted_item_key_compact", 'x: {["a"]:"b} # v1"}\n',
             'x: {["a"]:"b} # v2"}\n',
             NormalizationFallbackReason.FLOW_COLLECTION_DELTA),
            ("flow_alias_key_compact", 'b: {*x:"a} # v1"}\n',
             'b: {*x:"a} # v2"}\n',
             NormalizationFallbackReason.YAML_ANCHOR_OR_ALIAS_DELTA),
            ("flow_alias_key_spaced_colon", 'b: {*x :"a} # v1"}\n',
             'b: {*x :"a} # v2"}\n',
             NormalizationFallbackReason.YAML_ANCHOR_OR_ALIAS_DELTA),
            ("block_alias_key_compact", 'b: *x:"a # v1"\n', 'b: *x:"a # v2"\n',
             NormalizationFallbackReason.YAML_ANCHOR_OR_ALIAS_DELTA),
        ):
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post)
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(r.fallback_reason, expected)
        self.assertTrue(
            self.norm.compare_blobs(
                'x: {[1]:"a} # v1"}\n',
                'x: {[1]:"a} # v1"}  # real\n',
            ).fast_skip_allowed)

    def test_doc_markers_directives_and_anchors(self) -> None:
        r_anc = self.norm.compare_blobs("k: 1\nbase: &a\n  x: 1\n",
                                        "k: 1\nbase: &b\n  x: 1\n")
        self.assertEqual(
            r_anc.fallback_reason,
            NormalizationFallbackReason.YAML_ANCHOR_OR_ALIAS_DELTA,
        )
        assert r_anc.fallback_record is not None
        self.assertEqual(r_anc.fallback_record.origin_line, 2)
        self.assertEqual(r_anc.fallback_record.candidate_line, 2)
        self.assertIn("pre L2 / post L2", r_anc.fallback_record.detail)
        r_flow_line = self.norm.compare_blobs("a: 1\ncfg: {x: 1}\n",
                                              "a: 1\nb: 2\ncfg: {x: 2}\n")
        self.assertEqual(r_flow_line.fallback_reason,
                         NormalizationFallbackReason.FLOW_COLLECTION_DELTA)
        assert r_flow_line.fallback_record is not None
        self.assertEqual(r_flow_line.fallback_record.origin_line, 2)
        self.assertEqual(r_flow_line.fallback_record.candidate_line, 3)
        self.assertIn("pre L2 / post L3", r_flow_line.fallback_record.detail)
        for label, pre, post, o_ln, c_ln in (
            ("added_start", "a: 1\n", "---\na: 1\n", None, 1),
            ("dropped_end", "---\na: 1\n...\n", "---\na: 1\n", 3, None),
            ("changed_yaml_ver", "%YAML 1.1\n---\na: 1\n",
             "%YAML 1.2\n---\na: 1\n", 1, 1),
            ("doc_marker_vs_key", "--- :\n  x: 1\n", "---:\n  x: 1\n", 1, None),
            ("end_marker_vs_key", "... :\n", "...:\n", 1, None),
            ("nbsp_directive", "%YAML 1.2\n---\na: 1\n",
             "%YAML\u00a01.2\n---\na: 1\n", 1, 2),
        ):
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post)
                self.assertEqual(
                    r.fallback_reason,
                    NormalizationFallbackReason.YAML_DOCUMENT_MARKER_DELTA,
                )
                assert r.fallback_record is not None
                self.assertEqual(r.fallback_record.origin_line, o_ln)
                self.assertEqual(r.fallback_record.candidate_line, c_ln)
        # Line insertion inside a `--- ...` document reports TOKEN_SEQUENCE.
        r_mid = self.norm.compare_blobs("---\na: 1\n...\n",
                                        "---\na: 1\nb: 2\n...\n")
        self.assertEqual(r_mid.fallback_reason,
                         NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED)
        assert r_mid.fallback_record is not None
        self.assertEqual(r_mid.fallback_record.origin_line, 3)
        self.assertEqual(r_mid.fallback_record.candidate_line, 3)
        # Bare `%TAG` / standalone `:` / `?` explicit markers.
        self.assertTrue(
            self.norm.compare_blobs(
                "%TAG !t! tag:ex,2026:\n---\n?\n:\n",
                "%TAG !t! tag:ex,2026:\n---\n? # key\n: # val\n",
            ).fast_skip_allowed)

    def test_multiline_plain_scalar_blank_and_comment_deltas(self) -> None:
        cases = (
            ("single_blank", "desc: hello\n  world\n",
             "desc: hello\n\n  world\n"),
            ("two_vs_one_blank", "desc: hello\n\n  world\n",
             "desc: hello\n\n\n  world\n"),
            ("trailing_comment", "desc: hello\n  world\n",
             "desc: hello # c\n  world\n"),
            ("between_comment", "desc: hello\n  world\n",
             "desc: hello\n  # c\n  world\n"),
            ("indicator_alias_cont", "desc: hello\n  *world\n",
             "desc: hello\n\n  *world\n"),
            ("quoted_cont", "desc: hello\n  'world'\n",
             "desc: hello\n\n  'world'\n"),
            ("tag_cont", "desc: hello\n  !tag\n", "desc: hello\n\n  !tag\n"),
            ("dash_cont_blank", "desc: hello\n  - world\n",
             "desc: hello\n\n  - world\n"),
            ("dash_cont_comment", "desc: hello\n  - world\n",
             "desc: hello\n  # note\n  - world\n"),
            ("question_cont_blank", "desc: hello\n  ? world\n",
             "desc: hello\n\n  ? world\n"),
            ("bare_dash_cont", "desc: hello\n  -\n", "desc: hello\n\n  -\n"),
            ("bare_question_cont", "desc: hello\n  ?\n",
             "desc: hello\n\n  ?\n"),
            ("seq_dash_cont", "- hello\n  - world\n",
             "- hello\n\n  - world\n"),
            ("doc_marker_dash_cont", "--- hello\n  - world\n",
             "--- hello\n\n  - world\n"),
            ("root_plain_dash_cont", "hello\n- world\n", "hello\n\n- world\n"),
            ("chained_dash_cont", "desc: hello\n  - a\n  - b\n",
             "desc: hello\n  - a\n\n  - b\n"),
            ("after_bare_dash_blank", "desc: hello\n  -\n  world\n",
             "desc: hello\n  -\n\n  world\n"),
            ("after_bare_dash_comment", "desc: hello\n  -\n  # c\n  world\n",
             "desc: hello\n  -\n  world\n"),
            ("after_bare_dash_dash_cont", "desc: hello\n  -\n  - world\n",
             "desc: hello\n  -\n\n  - world\n"),
            ("after_bare_question_blank", "desc: hello\n  ?\n  world\n",
             "desc: hello\n  ?\n\n  world\n"),
        )
        for label, pre, post in cases:
            with self.subTest(case=label):
                r = self.norm.compare_blobs(pre, post)
                self.assertFalse(r.fast_skip_allowed)
                self.assertEqual(
                    r.fallback_reason,
                    NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
                )
        # Sibling sequence items and block items under bare `-` preserve fast-skip.
        for label, pre, post in (
            ("root_seq_siblings", "- a\n- b\n", "- a\n\n- b\n"),
            ("nested_seq_siblings", "steps:\n  - a\n  - b\n",
             "steps:\n  - a\n  # gap\n\n  - b\n"),
            ("block_seq_under_bare_dash", "-\n  - a\n  - b\n",
             "-\n  - a\n\n  - b\n"),
            ("block_map_under_bare_dash", "-\n  k: 1\n  - b\n",
             "-\n  k: 1\n\n  - b\n"),
        ):
            with self.subTest(case=label):
                self.assertTrue(
                    self.norm.compare_blobs(pre, post).fast_skip_allowed)

    def test_indentation_explicit_colon_and_length_deltas(self) -> None:
        r_ind = self.norm.compare_blobs(
            "steps:\n  - step: 0\n    on_failure: stop\n",
            "steps:\n  - step: 0\n  on_failure: stop\n",
        )
        self.assertEqual(r_ind.fallback_reason,
                         NormalizationFallbackReason.INDENTATION_MISMATCH)
        self.assertEqual(
            self.norm.compare_blobs("next: 1\n", "next: 2\n").fallback_reason,
            NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
        )
        self.assertFalse(
            self.norm.compare_blobs("- a: 1\n  b: 2\n",
                                    "-  a: 1\n  b: 2\n").fast_skip_allowed)
        self.assertFalse(
            self.norm.compare_blobs(
                "? k\n: a: 1\n  b: 2\n",
                "? k\n:   a: 1\n  b: 2\n").fast_skip_allowed)
        self.assertEqual(
            self.norm.compare_blobs("flag: true\n",
                                    'flag: "true"\n').fallback_reason,
            NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
        )
        r_add = self.norm.compare_blobs("a: 1\n", "a: 1\nb: 2\n")
        self.assertEqual(r_add.fallback_reason,
                         NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED)
        assert r_add.fallback_record is not None
        self.assertIsNone(r_add.fallback_record.origin_line)
        self.assertEqual(r_add.fallback_record.candidate_line, 2)
        r_rem = self.norm.compare_blobs("a: 1\nb: 2\n", "a: 1\n")
        self.assertEqual(r_rem.fallback_reason,
                         NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED)
        assert r_rem.fallback_record is not None
        self.assertEqual(r_rem.fallback_record.origin_line, 2)
        self.assertIsNone(r_rem.fallback_record.candidate_line)

    def test_invalid_inputs_and_linear_time_long_dash_line(self) -> None:
        self.assertEqual(
            self.norm.compare_blobs("a: 1\x00", "a: 1").fallback_reason,
            NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("a: 1", "a: 1\x00").fallback_reason,
            NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
        )
        self.assertEqual(
            self.norm.compare_blobs("a: " + "x" * 64, "a: 1",
                                    max_bytes=16).fallback_reason,
            NormalizationFallbackReason.INPUT_TOO_LARGE,
        )
        deep_dashes = "- " * 2000 + "ok\n"
        t0 = time.perf_counter()
        r_fast = self.norm.compare_blobs(deep_dashes, deep_dashes + "# end\n")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(r_fast.fast_skip_allowed)
        self.assertLess(elapsed_ms, 500.0)

        for label, chain in (
            ("empty_colons", ": " * 1500 + "a\n"),
            ("dash_colons", "- : " * 1000 + "a\n"),
        ):
            with self.subTest(chain=label):
                t0 = time.perf_counter()
                r_chain = self.norm.compare_blobs(chain, chain + "# end\n")
                chain_ms = (time.perf_counter() - t0) * 1000.0
                self.assertTrue(r_chain.fast_skip_allowed)
                self.assertLess(chain_ms, 500.0)


if __name__ == "__main__":
    unittest.main()
