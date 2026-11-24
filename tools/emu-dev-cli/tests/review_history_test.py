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

"""Unit tests for per-agent swarm timing metrics and incremental patchset history."""

import ast
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from commands.harness.mcp_server import execute_mcp_tool
from commands.harness.review_history import (
    INCREMENTAL_PASS_MODEL,
    apply_incremental_history,
    build_wave_metrics,
    load_iteration_history,
    load_recent_swarm_metrics,
    persist_iteration_and_metrics,
)
from commands.harness.review_swarm import (
    filter_and_aggregate_findings,
    prepare_review_swarm_bundle,
)

SAMPLE_CHANGE_ID: str = "I1234567890abcdef1234567890abcdef12345678"
UNICODE_SRC_NAME: str = "DeviceHub_测试_🚀_é.kt"
UNTOUCHED_SRC_NAME: str = "UntouchedHelper.kt"
ROUND_ONE_WALL_SEC: float = 18.5
MODULARITY_DURATION_SEC: float = 18.2
CONSTANTS_DURATION_SEC: float = 4.3
MAGIC_LINE_R1: int = 3
MAGIC_LINE_R2: int = 4
EXPECTED_INCREMENTAL_SPECIALISTS: int = 7
FULL_SPECIALIST_COUNT: int = 8
GIT_TEST_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@google.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@google.com",
}


def _git(repo_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=GIT_TEST_ENV,
    )
    return proc.stdout.strip()


def _sample_commit_message() -> str:
    return (
        "feat(cli): Support incremental swarm review\n\n"
        "Add DeviceHub telemetry handling across patchset iterations.\n\n"
        "Bug: 574245946\n"
        "Test: bazel test @aemu//tools/emu-dev-cli:review_history_test\n"
        f"Change-Id: {SAMPLE_CHANGE_ID}\n"
    )


SAMPLE_RAW_OUTPUTS = [
    {
        "specialist": "constants-auditor",
        "role": "Named Constants Auditor",
        "model": "flash",
        "duration_sec": CONSTANTS_DURATION_SEC,
        "checked_count": 2,
        "duplicate_count": 0,
        "finding_count": 1,
        "findings": [{
            "file": UNICODE_SRC_NAME,
            "line": MAGIC_LINE_R1,
            "category": "constants",
            "severity": "warning",
            "message": "Extract magic number 42 into a named constant.",
            "suggested_fix": "MAX_RETRIES = 42",
        }],
    },
    {
        "specialist": "modularity-auditor",
        "role": "Modularity Auditor",
        "model": "inherit",
        "duration_sec": MODULARITY_DURATION_SEC,
        "checked_count": 3,
        "duplicate_count": 0,
        "finding_count": 0,
        "findings": [],
    },
]


def _seed_round1_repo_and_history(root: Path) -> tuple[Path, Path, dict]:
    repo, cache_root = root / "repo", root / "cache" / "review-swarm"
    repo.mkdir()
    _git(repo, "init")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: Initial base commit")

    (repo / UNICODE_SRC_NAME).write_text("line1\nline2\nmagic = 42\n", encoding="utf-8")
    (repo / UNTOUCHED_SRC_NAME).write_text("helper = true\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", _sample_commit_message())

    r1 = prepare_review_swarm_bundle(commit="HEAD", repo_dir=repo, cache_root=cache_root)
    manifest_r1 = json.loads(Path(r1["manifest_path"]).read_text(encoding="utf-8"))
    metrics_r1 = build_wave_metrics(manifest_r1, SAMPLE_RAW_OUTPUTS, ROUND_ONE_WALL_SEC)
    agg_r1 = filter_and_aggregate_findings(
        SAMPLE_RAW_OUTPUTS, manifest_r1["changed_lines_by_file"], metrics=metrics_r1
    )
    persist_iteration_and_metrics(
        Path(r1["output_dir"]), cache_root, manifest_r1, SAMPLE_RAW_OUTPUTS, agg_r1, metrics_r1
    )
    return repo, cache_root, {"r1": r1, "metrics": metrics_r1, "agg": agg_r1}


class ReviewHistoryAndMetricsTest(unittest.TestCase):
    """Verifies per-specialist timing metrics, history persistence, and incremental passes."""

    def test_round1_metrics_persistence_and_mcp_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, cache_root, seeded = _seed_round1_repo_and_history(root)
            r1, metrics_r1, agg_r1 = seeded["r1"], seeded["metrics"], seeded["agg"]
            self.assertEqual(r1["round_number"], 1)
            self.assertEqual(r1["review_scope"], "full")
            self.assertEqual(r1["specialist_count"], FULL_SPECIALIST_COUNT)
            ast.parse(Path(r1["workflow_script_path"]).read_text(encoding="utf-8"))
            self.assertIn("## Swarm Telemetry & Agent Timing", agg_r1["markdown_report"])
            self.assertIn("`modularity-auditor`", agg_r1["markdown_report"])
            self.assertEqual(metrics_r1["bottleneck_specialist"], "modularity-auditor")
            self.assertEqual(len(load_recent_swarm_metrics(cache_root)), 1)

            with mock.patch(
                "commands.harness.mcp_server.get_harness_base_dir",
                return_value=root / "cache",
            ):
                mcp_state = execute_mcp_tool("aemu_get_harness_state", {})
                self.assertEqual(len(mcp_state["recent_review_swarm_metrics"]), 1)

    def test_round2_incremental_interdiff_and_force_full_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, cache_root, _ = _seed_round1_repo_and_history(Path(tmp))
            (repo / UNICODE_SRC_NAME).write_text(
                "header = 1\nline1\nline2\nmagic = 42\n", encoding="utf-8"
            )
            _git(repo, "add", UNICODE_SRC_NAME)
            _git(repo, "commit", "--amend", "-m", _sample_commit_message())

            r2 = prepare_review_swarm_bundle(commit="HEAD", repo_dir=repo, cache_root=cache_root)
            self.assertEqual(r2["round_number"], 2)
            self.assertEqual(r2["review_scope"], "incremental")
            self.assertEqual(r2["specialist_count"], EXPECTED_INCREMENTAL_SPECIALISTS)
            self.assertTrue(all(s["model"] == INCREMENTAL_PASS_MODEL for s in r2["specialists"]))
            self.assertNotIn(UNTOUCHED_SRC_NAME, r2["changed_lines_by_file"])
            self.assertEqual(r2["changed_lines_by_file"][UNICODE_SRC_NAME], [1, MAGIC_LINE_R2])

            workers_r2 = json.loads(Path(r2["swarm_briefs_path"]).read_text(encoding="utf-8"))
            const_worker = next(w for w in workers_r2 if w["name"] == "constants-auditor")
            self.assertIn("Extract magic number 42", const_worker["brief"])

            r2_full = prepare_review_swarm_bundle(
                commit="HEAD", repo_dir=repo, cache_root=cache_root, force_full=True
            )
            self.assertEqual(r2_full["review_scope"], "full")
            self.assertEqual(r2_full["specialist_count"], FULL_SPECIALIST_COUNT)

    def test_clean_rebase_zero_diff_fast_path_skips_specialist_launches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, cache_root = root / "repo", root / "cache" / "review-swarm"
            repo.mkdir()
            _git(repo, "init")
            (repo / UNICODE_SRC_NAME).write_text("clean_const = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", _sample_commit_message())

            r1 = prepare_review_swarm_bundle(commit="HEAD", repo_dir=repo, cache_root=cache_root)
            manifest_r1 = json.loads(Path(r1["manifest_path"]).read_text(encoding="utf-8"))
            metrics_r1 = build_wave_metrics(manifest_r1, [], 1.0)
            agg_r1 = filter_and_aggregate_findings([], manifest_r1["changed_lines_by_file"], metrics=metrics_r1)
            persist_iteration_and_metrics(
                Path(r1["output_dir"]), cache_root, manifest_r1, [], agg_r1, metrics_r1
            )

            _git(
                repo, "commit", "--amend", "--date=2026-10-21T16:00:00Z", "-m", _sample_commit_message()
            )
            r2 = prepare_review_swarm_bundle(commit="HEAD", repo_dir=repo, cache_root=cache_root)
            self.assertEqual(r2["round_number"], 2)
            self.assertEqual(r2["review_scope"], "incremental")
            self.assertEqual(r2["specialist_count"], 0)
            self.assertEqual(len(load_iteration_history(SAMPLE_CHANGE_ID, cache_root)["iterations"]), 1)

    def test_metrics_jsonl_records_stage_funnel_verified_mode_and_would_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, cache_root, seeded = _seed_round1_repo_and_history(root)
            jsonl_entries = load_recent_swarm_metrics(cache_root, limit=10)
            self.assertEqual(len(jsonl_entries), 1)
            rec = jsonl_entries[0]
            self.assertEqual(rec["verified_mode"], "advisory_unverified")
            self.assertFalse(rec["would_block_under_enforce"])
            self.assertEqual(
                rec["stage_funnel"],
                {
                    "stage0_blocking": 0,
                    "stage1_raw_blocking": 0,
                    "stage1_normalized_blocking": 0,
                    "stage2_kept_blocking": 0,
                    "stage2_downgraded_warning": 0,
                    "stage2_downgraded_pre_existing": 0,
                    "stage2_dropped": 0,
                    "final_diff_bounded_blocking": 0,
                },
            )

            # Explicit stage_funnel + closed 6-mode verified_mode + would_block_under_enforce.
            manifest_r1 = json.loads(
                Path(seeded["r1"]["manifest_path"]).read_text(encoding="utf-8")
            )
            custom_funnel = {
                "stage0_blocking": 1,
                "stage1_raw_blocking": 3,
                "stage1_normalized_blocking": 2,
                "stage2_kept_blocking": 0,
                "stage2_downgraded_warning": 1,
                "stage2_downgraded_pre_existing": 1,
                "stage2_dropped": 0,
                "final_diff_bounded_blocking": 1,
            }
            m_explicit = build_wave_metrics(
                manifest_r1,
                SAMPLE_RAW_OUTPUTS,
                4.2,
                stage_funnel=custom_funnel,
                verified_mode="equivalence_proof",
                would_block_under_enforce=True,
            )
            persist_iteration_and_metrics(
                Path(seeded["r1"]["output_dir"]),
                cache_root,
                manifest_r1,
                SAMPLE_RAW_OUTPUTS,
                {"findings": [], "total_findings": 0, "blocking_count": 1},
                m_explicit,
            )
            persisted = load_recent_swarm_metrics(cache_root, limit=10)[-1]
            self.assertEqual(persisted["verified_mode"], "equivalence_proof")
            self.assertTrue(persisted["would_block_under_enforce"])
            self.assertEqual(persisted["stage_funnel"], custom_funnel)

            # Invalid verified_mode and non-bool would_block_under_enforce fail closed.
            with self.assertRaises(ValueError):
                build_wave_metrics(manifest_r1, [], 1.0, verified_mode="bogus_mode")
            bad_flag: object = "true"
            with self.assertRaises(TypeError):
                build_wave_metrics(
                    manifest_r1, [], 1.0, would_block_under_enforce=bad_flag
                )

            # Explicit `would_block_under_enforce=True` persists even when an
            # unrelated raw blocking finding is dropped as out-of-bounds.
            oob_raw = [{
                "specialist": "concurrency-and-safety-auditor",
                "findings": [{
                    "file": "x.cc",
                    "line": 999,
                    "severity": "blocking",
                    "message": "stale",
                }],
            }]
            m_oob = build_wave_metrics(
                manifest_r1, oob_raw, 1.0, would_block_under_enforce=True
            )
            persist_iteration_and_metrics(
                Path(seeded["r1"]["output_dir"]),
                cache_root,
                manifest_r1,
                oob_raw,
                {"findings": [], "total_findings": 0, "blocking_count": 0},
                m_oob,
            )
            self.assertTrue(load_recent_swarm_metrics(cache_root, limit=10)[-1]["would_block_under_enforce"])

            # Without explicit `would_block_under_enforce`, dropped OOB blocking resolves False.
            m_oob_auto = build_wave_metrics(manifest_r1, oob_raw, 1.0)
            persist_iteration_and_metrics(
                Path(seeded["r1"]["output_dir"]),
                cache_root,
                manifest_r1,
                oob_raw,
                {"findings": [], "total_findings": 0, "blocking_count": 0},
                m_oob_auto,
            )
            self.assertFalse(load_recent_swarm_metrics(cache_root, limit=10)[-1]["would_block_under_enforce"])

    def test_round2_incremental_diff_text_preserves_valid_unified_headers_and_deletions(
        self,
    ) -> None:
        from lib.formal.anchors import parse_unified_diff_list

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, cache_root = root / "repo", root / "cache" / "review-swarm"
            repo.mkdir()
            _git(repo, "init")
            (repo / "keep.kt").write_text("val base = 1\n", encoding="utf-8")
            (repo / "guard.cc").write_text(
                "void g1() {}\nvoid g2() {}\nvoid g3() {}\n", encoding="utf-8"
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: base")

            # Round 1 modifies keep.kt and leaves guard.cc untouched.
            (repo / "keep.kt").write_text("val base = 1\nval r1 = 2\n", encoding="utf-8")
            _git(repo, "add", "keep.kt")
            _git(repo, "commit", "-m", _sample_commit_message())
            r1 = prepare_review_swarm_bundle(commit="HEAD", repo_dir=repo, cache_root=cache_root)
            m1 = json.loads(Path(r1["manifest_path"]).read_text(encoding="utf-8"))
            met1 = build_wave_metrics(m1, [], 1.0)
            agg1 = filter_and_aggregate_findings([], m1["changed_lines_by_file"], metrics=met1)
            persist_iteration_and_metrics(
                Path(r1["output_dir"]), cache_root, m1, [], agg1, met1
            )

            # Round 2 adds a line to keep.kt -> diff_text MUST have valid `@@` headers.
            (repo / "keep.kt").write_text(
                "val base = 1\nval r1 = 2\nval r2 = 3\n", encoding="utf-8"
            )
            _git(repo, "add", "keep.kt")
            _git(repo, "commit", "--amend", "-m", _sample_commit_message())
            r2 = prepare_review_swarm_bundle(commit="HEAD", repo_dir=repo, cache_root=cache_root)
            m2 = json.loads(Path(r2["manifest_path"]).read_text(encoding="utf-8"))
            self.assertNotIn("--- prev/", m2["diff_text"])
            self.assertNotIn("+++ curr/", m2["diff_text"])
            self.assertIn("@@", m2["diff_text"])
            self.assertIn("--- prev/keep.kt", m2["interdiff_text"])
            parsed_r2 = parse_unified_diff_list(m2["diff_text"], strict=True)
            self.assertEqual([s.canonical_path for s in parsed_r2], ["keep.kt"])
            workers_r2 = json.loads(Path(r2["swarm_briefs_path"]).read_text(encoding="utf-8"))
            self.assertIn("Enclosing File Context", workers_r2[0]["brief"])

            # Persist Round 2 and amend Round 3 deleting `guard.cc` (`+++ /dev/null`).
            met2 = build_wave_metrics(m2, [], 1.0)
            agg2 = filter_and_aggregate_findings([], m2["changed_lines_by_file"], metrics=met2)
            persist_iteration_and_metrics(
                Path(r2["output_dir"]), cache_root, m2, [], agg2, met2
            )
            _git(repo, "rm", "guard.cc")
            _git(repo, "commit", "--amend", "-m", _sample_commit_message())
            r3 = prepare_review_swarm_bundle(commit="HEAD", repo_dir=repo, cache_root=cache_root)
            m3 = json.loads(Path(r3["manifest_path"]).read_text(encoding="utf-8"))
            self.assertEqual(r3["review_scope"], "incremental")
            self.assertEqual(m3["removed_lines_by_file"], {"guard.cc": [1, 2, 3]})
            self.assertEqual(r3["code_lines_changed"], 3)
            self.assertEqual(r3["risk_tier"], "lite")
            self.assertEqual(r3["specialist_count"], EXPECTED_INCREMENTAL_SPECIALISTS)
            parsed_r3 = parse_unified_diff_list(m3["diff_text"], strict=True)
            self.assertEqual([s.canonical_path for s in parsed_r3], ["guard.cc"])
            self.assertTrue(parsed_r3[0].is_deletion)

    def test_round2_retains_still_deleted_and_partial_parent_findings(self) -> None:
        from lib.formal.anchors import parse_unified_diff_list

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, cache_root = root / "repo", root / "cache" / "review-swarm"
            repo.mkdir()
            _git(repo, "init")
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            (repo / "auth_guard.cc").write_text(
                "void g1() {}\nvoid g2() {}\nvoid g3() {}\n", encoding="utf-8"
            )
            (repo / "partial.cc").write_text(
                "void f() {\n  check_auth();\n  work();\n}\n", encoding="utf-8"
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: base")

            # Round 1 deletes `auth_guard.cc` and removes line 2 from `partial.cc`.
            _git(repo, "rm", "auth_guard.cc")
            (repo / "partial.cc").write_text(
                "void f() {\n  work();\n}\n", encoding="utf-8"
            )
            _git(repo, "add", "partial.cc")
            _git(repo, "commit", "-m", _sample_commit_message())
            r1 = prepare_review_swarm_bundle(
                commit="HEAD", repo_dir=repo, cache_root=cache_root
            )
            m1 = json.loads(Path(r1["manifest_path"]).read_text(encoding="utf-8"))
            raw_r1 = [{
                "specialist": "concurrency-and-safety-auditor",
                "checked_count": 2,
                "duplicate_count": 0,
                "finding_count": 2,
                "findings": [
                    {
                        "file": "auth_guard.cc",
                        "line": 2,
                        "category": "concurrency",
                        "severity": "blocking",
                        "message": "Deleted auth_guard.cc:g2().",
                        "suggested_fix": "Restore auth_guard.cc.",
                    },
                    {
                        "file": "partial.cc",
                        "line": 2,
                        "side": "PARENT",
                        "category": "concurrency",
                        "severity": "blocking",
                        "message": "Removed check_auth().",
                        "suggested_fix": "Restore check_auth().",
                    },
                ],
            }]
            met1 = build_wave_metrics(m1, raw_r1, 1.0)
            agg1 = filter_and_aggregate_findings(
                raw_r1,
                m1["changed_lines_by_file"],
                metrics=met1,
                removed_lines_by_file=m1["removed_lines_by_file"],
            )
            self.assertEqual(agg1["blocking_count"], 2)
            self.assertEqual(
                agg1["gerrit_review_payload"]["comments"]["partial.cc"][0]["side"],
                "PARENT",
            )
            persist_iteration_and_metrics(
                Path(r1["output_dir"]), cache_root, m1, raw_r1, agg1, met1
            )

            # Round 2 edits only README.md while keeping both deletions in place.
            (repo / "README.md").write_text("base\nupdated docs\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "--amend", "-m", _sample_commit_message())
            r2 = prepare_review_swarm_bundle(
                commit="HEAD", repo_dir=repo, cache_root=cache_root
            )
            m2 = json.loads(Path(r2["manifest_path"]).read_text(encoding="utf-8"))
            self.assertEqual(r2["review_scope"], "incremental")
            self.assertEqual(
                m2["removed_lines_by_file"],
                {"auth_guard.cc": [2], "partial.cc": [2]},
            )
            self.assertEqual(r2["removed_lines_by_file"], m2["removed_lines_by_file"])
            self.assertEqual(r2["risk_tier"], "lite")
            self.assertEqual(r2["specialist_count"], EXPECTED_INCREMENTAL_SPECIALISTS)
            parsed_r2 = parse_unified_diff_list(m2["diff_text"], strict=True)
            paths_r2 = {s.canonical_path for s in parsed_r2}
            self.assertIn("auth_guard.cc", paths_r2)
            self.assertIn("partial.cc", paths_r2)
            # Re-reported blocking findings remain accepted (not dropped as OOB).
            agg2 = filter_and_aggregate_findings(
                raw_r1,
                m2["changed_lines_by_file"],
                removed_lines_by_file=m2["removed_lines_by_file"],
            )
            self.assertEqual(agg2["blocking_count"], 2)
            self.assertEqual(agg2["dropped_out_of_bounds"], 0)
            self.assertEqual(
                agg2["gerrit_review_payload"]["comments"]["auth_guard.cc"][0]["side"],
                "PARENT",
            )

            # Uppercase/padded severity in `build_wave_metrics` matches `stage_funnel`.
            m_case = build_wave_metrics(
                {},
                [{"specialist": "constants-auditor", "findings": [{"severity": "BLOCKING"}]}],
                1.0,
            )
            self.assertEqual(m_case["agents"][0]["blocking_count"], 1)
            self.assertEqual(m_case["stage_funnel"]["stage1_raw_blocking"], 1)

    def test_apply_incremental_history_preserves_explicit_removed_lines_on_round1(
        self,
    ) -> None:
        del_diff = (
            "diff --git a/guard.cc b/guard.cc\n"
            "deleted file mode 100644\n"
            "--- a/guard.cc\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-void a() {}\n-void b() {}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp) / "cache"
            explicit = {"guard.cc": [1, 2], "partial.cc": [5]}
            enriched = apply_incremental_history(
                {
                    "target_type": "git_commit",
                    "target_id": "abc123",
                    "diff_text": del_diff,
                    "removed_lines_by_file": explicit,
                },
                cache_root,
                force_full=True,
            )
            self.assertEqual(enriched["removed_lines_by_file"], explicit)
            enriched_empty = apply_incremental_history(
                {
                    "target_type": "git_commit",
                    "target_id": "abc123",
                    "diff_text": del_diff,
                    "removed_lines_by_file": {},
                },
                cache_root,
                force_full=True,
            )
            self.assertEqual(enriched_empty["removed_lines_by_file"], {})

    def test_round2_retains_unshifted_and_shifted_deletion_anchors_without_side(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, cache_root = root / "repo_unshifted", root / "cache_u"
            repo.mkdir()
            _git(repo, "init")
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            (repo / "partial.cc").write_text(
                "void f() {\n  check_auth();\n  work();\n}\n", encoding="utf-8"
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: base")

            # Round 1: pure deletion hunk removing line 2 (`check_auth();`).
            (repo / "partial.cc").write_text(
                "void f() {\n  work();\n}\n", encoding="utf-8"
            )
            _git(repo, "add", "partial.cc")
            _git(repo, "commit", "-m", _sample_commit_message())
            r1 = prepare_review_swarm_bundle(
                commit="HEAD", repo_dir=repo, cache_root=cache_root
            )
            m1 = json.loads(Path(r1["manifest_path"]).read_text(encoding="utf-8"))
            # Blocking finding omits optional `side: "PARENT"` (anchored via
            # `changed_lines_by_file["partial.cc"] == [2]`).
            raw_r1 = [{
                "specialist": "concurrency-and-safety-auditor",
                "checked_count": 1,
                "duplicate_count": 0,
                "finding_count": 1,
                "findings": [{
                    "file": "partial.cc",
                    "line": 2,
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "Removed check_auth().",
                    "suggested_fix": "Restore check_auth().",
                }],
            }]
            met1 = build_wave_metrics(m1, raw_r1, 1.0)
            agg1 = filter_and_aggregate_findings(
                raw_r1,
                m1["changed_lines_by_file"],
                metrics=met1,
                removed_lines_by_file=m1["removed_lines_by_file"],
            )
            self.assertEqual(agg1["blocking_count"], 1)
            self.assertNotIn("side", agg1["findings"][0])
            persist_iteration_and_metrics(
                Path(r1["output_dir"]), cache_root, m1, raw_r1, agg1, met1
            )

            # Round 2 edits only README.md: gate MUST stay `lite` (not `stage0_only`).
            (repo / "README.md").write_text("base\ndocs\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "--amend", "-m", _sample_commit_message())
            out_r2 = root / "out_r2"
            r2 = prepare_review_swarm_bundle(
                commit="HEAD",
                repo_dir=repo,
                output_dir=out_r2,
                cache_root=cache_root,
            )
            self.assertEqual(r2["review_scope"], "incremental")
            self.assertEqual(r2["removed_lines_by_file"], {"partial.cc": [2]})
            self.assertGreaterEqual(r2["code_lines_changed"], 1)
            self.assertEqual(r2["risk_tier"], "lite")
            self.assertEqual(r2["specialist_count"], EXPECTED_INCREMENTAL_SPECIALISTS)
            self.assertFalse((out_r2 / "gerrit_review_payload.json").exists())

        # Shifted deletion anchor: hunk 1 removes pre lines 1..5 (`keep1` -> 1),
        # hunk 2 removes pre line 10 anchored at post line 5 (both unshifted
        # Round 2 and shifted Round 2 after inserting a header line).
        shifted_diff = (
            "diff --git a/partial.cc b/partial.cc\n"
            "--- a/partial.cc\n+++ b/partial.cc\n"
            "@@ -1,6 +1,1 @@\n"
            "-h1_a();\n-h1_b();\n-h1_c();\n-h1_d();\n-h1_e();\n"
            " keep1();\n"
            "@@ -10,1 +5,0 @@\n"
            "-check_auth();\n"
        )
        shifted_diff_r2 = (
            "diff --git a/partial.cc b/partial.cc\n"
            "--- a/partial.cc\n+++ b/partial.cc\n"
            "@@ -1,6 +1,2 @@\n"
            "-h1_a();\n-h1_b();\n-h1_c();\n-h1_d();\n-h1_e();\n"
            "+added_hdr();\n"
            " keep1();\n"
            "@@ -10,1 +6,0 @@\n"
            "-check_auth();\n"
        )
        prev_entry = {
            "full_diff_text": shifted_diff,
            "specialist_feedback": {
                "concurrency-and-safety-auditor": [{
                    "file": "partial.cc",
                    "line": 5,
                    "severity": "blocking",
                    "message": "Removed check_auth().",
                }],
            },
        }
        from commands.harness.review_history import _collect_prior_unresolved_parent_lines

        self.assertEqual(
            _collect_prior_unresolved_parent_lines(prev_entry, shifted_diff),
            {"partial.cc": {10}},
        )
        self.assertEqual(
            _collect_prior_unresolved_parent_lines(prev_entry, shifted_diff_r2),
            {"partial.cc": {10}},
        )


if __name__ == "__main__":
    unittest.main()
