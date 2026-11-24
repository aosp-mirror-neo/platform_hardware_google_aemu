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
"""Unit tests for `commands.gerrit.stack.diff_lines`."""

from __future__ import annotations

import os
import sys
import unittest

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))),
    "src",
)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from commands.gerrit.stack.diff_lines import (
    parse_diff_lines_and_spans,
    parse_tolerant_diff_spans,
)
from commands.gerrit.stack.formal_spec_adapter import stanza_mentions_formal_path
from lib.formal.anchors import FormalGateError, parse_unified_diff_list


class DiffLinesParserTest(unittest.TestCase):
    """Covers `parse_diff_lines_and_spans` and `parse_tolerant_diff_spans` edge cases."""

    def test_parse_diff_lines_extracts_crlf_edits_and_deletions(self) -> None:
        diff = ("diff --git a/deleted.txt b/deleted.txt\r\n"
                "deleted file mode 100644\r\n"
                "index 1111111..0000000\r\n"
                "--- a/deleted.txt\r\n"
                "+++ /dev/null\r\n"
                "@@ -1,2 +0,0 @@\r\n"
                "-first line\r\n"
                "-second line\r\n"
                "diff --git a/edited.py b/edited.py\r\n"
                "index 2222222..3333333 100644\r\n"
                "--- a/edited.py\r\n"
                "+++ b/edited.py\r\n"
                "@@ -1,2 +1,2 @@\r\n"
                " keep\r\n"
                "-old_val = 1\r\n"
                "+new_val = 2\r\n")
        entries = {e.path: e for e in parse_diff_lines_and_spans(diff)[0]}
        self.assertEqual(set(entries), {"deleted.txt", "edited.py"})
        self.assertTrue(entries["deleted.txt"].is_deleted)
        self.assertEqual(entries["deleted.txt"].removed_lines, {
            1: "first line",
            2: "second line",
        })
        self.assertFalse(entries["edited.py"].is_deleted)
        self.assertEqual(entries["edited.py"].added_lines, {2: "new_val = 2"})
        self.assertEqual(entries["edited.py"].removed_lines,
                         {2: "old_val = 1"})

    def test_parse_diff_lines_handles_zero_byte_add_and_delete(self) -> None:
        diff = ("diff --git a/empty_new.tla b/empty_new.tla\r\n"
                "new file mode 100644\r\n"
                "index 0000000..e69de29\r\n"
                "diff --git a/empty_del.lean b/empty_del.lean\r\n"
                "deleted file mode 100644\r\n"
                "index e69de29..0000000\r\n")
        entries = {e.path: e for e in parse_diff_lines_and_spans(diff)[0]}
        self.assertEqual(set(entries), {"empty_new.tla", "empty_del.lean"})
        self.assertFalse(entries["empty_new.tla"].is_deleted)
        self.assertEqual(entries["empty_new.tla"].added_lines, {})
        self.assertEqual(entries["empty_new.tla"].removed_lines, {})
        self.assertTrue(entries["empty_del.lean"].is_deleted)
        self.assertEqual(entries["empty_del.lean"].added_lines, {})
        self.assertEqual(entries["empty_del.lean"].removed_lines, {})

    def test_parse_diff_lines_handles_renames_and_ambiguous_b_slash_renames(
            self) -> None:
        diff = ("diff --git a/old_name.tla b/new_name.tla\r\n"
                "similarity index 100%\r\n"
                "rename from old_name.tla\r\n"
                "rename to new_name.tla\r\n"
                "diff --git a/dir b/old_ambig.tla b/dir b/new_ambig.tla\r\n"
                "similarity index 100%\r\n"
                "rename from dir b/old_ambig.tla\r\n"
                "rename to dir b/new_ambig.tla\r\n")
        entries = {e.path: e for e in parse_diff_lines_and_spans(diff)[0]}
        self.assertEqual(set(entries), {"new_name.tla", "dir b/new_ambig.tla"})
        self.assertFalse(entries["new_name.tla"].is_deleted)
        self.assertFalse(entries["dir b/new_ambig.tla"].is_deleted)

    def test_parse_diff_lines_skips_invalid_non_formal_paths(self) -> None:
        diff = ("diff --git a/bad\\path.py b/bad\\path.py\r\n"
                "--- a/bad\\path.py\r\n"
                "+++ b/bad\\path.py\r\n"
                "@@ -1 +1 @@\r\n"
                "-x = 1\r\n"
                "+x = 2\r\n"
                "diff --git a/ok.py b/ok.py\r\n"
                "--- a/ok.py\r\n"
                "+++ b/ok.py\r\n"
                "@@ -1 +1 @@\r\n"
                "-a = 1\r\n"
                "+a = 2\r\n")
        entries = parse_diff_lines_and_spans(diff)[0]
        self.assertEqual([e.path for e in entries], ["ok.py"])

    def test_parse_diff_lines_raises_on_malformed_header(self) -> None:
        with self.assertRaises(FormalGateError) as err:
            parse_diff_lines_and_spans("diff --git a/unclosed\n")
        self.assertEqual(err.exception.error_code, "MALFORMED_DIFF_HEADER")

    def test_parse_diff_lines_symmetric_b_slash_zero_byte_and_mode_only(
            self) -> None:
        diff = ("diff --git a/dir b/empty.tla b/dir b/empty.tla\n"
                "new file mode 100644\n"
                "index 0000000..e69de29\n"
                "diff --git a/dir b/mode.py b/dir b/mode.py\n"
                "old mode 100644\n"
                "new mode 100755\n"
                "diff --git a/dir b/old_only.py b/dir b/new_only.py\n"
                "old mode 100644\n"
                "new mode 100755\n")
        entries = {e.path: e for e in parse_diff_lines_and_spans(diff)[0]}
        self.assertEqual(set(entries), {"dir b/empty.tla", "dir b/mode.py"})
        self.assertFalse(entries["dir b/empty.tla"].is_deleted)
        self.assertFalse(entries["dir b/mode.py"].is_deleted)

    def test_parse_tolerant_diff_spans_handles_symmetric_and_skips_unresolvable_ambiguous_headers(
            self) -> None:
        diff = ("diff --git a/foo/b/bar b/foo/b/bar\n"
                "old mode 100644\n"
                "new mode 100755\n"
                "diff --git a/dir b/empty.tla b/dir b/empty.tla\n"
                "new file mode 100644\n"
                "index 0000000..e69de29\n"
                "diff --git a/dir b/old_only.py b/dir b/new_only.py\n"
                "old mode 100644\n"
                "new mode 100755\n"
                "diff --git a/dir b/src.py b/dir b/dst.py\n"
                "similarity index 100%\n"
                "old mode 100644\n"
                "new mode 100755\n"
                "rename from dir b/src.py\n"
                "rename to dir b/dst.py\n")
        spans = parse_tolerant_diff_spans(diff)
        self.assertEqual(
            [(s.old_path, s.new_path, s.status, s.old_mode, s.new_mode)
             for s in spans],
            [
                ("foo/b/bar", "foo/b/bar", "modified", "100644", "100755"),
                (None, "dir b/empty.tla", "added", "", "100644"),
                ("dir b/src.py", "dir b/dst.py", "renamed", "100644", "100755"),
            ],
        )

    def test_parse_tolerant_diff_spans_skips_unresolvable_ambiguous_non_formal_header(
            self) -> None:
        unresolvable = ("diff --git a/dir b/old_only.py b/dir b/new_only.py\n"
                        "old mode 100644\n"
                        "new mode 100755\n")
        self.assertEqual(parse_tolerant_diff_spans(unresolvable), ())
        self.assertEqual(parse_diff_lines_and_spans(unresolvable), ((), ()))

    def test_parse_diff_lines_and_spans_empty_input(self) -> None:
        self.assertEqual(parse_diff_lines_and_spans(""), ((), ()))
        self.assertEqual(parse_diff_lines_and_spans("   \n"), ((), ()))

    def test_parse_diff_lines_and_spans_single_pass_parity(self) -> None:
        diff = ("diff --git a/a.py b/a.py\r\n"
                "--- a/a.py\r\n"
                "+++ b/a.py\r\n"
                "@@ -1 +1 @@\r\n"
                "-old = 1\r\n"
                "+new = 2\r\n"
                "diff --git a/bad\\path.py b/bad\\path.py\r\n"
                "--- a/bad\\path.py\r\n"
                "+++ b/bad\\path.py\r\n"
                "@@ -1 +1 @@\r\n"
                "-x = 1\r\n"
                "+x = 2\r\n")
        files, spans = parse_diff_lines_and_spans(diff)
        self.assertEqual(spans, parse_tolerant_diff_spans(diff))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].path, "a.py")
        self.assertEqual(spans[0].canonical_path, "a.py")

    def test_parse_diff_lines_and_spans_vs_tolerant_on_non_formal_malformed_header(
            self) -> None:
        with self.assertRaises(FormalGateError) as err:
            parse_diff_lines_and_spans("diff --git a/unclosed\n")
        self.assertEqual(err.exception.error_code, "MALFORMED_DIFF_HEADER")
        with self.assertRaises(FormalGateError) as span_err:
            parse_tolerant_diff_spans("diff --git a/unclosed\n")
        self.assertEqual(span_err.exception.error_code, "MALFORMED_DIFF_HEADER")

    def test_parse_diff_lines_and_spans_respects_is_protected_stanza_predicate(
            self) -> None:
        for bad_path in (
                "docs/verification/bad\\Spec.tla",
                "sub\\lakefile.toml",
                "docs/verification/bad\\verification_manifest.json",
        ):
            diff = (f"diff --git a/{bad_path} b/{bad_path}\n"
                    f"--- a/{bad_path}\n"
                    f"+++ b/{bad_path}\n"
                    "@@ -1 +1 @@\n"
                    "-a\n"
                    "+b\n")
            with self.subTest(path=bad_path):
                # Without a caller predicate, diff_lines stays generic and skips
                # INVALID_DIFF_PATH stanzas.
                self.assertEqual(parse_diff_lines_and_spans(diff), ((), ()))
                self.assertEqual(parse_tolerant_diff_spans(diff), ())
                with self.assertRaises(FormalGateError) as err:
                    parse_diff_lines_and_spans(
                        diff, is_protected_stanza=stanza_mentions_formal_path)
                self.assertEqual(err.exception.error_code, "INVALID_DIFF_PATH")
                with self.assertRaises(FormalGateError) as span_err:
                    parse_tolerant_diff_spans(
                        diff, is_protected_stanza=stanza_mentions_formal_path)
                self.assertEqual(span_err.exception.error_code,
                                 "INVALID_DIFF_PATH")

    def test_stanza_mentions_formal_path_aligns_cfg_classification(
            self) -> None:
        from lib.formal.manifest import (
            stanza_mentions_formal_path as mf_stanza_mentions_formal_path,
        )
        self.assertIs(
            stanza_mentions_formal_path, mf_stanza_mentions_formal_path)
        self.assertFalse(
            stanza_mentions_formal_path((
                "diff --git a/setup.cfg b/setup.cfg",
                "--- a/setup.cfg",
                "+++ b/setup.cfg",
            )))
        self.assertFalse(
            stanza_mentions_formal_path((
                "diff --git a/PREUPLOAD.cfg b/PREUPLOAD.cfg",
                "--- a/PREUPLOAD.cfg",
                "+++ b/PREUPLOAD.cfg",
            )))
        self.assertTrue(
            stanza_mentions_formal_path((
                "diff --git a/docs/verification/Model.cfg b/docs/verification/Model.cfg",
                "--- a/docs/verification/Model.cfg",
                "+++ b/docs/verification/Model.cfg",
            )))
        self.assertTrue(
            stanza_mentions_formal_path((
                "diff --git a/tools/emu-dev-cli/docs/verification/Model.cfg "
                "b/tools/emu-dev-cli/docs/verification/Model.cfg",
            )))
        self.assertTrue(
            stanza_mentions_formal_path((
                "diff --git a/formal/Model.tla b/formal/Model.cfg",
                "rename from formal/Model.tla",
                "rename to formal/Model.cfg",
            )))

        for bad_plain_cfg in ("bad\\setup.cfg", "protos/bad\\PREUPLOAD.cfg"):
            plain_diff = (f"diff --git a/{bad_plain_cfg} b/{bad_plain_cfg}\n"
                          f"--- a/{bad_plain_cfg}\n"
                          f"+++ b/{bad_plain_cfg}\n"
                          "@@ -1 +1 @@\n-a\n+b\n")
            with self.subTest(plain_cfg=bad_plain_cfg):
                self.assertEqual(
                    parse_diff_lines_and_spans(
                        plain_diff,
                        is_protected_stanza=stanza_mentions_formal_path),
                    ((), ()),
                )
                self.assertEqual(
                    parse_tolerant_diff_spans(
                        plain_diff,
                        is_protected_stanza=stanza_mentions_formal_path),
                    (),
                )

        bad_mf_cfg = "docs/verification/bad\\Model.cfg"
        mf_cfg_diff = (f"diff --git a/{bad_mf_cfg} b/{bad_mf_cfg}\n"
                       f"--- a/{bad_mf_cfg}\n"
                       f"+++ b/{bad_mf_cfg}\n"
                       "@@ -1 +1 @@\n-a\n+b\n")
        with self.assertRaises(FormalGateError) as mf_err:
            parse_diff_lines_and_spans(
                mf_cfg_diff, is_protected_stanza=stanza_mentions_formal_path)
        self.assertEqual(mf_err.exception.error_code, "INVALID_DIFF_PATH")

    def test_parse_tolerant_diff_spans_raises_on_malformed_formal_hunk_header(
            self) -> None:
        for path in (
                "docs/verification/Spec.tla",
                "docs/verification/verification_manifest.json",
        ):
            diff = (f"diff --git a/{path} b/{path}\n"
                    f"--- a/{path}\n"
                    f"+++ b/{path}\n"
                    "@@ bad @@\n")
            with self.subTest(path=path):
                with self.assertRaises(FormalGateError) as err:
                    parse_tolerant_diff_spans(
                        diff, is_protected_stanza=stanza_mentions_formal_path)
                self.assertEqual(err.exception.error_code,
                                 "MALFORMED_HUNK_HEADER")

    def test_parse_diff_lines_handles_suppressed_blank_empty_context_lines(
            self) -> None:
        diff = ("diff --git a/sample.py b/sample.py\n"
                "--- a/sample.py\n"
                "+++ b/sample.py\n"
                "@@ -1,4 +1,4 @@\n"
                "\n"
                "-old = 1\n"
                "+new = 2\n"
                "\n"
                " tail\n")
        files, spans = parse_diff_lines_and_spans(diff)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].added_lines, {2: "new = 2"})
        self.assertEqual(files[0].removed_lines, {2: "old = 1"})
        self.assertEqual(spans[0].sorted_post_added_lines, (2,))
        self.assertEqual(spans, parse_tolerant_diff_spans(diff))

    def test_parse_diff_lines_still_rejects_truncated_hunk_with_blank_line(
            self) -> None:
        truncated = ("diff --git a/sample.py b/sample.py\n"
                     "--- a/sample.py\n"
                     "+++ b/sample.py\n"
                     "@@ -1,2 +1,2 @@\n"
                     "\n"
                     "-old = 1\n")
        with self.assertRaises(FormalGateError) as err:
            parse_diff_lines_and_spans(truncated)
        self.assertEqual(err.exception.error_code, "TRUNCATED_DIFF_HUNK")

    def test_parse_unified_diff_list_non_strict_allows_suppressed_blank_empty(
            self) -> None:
        diff = ("diff --git a/sample.py b/sample.py\n"
                "--- a/sample.py\n"
                "+++ b/sample.py\n"
                "@@ -1,3 +1,3 @@\n"
                "\n"
                "-old = 1\n"
                "+new = 2\n"
                "\n")
        with self.assertRaises(FormalGateError) as strict_err:
            parse_unified_diff_list(diff)
        self.assertEqual(strict_err.exception.error_code, "TRUNCATED_DIFF_HUNK")
        spans = parse_unified_diff_list(diff, strict=False)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].sorted_post_added_lines, (2,))
        truncated = ("diff --git a/sample.py b/sample.py\n"
                     "--- a/sample.py\n"
                     "+++ b/sample.py\n"
                     "@@ -1,2 +1,2 @@\n"
                     "\n"
                     "-old = 1\n")
        with self.assertRaises(FormalGateError) as trunc_err:
            parse_unified_diff_list(truncated, strict=False)
        self.assertEqual(trunc_err.exception.error_code, "TRUNCATED_DIFF_HUNK")

    def test_parse_diff_lines_rejects_malformed_backslash_hunk_lines(
            self) -> None:
        valid_no_nl = ("diff --git a/sample.py b/sample.py\n"
                       "--- a/sample.py\n"
                       "+++ b/sample.py\n"
                       "@@ -1 +1 @@\n"
                       "-old\n"
                       "\\ No newline at end of file\n"
                       "+new\n"
                       "\\ No newline at end of file\n")
        files, spans = parse_diff_lines_and_spans(valid_no_nl)
        self.assertEqual(files[0].removed_lines, {1: "old"})
        self.assertEqual(files[0].added_lines, {1: "new"})
        self.assertTrue(spans[0].hunks[0].old_no_newline_at_eof)
        self.assertTrue(spans[0].hunks[0].new_no_newline_at_eof)

        for bad_marker in ("\\", "\\bogus"):
            malformed = ("diff --git a/sample.py b/sample.py\n"
                         "--- a/sample.py\n"
                         "+++ b/sample.py\n"
                         "@@ -1,2 +1,2 @@\n"
                         "-old\n"
                         f"{bad_marker}\n"
                         "+new\n"
                         " tail\n")
            with self.subTest(bad_marker=bad_marker):
                with self.assertRaises(FormalGateError) as err:
                    parse_diff_lines_and_spans(malformed)
                self.assertEqual(err.exception.error_code, "MALFORMED_DIFF_HUNK")
                with self.assertRaises(FormalGateError) as span_err:
                    parse_tolerant_diff_spans(malformed)
                self.assertEqual(span_err.exception.error_code,
                                 "MALFORMED_DIFF_HUNK")


if __name__ == "__main__":
    unittest.main()
