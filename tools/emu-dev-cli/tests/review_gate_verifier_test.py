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
"""1:1 unit tests for `commands.harness.review_gate_verifier`."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from commands.harness import review_gate_verifier as rgv
from testlib.commit_provider_fakes import InMemoryCommitFileProvider
from testlib.git_repo import TempGitRepo


def _blocking(file_path: str, line: int, msg: str = "bug") -> dict[str, object]:
    return {
        "specialist": "concurrency-and-safety-auditor",
        "file": file_path,
        "line": line,
        "category": "concurrency",
        "severity": "blocking",
        "message": msg,
        "suggested_fix": "fix",
    }


class ReviewGateVerifierTest(unittest.TestCase):
    """Tests `review_gate_verifier` normalization, Stage 2 prompt, & pre-image checks."""

    def test_all_exports_are_sorted_and_present(self) -> None:
        self.assertEqual(rgv.__all__, sorted(rgv.__all__))
        for name in rgv.__all__:
            self.assertTrue(hasattr(rgv, name), f"Missing export: {name}")
        self.assertEqual(rgv.MAX_VERIFIER_DIFF_CHARS, 45_000)

    def test_make_pre_existing_verifier_validates_provider_sha_pairing(
        self,) -> None:
        self.assertIsNone(rgv.make_pre_existing_verifier(
            None, None, None, None))
        with self.assertRaises(ValueError):
            rgv.make_pre_existing_verifier(None, "abc123", None, None)
        prov = InMemoryCommitFileProvider()
        with self.assertRaises(ValueError):
            rgv.make_pre_existing_verifier(prov, None, None, None)

    def test_make_pre_existing_verifier_preserves_b_dir_and_override(
        self,) -> None:
        diff_added_b = ("diff --git a/b/new.cc b/b/new.cc\n"
                        "new file mode 100644\n"
                        "--- /dev/null\n+++ b/b/new.cc\n"
                        "@@ -0,0 +1,1 @@\n+unsafe_call();\n")
        # Unrelated `new.cc` exists in parent, `b/new.cc` is newly added!
        prov = InMemoryCommitFileProvider(
            blobs={
                "b/new.cc": "unsafe_call();\n",
                "ren.cc": "legacy();\n",
            },
            pre_blobs={
                "new.cc": "unsafe_call();\n",
                "old.cc": "legacy();\n",
            },
        )
        check = rgv.make_pre_existing_verifier(prov, "deadbeef", None,
                                               diff_added_b)
        if check is None:
            self.fail("expected non-None pre-existing verifier callback")
        self.assertFalse(check({"file": "b/new.cc", "line": 1}, {}))
        self.assertFalse(check({"file": "COMMIT_MSG", "line": 1}, {}))
        self.assertFalse(check({"file": "", "line": 1}, {}))
        self.assertFalse(check({"file": "ren.cc", "line": True}, {}))

        # Single-prefix fallback handles git-prefixed and leading-slash paths.
        check_ren = rgv.make_pre_existing_verifier(prov, "deadbeef",
                                                   {"ren.cc": "old.cc"}, None)
        if check_ren is None:
            self.fail("expected non-None pre-existing verifier callback")
        self.assertTrue(check_ren({"file": "b/ren.cc", "line": 1}, {}))
        self.assertTrue(check_ren({"file": "/b/ren.cc", "line": 1}, {}))
        self.assertTrue(check_ren({"file": "./b/ren.cc", "line": 1}, {}))

        # Provider post-image error fails closed.
        err_prov = InMemoryCommitFileProvider(
            pre_blobs={"old.cc": "legacy();\n"},
            post_error="CAT_FILE_TIMEOUT",
        )
        check_err = rgv.make_pre_existing_verifier(err_prov, "deadbeef",
                                                   {"ren.cc": "old.cc"}, None)
        if check_err is None:
            self.fail("expected non-None pre-existing verifier callback")
        self.assertFalse(check_err({"file": "ren.cc", "line": 1}, {}))

    def test_make_pre_existing_verifier_rejects_parent_side_and_pure_deletions(
        self,) -> None:
        pre_guard = (
            "void Handle() {\n"
            "  if (!authorized()) return;\n"
            "  do_critical_work();\n"
            "}\n"
        )
        post_guard = "void Handle() {\n  do_critical_work();\n}\n"
        diff_del_line = (
            "diff --git a/guard.cc b/guard.cc\n"
            "--- a/guard.cc\n+++ b/guard.cc\n"
            "@@ -1,4 +1,3 @@\n"
            " void Handle() {\n"
            "-  if (!authorized()) return;\n"
            "   do_critical_work();\n"
            " }\n"
        )
        prov = InMemoryCommitFileProvider(
            blobs={"guard.cc": post_guard},
            pre_blobs={"guard.cc": pre_guard},
        )
        check = rgv.make_pre_existing_verifier(prov, "deadbeef", None,
                                               diff_del_line)
        if check is None:
            self.fail("expected non-None pre-existing verifier callback")
        # Pure deletion anchor at post line 2 MUST fail closed (must not match
        # shifted neighbor `do_critical_work();`).
        self.assertFalse(check({"file": "guard.cc", "line": 2}, {}))
        self.assertFalse(
            check({"file": "guard.cc", "line": 2}, {"pre_image_line": 3}))
        # Explicit `side: "PARENT"` always fails closed.
        self.assertFalse(
            check({"file": "guard.cc", "line": 2, "side": "PARENT"},
                  {"pre_image_line": 2,
                   "pre_image_snippet": "if (!authorized()) return;"}))

    def test_make_pre_existing_verifier_fails_closed_on_malformed_diff_text(
        self,
    ) -> None:
        prov = InMemoryCommitFileProvider(
            blobs={"guard.cc": "void Handle() {\n  do_critical_work();\n}\n"},
            pre_blobs={
                "guard.cc": (
                    "void Handle() {\n"
                    "  if (!authorized()) return;\n"
                    "  do_critical_work();\n"
                    "}\n"
                )
            },
        )
        for bad_diff in (
            "diff --cc merge.cc\nindex a,b..c\n--- a/merge.cc\n+++ b/merge.cc\n",
            "diff --git a/guard.cc b/guard.cc\n--- a/guard.cc\n+++ b/guard.cc\n@@ -bad +bad @@\n",
            'diff --git "a/unclosed\n--- a/guard.cc\n+++ b/guard.cc\n',
        ):
            with self.assertLogs(rgv.LOGGER, level="WARNING") as logs:
                check = rgv.make_pre_existing_verifier(
                    prov, "deadbeef", None, bad_diff
                )
            if check is None:
                self.fail("expected fail-closed callback for unparseable diff")
            self.assertFalse(
                check({"file": "guard.cc", "line": 2}, {"pre_image_line": 3})
            )
            self.assertTrue(any("fail closed" in m for m in logs.output))

    def test_make_pre_existing_verifier_rejects_retired_rename_old_path(
        self,
    ) -> None:
        rename_diff = (
            "diff --git a/old.cc b/new.cc\n"
            "similarity index 60%\n"
            "rename from old.cc\n"
            "rename to new.cc\n"
            "--- a/old.cc\n"
            "+++ b/new.cc\n"
            "@@ -1,3 +1,3 @@\n"
            " void Run() {\n"
            "-  safe();\n"
            "+  bug();\n"
            " }\n"
        )
        prov = InMemoryCommitFileProvider(
            blobs={"new.cc": "void Run() {\n  bug();\n}\n"},
            pre_blobs={"old.cc": "void Run() {\n  safe();\n}\n"},
        )
        check = rgv.make_pre_existing_verifier(
            prov, "deadbeef", None, rename_diff
        )
        if check is None:
            self.fail("expected non-None verifier callback")
        ev = {"pre_image_line": 2, "pre_image_snippet": "  safe();"}
        # Retired pre-rename `old.cc` (and git-prefixed `a/old.cc`) MUST fail closed
        # instead of being treated as a whole-file deletion.
        self.assertFalse(check({"file": "old.cc", "line": 2}, ev))
        self.assertFalse(check({"file": "a/old.cc", "line": 2}, ev))
        self.assertFalse(check({"file": "new.cc", "line": 2}, ev))

        # Explicit `old_path_by_file` override without diff also rejects `old.cc`.
        check_ov = rgv.make_pre_existing_verifier(
            prov, "deadbeef", {"new.cc": "old.cc"}, None
        )
        if check_ov is None:
            self.fail("expected non-None verifier callback")
        self.assertFalse(check_ov({"file": "old.cc", "line": 2}, ev))

    def test_make_pre_existing_verifier_passes_file_path_language_context(
        self,) -> None:
        prov = InMemoryCommitFileProvider(
            blobs={
                "calc.py": "stride = total // divisor\n",
                "run.sh": "out=${in//evil/rm}\n",
                "note.cc": "counter_++; // touched comment\n",
            },
            pre_blobs={
                "calc.py": "stride = total // 2\n",
                "run.sh": "out=${in//foo/bar}\n",
                "note.cc": "counter_++;\n",
            },
        )
        check = rgv.make_pre_existing_verifier(prov, "deadbeef", None, None)
        if check is None:
            self.fail("expected non-None pre-existing verifier callback")
        self.assertFalse(check({"file": "calc.py", "line": 1}, {}))
        self.assertFalse(check({"file": "run.sh", "line": 1}, {}))
        self.assertTrue(check({"file": "note.cc", "line": 1}, {}))

    def test_normalize_stage1_outputs_guards_malformed_lines_and_booleans(
        self,) -> None:
        raw = [{
            "specialist": "control-flow-auditor",
            "findings": [
                {
                    "file": "a.cc",
                    "line": "10-12",
                    "category": "logic",
                    "severity": "blocking",
                    "message": "range line",
                },
                {
                    "file": "a.cc",
                    "line": True,
                    "category": "logic",
                    "severity": "blocking",
                    "message": "bool line",
                },
                {
                    "file": "/b/ren.cc",
                    "line": 2,
                    "category": "complexity",
                    "severity": "blocking",
                    "pre_existing": True,
                    "message": "advisory near snap",
                },
                {
                    "file": "ren.cc",
                    "line": 2,
                    "side": "PARENT",
                    "category": "logic",
                    "severity": "blocking",
                    "message": "parent must not snap",
                },
                {
                    "file": "ren.cc",
                    "line": 2.9,
                    "category": "logic",
                    "severity": "blocking",
                    "message": "float line",
                },
            ],
        }]
        out = rgv.normalize_stage1_outputs(raw, {"a.cc": {10}, "ren.cc": {4}})
        findings = out[0]["findings"]
        # Advisory blocking capped to warning, sorted after blocking.
        by_msg = {f["message"]: f for f in findings}
        # Malformed lines must not raise or snap onto line 10 / line 4.
        self.assertEqual(by_msg["range line"]["line"], "10-12")
        self.assertIs(by_msg["bool line"]["line"], True)
        self.assertEqual(by_msg["float line"]["line"], 2.9)
        # Explicit side="PARENT" must never snap onto post-image lines.
        self.assertEqual(by_msg["parent must not snap"]["line"], 2)
        # Leading-slash git-prefixed `/b/ren.cc` resolves to `ren.cc` and snaps 2->4.
        self.assertEqual(by_msg["advisory near snap"]["file"], "ren.cc")
        self.assertEqual(by_msg["advisory near snap"]["line"], 4)
        self.assertEqual(by_msg["advisory near snap"]["severity"], "warning")
        self.assertNotIn("pre_existing", by_msg["advisory near snap"])

    def test_build_manifest_commit_provider_logs_error_and_opens_git_repo(
        self,) -> None:
        self.assertEqual(
            rgv.build_manifest_commit_provider({"target_type": "gerrit_cl"}),
            (None, None),
        )
        self.assertEqual(
            rgv.build_manifest_commit_provider({
                "target_type": "git_commit",
                "repo_dir": "",
                "commit_sha": "abc",
            }),
            (None, None),
        )
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does_not_exist"
            with self.assertLogs(rgv.LOGGER, level="WARNING") as logs:
                prov, sha = rgv.build_manifest_commit_provider({
                    "target_type": "git_commit",
                    "repo_dir": str(missing_dir),
                    "commit_sha": "HEAD",
                })
            self.assertIsNone(prov)
            self.assertIsNone(sha)
            self.assertTrue(any("fail closed" in m for m in logs.output))

            with TempGitRepo(Path(tmp) / "repo_测试_🚀") as repo:
                repo.write_file("a.cc", "int ok = 1;\n")
                repo.git.add(["a.cc"], cwd=repo.path, check=True)
                repo.git.commit("chore: seed\n", cwd=repo.path, check=True)
                head = repo.head_sha()
                prov_ok, sha_ok = rgv.build_manifest_commit_provider({
                    "target_type": "git_commit",
                    "repo_dir": str(repo.path),
                    "current_revision": head,
                })
                self.assertIsNotNone(prov_ok)
                self.assertEqual(sha_ok, head)

    def test_collect_blocking_candidates_respects_cap(self) -> None:
        items = [_blocking("a.cc", i) for i in range(1, 5)]
        collected = rgv.collect_blocking_candidates(items, max_candidates=2)
        self.assertEqual([f["line"] for f in collected], [1, 2])

    def test_build_refutation_verifier_prompt_slices_incremental_and_truncates(
        self,) -> None:
        manifest = {
            "review_scope": "incremental",
            "full_diff_text": (
                "diff --git a/skip.cc b/skip.cc\n"
                "--- a/skip.cc\n+++ b/skip.cc\n@@ -1,1 +1,2 @@\n a;\n+b;\n"
                "diff --git a/keep.cc b/keep.cc\n"
                "--- a/keep.cc\n+++ b/keep.cc\n@@ -1,1 +1,2 @@\n c;\n+d;\n"),
            "changed_lines_by_file": {"keep.cc": [2]},
        }
        prompt = rgv.build_refutation_verifier_prompt(
            manifest, [_blocking("keep.cc", 2)], "ctx")
        self.assertIn("keep.cc", prompt)
        self.assertNotIn("skip.cc", prompt)

        huge = {"diff_text": "+x\n" * 20000}
        trunc_prompt = rgv.build_refutation_verifier_prompt(huge, [], "ctx")
        self.assertIn("... [diff truncated] ...", trunc_prompt)

    def test_apply_verifier_overflow_stays_blocking_and_counts_match(
        self,) -> None:
        s0 = [{"specialist": "stage0-deterministic", "severity": "blocking"}]
        s1 = [_blocking("a.cc", 1), _blocking("a.cc", 2)]
        verdict = {
            "decisions": [
                {"candidate_index": 0, "action": "downgrade_warning", "reason": "w"},
                {"candidate_index": 1, "action": "drop", "reason": "overflow"},
            ]
        }
        resolved, counts = rgv.apply_verifier_decisions_with_counts(
            s0, s1, verdict, max_candidates=1)
        self.assertEqual(resolved[1]["severity"], "warning")
        self.assertEqual(resolved[2]["severity"], "blocking")
        self.assertEqual(counts["stage2_downgraded_warning"], 1)
        self.assertEqual(counts["stage2_kept_blocking"], 1)
        self.assertEqual(
            rgv.apply_verifier_decisions(s0, s1, verdict, max_candidates=1),
            resolved,
        )

        outs_in = [{"specialist": "concurrency-and-safety-auditor", "findings": s1}]
        outs, out_counts = rgv.apply_verifier_to_specialist_outputs_with_counts(
            outs_in, verdict, max_candidates=1)
        self.assertEqual(out_counts, counts)
        self.assertEqual(
            rgv.apply_verifier_to_specialist_outputs(outs_in, verdict, max_candidates=1),
            outs,
        )

    def test_pre_existing_verifier_fail_closed_on_diffstat_override_and_mounts(
        self,
    ) -> None:
        from testlib.commit_provider_fakes import InMemoryCommitFileProvider
        prov = InMemoryCommitFileProvider(
            blobs={"guard.cc": "void f() {\n  do_work();\n}\n"},
            pre_blobs={"guard.cc": "void f() {\n  if (!ok()) return;\n  do_work();\n}\n"},
        )
        stat_only = "guard.cc | 1 -\n1 file changed, 1 deletion(-)\n"
        v_stat = rgv.make_pre_existing_verifier(prov, "deadbeef", None, stat_only)
        if v_stat is None:
            self.fail("expected callable verifier")
        self.assertFalse(v_stat({"file": "guard.cc", "line": 2}, {"pre_image_line": 3}))

        # Retired old_path remains rejected even when old_path_by_file maps new->None.
        ren_diff = (
            "diff --git a/old.cc b/new.cc\n"
            "similarity index 90%\n"
            "rename from old.cc\n"
            "rename to new.cc\n"
            "--- a/old.cc\n"
            "+++ b/new.cc\n"
            "@@ -1,2 +1,2 @@\n"
            " void keep();\n"
            "-void a();\n"
            "+void b();\n"
        )
        prov_ren = InMemoryCommitFileProvider(
            blobs={"new.cc": "void keep();\nvoid b();\n"},
            pre_blobs={"old.cc": "void keep();\nvoid a();\n"},
        )
        v_ren = rgv.make_pre_existing_verifier(
            prov_ren, "deadbeef", {"new.cc": None}, ren_diff)
        if v_ren is None:
            self.fail("expected callable verifier")
        self.assertFalse(
            v_ren(
                {"file": "old.cc", "line": 1},
                {"pre_image_line": 1, "pre_image_snippet": "void keep();"},
            )
        )

        # Mount-prefixed finding still hits the deletion-anchor guard.
        sub_del = (
            "diff --git a/guard.cc b/guard.cc\n"
            "--- a/guard.cc\n"
            "+++ b/guard.cc\n"
            "@@ -1,3 +1,2 @@\n"
            " void f() {\n"
            "-  if (!ok()) return;\n"
            "   do_work();\n"
        )
        prov_sub = InMemoryCommitFileProvider(
            blobs={"hardware/generic/goldfish/guard.cc": "void f() {\n  do_work();\n}\n"},
            pre_blobs={"hardware/generic/goldfish/guard.cc": "void f() {\n  if (!ok()) return;\n  do_work();\n}\n"},
        )
        v_sub = rgv.make_pre_existing_verifier(prov_sub, "deadbeef", None, sub_del)
        if v_sub is None:
            self.fail("expected callable verifier")
        self.assertFalse(
            v_sub(
                {"file": "hardware/generic/goldfish/guard.cc", "line": 2},
                {"pre_image_line": 3},
            )
        )

        # Deterministic tie-break when snapping equidistant near-hunk line.
        snapped = rgv.normalize_stage1_outputs(
            [{"specialist": "control-flow-auditor",
              "findings": [{"file": "a.cc", "line": 5, "severity": "warning", "category": "logic"}]}],
            {"a.cc": [7, 3]},
        )
        self.assertEqual(snapped[0]["findings"][0]["line"], 3)

    def test_cross_extension_rename_disables_comment_stripping(self) -> None:
        ren_diff = (
            "diff --git a/old.py b/new.cc\n"
            "similarity index 75%\n"
            "rename from old.py\n"
            "rename to new.cc\n"
            "--- a/old.py\n"
            "+++ b/new.cc\n"
            "@@ -1,1 +1,1 @@\n"
            "-stride = total // 2\n"
            "+stride = total // divisor\n"
        )
        prov = InMemoryCommitFileProvider(
            blobs={"new.cc": "stride = total // divisor\n"},
            pre_blobs={"old.py": "stride = total // 2\n"},
        )
        check = rgv.make_pre_existing_verifier(prov, "deadbeef", None, ren_diff)
        if check is None:
            self.fail("expected callable verifier")
        # Floor division `//` in `old.py` must NOT be treated as a C++ comment.
        self.assertFalse(
            check({"file": "new.cc", "line": 1}, {"pre_image_line": 1})
        )
        # Exact identical line across cross-extension rename still verifies.
        same_prov = InMemoryCommitFileProvider(
            blobs={"new.cc": "stride = total // 2\n"},
            pre_blobs={"old.py": "stride = total // 2\n"},
        )
        same_check = rgv.make_pre_existing_verifier(
            same_prov, "deadbeef", {"new.cc": "old.py"}, None
        )
        if same_check is None:
            self.fail("expected callable verifier")
        self.assertTrue(
            same_check({"file": "new.cc", "line": 1}, {"pre_image_line": 1})
        )

    def test_duplicate_diff_sections_fail_closed_while_siblings_verify(
        self,
    ) -> None:
        typechange_diff = (
            "diff --git a/dup.cc b/dup.cc\n"
            "deleted file mode 100644\n"
            "--- a/dup.cc\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-old_guard();\n-keep_call();\n"
            "diff --git a/dup.cc b/dup.cc\n"
            "new file mode 100644\n"
            "--- /dev/null\n+++ b/dup.cc\n"
            "@@ -0,0 +1,1 @@\n+keep_call();\n"
            "diff --git a/sibling.cc b/sibling.cc\n"
            "--- a/sibling.cc\n+++ b/sibling.cc\n"
            "@@ -1,1 +1,1 @@\n"
            "-legacy();\n+legacy(); // note\n"
        )
        prov = InMemoryCommitFileProvider(
            blobs={
                "dup.cc": "keep_call();\n",
                "sibling.cc": "legacy(); // note\n",
            },
            pre_blobs={
                "dup.cc": "keep_call();\n",
                "sibling.cc": "legacy();\n",
            },
        )
        check = rgv.make_pre_existing_verifier(
            prov, "deadbeef", None, typechange_diff
        )
        if check is None:
            self.fail("expected callable verifier")
        self.assertFalse(
            check({"file": "dup.cc", "line": 1}, {"pre_image_line": 1})
        )
        self.assertTrue(
            check({"file": "sibling.cc", "line": 1}, {"pre_image_line": 1})
        )

    def test_copy_source_stays_live_and_empty_override_key_skipped(
        self,
    ) -> None:
        copy_diff = (
            "diff --git a/src.cc b/dst.cc\n"
            "similarity index 90%\n"
            "copy from src.cc\n"
            "copy to dst.cc\n"
            "--- a/src.cc\n+++ b/dst.cc\n"
            "@@ -1,2 +1,2 @@\n"
            " void shared_bug();\n"
            "-void a();\n+void b();\n"
        )
        prov = InMemoryCommitFileProvider(
            blobs={
                "src.cc": "void shared_bug();\nvoid a();\n",
                "dst.cc": "void shared_bug();\nvoid b();\n",
            },
            pre_blobs={"src.cc": "void shared_bug();\nvoid a();\n"},
        )
        check = rgv.make_pre_existing_verifier(
            prov, "deadbeef", {"": "src.cc"}, copy_diff
        )
        if check is None:
            self.fail("expected callable verifier")
        # Copy source `src.cc` is still live and must NOT be treated as retired.
        self.assertTrue(
            check({"file": "src.cc", "line": 1}, {"pre_image_line": 1})
        )
        # Copied destination validates line 2 against `src.cc` and stays False for new code.
        self.assertFalse(
            check({"file": "dst.cc", "line": 2}, {"pre_image_line": 2})
        )

    def test_explicit_mount_isolation_and_multi_mount_ambiguity(self) -> None:
        unprefixed_diff = (
            "diff --git a/guard.cc b/guard.cc\n"
            "--- a/guard.cc\n+++ b/guard.cc\n"
            "@@ -1,1 +1,1 @@\n-safe();\n+new_bug();\n"
        )
        # Unrelated root and goldfish `guard.cc` already contain `new_bug()`, while
        # `hardware/google/aemu/guard.cc` freshly introduces it.
        prov_iso = InMemoryCommitFileProvider(
            blobs={
                "guard.cc": "new_bug();\n",
                "hardware/generic/goldfish/guard.cc": "new_bug();\n",
                "hardware/google/aemu/guard.cc": "new_bug();\n",
            },
            pre_blobs={
                "guard.cc": "new_bug();\n",
                "hardware/generic/goldfish/guard.cc": "new_bug();\n",
                "hardware/google/aemu/guard.cc": "safe();\n",
            },
        )
        v_iso = rgv.make_pre_existing_verifier(
            prov_iso, "deadbeef", None, unprefixed_diff
        )
        if v_iso is None:
            self.fail("expected callable verifier")
        self.assertFalse(
            v_iso({"file": "hardware/google/aemu/guard.cc", "line": 1}, {})
        )
        # When `hardware/google/aemu/guard.cc` truly matches its own pre-image, passes.
        prov_same = InMemoryCommitFileProvider(
            blobs={
                "guard.cc": "other();\n",
                "hardware/google/aemu/guard.cc": "legacy(); // touched\n",
            },
            pre_blobs={
                "guard.cc": "other();\n",
                "hardware/google/aemu/guard.cc": "legacy();\n",
            },
        )
        v_same = rgv.make_pre_existing_verifier(
            prov_same, "deadbeef", None, unprefixed_diff
        )
        if v_same is None:
            self.fail("expected callable verifier")
        self.assertTrue(
            v_same({"file": "hardware/google/aemu/guard.cc", "line": 1}, {})
        )

        # Unprefixed finding matching BOTH mount prefixes in superproject diff
        # MUST fail closed instead of picking `goldfish` first.
        dual_diff = (
            "diff --git a/hardware/generic/goldfish/guard.cc "
            "b/hardware/generic/goldfish/guard.cc\n"
            "--- a/hardware/generic/goldfish/guard.cc\n"
            "+++ b/hardware/generic/goldfish/guard.cc\n"
            "@@ -1,1 +1,1 @@\n-legacy();\n+legacy(); // note\n"
            "diff --git a/hardware/google/aemu/guard.cc "
            "b/hardware/google/aemu/guard.cc\n"
            "--- a/hardware/google/aemu/guard.cc\n"
            "+++ b/hardware/google/aemu/guard.cc\n"
            "@@ -1,1 +1,1 @@\n-safe();\n+new_bug();\n"
        )
        prov_dual = InMemoryCommitFileProvider(
            blobs={
                "hardware/generic/goldfish/guard.cc": "legacy(); // note\n",
                "hardware/google/aemu/guard.cc": "new_bug();\n",
            },
            pre_blobs={
                "hardware/generic/goldfish/guard.cc": "legacy();\n",
                "hardware/google/aemu/guard.cc": "safe();\n",
            },
        )
        v_dual = rgv.make_pre_existing_verifier(
            prov_dual, "deadbeef", None, dual_diff
        )
        if v_dual is None:
            self.fail("expected callable verifier")
        self.assertFalse(v_dual({"file": "guard.cc", "line": 1}, {}))
        # Explicit mounted paths remain individually resolvable.
        self.assertTrue(
            v_dual(
                {"file": "hardware/generic/goldfish/guard.cc", "line": 1}, {}
            )
        )
        self.assertFalse(
            v_dual({"file": "hardware/google/aemu/guard.cc", "line": 1}, {})
        )


if __name__ == "__main__":
    unittest.main()
