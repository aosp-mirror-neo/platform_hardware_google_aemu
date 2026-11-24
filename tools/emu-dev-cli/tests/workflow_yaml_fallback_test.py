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
"""Differential and boundary tests for `lib.workflow_yaml_fallback`."""

from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any, TypeVar
import unittest
from unittest import mock
import yaml

from lib import workflow_state_summary as wss
from lib import workflow_yaml_fallback as yaml_fb
from workflows.core.state_store import StateYamlDumper

_T = TypeVar("_T")


def _require(test_case: unittest.TestCase, value: _T | None) -> _T:
    """Asserts `value` is not `None` and narrows its static type."""
    test_case.assertIsNotNone(value)
    if value is None:  # pragma: no cover - unreachable after assertIsNotNone
        raise AssertionError("Expected non-None value")
    return value


class DifferentialYamlFallbackTest(unittest.TestCase):
    """Enforces parity between `StateYamlDumper` and the stdlib fallback."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wss_yaml_fb_test_")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)

    def _assert_differential_parity(self, payload: dict[str, Any],
                                    name: str) -> None:
        state_file = self.tmp_dir / f"wf-{name}" / f"STATE-{name}.yaml"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        dumped = yaml.dump(
            payload,
            Dumper=StateYamlDumper,
            sort_keys=False,
            default_flow_style=False,
        )
        state_file.write_text(dumped, encoding="utf-8")

        pyyaml_summary = _require(
            self,
            wss.extract_workflow_summary(state_file,
                                         include_sub_workflows=True),
        )
        with mock.patch.object(wss, "_yaml", None):
            fallback_summary = _require(
                self,
                wss.extract_workflow_summary(state_file,
                                             include_sub_workflows=True),
            )
        self.assertEqual(fallback_summary,
                         pyyaml_summary,
                         msg=f"mismatch on {name}")

    def test_differential_parity_across_core_state_yaml_dumper_payloads(
        self,) -> None:
        cases: dict[str, dict[str, Any]] = {
            "step_zero_in_place_call_stack": {
                "state": "RUNNING",
                "step": 0,
                "retries": 0,
                "stuck_reason": "",
                "created_at_ns": 1_700_000_000_000_000_000,
                "metadata": {
                    "conversation_id": "conv:abc-123:xyz",
                    "url": ("https://googleplex-android-review"
                            ".googlesource.com/c/1234"),
                    "_call_stack": ["root-frame"],
                },
            },
            "multiline_stuck_reason_and_null_coercions": {
                "state": "STUCK",
                "step": 2,
                "retries": 3,
                "stuck_reason": "Line 1: failed\nLine 2: exit code 1\n",
                "created_at_ns": 1_700_000_000_123_456_789,
                "metadata": {
                    "conversation_id": None,
                    "custom_title": "Fix: colon 'quoted' \"value\"",
                    "_call_stack": [],
                },
            },
            "nested_sub_workflow_call_stack_and_parent": {
                "state": "RETRY",
                "step": 1,
                "retries": 2,
                "stuck_reason": "transient: timeout",
                "metadata": {
                    "conversation_id": "conv-nested",
                    "_parent_state_id": "parent-abc",
                    "_call_stack": ["frame-0", "frame-1"],
                },
            },
            "multi_frame_call_stack_without_parent_id": {
                "state": "RUNNING",
                "step": 1,
                "retries": 0,
                "stuck_reason": "",
                "metadata": {
                    "conversation_id": "conv-stack-only",
                    "_call_stack": ["root", "child"],
                },
            },
            "multi_frame_dict_call_stack": {
                "state": "RUNNING",
                "step": 1,
                "retries": 0,
                "stuck_reason": "",
                "metadata": {
                    "conversation_id":
                        "conv-dict-stack",
                    "_call_stack": [
                        {
                            "workflow": "parent",
                            "step": 0
                        },
                        {
                            "workflow": "child",
                            "step": 1
                        },
                    ],
                },
            },
            "wrapped_quoted_call_stack_items": {
                "state": "RUNNING",
                "step": 1,
                "retries": 0,
                "stuck_reason": "",
                "metadata": {
                    "conversation_id":
                        "conv-wrapped-stack",
                    "_call_stack": [
                        "frame0: " + ("alpha beta gamma " * 6).strip(),
                        "frame1: " + ("delta epsilon " * 6).strip(),
                    ],
                },
            },
            "unicode_and_escaped_double_quoted_strings": {
                "state":
                    "STUCK",
                "step":
                    4,
                "retries":
                    1,
                "stuck_reason":
                    'tab:\t quote:" backslash:\\ emoji:🚀 null_byte:\0',
                "metadata": {
                    "conversation_id": "conv-uni"
                },
            },
            "empty_metadata_flow_map": {
                "state": "DONE",
                "step": 5,
                "retries": 0,
                "stuck_reason": "",
                "metadata": {},
            },
            "null_metadata": {
                "state": "RUNNING",
                "step": 0,
                "retries": 0,
                "stuck_reason": "",
                "metadata": None,
            },
            "boolean_metadata_parent_state_false": {
                "state": "RUNNING",
                "step": 0,
                "retries": 0,
                "stuck_reason": "",
                "metadata": {
                    "conversation_id": "conv-bool",
                    "_parent_state_id": False,
                },
            },
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                self._assert_differential_parity(payload, name)

    def test_differential_parity_for_wrapped_long_plain_and_colon_stuck_reasons(
        self,) -> None:
        cases = {
            "wrapped_plain_over_80_cols": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason":
                    ("Reached maximum loop iterations without colon " +
                     "word " * 20),
                "metadata": {
                    "conversation_id": "conv-wrap-plain"
                },
            },
            "wrapped_single_quoted_colon_over_80_cols": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason":
                    ("Step 2 failed: " + ("alpha beta gamma " * 8).strip()),
                "metadata": {
                    "conversation_id": "conv-wrap-colon"
                },
            },
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                self._assert_differential_parity(payload, name)

    def test_differential_parity_for_block_scalars_tabs_and_ansi_escapes(
        self,) -> None:
        cases = {
            "leading_space_literal_indent_indicator": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason": "  File foo.py\n  err",
                "metadata": {
                    "conversation_id": "conv-indent2"
                },
            },
            "leading_space_trailing_newline_indent_indicator": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason": "  File foo.py\n\nline2\n",
                "metadata": {
                    "conversation_id": "conv-indent2-nl"
                },
            },
            "whitespace_only_line_preserves_excess_spaces": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason": "line1\n  \nline2",
                "metadata": {
                    "conversation_id": "conv-ws-mid"
                },
            },
            "trailing_whitespace_only_line_preserved": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason": "line1\n  ",
                "metadata": {
                    "conversation_id": "conv-ws-end"
                },
            },
            "ansi_escape_short": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason": "\x1b[31mfail\x1b[0m",
                "metadata": {
                    "conversation_id": "conv-ansi-short"
                },
            },
            "ansi_escape_wrapped_nospace": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason": "\x1b[31mError: " + ("x" * 80) + "\x1b[0m",
                "metadata": {
                    "conversation_id": "conv-ansi-nospace"
                },
            },
            "ansi_escape_wrapped_with_spaces": {
                "state": "STUCK",
                "step": 2,
                "stuck_reason":
                    ("\x1b[31mError: " + ("word " * 20).strip() + "\x1b[0m"),
                "metadata": {
                    "conversation_id": "conv-ansi-spaces"
                },
            },
            "all_yaml_double_quoted_escapes": {
                "state":
                    "STUCK",
                "step":
                    0,
                "stuck_reason":
                    "esc:\x00\x07\x08\t\x0b\x0c\r\x1b\x85\xa0\u2028\u2029",
                "metadata": {
                    "conversation_id": "conv-all-esc"
                },
            },
            "top_level_block_list_preserved": {
                "state": "RUNNING",
                "step": 1,
                "history": ["step-0", "step-1"],
                "metadata": {
                    "conversation_id": "conv-top-list"
                },
            },
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                self._assert_differential_parity(payload, name)

    def test_literal_block_preserves_common_leading_tabs(self) -> None:
        raw_doc = ("state: STUCK\n"
                   "step: 1\n"
                   "stuck_reason: |-\n"
                   "  \tline1\n"
                   "  \tline2\n"
                   "metadata: {}\n")
        expected = yaml.safe_load(raw_doc)
        parsed = _require(self, yaml_fb.parse_legacy_yaml_fallback(raw_doc))
        self.assertEqual(parsed["stuck_reason"], expected["stuck_reason"])
        self.assertEqual(parsed["stuck_reason"], "\tline1\n\tline2")

    def test_folded_keep_chomp_matches_pyyaml(self) -> None:
        raw_doc = ("state: STUCK\n"
                   "step: 1\n"
                   "stuck_reason: >+\n"
                   "  first line\n"
                   "  second line\n\n"
                   "metadata: {}\n")
        expected = yaml.safe_load(raw_doc)
        parsed = _require(self, yaml_fb.parse_legacy_yaml_fallback(raw_doc))
        self.assertEqual(parsed["stuck_reason"], expected["stuck_reason"])
        self.assertEqual(parsed["stuck_reason"], "first line second line\n\n")

    def test_folded_block_scalar_preserves_paragraph_blank_lines_parity(
        self,) -> None:
        cases = {
            "single_blank_paragraph_separator": ("state: STUCK\n"
                                                 "stuck_reason: >\n"
                                                 "  para1 line1\n"
                                                 "  para1 line2\n\n"
                                                 "  para2\n"),
            "double_blank_paragraph_separator": ("state: STUCK\n"
                                                 "stuck_reason: >\n"
                                                 "  para1\n\n\n"
                                                 "  para2\n"),
            "leading_blank_line": ("state: STUCK\n"
                                   "stuck_reason: >\n\n"
                                   "  para1\n"),
            "strip_chomp_multi_paragraph": ("state: STUCK\n"
                                            "stuck_reason: >-\n"
                                            "  a\n"
                                            "  b\n\n"
                                            "  c\n"),
            "keep_chomp_multi_paragraph": ("state: STUCK\n"
                                           "stuck_reason: >+\n"
                                           "  a\n"
                                           "  b\n\n"
                                           "  c\n\n"),
        }
        for label, raw_doc in cases.items():
            with self.subTest(case=label):
                expected = yaml.safe_load(raw_doc)
                parsed = _require(self,
                                  yaml_fb.parse_legacy_yaml_fallback(raw_doc))
                self.assertEqual(parsed["stuck_reason"],
                                 expected["stuck_reason"])

    def test_plain_scalar_with_apostrophe_or_quote_and_comment_parity(
        self,) -> None:
        cases = {
            "apostrophe_contraction_with_comment":
                ("state: STUCK\n"
                 "step: 1\n"
                 "stuck_reason: agent can't proceed # auto-annotated\n"),
            "embedded_double_quotes_with_comment":
                ('state: STUCK\n'
                 'step: 1\n'
                 'stuck_reason: agent said "hi" here # trailing note\n'),
            "hash_without_leading_space_and_apostrophe":
                ("state: STUCK\n"
                 "step: 1\n"
                 "stuck_reason: issue#42 can't retry # trailing\n"),
        }
        for label, raw_doc in cases.items():
            with self.subTest(case=label):
                expected = yaml.safe_load(raw_doc)
                parsed = _require(self,
                                  yaml_fb.parse_legacy_yaml_fallback(raw_doc))
                self.assertEqual(parsed, expected)

    def test_untracked_metadata_block_scalars_are_skipped_consistently(
        self,) -> None:
        raw_doc = ("state: RUNNING\n"
                   "step: 1\n"
                   "metadata:\n"
                   "  custom_log: |\n"
                   "    line1\n"
                   "    line2\n"
                   "  custom_inline: ignored\n"
                   "  conversation_id: |-\n"
                   "    conv-block\n"
                   "  _parent_state_id: parent-1\n")
        parsed = _require(self, yaml_fb.parse_legacy_yaml_fallback(raw_doc))
        meta = parsed["metadata"]
        self.assertNotIn("custom_log", meta)
        self.assertNotIn("custom_inline", meta)
        self.assertEqual(meta["conversation_id"], "conv-block")
        self.assertEqual(meta["_parent_state_id"], "parent-1")

    def test_fallback_handles_doc_markers_comments_folded_and_quoted_hash_lines(
        self,) -> None:
        raw_doc = ("---\n"
                   "# leading comment\n"
                   "state: STUCK # inline comment\n"
                   "step: 2\n"
                   "stuck_reason: > # folded comment\n"
                   "  first line\n"
                   "  second line\n"
                   "notes: 'quoted with\n"
                   "  # hash continuation'\n"
                   "metadata: # trailing comment on metadata header\n"
                   "  - ignored non-kv line\n"
                   "  conversation_id: conv-doc\n"
                   "  _call_stack: null # trailing comment\n"
                   "...\n"
                   "state: IGNORED_AFTER_ELLIPSIS\n")
        parsed = _require(self, yaml_fb.parse_legacy_yaml_fallback(raw_doc))
        self.assertEqual(parsed["state"], "STUCK")
        self.assertEqual(parsed["stuck_reason"], "first line second line\n")
        self.assertEqual(parsed["notes"], "quoted with # hash continuation")
        self.assertEqual(parsed["metadata"]["conversation_id"], "conv-doc")
        self.assertIsNone(parsed["metadata"]["_call_stack"])

    def test_fallback_handles_keep_chomp_block_and_empty_or_nested_fields(
        self,) -> None:
        raw_doc = ("state: RUNNING\n"
                   "step: 1\n"
                   "stuck_reason: |+\n"
                   "  line1\n\n"
                   "plain_with_blank: hello\n"
                   "   \n"
                   "plain_with_indented_comment: world\n"
                   "  # indented comment breaks plain continuation\n"
                   "other_nested:\n"
                   "  deep_key: ignored\n"
                   "empty_after_comment: # empty\n"
                   "metadata:\n"
                   "  conversation_id:\n"
                   "  _call_stack:\n"
                   "    - root-frame\n"
                   "  _parent_state_id: parent-1\n")
        parsed = _require(self, yaml_fb.parse_legacy_yaml_fallback(raw_doc))
        self.assertEqual(parsed["stuck_reason"], "line1\n\n")
        self.assertEqual(parsed["plain_with_blank"], "hello")
        self.assertEqual(parsed["plain_with_indented_comment"], "world")
        self.assertIsNone(parsed["empty_after_comment"])
        self.assertIsNone(parsed["metadata"]["conversation_id"])
        self.assertEqual(parsed["metadata"]["_call_stack"], ["root-frame"])
        self.assertEqual(parsed["metadata"]["_parent_state_id"], "parent-1")

    def test_fallback_decodes_unquoted_booleans_and_preserves_quoted_strings(
        self,) -> None:
        raw_doc = ("state: RUNNING\n"
                   "step: 0\n"
                   "flag_t1: true\n"
                   "flag_t2: True\n"
                   "flag_t3: TRUE\n"
                   "flag_f1: false\n"
                   "flag_f2: False\n"
                   "flag_f3: FALSE\n"
                   "quoted_false: 'false'\n"
                   'dquoted_true: "true"\n'
                   "metadata:\n"
                   "  conversation_id: conv-bool\n"
                   "  _parent_state_id: false\n")
        parsed = _require(self, yaml_fb.parse_legacy_yaml_fallback(raw_doc))
        for key in ("flag_t1", "flag_t2", "flag_t3"):
            self.assertIs(parsed[key], True)
        for key in ("flag_f1", "flag_f2", "flag_f3"):
            self.assertIs(parsed[key], False)
        self.assertEqual(parsed["quoted_false"], "false")
        self.assertEqual(parsed["dquoted_true"], "true")
        self.assertIs(parsed["metadata"]["_parent_state_id"], False)

        # Unquoted `_parent_state_id: false` must NOT mark a top-level workflow
        # as a child sub-workflow when PyYAML is unavailable.
        sf = self.tmp_dir / "wf-bool" / "STATE-bool.yaml"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(raw_doc, encoding="utf-8")
        with mock.patch.object(wss, "_yaml", None):
            summary = _require(
                self,
                wss.extract_workflow_summary(sf, include_sub_workflows=False),
            )
        self.assertFalse(summary["is_sub_workflow"])

    def test_fallback_parses_flow_call_stack_with_quoted_commas_and_hashes(
        self,) -> None:
        flow_cases = [
            (
                "[frame-a, 'frame-b'] # inline",
                ["frame-a", "frame-b"],
            ),
            (
                '["a,b", "c"]',
                ["a,b", "c"],
            ),
            (
                "['a''b,c', 'd']",
                ["a'b,c", "d"],
            ),
            (
                '["a\\"b,c", d]',
                ['a"b,c', "d"],
            ),
            (
                '["frame #1", "frame #2"] # trailing comment',
                ["frame #1", "frame #2"],
            ),
            (
                "['it''s #1', \"say \\\"#2\\\"\"] # trailing",
                ["it's #1", 'say "#2"'],
            ),
            (
                "[foo#bar, baz] # trailing",
                ["foo#bar", "baz"],
            ),
            (
                "[a, ]",
                ["a"],
            ),
        ]
        for raw_stack, expected_stack in flow_cases:
            with self.subTest(raw_stack=raw_stack):
                flow_doc = ("state: RUNNING\nstep: 1\n"
                            f"metadata:\n  _call_stack: {raw_stack}\n")
                parsed = _require(self,
                                  yaml_fb.parse_legacy_yaml_fallback(flow_doc))
                self.assertEqual(parsed["metadata"]["_call_stack"],
                                 expected_stack)

    def test_fallback_parses_block_call_stack_mapping_and_wrapped_items(
        self,) -> None:
        block_dict_cases = [
            (
                "indented_dict_items",
                "state: RUNNING\n"
                "step: 1\n"
                "metadata:\n"
                "  _call_stack:\n"
                "    # frame comment\n"
                "    - workflow: parent\n"
                "      step: 0\n"
                "\n"
                "    - workflow: child\n"
                "      step: 1\n"
                "  conversation_id: conv-after-stack\n",
            ),
            (
                "compact_indent_dict_items",
                "state: RUNNING\n"
                "step: 1\n"
                "metadata:\n"
                "  _call_stack:\n"
                "  - workflow: parent\n"
                "    step: 0\n"
                "  - workflow: child\n"
                "    step: 1\n"
                "  conversation_id: conv-after-stack\n",
            ),
        ]
        for label, block_dict_doc in block_dict_cases:
            with self.subTest(case=label):
                parsed_block = _require(
                    self, yaml_fb.parse_legacy_yaml_fallback(block_dict_doc))
                self.assertEqual(len(parsed_block["metadata"]["_call_stack"]),
                                 2)
                self.assertEqual(parsed_block["metadata"]["conversation_id"],
                                 "conv-after-stack")

        with self.subTest(case="wrapped_quoted_block_item"):
            wrapped_block_doc = ("state: RUNNING\n"
                                 "step: 1\n"
                                 "metadata:\n"
                                 "  _call_stack:\n"
                                 "    - 'long frame:\n"
                                 "      continued'\n"
                                 "    - second\n")
            parsed_wrapped = _require(
                self, yaml_fb.parse_legacy_yaml_fallback(wrapped_block_doc))
            self.assertEqual(
                parsed_wrapped["metadata"]["_call_stack"],
                ["long frame: continued", "second"],
            )

    def test_fallback_rejects_malformed_call_stack_variants(self) -> None:
        for bad_stack in (
                "[unclosed",
                '["unterminated]',
                "['unterminated]",
                '["a,b]',
                "not_a_list",
                '["\\q"]',
        ):
            with self.subTest(bad_stack=bad_stack):
                bad_doc = ("state: RUNNING\nstep: 0\n"
                           f"metadata:\n  _call_stack: {bad_stack}\n")
                self.assertIsNone(yaml_fb.parse_legacy_yaml_fallback(bad_doc))

    def test_fallback_fails_closed_on_malformed_and_unsupported_inline_metadata(
        self,) -> None:
        malformed_docs = [
            ('state: RUNNING\nstep: 1\n'
             'metadata: {conversation_id: "unterminated\n'),
            "state: RUNNING\nstep: 1\nmetadata: [unclosed\n",
            "state: RUNNING\nstep: 1\nmetadata: {conversation_id: conv-1}\n",
        ]
        for raw_doc in malformed_docs:
            self.assertIsNone(yaml_fb.parse_legacy_yaml_fallback(raw_doc),
                              msg=raw_doc)

    def test_fallback_and_pyyaml_fail_closed_on_malformed_and_root_list_yaml(
        self,) -> None:
        bad_docs = [
            "just a plain scalar\n",
            "- list-item-1\n- list-item-2\n",
            'state: "unterminated quote\n',
            "state: 'unterminated single\n",
            "state: [unclosed_flow\n",
            'state: RUNNING\nmetadata:\n  conversation_id: "\\q"\n',
            ('state: RUNNING\nstep: 1\n'
             'metadata: {conversation_id: "unterminated\n'),
        ]
        for idx, text in enumerate(bad_docs):
            sf = self.tmp_dir / "bad" / f"STATE-bad{idx}.yaml"
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_text(text, encoding="utf-8")
            self.assertIsNone(wss.load_yaml_state_dict(sf),
                              msg=f"pyyaml idx={idx}")
            with mock.patch.object(wss, "_yaml", None):
                self.assertIsNone(wss.load_yaml_state_dict(sf),
                                  msg=f"fallback idx={idx}")

    def test_load_and_list_fail_closed_on_invalid_utf8_and_oversized_yaml(
        self,) -> None:
        bad_utf8 = self.tmp_dir / "wf-utf8" / "STATE-corrupt.yaml"
        bad_utf8.parent.mkdir(parents=True, exist_ok=True)
        bad_utf8.write_bytes(b"\xff\xfe\x00invalid-utf8")

        oversized = self.tmp_dir / "wf-big" / "STATE-big.yaml"
        oversized.parent.mkdir(parents=True, exist_ok=True)
        oversized.write_text(
            "state: RUNNING\nstep: 0\npad: " +
            ("x" * (wss.MAX_STATE_YAML_BYTES + 16)) + "\n",
            encoding="utf-8",
        )

        self.assertIsNone(wss.load_yaml_state_dict(bad_utf8))
        self.assertIsNone(wss.extract_workflow_summary(bad_utf8))
        self.assertIsNone(wss.load_yaml_state_dict(oversized))
        with mock.patch.object(wss, "_yaml", None):
            self.assertIsNone(wss.load_yaml_state_dict(bad_utf8))
            self.assertIsNone(wss.load_yaml_state_dict(oversized))
        self.assertEqual(wss.list_workflow_summaries(self.tmp_dir), [])


if __name__ == "__main__":
    unittest.main()
