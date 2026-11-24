#!/usr/bin/env python3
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
"""1:1 unit tests for `commands.harness.review_gate_schema`."""

from __future__ import annotations

import copy
from typing import Any
import unittest

from commands.harness import review_gate_schema as rgs
from lib.formal import stage0_tree_checks_candidates as stc_cand

_ALLOWED_DRAFT2020_TYPES = frozenset({
    "array",
    "boolean",
    "integer",
    "null",
    "number",
    "object",
    "string",
})


def _collect_schema_types(node: object) -> list[str]:
    """Recursively collects all `type` keyword strings inside a JSON Schema."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "type":
                if isinstance(value, str):
                    found.append(value)
                elif isinstance(value, list):
                    found.extend(str(item) for item in value)
            else:
                found.extend(_collect_schema_types(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_schema_types(item))
    return found


class VerifierSchemaDraft202012Test(unittest.TestCase):
    """Tests Draft 2020-12 schema construction and re-exported constants."""

    def test_default_schema_is_lowercase_draft_2020_12(self) -> None:
        schema = rgs.build_verifier_schema()
        self.assertEqual(schema["$schema"], rgs.JSON_SCHEMA_DRAFT_2020_12)
        self.assertEqual(
            schema["$schema"],
            "https://json-schema.org/draft/2020-12/schema",
        )
        self.assertEqual(schema["type"], "object")
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["required"], ["decisions"])
        self.assertNotIn("exemption_decisions", schema["properties"])

        all_types = _collect_schema_types(schema)
        self.assertGreater(len(all_types), 0)
        for type_name in all_types:
            self.assertEqual(type_name, type_name.lower())
            self.assertIn(type_name, _ALLOWED_DRAFT2020_TYPES)

        item = schema["properties"]["decisions"]["items"]
        self.assertEqual(item["type"], "object")
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(
            item["properties"]["candidate_index"],
            {
                "type": "integer",
                "minimum": 0
            },
        )
        self.assertEqual(
            item["properties"]["action"]["enum"],
            list(stc_cand.VERIFIER_DECISION_ACTIONS),
        )
        self.assertEqual(
            item["properties"]["pre_image_line"],
            {
                "type": "integer",
                "minimum": 1
            },
        )
        self.assertEqual(
            item["properties"]["pre_image_snippet"],
            {
                "type": "string",
                "minLength": 1
            },
        )
        self.assertEqual(
            item["required"],
            ["candidate_index", "action", "reason"],
        )

    def test_ring2_exemption_claim_adds_required_exemption_decisions(
        self,) -> None:
        schema = rgs.build_verifier_schema(has_ring2_exemption_claim=True)
        self.assertEqual(
            schema["required"],
            ["decisions", "exemption_decisions"],
        )
        ex_prop = schema["properties"]["exemption_decisions"]
        self.assertEqual(ex_prop["type"], "array")
        ex_item = ex_prop["items"]
        self.assertEqual(ex_item["type"], "object")
        self.assertFalse(ex_item["additionalProperties"])
        self.assertEqual(
            ex_item["properties"]["verdict"]["enum"],
            ["approve_exemption", "reject_exemption"],
        )
        self.assertEqual(ex_item["required"], ["file", "verdict", "reason"])
        for type_name in _collect_schema_types(schema):
            self.assertIn(type_name, _ALLOWED_DRAFT2020_TYPES)

    def test_build_verifier_schema_returns_fresh_copy_and_rejects_non_bool(
        self,) -> None:
        first = rgs.build_verifier_schema()
        snapshot = copy.deepcopy(rgs.VERIFIER_SCHEMA)
        first["properties"]["extra"] = {"type": "string"}
        self.assertEqual(rgs.VERIFIER_SCHEMA, snapshot)
        self.assertNotIn("extra", rgs.build_verifier_schema()["properties"])
        bad_values: tuple[Any, ...] = (1, 0, "true", None, [])
        for bad in bad_values:
            with self.assertRaises(TypeError):
                rgs.build_verifier_schema(bad)

    def test_module_metadata_single_source_enums_and_exports(self) -> None:
        self.assertTrue(rgs.__PURE_ZERO_IO__)
        self.assertEqual(rgs.__all__, sorted(rgs.__all__))
        for name in rgs.__all__:
            self.assertTrue(hasattr(rgs, name), f"Missing export: {name}")
        self.assertIs(
            rgs.VERIFIER_DECISION_ACTIONS,
            stc_cand.VERIFIER_DECISION_ACTIONS,
        )
        self.assertIs(
            rgs.STAGE2_COUNT_KEY_BY_ACTION,
            stc_cand.STAGE2_COUNT_KEY_BY_ACTION,
        )
        self.assertIn("downgrade_pre_existing", rgs.REFUTATION_VERIFIER_HEADER)


class NormalizeRepoRelPathTest(unittest.TestCase):
    """Tests single-prefix path normalization and `/COMMIT_MSG` preservation."""

    def test_commit_msg_variants(self) -> None:
        for raw in (
            "COMMIT_MSG",
            "/COMMIT_MSG",
            "//COMMIT_MSG",
            "./COMMIT_MSG",
            "/./COMMIT_MSG",
            "\\COMMIT_MSG",
        ):
            norm = rgs.normalize_repo_rel_path(raw)
            self.assertEqual(norm, "/COMMIT_MSG", msg=raw)
            self.assertEqual(rgs.normalize_repo_rel_path(norm), "/COMMIT_MSG")
        for prefixed in ("a/COMMIT_MSG", "b/COMMIT_MSG", "/./b/COMMIT_MSG"):
            self.assertEqual(
                rgs.normalize_repo_rel_path(prefixed, strip_git_prefix=True),
                "/COMMIT_MSG",
                msg=prefixed,
            )
        self.assertEqual(
            rgs.normalize_repo_rel_path("b/COMMIT_MSG"), "b/COMMIT_MSG"
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path("COMMIT_MSG", strip_git_prefix=True),
            "/COMMIT_MSG",
        )

    def test_default_preserves_top_level_a_and_b_directories(self) -> None:
        self.assertEqual(rgs.normalize_repo_rel_path("a/b/foo.cc"),
                         "a/b/foo.cc")
        self.assertEqual(rgs.normalize_repo_rel_path("b/driver.cc"),
                         "b/driver.cc")
        self.assertEqual(rgs.normalize_repo_rel_path("  /src\\baz.py  "),
                         "src/baz.py")

    def test_strip_git_prefix_removes_at_most_one_prefix(self) -> None:
        self.assertEqual(
            rgs.normalize_repo_rel_path("a/b/foo.cc", strip_git_prefix=True),
            "b/foo.cc",
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path("b/a/foo.cc", strip_git_prefix=True),
            "a/foo.cc",
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path("a/src\\foo.cc", strip_git_prefix=True),
            "src/foo.cc",
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path("b/src/bar.kt", strip_git_prefix=True),
            "src/bar.kt",
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path("/b/ren.cc", strip_git_prefix=True),
            "ren.cc",
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path("./src/foo.cc"),
            "src/foo.cc",
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path("/./b/ren.cc", strip_git_prefix=True),
            "ren.cc",
        )

    def test_resolve_repo_rel_path_and_normalize_line_map(self) -> None:
        known = {"ren.cc": {1}, "b/driver.cc": {2}}
        self.assertEqual(rgs.resolve_repo_rel_path("/b/ren.cc", known),
                         "ren.cc")
        self.assertEqual(rgs.resolve_repo_rel_path("b/driver.cc", known),
                         "b/driver.cc")
        self.assertEqual(rgs.resolve_repo_rel_path("a/b/driver.cc", known),
                         "b/driver.cc")
        self.assertEqual(rgs.resolve_repo_rel_path("COMMIT_MSG", known),
                         rgs.COMMIT_MSG_FILE)
        self.assertEqual(
            rgs.normalize_line_map({
                "b/driver.cc": [1, True, 0, -3, "4", "bad", 2.5],
                "./a.cc": [],
            }),
            {"b/driver.cc": {1, 4}},
        )
        self.assertEqual(
            rgs.normalize_line_map({"./a.cc": []}, keep_empty=True),
            {"a.cc": set()},
        )
        # Non-mapping inputs and scalar/string/bytes/mapping line entries are ignored.
        bad_raw: Any
        for bad_raw in (None, "a.cc", [1, 2], 42):
            self.assertEqual(rgs.normalize_line_map(bad_raw), {})
        malformed: dict[str, Any] = {
            "str.cc": "12",
            "bytes.cc": b"12",
            "ba.cc": bytearray(b"12"),
            "map.cc": {"1": 2},
            "int.cc": 12,
            "bool.cc": True,
            "none.cc": None,
            "ok.cc": [3],
        }
        self.assertEqual(rgs.normalize_line_map(malformed), {"ok.cc": {3}})
        self.assertEqual(
            rgs.normalize_line_map(malformed, keep_empty=True),
            {"ok.cc": {3}},
        )

    def test_non_ascii_paths_normalize_and_resolve(self) -> None:
        raw_path = "a/dir_中文/täst_🚀.cc"
        self.assertEqual(
            rgs.normalize_repo_rel_path(raw_path), "a/dir_中文/täst_🚀.cc"
        )
        self.assertEqual(
            rgs.normalize_repo_rel_path(raw_path, strip_git_prefix=True),
            "dir_中文/täst_🚀.cc",
        )
        known = {"dir_中文/täst_🚀.cc": {2}}
        self.assertEqual(
            rgs.resolve_repo_rel_path(raw_path, known),
            "dir_中文/täst_🚀.cc",
        )
        self.assertEqual(
            rgs.resolve_repo_rel_path(r"/b/dir_中文\täst_🚀.cc", known),
            "dir_中文/täst_🚀.cc",
        )
        self.assertEqual(
            rgs.normalize_line_map({"/dir_中文\\täst_🚀.cc": [1, 2]}),
            {"dir_中文/täst_🚀.cc": {1, 2}},
        )


class PreExistingEvidenceTest(unittest.TestCase):
    """Tests pure fail-closed `<commit>~1` pre-image evidence verification."""

    def test_shifted_and_unicode_whole_line_matches(self) -> None:
        pre = ('#include <string>\nvoid Run() {\n  counter_++;\n'
               '  log("测试_🚀_é");\n}\n')
        post = ('#include <string>\n// added comment\nvoid Run() {\n'
                '  if (ok) {\n    counter_++;\n  }\n'
                '  log("测试_🚀_é");\n}\n')
        self.assertTrue(rgs.verify_pre_existing_evidence(pre, post, 5))
        self.assertTrue(rgs.verify_pre_existing_evidence(pre, post, 7))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(pre, post, 5, pre_image_line=3))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                pre,
                post,
                5,
                pre_image_line=3,
                pre_image_snippet="counter_++;",
            ))

    def test_trailing_line_comment_equivalence_and_string_literal_safety(
        self,) -> None:
        pre = 'void Run() {\n  counter_++;\n  fetch("https://example.com");\n}\n'
        post = ('void Run() {\n  counter_++; // touched\n'
                '  fetch("https://example.com"); // note\n}\n')
        # Without `file_path`, unknown/untyped input fails closed (no `//` strip).
        self.assertFalse(rgs.verify_pre_existing_evidence(pre, post, 2))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                pre,
                post,
                2,
                file_path="run.cc",
                pre_image_line=2,
                pre_image_snippet="counter_++;",
            ))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(pre, post, 3, file_path="run.cc"))
        # Different URL inside quotes must NOT match.
        bad_url = 'void Run() {\n  counter_++;\n  fetch("https://other.com");\n}\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre, bad_url, 3,
                                             file_path="run.cc"))

    def test_raw_string_literal_preserves_slashes(self) -> None:
        pre = 'const char* s = R"(foo // bar)";\n'
        post = 'const char* s = R"(foo // baz)";\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre, post, 1, file_path="raw.cc"))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(pre, pre, 1, file_path="raw.cc"))
        # Multi-line C++ raw string preserves interior URL slashes.
        pre_ml = 'const char* s = R"(\n  https://old.example\n)";\n'
        post_ml = 'const char* s = R"(\n  https://new.example\n)";\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre_ml, post_ml, 2,
                                             file_path="raw.cc"))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(pre_ml, pre_ml, 2,
                                             file_path="raw.cc",
                                             pre_image_line=2,
                                             pre_image_snippet="https://old.example"))

    def test_non_c_languages_backticks_text_blocks_and_digit_separators(
        self,) -> None:
        # Python floor division, Bash substitution, Starlark labels keep `//`.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "stride = total // 2\n",
                "stride = total // divisor\n",
                1,
            ))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "stride = total // 2\n",
                "stride = total // divisor\n",
                1,
                file_path="math.py",
            ))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "out=${in//foo/bar}\n",
                "out=${in//evil/rm}\n",
                1,
                file_path="run.sh",
            ))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "deps = //foo:bar\n",
                "deps = //baz:qux\n",
                1,
                file_path="BUILD.bazel",
            ))
        # TS/Go backtick literals never truncate `https://...`.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "const u = `https://safe.example`;\n",
                "const u = `https://evil.example`;\n",
                1,
                file_path="client.ts",
            ))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                "const u = `https://safe.example`;\n",
                "const u = `https://safe.example`; // trailing\n",
                1,
                file_path="client.ts",
            ))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "const u = `https://safe.example`\n",
                "const u = `https://evil.example`\n",
                1,
                file_path="client.go",
            ))
        # C++14 digit separator `1'000` must not corrupt quote state.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                'const auto a = 1\'000; const char* s = "it\'s https://old";\n',
                'const auto a = 1\'000; const char* s = "it\'s https://new";\n',
                1,
                file_path="digits.cc",
            ))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                'const auto a = 1\'000; const char* s = "it\'s https://old";\n',
                'const auto a = 1\'000; const char* s = "it\'s https://old"; // ok\n',
                1,
                file_path="digits.cc",
            ))
        # Kotlin/Java multi-line text blocks preserve interior slashes.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                'val u = """\n  https://old\n"""\n',
                'val u = """\n  https://new\n"""\n',
                2,
                file_path="doc.kt",
            ))
        # Uncommenting code that lived inside a block comment fails closed.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "/*\n  secret();\n*/\n",
                "secret();\n",
                1,
                file_path="block.cc",
            ))

    def test_rejects_short_substring_and_partial_token_matches(self) -> None:
        pre = "int ok = 1;\nvoid Run() {\n  safe();\n}\n"
        post = ("int ok = 1;\nvoid Run() {\n  safe();\n"
                "  int *p = nullptr; *p = 1;\n}\n")
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre,
                                             post,
                                             4,
                                             pre_image_line=1,
                                             pre_image_snippet="int"))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre,
                                             post,
                                             3,
                                             pre_image_line=3,
                                             pre_image_snippet="safe()"))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre,
                post,
                4,
                pre_image_line=1,
                pre_image_snippet="int ok = 1;",
            ))

    def test_rejects_guard_removal_and_call_argument_mutations(self) -> None:
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "if (mu.try_lock()) counter++;\n",
                "counter++;\n",
                1,
                pre_image_snippet="counter++;",
            ))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "raw_ptr_->Send();\n",
                "raw_ptr_->Send(/*tag=*/1);\n",
                1,
                pre_image_line=1,
                pre_image_snippet="raw_ptr_->Send(",
            ))

    def test_rejects_boilerplate_in_newly_added_function(self) -> None:
        pre = "bool A() {\n  return false;\n}\n"
        post_after = ("bool A() {\n  return false;\n}\n"
                      "bool B() {\n  return false;\n}\n")
        # Newly added B() line 5 must fail both unanchored and forged-anchor.
        self.assertFalse(rgs.verify_pre_existing_evidence(pre, post_after, 5))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre,
                                             post_after,
                                             5,
                                             pre_image_line=2))
        # Genuine A() line 2 succeeds only when anchored to pre line 2.
        self.assertFalse(rgs.verify_pre_existing_evidence(pre, post_after, 2))
        self.assertTrue(
            rgs.verify_pre_existing_evidence(pre,
                                             post_after,
                                             2,
                                             pre_image_line=2))

        post_before = ("bool B() {\n  return false;\n}\n"
                       "bool A() {\n  return false;\n}\n")
        self.assertFalse(rgs.verify_pre_existing_evidence(pre, post_before, 2))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre,
                                             post_before,
                                             2,
                                             pre_image_line=2))

        # Tied `SequenceMatcher` duplicate inside newly inserted function before
        # edited pre-existing function MUST fail closed even with `pre_image_line`.
        post_tie = (
            "bool NewBug() {\n  return false;\n}\n"
            "bool A() {\n  log();\n  return false;\n}\n"
        )
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre, post_tie, 2,
                                             file_path="tie.cc",
                                             pre_image_line=2))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre,
                post_tie,
                2,
                file_path="tie.cc",
                pre_image_line=2,
                pre_image_snippet="return false;",
            ))

    def test_reordered_unique_line_requires_explicit_anchor_and_context(
        self,) -> None:
        pre = ("void Alpha() {\n  unique_alpha_call();\n}\n"
               "void Beta() {\n  b1();\n  b2();\n  unique_beta_call();\n}\n")
        post = ("void Beta() {\n  b1();\n  b2();\n  unique_beta_call();\n}\n"
                "void Alpha() {\n  unique_alpha_call();\n}\n")
        # Reordered block is not in `equal` map; unanchored fails closed.
        self.assertFalse(rgs.verify_pre_existing_evidence(pre, post, 7))
        # Explicit pre_image_line with matching adjacent `void Alpha() {` passes.
        self.assertTrue(
            rgs.verify_pre_existing_evidence(pre, post, 7, pre_image_line=2))

        # Replaced unrelated function's boilerplate `return false;` fails closed.
        old_fn = ("bool Old() {\n  old_check();\n  return false;\n}\n"
                  "void Mid() {\n  m1();\n  m2();\n  m3();\n}\n")
        new_fn = ("void Mid() {\n  m1();\n  m2();\n  m3();\n}\n"
                  "bool New() {\n  new_check();\n  return false;\n}\n")
        self.assertFalse(
            rgs.verify_pre_existing_evidence(old_fn,
                                             new_fn,
                                             8,
                                             pre_image_line=3))

    def test_missing_empty_and_bad_bounds_fail_closed(self) -> None:
        pre = "int ok = 1;\nvoid Run() {\n  safe();\n}\n"
        post = "int ok = 1;\nvoid Run() {\n  safe();\n  new_bug_call();\n}\n"
        for bad_pre in (None, "", "   \n"):
            self.assertFalse(rgs.verify_pre_existing_evidence(bad_pre, post, 4))
        for bad_line in (0, -1, True, 99, "3"):
            self.assertFalse(
                rgs.verify_pre_existing_evidence(pre, post, bad_line))
        for bad_pre_line in (0, True, 99):
            self.assertFalse(
                rgs.verify_pre_existing_evidence(pre,
                                                 post,
                                                 3,
                                                 pre_image_line=bad_pre_line))
        for bad_snip in (";", "}", "// comment only", 123):
            self.assertFalse(
                rgs.verify_pre_existing_evidence(pre,
                                                 post,
                                                 3,
                                                 pre_image_snippet=bad_snip))
        self.assertFalse(rgs.verify_pre_existing_evidence(
            "{\n}\n", "{\n}\n", 2))

    def test_deleted_file_requires_bounds_line_match_and_whole_snippet(
        self,) -> None:
        pre = "int ok = 1;\nvoid Run() {\n  safe();\n}\n"
        # Out-of-bounds finding_line MUST fail closed when post_text is None.
        self.assertFalse(
            rgs.verify_pre_existing_evidence("int ok = 1;\n",
                                             None,
                                             999,
                                             pre_image_snippet="int"))
        self.assertFalse(rgs.verify_pre_existing_evidence(pre, None, 3))
        # Partial snippet / mismatched pre_image_line fail closed.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre,
                                             None,
                                             3,
                                             pre_image_line=3,
                                             pre_image_snippet="safe()"))
        self.assertFalse(
            rgs.verify_pre_existing_evidence(pre,
                                             None,
                                             3,
                                             pre_image_line=1,
                                             pre_image_snippet="int ok = 1;"))
        # Matching line and exact whole-line snippet succeeds.
        self.assertTrue(
            rgs.verify_pre_existing_evidence(pre,
                                             None,
                                             3,
                                             pre_image_line=3,
                                             pre_image_snippet="safe();"))

    def test_parse_pos_line_rejects_bool_float_and_non_positive(self) -> None:
        for good, expected in ((1, 1), (42, 42), ("7", 7), (" 12 ", 12)):
            self.assertEqual(rgs.parse_pos_line(good), expected)
        for bad in (None, True, False, 0, -3, 1.0, 2.9, "0", "-1", "3.0",
                    "10-12", "", "   ", [], {}):
            self.assertIsNone(rgs.parse_pos_line(bad))

    def test_multiline_asi_semi_languages_ignore_synthetic_semicolons(
        self,
    ) -> None:
        # Modified Go file: single-line verbatim snippet matches multi-line scan.
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                "x := foo()\nreturn x\n",
                "x := foo() // note\nreturn x\n",
                1,
                file_path="svc.go",
                pre_image_line=1,
                pre_image_snippet="x := foo()",
            )
        )
        # Deleting a following statement before `}` must not drop `x := foo()`.
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                "func f() {\n\tx := foo()\n\tbar()\n}\n",
                "func f() {\n\tx := foo()\n}\n",
                2,
                file_path="svc.go",
            )
        )
        # Deleted multi-line Go, Kotlin, TS, and JS files accept verbatim snippets.
        for path, pre_src, snippet in (
            ("svc.go", "x := foo()\nreturn x\n", "x := foo()"),
            ("svc.kt", "val x = foo()\nreturn x\n", "val x = foo()"),
            ("svc.ts", "const x = foo()\nreturn x\n", "const x = foo()"),
            ("svc.js", "const x = foo()\nreturn x\n", "const x = foo()"),
        ):
            self.assertTrue(
                rgs.verify_pre_existing_evidence(
                    pre_src,
                    None,
                    1,
                    file_path=path,
                    pre_image_line=1,
                    pre_image_snippet=snippet,
                ),
                f"expected deleted-file match for {path}",
            )

    def test_duplicate_multiline_block_and_cross_extension_fail_closed(
        self,
    ) -> None:
        from types import MappingProxyType
        self.assertIsInstance(rgs.SEVERITY_RANK, MappingProxyType)

        pre = "void A() {\n  free(ptr);\n  cleanup();\n}\n"
        post = (
            "void NewBug() {\n  free(ptr);\n  cleanup();\n}\n"
            "void A() {\n  log();\n  free(ptr);\n  cleanup();\n}\n"
        )
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre,
                post,
                2,
                file_path="dup.cc",
                pre_image_line=2,
                pre_image_snippet="free(ptr);",
            )
        )

        # Cross-extension rename (.py -> .cc) falls back to exact raw comparison.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "stride = total // 2\n",
                "stride = total // divisor\n",
                1,
                file_path="new.cc",
                pre_file_path="old.py",
                pre_image_line=1,
            )
        )

    def test_multiline_tokens_do_not_collide_across_kinds_or_fallback(
        self,
    ) -> None:
        # C++ raw string must NOT match executable multi-line #define.
        pre_raw_cc = 'const char* s = R"(\n  unsafe_call();\n)";\n'
        post_def_cc = '#define RUN_IT() \\\n  unsafe_call();\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre_raw_cc, post_def_cc, 2, file_path="m.cc", pre_image_line=2
            )
        )
        # Go backtick raw string must NOT match cgo multi-line preamble block.
        pre_go_raw = 's := `\n  unsafe_call();\n`\n'
        post_go_cgo = '/*\n  unsafe_call();\n*/\nimport "C"\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre_go_raw, post_go_cgo, 2, file_path="m.go", pre_image_line=2
            )
        )
        # Multi-line raw string must NOT collide with scanner fallback (`??/`).
        post_tri_cc = '// ??/\n  unsafe_call();\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre_raw_cc, post_tri_cc, 2, file_path="m.cc", pre_image_line=2
            )
        )
        # Java multi-line text block must NOT collide with `\\u` fallback blob.
        pre_java = 'String s = """\n  unsafe_call();\n""";\n'
        post_java_fb = '// \\u0041\n  unsafe_call();\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre_java, post_java_fb, 2, file_path="M.java", pre_image_line=2
            )
        )
        # TS template literal must NOT collide with U+2028 line-sep fallback.
        pre_ts = 'const s = `\n  unsafe_call();\n`;\n'
        post_ts_fb = 'const a = 1;\u2028\n  unsafe_call();\n'
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre_ts, post_ts_fb, 2, file_path="m.ts", pre_image_line=2
            )
        )
        # Deleted multi-line raw string rejects trailing comment-stripped drift.
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                pre_raw_cc,
                None,
                2,
                file_path="m.cc",
                pre_image_line=2,
                pre_image_snippet="unsafe_call();",
            )
        )
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                pre_raw_cc,
                None,
                2,
                file_path="m.cc",
                pre_image_line=2,
                pre_image_snippet="unsafe_call(); // extra",
            )
        )

    def test_context_dependent_verbatim_parent_snippets(self) -> None:
        cases = [
            (
                "block_close.cc",
                "/*\n * hdr\n */ counter_++;\n",
                "/*\n * hdr\n */ counter_++;\nint extra = 1;\n",
                3,
                " */ counter_++;",
            ),
            (
                "block_open.cc",
                "counter_++; /* trailing\n * comment\n */\n",
                "counter_++; /* trailing\n * comment\n */\nint extra = 1;\n",
                1,
                "counter_++; /* trailing",
            ),
            (
                "cgo.go",
                '// #include <stdlib.h>\nimport "C"\n',
                '// #include <stdlib.h>\nimport "C"\nfunc f() {}\n',
                1,
                "// #include <stdlib.h>",
            ),
            (
                "div.ts",
                "const x = 10\n/200 // div\n",
                "const x = 10\n/200 // changed\n",
                2,
                "/200 // div",
            ),
        ]
        for path, pre_src, post_src, ln, snippet in cases:
            self.assertTrue(
                rgs.verify_pre_existing_evidence(
                    pre_src,
                    None,
                    ln,
                    file_path=path,
                    pre_image_line=ln,
                    pre_image_snippet=snippet,
                ),
                msg=f"deleted {path}",
            )
            self.assertTrue(
                rgs.verify_pre_existing_evidence(
                    pre_src,
                    post_src,
                    ln,
                    file_path=path,
                    pre_image_line=ln,
                    pre_image_snippet=snippet,
                ),
                msg=f"modified anchored {path}",
            )
            self.assertTrue(
                rgs.verify_pre_existing_evidence(
                    pre_src,
                    post_src,
                    ln,
                    file_path=path,
                    pre_image_snippet=snippet,
                ),
                msg=f"modified unanchored {path}",
            )
        # Forged TS snippet must still fail closed.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "const x = 10\n/200 // div\n",
                None,
                2,
                file_path="div.ts",
                pre_image_line=2,
                pre_image_snippet="/200 // fake",
            )
        )
        # Detached Go comment (not adjacent to `import "C"`) fails closed.
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                '// #include <stdlib.h>\n\nimport "C"\n',
                None,
                1,
                file_path="plain.go",
                pre_image_line=1,
                pre_image_snippet="// #include <stdlib.h>",
            )
        )

    def test_verify_pre_existing_evidence_with_non_ascii_paths(self) -> None:
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                "counter_++;\n",
                "counter_++; // note\n",
                1,
                file_path="dir_中文/täst_🚀.cc",
                pre_image_line=1,
                pre_image_snippet="counter_++;",
            )
        )
        self.assertFalse(
            rgs.verify_pre_existing_evidence(
                "stride = total // 2\n",
                "stride = total // div\n",
                1,
                file_path="dir_中文/täst_🚀.py",
                pre_image_line=1,
            )
        )
        self.assertTrue(
            rgs.verify_pre_existing_evidence(
                "counter_++;\n",
                None,
                1,
                file_path="dir_中文/täst_🚀.cc",
                pre_image_line=1,
                pre_image_snippet="counter_++;",
            )
        )


if __name__ == "__main__":
    unittest.main()
