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
"""Integration tests for Review Gate v2 and pre-image verification."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any
import unittest
from unittest import mock

from commands.harness import (
    review_aggregation,
    review_gate_schema,
    review_gate_v2,
    review_gate_verifier,
    review_swarm,
)
from commands.harness.review_aggregation import (
    filter_and_aggregate_findings,
    normalize_finding_file,
)
from commands.harness.review_history import load_recent_swarm_metrics
from commands.harness.review_swarm import prepare_review_swarm_bundle
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
)
from testlib.git_repo import TempGitRepo


class ReviewGateV2IntegrationTest(unittest.TestCase):
    """Tests Gate v2 3-stage pipeline, pre-image verification, and exports."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base_path = Path(self._tmp.name)

    def _seed_pre_existing_repo(self, name: str) -> dict[str, Any]:
        """Seeds a 2-commit TempGitRepo with shifted, commented, renamed, and new files."""
        repo = TempGitRepo(self.base_path / name)
        repo.__enter__()
        self.addCleanup(repo.__exit__, None, None, None)
        repo.write_file(
            "worker.cc",
            '#include "worker.h"\nvoid Run() {\n  counter_++;\n  raw_ptr_->Send();\n}\n',
        )
        repo.write_file("old_mod.cc", "void Legacy() {\n  legacy_unsafe();\n}\n")
        repo.write_file("b/driver.cc", "void Drive() {\n  drive_old();\n}\n")
        repo.git.add(["."], cwd=repo.path, check=True)
        repo.git.commit("chore: root\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
        sha_root = repo.head_sha()

        repo.write_file(
            "worker.cc",
            (
                '#include "worker.h"\n// shifted comment\nvoid Run() {\n'
                "  if (ok) {\n    counter_++;\n  }\n"
                "  raw_ptr_->Send(); // trailing comment only\n"
                "  raw_ptr_->Send(/*tag=*/1);\n"
                "  new_race_call();\n}\n"
            ),
        )
        repo.write_file("brand_new.cc", "void Fresh() {\n  fresh_bug();\n}\n")
        repo.write_file(
            "b/driver.cc",
            "void Drive() {\n  if (flag) {\n    drive_old();\n  }\n}\n",
        )
        subprocess.run(
            ["git", "mv", "old_mod.cc", "new_mod.cc"],
            cwd=str(repo.path),
            check=True,
            capture_output=True,
        )
        repo.git.add(["."], cwd=repo.path, check=True)
        repo.git.commit("feat: c1\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
        sha_c1 = repo.head_sha()
        diff_c1 = subprocess.run(
            ["git", "-c", "core.quotePath=false", "show", "--format=", "--unified=3", sha_c1, "--"],
            cwd=str(repo.path),
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
        return {"repo": repo, "sha_root": sha_root, "sha_c1": sha_c1, "diff_c1": diff_c1}

    @staticmethod
    def _blocking_finding(
        file_path: str,
        line: int,
        message: str,
        specialist: str = "concurrency-and-safety-auditor",
    ) -> dict[str, Any]:
        return {
            "specialist": specialist,
            "file": file_path,
            "line": line,
            "category": "concurrency" if specialist != "commit-and-bug-auditor" else "commit",
            "severity": "blocking",
            "message": message,
            "suggested_fix": "Fix defect",
        }

    def test_verifier_schema_draft_2020_12_and_trimmed_reexports(self) -> None:
        self.assertEqual(
            review_swarm.VERIFIER_SCHEMA,
            review_gate_schema.build_verifier_schema(),
        )
        self.assertEqual(
            review_gate_v2.VERIFIER_SCHEMA["$schema"],
            "https://json-schema.org/draft/2020-12/schema",
        )
        self.assertEqual(review_gate_v2.VERIFIER_SCHEMA["type"], "object")
        action_enum = review_gate_v2.VERIFIER_SCHEMA["properties"]["decisions"]["items"][
            "properties"
        ]["action"]["enum"]
        self.assertIn("downgrade_pre_existing", action_enum)
        self.assertNotIn("OBJECT", json.dumps(review_gate_v2.VERIFIER_SCHEMA))
        self.assertNotIn("STRING", json.dumps(review_gate_v2.VERIFIER_SCHEMA))
        ring2_schema = review_gate_schema.build_verifier_schema(has_ring2_exemption_claim=True)
        self.assertIn("exemption_decisions", ring2_schema["properties"])
        self.assertIn("exemption_decisions", ring2_schema["required"])
        # New 6c-0b helpers live on their defining modules instead of chaining
        # redundant re-exports through `review_gate_v2` and `review_swarm`.
        for sym in (
            "build_stage_funnel",
            "build_verifier_schema",
            "apply_verifier_decisions_with_counts",
            "apply_verifier_to_specialist_outputs_with_counts",
        ):
            self.assertNotIn(sym, review_gate_v2.__all__)
            self.assertNotIn(sym, review_swarm.__all__)
            self.assertFalse(hasattr(review_gate_v2, sym), f"unexpected {sym} on review_gate_v2")
            self.assertFalse(hasattr(review_swarm, sym), f"unexpected {sym} on review_swarm")

    def test_gate_v2_all_exports_are_sorted_and_present(self) -> None:
        self.assertEqual(review_gate_v2.__all__, sorted(review_gate_v2.__all__))
        for name in review_gate_v2.__all__:
            self.assertTrue(hasattr(review_gate_v2, name), f"Missing export: {name}")
        self.assertFalse(hasattr(review_gate_v2, "_extract_diff_text"))
        self.assertFalse(hasattr(review_aggregation, "normalize_stage1_outputs"))

    def test_downgrade_pre_existing_verifies_shifted_comment_and_renamed(self) -> None:
        env = self._seed_pre_existing_repo("pre_existing_verified")
        provider = GitBlobCommitFileProvider(env["repo"].path)
        findings = [
            self._blocking_finding("worker.cc", 5, "Unlocked counter_++"),
            self._blocking_finding("worker.cc", 7, "Trailing comment unchanged call"),
            self._blocking_finding("new_mod.cc", 2, "Legacy unsafe"),
            self._blocking_finding("b/driver.cc", 3, "Top-level b/ dir unchanged line"),
        ]
        v_res = {
            "decisions": [
                {"candidate_index": 0, "action": "downgrade_pre_existing", "reason": "shifted"},
                {
                    "candidate_index": 1,
                    "action": "downgrade_pre_existing",
                    "reason": "comment only",
                    "pre_image_line": 4,
                    "pre_image_snippet": "raw_ptr_->Send();",
                },
                {"candidate_index": 2, "action": "downgrade_pre_existing", "reason": "renamed"},
                {"candidate_index": 3, "action": "downgrade_pre_existing", "reason": "b/ dir"},
            ]
        }
        resolved, counts = review_gate_verifier.apply_verifier_decisions_with_counts(
            [],
            findings,
            v_res,
            commit_file_provider=provider,
            commit_sha=env["sha_c1"],
            diff_text=env["diff_c1"],
        )
        for item in resolved:
            self.assertEqual(item["severity"], "warning")
            self.assertTrue(item.get("pre_existing"))
        self.assertEqual(
            counts,
            {
                "stage2_kept_blocking": 0,
                "stage2_downgraded_warning": 0,
                "stage2_downgraded_pre_existing": 4,
                "stage2_dropped": 0,
            },
        )

    def test_downgrade_pre_existing_rejects_mutated_new_and_commit_msg(self) -> None:
        env = self._seed_pre_existing_repo("pre_existing_rejected")
        provider = GitBlobCommitFileProvider(env["repo"].path)
        findings = [
            self._blocking_finding("worker.cc", 8, "Mutated Send arg"),
            self._blocking_finding("worker.cc", 9, "New race call"),
            self._blocking_finding("brand_new.cc", 2, "Fresh bug"),
            self._blocking_finding(
                "COMMIT_MSG", 1, "Bad msg", specialist="commit-and-bug-auditor"
            ),
        ]
        v_res = {
            "decisions": [
                {
                    "candidate_index": 0,
                    "action": "downgrade_pre_existing",
                    "reason": "partial snippet",
                    "pre_image_line": 4,
                    "pre_image_snippet": "raw_ptr_->Send(",
                },
                {
                    "candidate_index": 1,
                    "action": "downgrade_pre_existing",
                    "reason": "bogus header cite",
                    "pre_image_line": 1,
                    "pre_image_snippet": '#include "worker.h"',
                },
                {"candidate_index": 2, "action": "downgrade_pre_existing", "reason": "new file"},
                {"candidate_index": 3, "action": "downgrade_pre_existing", "reason": "commit"},
            ]
        }
        resolved, counts = review_gate_verifier.apply_verifier_decisions_with_counts(
            [],
            findings,
            v_res,
            commit_file_provider=provider,
            commit_sha=env["sha_c1"],
            diff_text=env["diff_c1"],
        )
        for item in resolved:
            self.assertEqual(item["severity"], "blocking")
            self.assertNotIn("pre_existing", item)
        self.assertEqual(counts["stage2_kept_blocking"], 4)
        self.assertEqual(counts["stage2_downgraded_pre_existing"], 0)

    def test_downgrade_pre_existing_honors_old_path_by_file_override(self) -> None:
        env = self._seed_pre_existing_repo("pre_existing_override")
        provider = GitBlobCommitFileProvider(env["repo"].path)
        renamed_finding = [self._blocking_finding("new_mod.cc", 2, "Legacy unsafe")]
        decision = {
            "decisions": [{
                "candidate_index": 0,
                "action": "downgrade_pre_existing",
                "reason": "renamed",
            }]
        }
        mapped = review_gate_v2.apply_verifier_decisions(
            [],
            renamed_finding,
            decision,
            commit_file_provider=provider,
            commit_sha=env["sha_c1"],
            old_path_by_file={"new_mod.cc": "old_mod.cc"},
        )
        self.assertEqual(mapped[0]["severity"], "warning")
        self.assertTrue(mapped[0]["pre_existing"])

        suppressed = review_gate_v2.apply_verifier_decisions(
            [],
            renamed_finding,
            decision,
            commit_file_provider=provider,
            commit_sha=env["sha_c1"],
            diff_text=env["diff_c1"],
            old_path_by_file={"new_mod.cc": None},
        )
        self.assertEqual(suppressed[0]["severity"], "blocking")
        self.assertNotIn("pre_existing", suppressed[0])

    def test_downgrade_pre_existing_fails_closed_on_missing_or_shallow_provider(
        self,
    ) -> None:
        env = self._seed_pre_existing_repo("pre_existing_failclosed")
        provider = GitBlobCommitFileProvider(env["repo"].path)
        finding_c1 = [self._blocking_finding("worker.cc", 5, "Unlocked counter_++")]
        decision = {
            "decisions": [{
                "candidate_index": 0,
                "action": "downgrade_pre_existing",
                "reason": "old",
            }]
        }

        root_out = review_gate_v2.apply_verifier_decisions(
            [],
            [self._blocking_finding("worker.cc", 3, "Unlocked counter_++")],
            decision,
            commit_file_provider=provider,
            commit_sha=env["sha_root"],
        )
        self.assertEqual(root_out[0]["severity"], "blocking")

        no_prov = review_gate_v2.apply_verifier_decisions([], finding_c1, decision)
        self.assertEqual(no_prov[0]["severity"], "blocking")

        with self.assertRaises(ValueError):
            review_gate_v2.apply_verifier_decisions(
                [], finding_c1, decision, commit_sha=env["sha_c1"]
            )

        with mock.patch.object(
            provider,
            "read_pre_image",
            side_effect=CommitFileProviderError(
                "shallow", error_code="SHALLOW_HISTORY_BOUNDARY"
            ),
        ):
            shallow_out = review_gate_v2.apply_verifier_decisions(
                [],
                finding_c1,
                decision,
                commit_file_provider=provider,
                commit_sha=env["sha_c1"],
            )
        self.assertEqual(shallow_out[0]["severity"], "blocking")

    def test_pre_existing_flag_stripped_and_boolean_lines_rejected(self) -> None:
        self.assertEqual(normalize_finding_file("a/b/foo.cc"), "b/foo.cc")
        raw_stage1 = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": [{
                "file": "b/driver.cc",
                "line": 2,
                "category": "concurrency",
                "severity": "warning",
                "pre_existing": True,
                "message": "Untrusted specialist marker",
                "suggested_fix": "Guard",
            }],
        }]
        cleaned = review_gate_verifier.normalize_stage1_outputs(
            raw_stage1, {"b/driver.cc": {2}}
        )
        self.assertNotIn("pre_existing", cleaned[0]["findings"][0])

        # Boolean lines MUST NOT be coerced to line 1 (including /COMMIT_MSG).
        bool_outputs = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": [
                {
                    "file": "b/driver.cc",
                    "line": True,
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "bool true line",
                },
                {
                    "file": "/COMMIT_MSG",
                    "line": False,
                    "category": "commit",
                    "severity": "blocking",
                    "message": "bool false commit line",
                },
            ],
        }]
        agg_bool = filter_and_aggregate_findings(bool_outputs, {"b/driver.cc": [1]})
        self.assertEqual(agg_bool["findings"], [])

        # Raw blocking finding claiming pre_existing=True directly is stripped.
        raw_blocking_spoof = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": [{
                "file": "b/driver.cc",
                "line": 2,
                "category": "concurrency",
                "severity": "blocking",
                "pre_existing": True,
                "message": "Blocking spoof",
                "suggested_fix": "Fix",
            }],
        }]
        agg_spoof = filter_and_aggregate_findings(
            raw_blocking_spoof, {"b/driver.cc": [2]}
        )
        self.assertEqual(agg_spoof["blocking_count"], 1)
        self.assertEqual(agg_spoof["findings"][0]["file"], "b/driver.cc")
        self.assertNotIn("pre_existing", agg_spoof["findings"][0])

        # Verified Stage 2 `downgrade_pre_existing` preserves `pre_existing=True`.
        env = self._seed_pre_existing_repo("pre_existing_agg")
        provider = GitBlobCommitFileProvider(env["repo"].path)
        outputs = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": [self._blocking_finding("worker.cc", 5, "Unlocked counter_++")],
        }]
        verified_outs = review_gate_v2.apply_verifier_to_specialist_outputs(
            outputs,
            {"decisions": [{"candidate_index": 0, "action": "downgrade_pre_existing", "reason": "old"}]},
            commit_file_provider=provider,
            commit_sha=env["sha_c1"],
            diff_text=env["diff_c1"],
        )
        agg = filter_and_aggregate_findings(verified_outs, {"worker.cc": [5]})
        self.assertEqual(agg["blocking_count"], 0)
        self.assertTrue(agg["findings"][0].get("pre_existing"))
        self.assertFalse(agg["gerrit_review_payload"]["comments"]["worker.cc"][0]["unresolved"])

    def test_deleted_file_prompts_and_aggregation_emit_parent_side_comment(self) -> None:
        del_diff = (
            "diff --git a/guard.cc b/guard.cc\n"
            "deleted file mode 100644\n"
            "--- a/guard.cc\n+++ /dev/null\n"
            "@@ -1,3 +0,0 @@\n"
            "-void g1() {}\n-void g2() {}\n-void g3() {}\n"
        )
        manifest = {
            "target_type": "git_commit",
            "target_id": "deadbeef",
            "project": "goldfish",
            "branch": "main",
            "review_scope": "full",
            "risk_tier": "lite",
            "commit_message": "fix: Drop guard.cc\n\nBug: 1\nTest: unit\n",
            "diff_text": del_diff,
            "changed_lines_by_file": {},
            "removed_lines_by_file": {"guard.cc": [1, 2, 3]},
        }
        prompts = review_swarm.build_specialist_prompts(manifest)
        self.assertEqual(len(prompts), 8)
        self.assertIn("removed_lines_by_file", prompts[0]["prompt"])
        self.assertIn("guard.cc", prompts[0]["prompt"])

        outputs = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": [{
                "file": "guard.cc",
                "line": 2,
                "category": "concurrency",
                "severity": "blocking",
                "message": "Deleted safety check g2() breaks callers.",
                "suggested_fix": "Keep guard check.",
            }],
        }]
        agg = filter_and_aggregate_findings(
            outputs, {}, removed_lines_by_file={"guard.cc": [1, 2, 3]}
        )
        self.assertEqual(agg["blocking_count"], 1)
        self.assertEqual(agg["dropped_out_of_bounds"], 0)
        comment = agg["gerrit_review_payload"]["comments"]["guard.cc"][0]
        self.assertEqual(comment["side"], "PARENT")
        self.assertEqual(comment["line"], 2)
        self.assertTrue(comment["unresolved"])

    def test_incremental_stage0_retains_starlark_syntax_error_through_aggregation(
        self,
    ) -> None:
        repo_dir = self.base_path / "inc_bazel_repo"
        pkg = repo_dir / "emulator" / "pkg"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "ok.cc").write_text("int ok = 1;\n", encoding="utf-8")
        (pkg / "BUILD.bazel").write_text(
            'cc_binary(\n    name = "a",\n    srcs = ["ok.cc"],\n)\n',
            encoding="utf-8",
        )
        diff = (
            "diff --git a/emulator/pkg/BUILD.bazel b/emulator/pkg/BUILD.bazel\n"
            "--- a/emulator/pkg/BUILD.bazel\n"
            "+++ b/emulator/pkg/BUILD.bazel\n"
            "@@ -1,3 +1,4 @@\n"
            "+cc_binary(\n"
            '     name = "a",\n'
            '+    srcs = ["ok.cc"],\n'
            " )\n"
        )
        manifest = {
            "repo_dir": str(repo_dir),
            "review_scope": "incremental",
            "commit_message": "fix: Touch srcs\n\nBody.\n\nBug: 1\nTest: unit\n",
            "full_diff_text": diff,
            "changed_lines_by_file": {"emulator/pkg/BUILD.bazel": [3]},
        }
        s0 = review_gate_v2.run_deterministic_stage0(manifest, repo_dir=repo_dir)
        self.assertEqual(s0[0]["findings"], [])

        # Whole-file Starlark syntax error at line 1 MUST survive `filter_and_aggregate_findings`
        # anchored onto allowed line 3 even when `exc.lineno` is outside `[3]`.
        (pkg / "BUILD.bazel").write_text('cc_library(name = "broken",\n', encoding="utf-8")
        s0_syn = review_gate_v2.run_deterministic_stage0(manifest, repo_dir=repo_dir)
        self.assertTrue(
            any(f.get("code") == "STARLARK_SYNTAX_ERROR" for f in s0_syn[0]["findings"])
        )
        agg = filter_and_aggregate_findings(
            s0_syn, {"emulator/pkg/BUILD.bazel": [3]}
        )
        self.assertEqual(agg["blocking_count"], 1)
        self.assertEqual(agg["dropped_out_of_bounds"], 0)
        comments = agg["gerrit_review_payload"]["comments"]["emulator/pkg/BUILD.bazel"]
        self.assertEqual(comments[0]["line"], 3)
        self.assertTrue(comments[0]["unresolved"])
        self.assertIn("line 1", comments[0]["message"])

        # Distant EOF line (50) beyond snap window also survives via nearest allowed line.
        eof_s0 = [{
            "specialist": "stage0-deterministic",
            "findings": [{
                "file": "emulator/pkg/BUILD.bazel",
                "line": 50,
                "severity": "blocking",
                "category": "build",
                "code": "STARLARK_SYNTAX_ERROR",
                "message": "Starlark syntax error at line 50.",
                "suggested_fix": "Close paren.",
            }],
        }]
        agg_eof = filter_and_aggregate_findings(
            eof_s0, {"emulator/pkg/BUILD.bazel": [3, 20]}
        )
        self.assertEqual(agg_eof["blocking_count"], 1)
        self.assertEqual(agg_eof["findings"][0]["line"], 20)

        # Removal-only BUILD.bazel anchors syntax error to PARENT side.
        agg_parent = filter_and_aggregate_findings(
            eof_s0, {}, removed_lines_by_file={"emulator/pkg/BUILD.bazel": [4]}
        )
        self.assertEqual(agg_parent["blocking_count"], 1)
        self.assertEqual(agg_parent["findings"][0]["side"], "PARENT")
        self.assertEqual(agg_parent["findings"][0]["line"], 4)

    def test_legacy_headerless_interdiff_uses_full_diff_across_all_3_call_sites(
        self,
    ) -> None:
        src_dir = self.base_path / "interdiff_repo"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "widget.h").write_text("struct Widget { int val = 1; };\n", encoding="utf-8")
        (src_dir / "widget.cc").write_text(
            '#include "widget.h"\n#include <fstream>\nvoid Go() {\n  std::ifstream f("测试.bin");\n}\n',
            encoding="utf-8",
        )
        (src_dir / "untouched.cc").write_text(
            'void Old() {\n  std::ifstream stale("old.bin");\n}\n',
            encoding="utf-8",
        )
        full_diff = (
            "diff --git a/untouched.cc b/untouched.cc\n"
            "--- a/untouched.cc\n+++ b/untouched.cc\n"
            "@@ -1,2 +1,3 @@\n"
            " void Old() {\n"
            '+  std::ifstream stale("old.bin");\n'
            " }\n"
            "diff --git a/widget.cc b/widget.cc\n"
            "--- a/widget.cc\n+++ b/widget.cc\n"
            "@@ -1,3 +1,5 @@\n"
            ' #include "widget.h"\n'
            "+#include <fstream>\n"
            " void Go() {\n"
            '+  std::ifstream f("测试.bin");\n'
            " }\n"
        )
        legacy_inc_manifest = {
            "repo_dir": str(src_dir),
            "review_scope": "incremental",
            "commit_message": "fix: Test\n\nBody.\n\nBug: 1\nTest: unit\n",
            "full_diff_text": full_diff,
            "diff_text": (
                "--- prev/widget.cc\n+++ curr/widget.cc\n"
                '+ [L4] +  std::ifstream f("测试.bin");\n'
            ),
            "changed_lines_by_file": {"widget.cc": [4]},
        }
        s0 = review_gate_v2.run_deterministic_stage0(legacy_inc_manifest, repo_dir=src_dir)
        s0_files_lines = [(f["file"], f["line"]) for f in s0[0]["findings"]]
        self.assertIn(("widget.cc", 4), s0_files_lines)
        self.assertNotIn(("untouched.cc", 2), s0_files_lines)

        enclosing = review_gate_v2.build_enclosing_file_context(
            legacy_inc_manifest, repo_dir=src_dir
        )
        self.assertIn("Paired Header `widget.h`", enclosing)
        self.assertIn("std::ifstream f", enclosing)
        self.assertNotIn("untouched.cc", enclosing)

        v_prompt = review_gate_v2.build_refutation_verifier_prompt(
            legacy_inc_manifest,
            [{"file": "widget.cc", "line": 4, "category": "unicode", "message": "fstream"}],
            enclosing,
        )
        self.assertIn("--- a/widget.cc", v_prompt)
        self.assertIn("+++ b/widget.cc", v_prompt)
        self.assertIn("@@ -1,3 +1,5 @@", v_prompt)
        self.assertNotIn("--- prev/", v_prompt)
        self.assertNotIn("untouched.cc", v_prompt)
        self.assertIn("downgrade_pre_existing", v_prompt)

    def test_pure_deletion_routes_to_lite_and_full_tiers(self) -> None:
        with TempGitRepo(self.base_path / "pure_del_repo") as repo:
            repo.write_file(
                "small_guard.cc",
                "".join(f"void guard_{i}() {{}}\n" for i in range(5)),
            )
            repo.write_file(
                "big_guard.cc",
                "".join(f"int keep_{i} = {i};\n" for i in range(40)),
            )
            repo.write_file("README.md", "line1\nline2\nline3\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("chore: seed\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)

            subprocess.run(
                ["git", "rm", "small_guard.cc"],
                cwd=str(repo.path),
                check=True,
                capture_output=True,
            )
            repo.git.commit(
                "fix(core): Drop unused guard\n\nBody.\n\nBug: 1\nTest: unit\n",
                cwd=repo.path,
                check=True,
            )
            with mock.patch.dict(os.environ, {"AEMU_STAGE0_ONLY_MAX_CODE_LINES": "1"}):
                del_bundle = prepare_review_swarm_bundle(
                    commit="HEAD",
                    repo_dir=repo.path,
                    cache_root=self.base_path / "del_cache_1",
                )
            self.assertEqual(del_bundle["code_lines_changed"], 5)
            self.assertEqual(del_bundle["risk_tier"], "lite")
            self.assertEqual(del_bundle["specialist_count"], 8)
            self.assertEqual(
                del_bundle["removed_lines_by_file"],
                {"small_guard.cc": [1, 2, 3, 4, 5]},
            )

            repo.write_file(
                "big_guard.cc",
                "".join(f"int keep_{i} = {i};\n" for i in range(5)),
            )
            repo.git.add(["big_guard.cc"], cwd=repo.path, check=True)
            repo.git.commit(
                "refactor(core): Trim guards\n\nBody.\n\nBug: 1\nTest: unit\n",
                cwd=repo.path,
                check=True,
            )
            in_file_bundle = prepare_review_swarm_bundle(
                commit="HEAD",
                repo_dir=repo.path,
                cache_root=self.base_path / "del_cache_2",
            )
            self.assertEqual(in_file_bundle["code_lines_changed"], 35)
            self.assertEqual(in_file_bundle["risk_tier"], "full")
            self.assertTrue(
                any(s["model"] == "inherit" for s in in_file_bundle["specialists"])
            )

            doc_tier = review_gate_v2.classify_review_risk_tier(
                {
                    "commit_message": "docs: Remove readme\n\nBody.\n\nBug: 1\nTest: docs\n",
                    "diff_text": (
                        "diff --git a/README.md b/README.md\n"
                        "deleted file mode 100644\n"
                        "--- a/README.md\n+++ /dev/null\n"
                        "@@ -1,3 +0,0 @@\n-line1\n-line2\n-line3\n"
                    ),
                    "changed_lines_by_file": {},
                },
                repo_dir=repo.path,
            )
            self.assertEqual(doc_tier["code_lines_changed"], 0)
            self.assertEqual(doc_tier["risk_tier"], "stage0_only")

    def test_generated_workflow_script_runs_stage2_and_persists_stage_funnel(self) -> None:
        with TempGitRepo(self.base_path / "wf_exec_repo") as repo:
            repo.write_file("a.cc", "void f() {\n  counter_++;\n}\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("chore: seed\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            repo.write_file("a.cc", "void f() {\n  if (ok) {\n    counter_++;\n  }\n}\n")
            repo.git.add(["a.cc"], cwd=repo.path, check=True)
            repo.git.commit(
                "fix(core): Shift code\n\nBody.\n\nBug: 1\nTest: unit\n",
                cwd=repo.path,
                check=True,
            )
            cache_root = self.base_path / "wf_exec_cache"
            bundle = prepare_review_swarm_bundle(
                commit="HEAD", repo_dir=repo.path, cache_root=cache_root
            )
            manifest_path = Path(bundle["manifest_path"])
            m_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            m_data["commit_sha"] = m_data.pop("current_revision")
            manifest_path.write_text(json.dumps(m_data), encoding="utf-8")
            script_src = Path(bundle["workflow_script_path"]).read_text(encoding="utf-8")
            self.assertNotIn("VERIFIER_SCHEMA", script_src)
            self.assertNotIn("from commands.harness.review_gate_v2 import", script_src)
            seen_schemas: list[dict[str, Any]] = []

            async def _fake_agent(
                prompt: str, schema: dict[str, Any], role: str, model: str
            ) -> dict[str, Any]:
                seen_schemas.append(schema)
                if role == "Stage 2 Refutation Verifier":
                    return {
                        "decisions": [{
                            "candidate_index": 0,
                            "action": "downgrade_pre_existing",
                            "reason": "counter_++ existed in parent",
                        }]
                    }
                if "Concurrency" in role:
                    return {
                        "specialist": "concurrency-and-safety-auditor",
                        "checked_count": 1,
                        "duplicate_count": 0,
                        "finding_count": 1,
                        "findings": [{
                            "file": "a.cc",
                            "line": 3,
                            "category": "concurrency",
                            "severity": "blocking",
                            "message": "Unlocked counter_++",
                            "suggested_fix": "Lock mu_",
                        }],
                    }
                return {"checked_count": 0, "duplicate_count": 0, "finding_count": 0, "findings": []}

            async def _fake_parallel(items: list[Any], fn: Any) -> list[Any]:
                return [await fn(item) for item in items]

            indented = "\n".join(f"    {line}" for line in script_src.splitlines())
            ns: dict[str, Any] = {
                "agent": _fake_agent,
                "parallel": _fake_parallel,
                "phase": lambda _name: None,
                "log": lambda _msg: None,
            }
            exec(compile(f"async def _run_wf():\n{indented}\n", "wf.py", "exec"), ns)
            with mock.patch("builtins.print"):
                asyncio.run(ns["_run_wf"]())

            verifier_schema = seen_schemas[-1]
            self.assertEqual(
                verifier_schema["$schema"],
                "https://json-schema.org/draft/2020-12/schema",
            )
            self.assertEqual(verifier_schema["type"], "object")
            recent = load_recent_swarm_metrics(cache_root, limit=5)
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["verified_mode"], "advisory_unverified")
            self.assertFalse(recent[0]["would_block_under_enforce"])
            self.assertEqual(recent[0]["stage_funnel"]["stage1_raw_blocking"], 1)
            self.assertEqual(recent[0]["stage_funnel"]["stage1_normalized_blocking"], 1)
            self.assertEqual(recent[0]["stage_funnel"]["stage2_downgraded_pre_existing"], 1)
            self.assertEqual(recent[0]["stage_funnel"]["final_diff_bounded_blocking"], 0)

    def test_generated_workflow_script_handles_omitted_removed_lines_on_deletion(
        self,
    ) -> None:
        with TempGitRepo(self.base_path / "wf_del_repo") as repo:
            repo.write_file(
                "guard.cc",
                "void g1() {}\nvoid g2() {}\nvoid g3() {}\n",
            )
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("chore: seed\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            subprocess.run(
                ["git", "rm", "guard.cc"],
                cwd=str(repo.path),
                check=True,
                capture_output=True,
            )
            repo.git.commit(
                "fix(core): Delete guard\n\nBody.\n\nBug: 1\nTest: unit\n",
                cwd=repo.path,
                check=True,
            )
            cache_root = self.base_path / "wf_del_cache"
            bundle = prepare_review_swarm_bundle(
                commit="HEAD", repo_dir=repo.path, cache_root=cache_root
            )
            manifest_path = Path(bundle["manifest_path"])
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["changed_lines_by_file"], {})
            self.assertEqual(manifest["removed_lines_by_file"], {"guard.cc": [1, 2, 3]})
            # Drop optional `removed_lines_by_file` from legacy manifest to verify
            # `WORKFLOW_SCRIPT_TEMPLATE` derives deletions automatically.
            manifest.pop("removed_lines_by_file")
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            logged: list[str] = []

            async def _fake_agent(
                prompt: str, schema: dict[str, Any], role: str, model: str
            ) -> dict[str, Any]:
                if role == "Stage 2 Refutation Verifier":
                    raise RuntimeError("transient backend timeout")
                if "Concurrency" in role:
                    return {
                        "specialist": "concurrency-and-safety-auditor",
                        "checked_count": 1,
                        "duplicate_count": 0,
                        "finding_count": 1,
                        "findings": [{
                            "file": "guard.cc",
                            "line": 2,
                            "category": "concurrency",
                            "severity": "blocking",
                            "message": "Deleting g2() drops synchronization check.",
                            "suggested_fix": "Retain g2() call.",
                        }],
                    }
                return {"checked_count": 0, "duplicate_count": 0, "finding_count": 0, "findings": []}

            async def _fake_parallel(items: list[Any], fn: Any) -> list[Any]:
                return [await fn(item) for item in items]

            script_src = Path(bundle["workflow_script_path"]).read_text(encoding="utf-8")
            indented = "\n".join(f"    {line}" for line in script_src.splitlines())
            ns: dict[str, Any] = {
                "agent": _fake_agent,
                "parallel": _fake_parallel,
                "phase": lambda _name: None,
                "log": logged.append,
            }
            exec(compile(f"async def _run_wf():\n{indented}\n", "wf_del.py", "exec"), ns)
            with mock.patch("builtins.print"):
                asyncio.run(ns["_run_wf"]())

            self.assertTrue(any("Stage 2 verifier failed" in m for m in logged))
            payload = json.loads(
                (Path(bundle["output_dir"]) / "gerrit_review_payload.json").read_text(encoding="utf-8")
            )
            self.assertIn("guard.cc", payload["comments"])
            self.assertEqual(payload["comments"]["guard.cc"][0]["side"], "PARENT")
            self.assertTrue(payload["comments"]["guard.cc"][0]["unresolved"])
            recent = load_recent_swarm_metrics(cache_root, limit=5)
            self.assertEqual(recent[-1]["stage_funnel"]["final_diff_bounded_blocking"], 1)
            self.assertTrue(recent[-1]["would_block_under_enforce"])

    def test_explicit_side_parent_and_revision_filtering_and_dedupe(self) -> None:
        side_prop = review_aggregation.SPECIALIST_FINDING_ITEM_SCHEMA["properties"]["side"]
        self.assertEqual(side_prop["enum"], ["REVISION", "PARENT"])
        self.assertNotIn(
            "side",
            review_aggregation.SPECIALIST_FINDING_ITEM_SCHEMA["required"],
        )
        # Explicit side="PARENT" overlapping with changed line 2 MUST stay PARENT,
        # avoid collapsing with a REVISION finding at the same line/category,
        # and reject out-of-bounds parent lines colliding with changed_lines_by_file.
        outputs = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": [
                {
                    "file": "partial.cc",
                    "line": 2,
                    "side": "PARENT",
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "Removed guard on parent line 2.",
                    "suggested_fix": "Restore guard.",
                },
                {
                    "file": "partial.cc",
                    "line": 2,
                    "side": "REVISION",
                    "category": "concurrency",
                    "severity": "warning",
                    "message": "New race on revision line 2.",
                    "suggested_fix": "Lock.",
                },
                {
                    "file": "partial.cc",
                    "line": 2.9,
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "Float line must be dropped, not truncated.",
                },
            ],
        }]
        agg = filter_and_aggregate_findings(
            outputs,
            {"partial.cc": [2]},
            removed_lines_by_file={"partial.cc": [2]},
        )
        self.assertEqual(agg["total_findings"], 2)
        self.assertEqual(agg["dropped_duplicates"], 0)
        sides = {f.get("side") for f in agg["findings"]}
        self.assertEqual(sides, {"PARENT", "REVISION"})
        comments = agg["gerrit_review_payload"]["comments"]["partial.cc"]
        self.assertEqual(len(comments), 2)
        self.assertTrue(any(c.get("side") == "PARENT" for c in comments))

        # Out-of-bounds explicit side="PARENT" must NOT be admitted via post lines.
        oob_parent = filter_and_aggregate_findings(
            [{
                "specialist": "concurrency-and-safety-auditor",
                "findings": [{
                    "file": "partial.cc",
                    "line": 2,
                    "side": "PARENT",
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "Parent line 2 removed? No, line 9 is.",
                }],
            }],
            {"partial.cc": [2]},
            removed_lines_by_file={"partial.cc": [9]},
        )
        self.assertEqual(oob_parent["total_findings"], 0)
        self.assertEqual(oob_parent["dropped_out_of_bounds"], 1)

        # Out-of-bounds explicit side="REVISION" must NOT fall back to parent lines.
        oob_rev = filter_and_aggregate_findings(
            [{
                "specialist": "concurrency-and-safety-auditor",
                "findings": [{
                    "file": "partial.cc",
                    "line": 9,
                    "side": "REVISION",
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "Explicit revision on removed line 9.",
                }],
            }],
            {"partial.cc": [2]},
            removed_lines_by_file={"partial.cc": [9]},
        )
        self.assertEqual(oob_rev["total_findings"], 0)
        self.assertEqual(oob_rev["dropped_out_of_bounds"], 1)

    def test_commit_msg_strips_side_parent_and_deduplicates(self) -> None:
        agg = filter_and_aggregate_findings(
            [{
                "specialist": "commit-and-bug-auditor",
                "findings": [
                    {
                        "file": "/COMMIT_MSG",
                        "line": 1,
                        "side": "PARENT",
                        "category": "commit",
                        "severity": "warning",
                        "message": "Subject too long.",
                    },
                    {
                        "file": "COMMIT_MSG",
                        "line": 1,
                        "side": "REVISION",
                        "category": "commit",
                        "severity": "blocking",
                        "message": "Subject forbidden trailer.",
                    },
                ],
            }],
            {},
        )
        self.assertEqual(agg["total_findings"], 1)
        self.assertEqual(agg["dropped_duplicates"], 1)
        self.assertEqual(agg["findings"][0]["severity"], "blocking")
        self.assertNotIn("side", agg["findings"][0])
        cm_comments = agg["gerrit_review_payload"]["comments"]["/COMMIT_MSG"]
        self.assertEqual(len(cm_comments), 1)
        self.assertNotIn("side", cm_comments[0])
        self.assertEqual(cm_comments[0]["line"], 7)

        # Direct call to `build_gerrit_review_payload` also drops `side: "PARENT"`.
        direct_payload = review_aggregation.build_gerrit_review_payload(
            [{
                "file": "/COMMIT_MSG",
                "line": 2,
                "side": "PARENT",
                "category": "commit",
                "severity": "warning",
                "message": "Direct caller check.",
                "suggested_fix": "",
            }],
            "Reuse audit: 0",
            "Error-message audit: 0",
        )
        self.assertNotIn("side", direct_payload["comments"]["/COMMIT_MSG"][0])

    def test_bazel_syntax_error_prefers_post_image_line_over_pre(self) -> None:
        from lib.formal.stage0_tree_checks import BAZEL_SYNTAX_ERROR_CODE

        stage0 = [{
            "specialist": "stage0-deterministic",
            "findings": [{
                "file": "BUILD.bazel",
                "line": 1,
                "category": "build",
                "code": BAZEL_SYNTAX_ERROR_CODE,
                "severity": "blocking",
                "message": "Starlark syntax error at post line 1.",
                "suggested_fix": "Fix parentheses.",
            }],
        }]
        # When `post={3}` is non-empty and `pre={1}`, prefer `post` (REVISION line 3),
        # NOT `side: "PARENT"` line 1.
        agg_post = filter_and_aggregate_findings(
            stage0,
            {"BUILD.bazel": [3]},
            removed_lines_by_file={"BUILD.bazel": [1]},
        )
        self.assertEqual(agg_post["blocking_count"], 1)
        f_post = agg_post["findings"][0]
        self.assertEqual(f_post["line"], 3)
        self.assertNotIn("side", f_post)
        self.assertNotIn(
            "side",
            agg_post["gerrit_review_payload"]["comments"]["BUILD.bazel"][0],
        )

        # Removal-only BUILD diff falls back to `pre` with `side: "PARENT"`.
        agg_pre = filter_and_aggregate_findings(
            stage0,
            {},
            removed_lines_by_file={"BUILD.bazel": [1, 4]},
        )
        self.assertEqual(agg_pre["blocking_count"], 1)
        f_pre = agg_pre["findings"][0]
        self.assertEqual(f_pre["line"], 1)
        self.assertEqual(f_pre["side"], "PARENT")

    def test_incremental_enclosing_context_keeps_removed_only_file_and_header(
        self,
    ) -> None:
        ws = self.base_path / "enclosing_inc_rem"
        ws.mkdir()
        (ws / "guard.h").write_text("void check_auth();\n", encoding="utf-8")
        (ws / "guard.cc").write_text(
            "void f() {\n  do_work();\n}\n", encoding="utf-8"
        )
        diff = (
            "diff --git a/guard.cc b/guard.cc\n"
            "--- a/guard.cc\n+++ b/guard.cc\n"
            "@@ -1,4 +1,3 @@\n"
            " void f() {\n"
            "-  check_auth();\n"
            "   do_work();\n"
            " }\n"
        )
        manifest = {
            "review_scope": "incremental",
            "full_diff_text": diff,
            "changed_lines_by_file": {},
            "removed_lines_by_file": {"guard.cc": [2]},
        }
        ctx = review_gate_v2.build_enclosing_file_context(
            manifest, repo_dir=ws
        )
        self.assertIn("Enclosing File Context: `guard.cc`", ctx)
        self.assertIn("do_work();", ctx)
        self.assertIn("Paired Header `guard.h`", ctx)

        # Trailing EOF deletion anchor (`ln == len(file_lines) + 1`) still renders.
        eof_diff = (
            "diff --git a/guard.cc b/guard.cc\n"
            "--- a/guard.cc\n+++ b/guard.cc\n"
            "@@ -1,4 +1,3 @@\n"
            " void f() {\n"
            "   do_work();\n"
            " }\n"
            "-// tail\n"
        )
        ctx_eof = review_gate_v2.build_enclosing_file_context(
            {
                "review_scope": "incremental",
                "full_diff_text": eof_diff,
                "changed_lines_by_file": {},
                "removed_lines_by_file": {"guard.cc": [4]},
            },
            repo_dir=ws,
        )
        self.assertIn("Enclosing File Context: `guard.cc`", ctx_eof)

    def test_stage2_verifier_empty_exception_logs_class_and_count(self) -> None:
        cache_root = self.base_path / "cache_bare_exc"
        with TempGitRepo(self.base_path / "repo_bare_exc") as repo:
            repo.write_file("a.cc", "int x = 1;\n")
            repo.git.add(["a.cc"], cwd=repo.path, check=True)
            repo.git.commit("chore: base\n", cwd=repo.path, check=True)
            repo.write_file("a.cc", "int x = 2;\n")
            repo.git.add(["a.cc"], cwd=repo.path, check=True)
            repo.git.commit("feat: edit\n", cwd=repo.path, check=True)
            bundle = prepare_review_swarm_bundle(
                commit="HEAD", repo_dir=repo.path, cache_root=cache_root
            )
            logged: list[str] = []

            async def _fake_agent(
                prompt: str, schema: dict[str, Any], role: str, model: str
            ) -> dict[str, Any]:
                if role == "Stage 2 Refutation Verifier":
                    raise TimeoutError()
                if "Concurrency" in role:
                    return {
                        "specialist": "concurrency-and-safety-auditor",
                        "checked_count": 1,
                        "duplicate_count": 0,
                        "finding_count": 1,
                        "findings": [{
                            "file": "a.cc",
                            "line": 1,
                            "category": "concurrency",
                            "severity": "blocking",
                            "message": "Race.",
                            "suggested_fix": "Lock.",
                        }],
                    }
                return {"checked_count": 0, "duplicate_count": 0, "finding_count": 0, "findings": []}

            async def _fake_parallel(items: list[Any], fn: Any) -> list[Any]:
                return [await fn(item) for item in items]

            src = Path(bundle["workflow_script_path"]).read_text(encoding="utf-8")
            indented = "\n".join(f"    {ln}" for ln in src.splitlines())
            ns: dict[str, Any] = {
                "agent": _fake_agent,
                "parallel": _fake_parallel,
                "phase": lambda _n: None,
                "log": logged.append,
            }
            exec(compile(f"async def _run():\n{indented}\n", "wf_exc.py", "exec"), ns)
            with mock.patch("builtins.print"):
                asyncio.run(ns["_run"]())
            self.assertTrue(
                any(
                    "TimeoutError()" in m and "1 candidate(s)" in m
                    for m in logged
                ),
                msg=f"Unexpected logs: {logged!r}",
            )

    def test_prepare_bundle_normalizes_explicit_none_removed_lines_to_dict(
        self,
    ) -> None:
        cache_root = self.base_path / "cache_none_rem"
        out_dir = self.base_path / "out_none_rem"
        add_diff = (
            "diff --git a/add.cc b/add.cc\n"
            "new file mode 100644\n"
            "--- /dev/null\n+++ b/add.cc\n"
            "@@ -0,0 +1,1 @@\n+int x = 1;\n"
        )
        bundle = prepare_review_swarm_bundle(
            preloaded_target={
                "target_type": "git_commit",
                "target_id": "abc123",
                "project": "aemu",
                "branch": "main",
                "commit_message": "feat: add file\n\nChange-Id: Iaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n",
                "files": ["add.cc"],
                "diff_text": add_diff,
                "changed_lines_by_file": {"add.cc": [1]},
                "removed_lines_by_file": None,
            },
            output_dir=out_dir,
            cache_root=cache_root,
        )
        self.assertEqual(bundle["removed_lines_by_file"], {})
        self.assertIsInstance(bundle["removed_lines_by_file"], dict)


if __name__ == "__main__":
    unittest.main()
