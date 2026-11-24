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
"""1:1 unit tests for `commands.harness.review_gate_diff`."""

from __future__ import annotations

import unittest

from commands.harness import review_gate_diff as rgd
from lib.formal.anchors import parse_unified_diff_list

_CODE_EXTS = frozenset({".cc", ".py", ".kt"})


class DiffMetadataAndPathMapTest(unittest.TestCase):
    """Tests manifest diff extraction, line maps, and `old_path` / deletion maps."""

    def test_module_metadata_and_exports(self) -> None:
        self.assertTrue(rgd.__PURE_ZERO_IO__)
        self.assertEqual(rgd.__all__, sorted(rgd.__all__))
        for name in rgd.__all__:
            self.assertTrue(hasattr(rgd, name), f"Missing export: {name}")
        self.assertFalse(hasattr(rgd, "normalize_stage1_outputs"))
        from lib.formal import anchors
        self.assertIn("HUNK_HEADER_RE", anchors.__all__)
        self.assertTrue(hasattr(anchors, "HUNK_HEADER_RE"))

    def test_resolve_manifest_removed_lines_explicit_vs_derived(self) -> None:
        del_diff = (
            "diff --git a/gone.cc b/gone.cc\ndeleted file mode 100644\n"
            "--- a/gone.cc\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a;\n-b;\n"
        )
        self.assertEqual(
            rgd.resolve_manifest_removed_lines({
                "review_scope": "full",
                "diff_text": del_diff,
            }),
            {"gone.cc": [1, 2]},
        )
        self.assertEqual(
            rgd.resolve_manifest_removed_lines({
                "review_scope": "full",
                "unified_diff": del_diff,
            }),
            {"gone.cc": [1, 2]},
        )
        self.assertEqual(
            rgd.resolve_manifest_removed_lines({
                "review_scope": "full",
                "diff_text": del_diff,
                "removed_lines_by_file": {},
            }),
            {},
        )
        self.assertEqual(
            rgd.resolve_manifest_removed_lines({
                "review_scope": "incremental",
                "diff_text": del_diff,
            }),
            {},
        )
        # Explicit mapping MUST normalize paths, dedupe, drop bool/invalid items,
        # and convert `set[int]` values into sorted JSON-serializable `list[int]`.
        self.assertEqual(
            rgd.resolve_manifest_removed_lines({
                "removed_lines_by_file": {
                    "/src/a.cc": {5, 2},
                    "src\\a.cc": [2, 1, True, False, 0, -3, "bad", "4"],
                    "scalar.cc": "12",
                    "empty.cc": [],
                },
            }),
            {"src/a.cc": [1, 2, 4, 5]},
        )
        self.assertEqual(
            rgd.resolve_manifest_removed_lines({"removed_lines_by_file": "bad"}),
            {},
        )

    def test_extract_manifest_diff_text_prefers_full_diff_text(self) -> None:
        self.assertEqual(
            rgd.extract_manifest_diff_text({
                "full_diff_text": "FULL",
                "diff_text": "--- prev/x",
            }),
            "FULL",
        )
        self.assertEqual(
            rgd.extract_manifest_diff_text({"unified_diff": "UNI"}),
            "UNI",
        )

    def test_incremental_changed_lines_preserves_b_dir_and_unions_collisions(
        self,) -> None:
        self.assertIsNone(
            rgd.incremental_changed_lines({"review_scope": "full"}))
        self.assertIsNone(
            rgd.incremental_changed_lines({"review_scope": "incremental"}))
        self.assertEqual(
            rgd.incremental_changed_lines({
                "review_scope": "incremental",
                "changed_lines_by_file": {
                    "b/driver.cc": [1, 4, True],
                    "/src/a.cc": [2],
                    "src\\a.cc": [5],
                },
            }),
            {
                "b/driver.cc": {1, 4},
                "src/a.cc": {2, 5}
            },
        )

    def test_extract_diff_spans_map_tracks_rename_add_delete(self) -> None:
        diff = ("diff --git a/old.cc b/new.cc\n"
                "similarity index 90%\n"
                "rename from old.cc\n"
                "rename to new.cc\n"
                "--- a/old.cc\n"
                "+++ b/new.cc\n"
                "@@ -1,2 +1,2 @@\n"
                " int keep = 1;\n"
                "-int a = 0;\n"
                "+int a = 2;\n"
                "diff --git a/fresh.cc b/fresh.cc\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/fresh.cc\n"
                "@@ -0,0 +1,1 @@\n"
                "+int brand_new = 1;\n"
                "diff --git a/gone.cc b/gone.cc\n"
                "deleted file mode 100644\n"
                "--- a/gone.cc\n"
                "+++ /dev/null\n"
                "@@ -1,1 +0,0 @@\n"
                "-int gone = 1;\n")
        self.assertEqual(
            {
                path: span.old_path
                for path, span in rgd.extract_diff_spans_map(diff).items()
            },
            {
                "new.cc": "old.cc",
                "fresh.cc": None,
                "gone.cc": "gone.cc"
            },
        )
        self.assertEqual(rgd.extract_diff_spans_map(""), {})
        self.assertEqual(
            rgd.extract_diff_spans_map(
                "--- prev/x.cc\n+++ curr/x.cc\n+ bad\n"),
            {},
        )

    def test_extract_deleted_file_removed_lines_only_collects_deletions(
        self,) -> None:
        diff = ("diff --git a/keep.cc b/keep.cc\n"
                "--- a/keep.cc\n+++ b/keep.cc\n"
                "@@ -1,2 +1,1 @@\n-old = 1;\n keep;\n"
                "diff --git a/gone.cc b/gone.cc\n"
                "deleted file mode 100644\n"
                "--- a/gone.cc\n+++ /dev/null\n"
                "@@ -1,3 +0,0 @@\n-a;\n-b;\n-c;\n")
        self.assertEqual(
            rgd.extract_deleted_file_removed_lines(diff),
            {"gone.cc": [1, 2, 3]},
        )
        self.assertEqual(rgd.extract_deleted_file_removed_lines(""), {})
        self.assertEqual(
            rgd.extract_deleted_file_removed_lines("@@ -1,1 +1,1 @@\n"), {})

    def test_compute_removed_lines_delta_cases(self) -> None:
        prev = "--- a/keep.cc\n+++ b/keep.cc\n@@ -1,2 +1,1 @@\n-old = 1;\n keep;\n"
        self.assertEqual(rgd.compute_removed_lines_delta(prev, prev), {})
        curr_del = (prev +
                    "diff --git a/gone.cc b/gone.cc\ndeleted file mode 100644\n"
                    "--- a/gone.cc\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a;\n-b;\n")
        self.assertEqual(
            rgd.compute_removed_lines_delta(prev, curr_del),
            {"gone.cc": [1, 2]},
        )
        self.assertEqual(rgd.compute_removed_lines_delta("", ""), {})
        self.assertEqual(rgd.compute_removed_lines_delta(prev, "bad\ndiff"), {})

    def test_compute_removed_lines_delta_mod_to_delete_and_malformed_prev(
        self,) -> None:
        prev_mod = ("--- a/gone.cc\n+++ b/gone.cc\n@@ -1,2 +1,2 @@\n"
                    "-old1;\n+new1;\n keep;\n")
        curr_del = (
            "diff --git a/gone.cc b/gone.cc\ndeleted file mode 100644\n"
            "--- a/gone.cc\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-old1;\n-keep;\n")
        self.assertEqual(
            rgd.compute_removed_lines_delta(prev_mod, curr_del),
            {"gone.cc": [1, 2]},
        )
        self.assertEqual(
            rgd.compute_removed_lines_delta("bad diff header", curr_del),
            {"gone.cc": [1, 2]},
        )
        self.assertEqual(
            rgd.compute_removed_lines_delta("@@ -1,1 +1,1 @@\n", curr_del),
            {"gone.cc": [1, 2]},
        )
        self.assertEqual(
            rgd.compute_removed_lines_delta(prev_mod, "@@ -1,1 +1,1 @@\n"), {})

    def test_compute_removed_lines_delta_aggregates_rewrite_and_old_path_change(
        self,
    ) -> None:
        # `git diff -B` rewrite: delete + add sections share canonical_path `rw.cc`.
        rewrite_diff = (
            "diff --git a/rw.cc b/rw.cc\n"
            "deleted file mode 100644\n"
            "--- a/rw.cc\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-old1();\n-old2();\n"
            "diff --git a/rw.cc b/rw.cc\n"
            "new file mode 100644\n"
            "--- /dev/null\n+++ b/rw.cc\n"
            "@@ -0,0 +1,1 @@\n+new1();\n"
        )
        self.assertEqual(
            rgd.compute_removed_lines_delta("", rewrite_diff),
            {"rw.cc": [1, 2]},
        )
        # Same rewrite across consecutive patchsets cancels to `{}`.
        self.assertEqual(
            rgd.compute_removed_lines_delta(rewrite_diff, rewrite_diff),
            {},
        )
        # Changed `old_path`: PS1 edited `target.cc` line 1, PS2 replaced
        # `target.cc` via rename `other.cc -> target.cc` removing line 1.
        ps1 = (
            "diff --git a/target.cc b/target.cc\n"
            "--- a/target.cc\n+++ b/target.cc\n"
            "@@ -1,2 +1,2 @@\n-a();\n+b();\n keep();\n"
        )
        ps2 = (
            "diff --git a/other.cc b/target.cc\n"
            "similarity index 75%\n"
            "rename from other.cc\n"
            "rename to target.cc\n"
            "--- a/other.cc\n+++ b/target.cc\n"
            "@@ -1,2 +1,2 @@\n-other_old();\n+other_new();\n keep();\n"
        )
        self.assertEqual(
            rgd.compute_removed_lines_delta(ps1, ps2),
            {"target.cc": [1]},
        )


class FilterUnifiedDiffToLinesTest(unittest.TestCase):
    """Tests `filter_unified_diff_to_lines` slicing and boundary recovery."""

    def test_preserves_matching_hunks_and_skips_untouched_files(self) -> None:
        full_diff = ("diff --git a/untouched.cc b/untouched.cc\n"
                     "index 1111111..2222222 100644\n"
                     "--- a/untouched.cc\n"
                     "+++ b/untouched.cc\n"
                     "@@ -1,2 +1,3 @@\n"
                     " int a = 1;\n"
                     "+int b = 2;\n"
                     " int c = 3;\n"
                     "diff --git a/edited.cc b/edited.cc\n"
                     "index 3333333..4444444 100644\n"
                     "--- a/edited.cc\n"
                     "+++ b/edited.cc\n"
                     "@@ -1,2 +1,3 @@\n"
                     " int first = 0;\n"
                     "+int hunk1 = 1;\n"
                     " int second = 0;\n"
                     "@@ -20,2 +21,3 @@\n"
                     " void run() {\n"
                     '+  std::ifstream bad("测试_🚀_é");\n'
                     " }\n"
                     "\\ No newline at end of file\n")
        sliced = rgd.filter_unified_diff_to_lines(full_diff,
                                                  {"edited.cc": [22]})
        self.assertNotIn("untouched.cc", sliced)
        self.assertNotIn("hunk1", sliced)
        self.assertIn("@@ -20,2 +21,3 @@", sliced)
        self.assertIn("\\ No newline at end of file", sliced)
        parsed = parse_unified_diff_list(sliced, strict=True)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].canonical_path, "edited.cc")
        self.assertEqual(parsed[0].post_added_lines, frozenset({22}))
        self.assertEqual(rgd.filter_unified_diff_to_lines(full_diff, {}), "")
        self.assertEqual(rgd.filter_unified_diff_to_lines("", {"a.cc": [1]}),
                         "")

    def test_preserves_files_under_top_level_b_and_a_directories(self) -> None:
        diff = ("diff --git a/b/driver.cc b/b/driver.cc\n"
                "--- a/b/driver.cc\n"
                "+++ b/b/driver.cc\n"
                "@@ -1,1 +1,2 @@\n"
                " ok;\n"
                "+bug;\n"
                "diff --git a/a/core.cc b/a/core.cc\n"
                "--- a/a/core.cc\n"
                "+++ b/a/core.cc\n"
                "@@ -1,1 +1,2 @@\n"
                " keep;\n"
                "+fix;\n")
        sliced = rgd.filter_unified_diff_to_lines(diff, {
            "b/driver.cc": [2],
            "a/core.cc": [2]
        })
        parsed = parse_unified_diff_list(sliced, strict=True)
        self.assertEqual(
            [s.canonical_path for s in parsed],
            ["b/driver.cc", "a/core.cc"],
        )

    def test_handles_dash_body_and_deleted_file(self) -> None:
        del_diff = ("diff --git a/guard.cc b/guard.cc\n"
                    "deleted file mode 100644\n"
                    "index 1111111..0000000\n"
                    "--- a/guard.cc\n"
                    "+++ /dev/null\n"
                    "@@ -1,3 +0,0 @@\n"
                    "---- not a header\n"
                    "-if (!ok) abort();\n"
                    "-return;\n")
        sliced = rgd.filter_unified_diff_to_lines(
            del_diff, {}, removed_lines_by_file={"guard.cc": [1, 2, 3]})
        parsed = parse_unified_diff_list(sliced, strict=True)
        self.assertEqual(len(parsed), 1)
        self.assertTrue(parsed[0].is_deletion)
        self.assertEqual(parsed[0].pre_removed_lines, frozenset({1, 2, 3}))

    def test_matches_renamed_section_via_old_path_and_bare_headers(
        self,) -> None:
        bare_two = (
            "--- a/old.cc\n+++ b/new.cc\n@@ -1,1 +1,1 @@\n-a;\n+b;\n"
            "--- a/plain.cc\n+++ b/plain.cc\n@@ -1,1 +1,1 @@\n-c;\n+d;\n")
        sliced = rgd.filter_unified_diff_to_lines(bare_two, {"old.cc": [1]})
        self.assertIn("+++ b/new.cc", sliced)
        self.assertNotIn("plain.cc", sliced)

    def test_ignores_escaping_header_paths(self) -> None:
        bad = "--- a/../escape.cc\n+++ b/../escape.cc\n@@ -1,2 +1,2 @@\n+x\n"
        self.assertEqual(
            rgd.filter_unified_diff_to_lines(bad, {"escape.cc": [1]}), "")

    def test_recovers_next_diff_git_section_after_truncated_hunk(self) -> None:
        trunc = ("diff --git a/first.cc b/first.cc\n"
                 "--- a/first.cc\n"
                 "+++ b/first.cc\n"
                 "@@ -1,3 +1,3 @@\n"
                 " keep\n"
                 "-old\n"
                 "+new\n"
                 "diff --git a/second.cc b/second.cc\n"
                 "--- a/second.cc\n"
                 "+++ b/second.cc\n"
                 "@@ -1,1 +1,2 @@\n"
                 " ok\n"
                 "+bug;\n")
        sliced = rgd.filter_unified_diff_to_lines(trunc, {"second.cc": [2]})
        self.assertNotIn("first.cc", sliced)
        parsed = parse_unified_diff_list(sliced, strict=True)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].canonical_path, "second.cc")
        self.assertEqual(parsed[0].post_added_lines, frozenset({2}))

    def test_recovers_next_hunk_header_after_truncated_same_file_hunk(
        self,) -> None:
        trunc = ("diff --git a/same.cc b/same.cc\n"
                 "--- a/same.cc\n"
                 "+++ b/same.cc\n"
                 "@@ -1,3 +1,3 @@\n"
                 " keep\n"
                 "-old\n"
                 "@@ -20,1 +20,2 @@\n"
                 " ok\n"
                 "+bug;\n")
        sliced = rgd.filter_unified_diff_to_lines(trunc, {"same.cc": [21]})
        parsed = parse_unified_diff_list(sliced, strict=True)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].post_added_lines, frozenset({21}))

    def test_preserves_no_prefix_added_b_and_deleted_a_paths(self) -> None:
        add_b = (
            "diff --git b/new.cc b/new.cc\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/new.cc\n"
            "@@ -0,0 +1,1 @@\n"
            "+int x = 1;\n"
        )
        self.assertIn(
            "+++ b/new.cc",
            rgd.filter_unified_diff_to_lines(add_b, {"b/new.cc": [1]}),
        )
        del_a = (
            "diff --git a/old.cc a/old.cc\n"
            "deleted file mode 100644\n"
            "--- a/old.cc\n"
            "+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n"
            "-int y = 2;\n"
        )
        self.assertIn(
            "--- a/old.cc",
            rgd.filter_unified_diff_to_lines(
                del_a, {}, removed_lines_by_file={"a/old.cc": [1]}),
        )

    def test_flushes_incomplete_minus_binary_and_mode_only_headers(
        self,
    ) -> None:
        # Incomplete `--- ` preamble must not bleed into next `--- `/`+++ `.
        incomplete = (
            "--- a/dangling.cc\n"
            "--- a/real.cc\n+++ b/real.cc\n"
            "@@ -1,1 +1,2 @@\n ok;\n+bug;\n"
        )
        for label, raw_diff, expected_path in (
            ("incomplete_minus", incomplete, "real.cc"),
            (
                "binary_diff_other_file",
                "diff --git a/img.png b/img.png\n"
                "index 111..222 100644\n"
                "Binary files a/img.png and b/img.png differ\n"
                "--- a/real.cc\n+++ b/real.cc\n"
                "@@ -1,1 +1,2 @@\n ok;\n+bug;\n",
                "real.cc",
            ),
            (
                "binary_diff_same_path",
                "diff --git a/real.cc b/real.cc\n"
                "Binary files a/real.cc and b/real.cc differ\n"
                "--- a/real.cc\n+++ b/real.cc\n"
                "@@ -1,1 +1,2 @@\n ok;\n+bug;\n",
                "real.cc",
            ),
            (
                "git_binary_patch",
                "diff --git a/blob.bin b/blob.bin\n"
                "GIT binary patch\n"
                "literal 0\nHcmV?d00001\n\n"
                "--- a/real.cc\n+++ b/real.cc\n"
                "@@ -1,1 +1,2 @@\n ok;\n+bug;\n",
                "real.cc",
            ),
            (
                "mode_only_prefixed",
                "diff --git a/tool.sh b/tool.sh\n"
                "old mode 100644\nnew mode 100755\n"
                "--- a/real.cc\n+++ b/real.cc\n"
                "@@ -1,1 +1,2 @@\n ok;\n+bug;\n",
                "real.cc",
            ),
            (
                "mode_only_no_prefix",
                "diff --git tool.sh tool.sh\n"
                "old mode 100644\nnew mode 100755\n"
                "--- a/real.cc\n+++ b/real.cc\n"
                "@@ -1,1 +1,2 @@\n ok;\n+bug;\n",
                "real.cc",
            ),
            (
                "mode_only_before_new_file",
                "diff --git a/tool.sh b/tool.sh\n"
                "old mode 100644\nnew mode 100755\n"
                "--- /dev/null\n+++ b/added.cc\n"
                "@@ -0,0 +1,2 @@\n+a;\n+b;\n",
                "added.cc",
            ),
        ):
            sliced = rgd.filter_unified_diff_to_lines(
                raw_diff, {expected_path: [2]}
            )
            parsed = parse_unified_diff_list(sliced, strict=True)
            self.assertEqual(
                [s.canonical_path for s in parsed],
                [expected_path],
                msg=label,
            )
            self.assertEqual(parsed[0].post_added_lines,
                             frozenset({1, 2}) if expected_path == "added.cc" else frozenset({2}),
                             msg=label)

    def test_unicode_raw_and_octal_c_quoted_paths(self) -> None:
        raw_path = "src/täst_中文_🚀.cc"
        raw_diff = (
            f"diff --git a/{raw_path} b/{raw_path}\n"
            f"--- a/{raw_path}\n"
            f"+++ b/{raw_path}\n"
            "@@ -1,1 +1,2 @@\n"
            " ok();\n"
            "+added();\n"
        )
        # Octal UTF-8 for `src/测试_🚀.cc` (`\346\265\213` = 测, `\350\257\225` = 试,
        # `\360\237\232\200` = 🚀).
        quoted_old = r'"a/src/\346\265\213\350\257\225_\360\237\232\200.cc"'
        quoted_new = r'"b/src/\346\265\213\350\257\225_\360\237\232\200.cc"'
        decoded_quoted = "src/测试_🚀.cc"
        quoted_diff = (
            f"diff --git {quoted_old} {quoted_new}\n"
            f"--- {quoted_old}\n"
            f"+++ {quoted_new}\n"
            "@@ -1,1 +1,2 @@\n"
            " keep();\n"
            "+new_fn();\n"
        )
        combined = raw_diff + quoted_diff
        spans = rgd.extract_diff_spans_map(combined)
        self.assertEqual(set(spans), {raw_path, decoded_quoted})

        sliced_raw = rgd.filter_unified_diff_to_lines(combined, {raw_path: [2]})
        parsed_raw = parse_unified_diff_list(sliced_raw, strict=True)
        self.assertEqual([s.canonical_path for s in parsed_raw], [raw_path])

        sliced_q = rgd.filter_unified_diff_to_lines(combined, {decoded_quoted: [2]})
        parsed_q = parse_unified_diff_list(sliced_q, strict=True)
        self.assertEqual([s.canonical_path for s in parsed_q], [decoded_quoted])

        self.assertEqual(
            rgd.count_code_lines_changed(combined, {}, _CODE_EXTS),
            ([raw_path, decoded_quoted], 2),
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                combined, {decoded_quoted: [2]}, _CODE_EXTS, is_incremental=True
            ),
            ([decoded_quoted], 1),
        )


class CountCodeLinesChangedTest(unittest.TestCase):
    """Focused AAA tests for `count_code_lines_changed`."""

    def test_whole_file_deletion_counts_all_removed_lines(self) -> None:
        whole_del = ("diff --git a/guard.cc b/guard.cc\n"
                     "deleted file mode 100644\n"
                     "--- a/guard.cc\n"
                     "+++ /dev/null\n"
                     "@@ -1,4 +0,0 @@\n"
                     "-void a() {}\n-void b() {}\n-void c() {}\n-void d() {}\n")
        self.assertEqual(
            rgd.count_code_lines_changed(whole_del, {}, _CODE_EXTS),
            (["guard.cc"], 4),
        )

    def test_in_file_pure_deletion_does_not_collapse_to_one(self) -> None:
        body = "".join(f"-int x{i} = {i};\n" for i in range(35))
        diff = f"--- a/big.cc\n+++ b/big.cc\n@@ -10,35 +9,0 @@\n{body}"
        self.assertEqual(
            rgd.count_code_lines_changed(diff, {"big.cc": [9]}, _CODE_EXTS),
            (["big.cc"], 35),
        )
        self.assertEqual(
            rgd.count_code_lines_changed(diff, {"big.cc": [9]},
                                         _CODE_EXTS,
                                         is_incremental=True),
            (["big.cc"], 35),
        )

    def test_mixed_edit_and_rename_from_code_to_doc(self) -> None:
        mixed = ("--- a/mix.py\n+++ b/mix.py\n@@ -1,2 +1,3 @@\n"
                 " keep = 1\n-old = 2\n+new_a = 2\n+new_b = 3\n")
        self.assertEqual(
            rgd.count_code_lines_changed(mixed, {}, _CODE_EXTS),
            (["mix.py"], 3),
        )
        ren = ("diff --git a/old.py b/note.txt\n"
               "similarity index 50%\n"
               "rename from old.py\nrename to note.txt\n"
               "--- a/old.py\n+++ b/note.txt\n@@ -1,2 +1,1 @@\n"
               "-a = 1\n-b = 2\n+doc\n")
        self.assertEqual(
            rgd.count_code_lines_changed(ren, {}, _CODE_EXTS),
            (["note.txt"], 3),
        )

    def test_docs_only_diff_returns_zero(self) -> None:
        doc_diff = "--- a/README.md\n+++ b/README.md\n@@ -1,1 +1,2 @@\n a\n+b\n"
        self.assertEqual(rgd.count_code_lines_changed(doc_diff, {}, _CODE_EXTS),
                         ([], 0))

    def test_incremental_with_explicit_removed_lines_map(self) -> None:
        mixed = ("--- a/mix.py\n+++ b/mix.py\n@@ -1,2 +1,3 @@\n"
                 " keep = 1\n-old = 2\n+new_a = 2\n+new_b = 3\n")
        self.assertEqual(
            rgd.count_code_lines_changed(
                mixed,
                {},
                _CODE_EXTS,
                is_incremental=True,
                removed_lines_by_file={},
            ),
            ([], 0),
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                mixed,
                {"mix.py": [2]},
                _CODE_EXTS,
                is_incremental=True,
                removed_lines_by_file={"mix.py": [2]},
            ),
            (["mix.py"], 2),
        )

    def test_incremental_preserves_top_level_b_dir_path(self) -> None:
        diff = ("diff --git a/b/driver.cc b/b/driver.cc\n"
                "--- a/b/driver.cc\n+++ b/b/driver.cc\n"
                "@@ -1,1 +1,2 @@\n ok;\n+bug;\n")
        self.assertEqual(
            rgd.count_code_lines_changed(
                diff,
                {"b/driver.cc": [2]},
                _CODE_EXTS,
                is_incremental=True,
            ),
            (["b/driver.cc"], 1),
        )

    def test_incremental_pure_deletion_hunk_beside_prior_added_hunk(
        self,) -> None:
        del_body = "".join(f"-int d{i} = {i};\n" for i in range(35))
        zero_ctx_diff = ("--- a/m.cc\n+++ b/m.cc\n"
                         "@@ -1,2 +1,3 @@\n a;\n+b;\n c;\n"
                         f"@@ -50,35 +51,0 @@\n{del_body}")
        self.assertEqual(
            rgd.count_code_lines_changed(
                zero_ctx_diff,
                {"m.cc": [51]},
                _CODE_EXTS,
                is_incremental=True,
            ),
            (["m.cc"], 35),
        )
        # Same scenario with standard unified=3 context around the deletion.
        ctx_diff = ("--- a/m.cc\n+++ b/m.cc\n"
                    "@@ -1,2 +1,3 @@\n a;\n+b;\n c;\n"
                    "@@ -47,7 +48,4 @@\n ctx1;\n ctx2;\n ctx3;\n"
                    "-del1;\n-del2;\n-del3;\n ctx4;\n")
        self.assertEqual(
            rgd.count_code_lines_changed(
                ctx_diff,
                {"m.cc": [51]},
                _CODE_EXTS,
                is_incremental=True,
            ),
            (["m.cc"], 3),
        )

    def test_incremental_mixed_edit_without_removed_map(self) -> None:
        mixed = "--- a/m.cc\n+++ b/m.cc\n@@ -1,2 +1,2 @@\n keep;\n-old;\n+new;\n"
        self.assertEqual(
            rgd.count_code_lines_changed(mixed, {"m.cc": [2]},
                                         _CODE_EXTS,
                                         is_incremental=True),
            (["m.cc"], 1),
        )

    def test_incremental_mixed_hunk_deletion_and_multi_hunk_pure_deletion(
        self,) -> None:
        # Standard git-diff ordering (`-` before `+`): 35 removed replaced by 1 added.
        mixed_std = (
            "--- a/m.cc\n+++ b/m.cc\n@@ -1,36 +1,2 @@\n keep;\n" +
            "".join(f"-d{i};\n" for i in range(35)) + "+new_a;\n"
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                mixed_std, {"m.cc": [2]}, _CODE_EXTS, is_incremental=True),
            (["m.cc"], 35),
        )
        # Trailing deletion (`+` before `-`): anchor sits at line 3.
        mixed_del = (
            "--- a/m.cc\n+++ b/m.cc\n@@ -1,36 +1,2 @@\n keep;\n+new_a;\n" +
            "".join(f"-d{i};\n" for i in range(35))
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                mixed_del, {"m.cc": [3]}, _CODE_EXTS, is_incremental=True),
            (["m.cc"], 35),
        )
        # Adjacent `-U0` hunks: hunk 2 anchored at line 2 must NOT pick up hunk 1.
        adj_zero = (
            "--- a/m.cc\n+++ b/m.cc\n"
            "@@ -1,4 +1,1 @@\n-a1;\n-a2;\n-a3;\n keep1;\n"
            "@@ -10,1 +2,0 @@\n-tail;\n"
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                adj_zero, {"m.cc": [2]}, _CODE_EXTS, is_incremental=True),
            (["m.cc"], 1),
        )
        adj_mixed = (
            "--- a/m.cc\n+++ b/m.cc\n"
            "@@ -1,4 +1,1 @@\n-a1;\n-a2;\n-a3;\n-a4;\n+rep;\n"
            "@@ -10,1 +2,0 @@\n-tail;\n"
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                adj_mixed, {"m.cc": [2]}, _CODE_EXTS, is_incremental=True),
            (["m.cc"], 1),
        )
        multi_del = (
            "--- a/p.cc\n+++ b/p.cc\n"
            "@@ -1,4 +1,1 @@\n-a1;\n-a2;\n-a3;\n keep1;\n"
            "@@ -50,4 +47,1 @@\n-b1;\n-b2;\n-b3;\n keep2;\n"
        )
        # Only hunk 2 anchored at line 47 is counted (3, not 6).
        self.assertEqual(
            rgd.count_code_lines_changed(
                multi_del, {"p.cc": [47]}, _CODE_EXTS, is_incremental=True),
            (["p.cc"], 3),
        )

    def test_fallback_on_empty_or_unparseable_diff(self) -> None:
        self.assertEqual(
            rgd.count_code_lines_changed("", {
                "a.kt": [1, 2, 3],
                "README.md": [1]
            }, _CODE_EXTS),
            (["a.kt"], 3),
        )
        self.assertEqual(
            rgd.count_code_lines_changed("preamble only text\n",
                                         {"a.kt": [1, 2]}, _CODE_EXTS),
            (["a.kt"], 2),
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                "diff --git a/a.kt b/a.kt\n+val x = 1\n",
                {"a.kt": [1, 2]},
                _CODE_EXTS,
                removed_lines_by_file={"gone.cc": [1, 2, 3]},
            ),
            (["a.kt", "gone.cc"], 5),
        )
        # Fallback normalizes colliding paths, dedupes lines, and drops invalid values.
        self.assertEqual(
            rgd.count_code_lines_changed(
                "",
                {
                    "/src/a.cc": [1, 1, True, 0, -2],
                    "src\\a.cc": [1, 2, "bad"],
                    "scalar.cc": "12",
                },
                _CODE_EXTS,
                removed_lines_by_file={"/gone\\b.cc": [3, 3, False]},
            ),
            (["src/a.cc", "gone/b.cc"], 3),
        )

    def test_incremental_partial_allowed_post_does_not_under_count_deletions(
        self,
    ) -> None:
        # 35 deleted lines before 35 added lines; only anchor line 2 in allowed_post.
        dels = "".join(f"-d{i};\n" for i in range(35))
        adds35 = "".join(f"+a{i};\n" for i in range(35))
        rep35 = (
            "--- a/m.cc\n+++ b/m.cc\n@@ -1,36 +1,36 @@\n keep;\n"
            f"{dels}{adds35}"
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                rep35, {"m.cc": [2]}, _CODE_EXTS, is_incremental=True
            ),
            (["m.cc"], 35),
        )
        # 35 deleted lines before 6 added lines; only anchor line 2 in allowed_post.
        adds6 = "".join(f"+a{i};\n" for i in range(6))
        rep6 = (
            "--- a/m.cc\n+++ b/m.cc\n@@ -1,36 +1,7 @@\n keep;\n"
            f"{dels}{adds6}"
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                rep6, {"m.cc": [2]}, _CODE_EXTS, is_incremental=True
            ),
            (["m.cc"], 35),
        )
        # Non-contiguous allowed_post across a 5-for-5 replacement stays exact (5).
        rep5 = (
            "--- a/m.cc\n+++ b/m.cc\n@@ -1,6 +1,6 @@\n keep;\n"
            + "".join(f"-d{i};\n" for i in range(5))
            + "".join(f"+a{i};\n" for i in range(5))
        )
        self.assertEqual(
            rgd.count_code_lines_changed(
                rep5, {"m.cc": [2, 4]}, _CODE_EXTS, is_incremental=True
            ),
            (["m.cc"], 5),
        )

    def test_extract_all_removed_lines_and_rename_swap_isolation(self) -> None:
        swap_diff = (
            "diff --git a/a.cc b/b.cc\n"
            "copy from a.cc\n"
            "copy to b.cc\n"
            "--- a/a.cc\n"
            "+++ b/b.cc\n"
            "@@ -1,2 +1,2 @@\n"
            "-old_b();\n"
            "+new_b();\n"
            " keep();\n"
            "diff --git a/a.cc b/a.cc\n"
            "--- a/a.cc\n"
            "+++ b/a.cc\n"
            "@@ -1,2 +1,2 @@\n"
            "-old_a();\n"
            "+new_a();\n"
            " keep();\n"
        )
        self.assertEqual(
            rgd.extract_all_removed_lines(swap_diff),
            {"a.cc": [1], "b.cc": [1]},
        )
        sliced = rgd.filter_unified_diff_to_lines(swap_diff, {"a.cc": [1]})
        self.assertIn("a/a.cc b/a.cc", sliced)
        self.assertNotIn("b/b.cc", sliced)
        files, count = rgd.count_code_lines_changed(
            swap_diff, {"a.cc": [1]}, _CODE_EXTS, is_incremental=True)
        self.assertEqual(files, ["a.cc"])
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
