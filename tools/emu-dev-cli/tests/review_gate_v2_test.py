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
from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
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
            advisory_policy = ActorPolicy.for_testing(
                actor_kind=ActorKind.HUMAN,
                state_gate_mode=StateGateMode.ADVISORY,
            )
            with mock.patch.dict(os.environ, {"AEMU_STAGE0_ONLY_MAX_CODE_LINES": "1"}):
                del_bundle = prepare_review_swarm_bundle(
                    commit="HEAD",
                    repo_dir=repo.path,
                    cache_root=self.base_path / "del_cache_1",
                    actor_policy=advisory_policy,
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
                "args": bundle["workflow_args"],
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
                "args": bundle["workflow_args"],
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
                (Path(bundle["output_dir"]) / bundle["verdict_filename"]).read_text(encoding="utf-8")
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
                "args": bundle["workflow_args"],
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
    def test_stage0_ratchet_test_skips_sleeps_and_commit_comparator(self) -> None:
        diff_text = (
            "diff --git a/tests/unit_test.py b/tests/unit_test.py\n"
            "--- a/tests/unit_test.py\n"
            "+++ b/tests/unit_test.py\n"
            "@@ -1,1 +1,4 @@\n"
            "+@unittest.skip('flaky')\n"
            "+@unittest.skip('tracked in b/123456')\n"
            "+time.sleep(0.25)\n"
        )
        out = review_gate_v2.run_deterministic_stage0(
            {"diff_text": diff_text, "commit_message": "fix: test\n\nBug: 1\nTest: unit\n"},
            repo_dir=self.base_path,
        )
        findings = out[0]["findings"]
        by_code = {f.get("code"): f for f in findings}
        self.assertIn("UNLINKED_TEST_SKIP", by_code)
        self.assertEqual(by_code["UNLINKED_TEST_SKIP"]["severity"], "blocking")
        self.assertEqual(by_code["UNLINKED_TEST_SKIP"]["line"], 1)
        self.assertIn("TEST_SLEEP_ADVISORY", by_code)
        self.assertEqual(by_code["TEST_SLEEP_ADVISORY"]["severity"], "warning")
        # Only line 1 is flagged; line 2 carries b/123456.
        self.assertEqual(
            [f for f in findings if f.get("code") == "UNLINKED_TEST_SKIP"],
            [by_code["UNLINKED_TEST_SKIP"]],
        )

        # Provider-backed Stage 0 blocks removing __PURE_ZERO_IO__ in a commit
        # WITHOUT manually constructing or injecting `commit_file_provider`.
        with TempGitRepo(self.base_path / "ratchet_stage0_repo") as repo:
            repo.write_file(
                "tools/emu-dev-cli/src/lib/pure.py",
                "__PURE_ZERO_IO__ = True\nX = 1\n",
            )
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit(
                "chore: seed\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True
            )
            repo.write_file("tools/emu-dev-cli/src/lib/pure.py", "X = 2\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit(
                "fix: weaken\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True
            )
            sha = repo.head_sha()
            diff = subprocess.run(
                ["git", "show", "--format=", "--unified=3", sha, "--"],
                cwd=str(repo.path), check=True, capture_output=True, text=True,
                encoding="utf-8",
            ).stdout
            s0_auto = review_gate_v2.run_deterministic_stage0(
                {
                    "target_type": "git_commit",
                    "repo_dir": str(repo.path),
                    "current_revision": sha,
                    "commit_message": "fix: weaken\n\nBug: 1\nTest: unit\n",
                    "diff_text": diff,
                },
            )
            codes = {f.get("code") for f in s0_auto[0]["findings"]}
            self.assertIn("RATCHET_MARKER_WEAKENED", codes)

            # End-to-end `prepare_review_swarm_bundle` auto-triggers Stage 0 ratchet!
            bundle = review_swarm.prepare_review_swarm_bundle(
                commit="HEAD",
                repo_dir=repo.path,
                cache_root=self.base_path / "swarm_cache",
            )
            self.assertGreaterEqual(bundle["stage0_blocking_count"], 1)

            # Valid Git repo with missing or malformed revision fails closed
            # with `RATCHET_PROVIDER_ERROR` even when diff touches BUILD/C++/test.
            mixed_diff = (
                "diff --git a/pkg/BUILD.bazel b/pkg/BUILD.bazel\n"
                "--- /dev/null\n"
                "+++ b/pkg/BUILD.bazel\n"
                "@@ -0,0 +1,1 @@\n"
                "+# note\n"
                "diff --git a/pkg/foo.cc b/pkg/foo.cc\n"
                "--- /dev/null\n"
                "+++ b/pkg/foo.cc\n"
                "@@ -0,0 +1,1 @@\n"
                "+int ok = 1;\n"
                "diff --git a/tests/unit_test.py b/tests/unit_test.py\n"
                "--- /dev/null\n"
                "+++ b/tests/unit_test.py\n"
                "@@ -0,0 +1,1 @@\n"
                "+@unittest.skip('flaky')\n"
            )
            for bad_rev in ("deadbeef" * 5, "--option"):
                with self.subTest(bad_rev=bad_rev):
                    bad_rev_out = review_gate_v2.run_deterministic_stage0({
                        "target_type": "git_commit",
                        "repo_dir": str(repo.path),
                        "current_revision": bad_rev,
                        "commit_message": "fix: test\n\nBug: 1\nTest: unit\n",
                        "diff_text": mixed_diff,
                    })
                    rev_codes = {f.get("code") for f in bad_rev_out[0]["findings"]}
                    self.assertIn("RATCHET_PROVIDER_ERROR", rev_codes)
                    self.assertIn("UNLINKED_TEST_SKIP", rev_codes)
                    with self.assertLogs(review_gate_verifier.LOGGER, level="WARNING"):
                        prov, res_sha = review_gate_verifier.build_manifest_commit_provider({
                            "target_type": "git_commit",
                            "repo_dir": str(repo.path),
                            "current_revision": bad_rev,
                        })
                    self.assertIsNone(prov)
                    self.assertIsNone(res_sha)

        # Corrupted/non-repo `repo_dir` with `git_commit` revision fails closed.
        missing_dir = self.base_path / "not_a_git_repo"
        missing_dir.mkdir(exist_ok=True)
        bad_auto = review_gate_v2.run_deterministic_stage0(
            {
                "target_type": "git_commit",
                "repo_dir": str(missing_dir),
                "current_revision": "deadbeef",
                "commit_message": "fix: test\n\nBug: 1\nTest: unit\n",
                "diff_text": "",
            },
        )
        bad_codes = {f.get("code") for f in bad_auto[0]["findings"]}
        self.assertIn("RATCHET_PROVIDER_ERROR", bad_codes)

    def test_provider_error_blocks_live_disk_fallback(self) -> None:
        # Provider init failure MUST NOT read unrelated live working-tree files
        # on disk (broken BUILD.bazel, goldfish headers, or `# b/` in tests),
        # while still executing diff-only Stage 0 checks.
        with TempGitRepo(self.base_path / "provider_err_disk_trap_repo") as repo:
            (repo.path / "pkg").mkdir(parents=True, exist_ok=True)
            (repo.path / "pkg" / "BUILD.bazel").write_text("broken(\n", encoding="utf-8")
            (repo.path / "emulator" / "libs" / "demo" / "include" / "goldfish").mkdir(
                parents=True, exist_ok=True
            )
            (
                repo.path / "emulator" / "libs" / "demo" / "include" / "goldfish" / "ok.h"
            ).write_text("void goldfish_ok(void);\n", encoding="utf-8")
            (repo.path / "tests").mkdir(parents=True, exist_ok=True)
            (repo.path / "tests" / "unit_test.py").write_text(
                "# b/999999\n@unittest.skip('flaky')\n", encoding="utf-8"
            )
            disk_trap_diff = (
                "diff --git a/pkg/BUILD.bazel b/pkg/BUILD.bazel\n"
                "--- /dev/null\n"
                "+++ b/pkg/BUILD.bazel\n"
                "@@ -0,0 +1,1 @@\n"
                "+# clean diff line\n"
                "diff --git a/pkg/foo.cc b/pkg/foo.cc\n"
                "--- /dev/null\n"
                "+++ b/pkg/foo.cc\n"
                "@@ -0,0 +1,2 @@\n"
                '+#include "goldfish/missing.h"\n'
                "+std::ifstream f(path);\n"
                "diff --git a/tests/unit_test.py b/tests/unit_test.py\n"
                "--- /dev/null\n"
                "+++ b/tests/unit_test.py\n"
                "@@ -0,0 +2,1 @@\n"
                "+@unittest.skip('flaky')\n"
            )
            trap_out = review_gate_v2.run_deterministic_stage0({
                "target_type": "git_commit",
                "repo_dir": str(repo.path),
                "current_revision": "deadbeef" * 5,
                "commit_message": "fix: test\n\nBug: 1\nTest: unit\n",
                "diff_text": disk_trap_diff,
            })
            trap_findings = trap_out[0]["findings"]
            trap_codes = {f.get("code") for f in trap_findings}
            self.assertIn("RATCHET_PROVIDER_ERROR", trap_codes)
            self.assertIn("UNLINKED_TEST_SKIP", trap_codes)
            self.assertNotIn(review_gate_v2.BAZEL_SYNTAX_ERROR_CODE, trap_codes)
            self.assertTrue(
                any("std::ifstream" in f.get("message", "") for f in trap_findings),
                trap_findings,
            )
            self.assertFalse(
                any("goldfish/missing.h" in f.get("message", "") for f in trap_findings),
                trap_findings,
            )

    def test_filter_and_aggregate_preserves_all_stage0_ratchet_findings(self) -> None:
        stage0_out = [
            {
                "specialist": "stage0-deterministic",
                "checked_count": 1,
                "duplicate_count": 0,
                "finding_count": 4,
                "findings": [
                    {
                        "file": "tools/emu-dev-cli/src/commands/escaped.py",
                        "line": 1,
                        "category": "architecture",
                        "code": "RATCHET_BOUNDARY_ESCAPE",
                        "severity": "blocking",
                        "message": "pure git mv moved protected module outside boundary.",
                        "suggested_fix": "keep inside boundary",
                    },
                    {
                        "file": "tools/emu-dev-cli/src/lib/pure.py",
                        "line": 1,
                        "side": "PARENT",
                        "category": "architecture",
                        "code": "RATCHET_PROTECTED_MODULE_DELETED",
                        "severity": "blocking",
                        "message": "deleted pure module without retirement.",
                        "suggested_fix": "retire or restore",
                    },
                    {
                        "file": "tools/emu-dev-cli/src/core/architecture_policies.py",
                        "line": 99,
                        "category": "architecture",
                        "code": "RATCHET_CEILING_INCREASED",
                        "severity": "blocking",
                        "message": "raised ceiling for file A.",
                        "suggested_fix": "restore ceiling A",
                    },
                    {
                        "file": "tools/emu-dev-cli/src/core/architecture_policies.py",
                        "line": 120,
                        "category": "architecture",
                        "code": "RATCHET_CEILING_INCREASED",
                        "severity": "blocking",
                        "message": "raised ceiling for file B.",
                        "suggested_fix": "restore ceiling B",
                    },
                ],
            }
        ]
        agg = review_swarm.filter_and_aggregate_findings(
            stage0_out,
            changed_lines_by_file={
                "tools/emu-dev-cli/src/core/architecture_policies.py": [10],
            },
            removed_lines_by_file={
                "tools/emu-dev-cli/src/lib/pure.py": [5],
            },
        )
        self.assertEqual(agg["dropped_out_of_bounds"], 0)
        self.assertEqual(agg["dropped_duplicates"], 0)
        self.assertEqual(agg["blocking_count"], 4)
        by_code = [f["code"] for f in agg["findings"]]
        self.assertEqual(by_code.count("RATCHET_CEILING_INCREASED"), 2)
        esc = next(f for f in agg["findings"] if f["code"] == "RATCHET_BOUNDARY_ESCAPE")
        self.assertEqual(esc["file"], "/COMMIT_MSG")
        self.assertIn("escaped.py", esc["message"])
        deleted = next(
            f for f in agg["findings"] if f["code"] == "RATCHET_PROTECTED_MODULE_DELETED"
        )
        self.assertEqual(deleted["line"], 5)
        self.assertEqual(deleted["side"], "PARENT")

        # Post-image `RATCHET_*` whose AST line collides with a removed `pre` line
        # MUST anchor to `post` (`REVISION`), not `side: "PARENT"`.
        collision_agg = review_swarm.filter_and_aggregate_findings(
            [
                {
                    "specialist": "stage0-deterministic",
                    "checked_count": 1,
                    "duplicate_count": 0,
                    "finding_count": 1,
                    "findings": [
                        {
                            "file": "tools/emu-dev-cli/src/core/architecture_policies.py",
                            "line": 10,
                            "category": "contracts",
                            "code": "RATCHET_CEILING_INCREASED",
                            "severity": "blocking",
                            "message": "raised ceiling colliding with pre line 10.",
                            "suggested_fix": "restore ceiling",
                        },
                    ],
                }
            ],
            changed_lines_by_file={
                "tools/emu-dev-cli/src/core/architecture_policies.py": [25],
            },
            removed_lines_by_file={
                "tools/emu-dev-cli/src/core/architecture_policies.py": [10],
            },
        )
        self.assertEqual(len(collision_agg["findings"]), 1)
        hit = collision_agg["findings"][0]
        self.assertEqual(hit["line"], 25)
        self.assertNotIn("side", hit)

    def test_review_swarm_prompts_inject_commit_msg_reliability_check(self) -> None:
        prompts = review_swarm.build_specialist_prompts(
            {
                "target_type": "git_commit",
                "target_id": "abc",
                "project": "goldfish",
                "branch": "main",
                "commit_message": "fix: demo\n\nBug: 1\nTAG=agy\n",
                "diff_text": "",
                "changed_lines_by_file": {},
            },
            repo_dir=self.base_path,
        )
        by_name = {p["name"]: p["prompt"] for p in prompts}
        self.assertIn(
            "commit-forbidden-trailer-hint",
            by_name["commit-and-bug-auditor"],
        )

    def test_review_swarm_prompts_inject_matched_reliability_checks_only(self) -> None:
        prompts_mutex = review_swarm.build_specialist_prompts(
            {
                "target_type": "git_commit",
                "target_id": "abc",
                "project": "goldfish",
                "branch": "main",
                "commit_message": "fix: lock\n\nBug: 1\nTest: unit\n",
                "diff_text": (
                    "diff --git a/worker.cc b/worker.cc\n"
                    "--- a/worker.cc\n"
                    "+++ b/worker.cc\n"
                    "@@ -1,1 +1,2 @@\n"
                    "+absl::MutexLock lock(mu_);\n"
                ),
                "changed_lines_by_file": {"worker.cc": [1]},
            },
            repo_dir=self.base_path,
        )
        by_name = {p["name"]: p["prompt"] for p in prompts_mutex}
        self.assertIn(
            "## Diff-Triggered Reliability Checks",
            by_name["concurrency-and-safety-auditor"],
        )
        self.assertIn(
            "cpp-mutex-lock-order",
            by_name["concurrency-and-safety-auditor"],
        )
        self.assertNotIn(
            "## Diff-Triggered Reliability Checks",
            by_name["constants-auditor"],
        )
        self.assertNotIn(
            "## Diff-Triggered Reliability Checks",
            by_name["unicode-and-platform-auditor"],
        )

    def test_open_manifest_commit_provider_preserves_literal_whitespace_repo_dir(self) -> None:
        spaced_dir = self.base_path / " repo with spaces "
        spaced_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=spaced_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "init"],
            cwd=spaced_dir, check=True, capture_output=True,
        )
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=spaced_dir, check=True, capture_output=True, text=True,
        ).stdout.strip()
        provider, rev_sha, err = review_gate_verifier.open_manifest_commit_provider({
            "target_type": "git_commit",
            "repo_dir": str(spaced_dir),
            "commit_sha": "HEAD",
        })
        self.assertIsNone(err)
        self.assertIsNotNone(provider)
        self.assertEqual(rev_sha, head_sha)

    def test_review_swarm_prompts_reliability_checks_respect_full_diff_and_incremental_scope(self) -> None:
        two_file_diff = (
            "diff --git a/worker.cc b/worker.cc\n"
            "--- a/worker.cc\n"
            "+++ b/worker.cc\n"
            "@@ -1,1 +1,2 @@\n"
            "+absl::MutexLock lock(mu_);\n"
            "diff --git a/readme.md b/readme.md\n"
            "--- a/readme.md\n"
            "+++ b/readme.md\n"
            "@@ -1,1 +1,2 @@\n"
            "+Updated docs.\n"
        )
        # Full scope reading `full_diff_text` (with empty `diff_text`) triggers the mutex check.
        prompts_full = review_swarm.build_specialist_prompts(
            {
                "target_type": "git_commit",
                "target_id": "abc",
                "project": "goldfish",
                "branch": "main",
                "commit_message": "fix: lock\n\nBug: 1\nTest: unit\n",
                "diff_text": "",
                "full_diff_text": two_file_diff,
                "changed_lines_by_file": {"worker.cc": [1], "readme.md": [1]},
            },
            repo_dir=self.base_path,
        )
        by_full = {p["name"]: p["prompt"] for p in prompts_full}
        self.assertIn("cpp-mutex-lock-order", by_full["concurrency-and-safety-auditor"])

        # Incremental scope touching only `readme.md` must NOT inject `worker.cc` mutex checks.
        prompts_inc = review_swarm.build_specialist_prompts(
            {
                "target_type": "git_commit",
                "target_id": "abc",
                "project": "goldfish",
                "branch": "main",
                "review_scope": "incremental",
                "commit_message": "fix: lock\n\nBug: 1\nTest: unit\n",
                "diff_text": "",
                "full_diff_text": two_file_diff,
                "changed_lines_by_file": {"readme.md": [1]},
            },
            repo_dir=self.base_path,
        )
        by_inc = {p["name"]: p["prompt"] for p in prompts_inc}
        self.assertNotIn("cpp-mutex-lock-order", by_inc["concurrency-and-safety-auditor"])

    def test_run_deterministic_stage0_resolves_removed_lines_for_deleted_protected_file(self) -> None:
        del_path = "tools/emu-dev-cli/src/lib/formal/pure_deleted.py"
        del_diff = (
            f"diff --git a/{del_path} b/{del_path}\n"
            "deleted file mode 100644\n"
            f"--- a/{del_path}\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n"
            "-__PURE_ZERO_IO__ = True\n"
            "-X = 1\n"
        )
        fake_findings = [{
            "file": del_path,
            "line": 1,
            "side": "PARENT",
            "category": "architecture",
            "code": "RATCHET_PROTECTED_MODULE_DELETED",
            "severity": "blocking",
            "message": "Protected module deleted.",
            "suggested_fix": "Restore module or retire it.",
        }]
        seen_removed: list[Any] = []

        def _fake_ratchet(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            seen_removed.append(kwargs.get("removed_lines_by_file"))
            return fake_findings

        with mock.patch.object(
            review_gate_v2, "run_stage0_ratchet_checks", side_effect=_fake_ratchet
        ):
            out = review_gate_v2.run_deterministic_stage0(
                {
                    "target_type": "gerrit_cl",
                    "commit_message": "fix: demo\n\nBug: 1\nTest: unit\n",
                    "diff_text": del_diff,
                    "changed_lines_by_file": {},
                },
                repo_dir=self.base_path,
            )
        self.assertEqual(seen_removed, [{del_path: {1, 2}}])
        self.assertIn(
            "RATCHET_PROTECTED_MODULE_DELETED",
            [f.get("code") for f in out[0]["findings"]],
        )


if __name__ == "__main__":
    unittest.main()
