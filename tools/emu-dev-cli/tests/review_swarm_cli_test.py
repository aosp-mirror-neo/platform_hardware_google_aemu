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
"""1:1 unit tests for `commands.harness.review_swarm_cli`."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from typing import Any
import unittest
from unittest import mock

from commands.harness import review_swarm_cli
from commands.harness.review_aggregation import filter_and_aggregate_findings
from commands.harness.review_swarm_status import (
    GERRIT_REVIEW_PAYLOAD_FILENAME,
    write_auditing_swarm_status,
)
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    REVIEW_VERDICT_GERRIT_FILENAME,
    REVIEW_VERDICT_LOCAL_FILENAME,
    resolve_expected_review_verdict_filename,
)
from lib.formal.stage0_tree_checks_candidates import IndexedBlockingCandidate
from testlib.git_repo import TempGitRepo


class ReviewSwarmCliTest(unittest.TestCase):
    """Complete 1:1 unit tests for `commands.harness.review_swarm_cli`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_all_exports_and_shared_filename_constants(self) -> None:
        self.assertEqual(
            review_swarm_cli.__all__, sorted(review_swarm_cli.__all__)
        )
        for name in review_swarm_cli.__all__:
            self.assertTrue(
                hasattr(review_swarm_cli, name), f"Missing export: {name}"
            )
        self.assertEqual(
            review_swarm_cli.GERRIT_PAYLOAD_FILENAME,
            GERRIT_REVIEW_PAYLOAD_FILENAME,
        )
        self.assertEqual(
            review_swarm_cli.REPORT_MD_FILENAME, "review_swarm_report.md"
        )
        self.assertEqual(review_swarm_cli.JSON_INDENT_SPACES, 2)

    def test_attach_cli_aggregation_validates_inputs_and_derives_removed_lines(
        self,
    ) -> None:
        bad_obj = self.root / "bad_obj.json"
        bad_obj.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "got dict"):
            review_swarm_cli.attach_cli_aggregation({}, str(bad_obj), {})

        bad_elem = self.root / "bad_elem.json"
        bad_elem.write_text(json.dumps(["bad"]), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"element\[0\] of type str"):
            review_swarm_cli.attach_cli_aggregation({}, str(bad_elem), {})

        del_diff = (
            "diff --git a/gone_测试.cc b/gone_测试.cc\n"
            "deleted file mode 100644\n"
            "--- a/gone_测试.cc\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-void a() {}\n-void b() {}\n"
        )
        out_dir = self.root / "out_测试_🚀"
        manifest_path = self.root / "diff_manifest.json"
        manifest_path.write_text(
            json.dumps({
                "target_type": "git_commit",
                "target_id": "deadbeef",
                "review_scope": "full",
                "diff_text": del_diff,
                "changed_lines_by_file": {},
            }),
            encoding="utf-8",
        )
        raw_path = self.root / "raw_findings.json"
        raw_path.write_text(
            json.dumps([{
                "specialist": "concurrency-and-safety-auditor",
                "duration_sec": 1.5,
                "checked_count": 1,
                "finding_count": 1,
                "findings": [{
                    "file": "gone_测试.cc",
                    "line": 2,
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "Deleted guard.",
                    "suggested_fix": "Restore.",
                }],
            }]),
            encoding="utf-8",
        )
        harness_base = self.root / "harness_base"
        payload: dict[str, Any] = {
            "target_id": "deadbeef",
            "manifest_path": str(manifest_path),
            "output_dir": str(out_dir),
        }
        expected_verdict = resolve_expected_review_verdict_filename()
        with mock.patch.object(
            review_swarm_cli, "get_harness_base_dir", return_value=harness_base
        ):
            review_swarm_cli.attach_cli_aggregation(payload, str(raw_path), {})
        self.assertEqual(payload["aggregated"]["blocking_count"], 1)
        self.assertEqual(
            payload["aggregated"]["gerrit_review_payload"]["comments"][
                "gone_测试.cc"
            ][0]["side"],
            "PARENT",
        )
        self.assertTrue(Path(payload["report_md_path"]).is_file())
        self.assertEqual(payload["verdict_filename"], expected_verdict)
        self.assertTrue(Path(payload["verdict_json_path"]).is_file())
        self.assertEqual(
            Path(payload["verdict_json_path"]).name, expected_verdict
        )
        if expected_verdict == REVIEW_VERDICT_GERRIT_FILENAME:
            self.assertEqual(
                payload["gerrit_json_path"], payload["verdict_json_path"]
            )
        else:
            self.assertNotIn("gerrit_json_path", payload)
        self.assertTrue(Path(payload["metrics_path"]).is_file())
        mirror = harness_base / "review-swarm" / "deadbeef"
        self.assertTrue(
            (mirror / review_swarm_cli.REPORT_MD_FILENAME).is_file()
        )
        self.assertTrue((mirror / expected_verdict).is_file())
        self.assertIn("Aggregated 1 diff-bounded finding(s)", payload["summary"])

        same_dir_payload: dict[str, Any] = {
            "target_id": "deadbeef",
            "manifest_path": str(manifest_path),
            "output_dir": str(mirror),
        }
        with mock.patch.object(
            review_swarm_cli, "get_harness_base_dir", return_value=harness_base
        ):
            review_swarm_cli.attach_cli_aggregation(
                same_dir_payload, str(raw_path), {}
            )
        self.assertEqual(
            Path(same_dir_payload["verdict_json_path"]).resolve(),
            (mirror / expected_verdict).resolve(),
        )

        # Explicit ActorPolicy routes to the matching verdict filename only.
        for kind, exp_file, forbid_file in (
            (
                ActorKind.HUMAN,
                REVIEW_VERDICT_LOCAL_FILENAME,
                REVIEW_VERDICT_GERRIT_FILENAME,
            ),
            (
                ActorKind.AUTONOMOUS_AGENT,
                REVIEW_VERDICT_GERRIT_FILENAME,
                REVIEW_VERDICT_LOCAL_FILENAME,
            ),
        ):
            pol_out = self.root / f"out_{kind.value}"
            pol_base = self.root / f"base_{kind.value}"
            pol_payload: dict[str, Any] = {
                "target_id": "deadbeef",
                "manifest_path": str(manifest_path),
                "output_dir": str(pol_out),
            }
            policy = ActorPolicy.for_testing(actor_kind=kind)
            with mock.patch.object(
                review_swarm_cli, "get_harness_base_dir", return_value=pol_base
            ):
                review_swarm_cli.attach_cli_aggregation(
                    pol_payload, str(raw_path), {}, actor_policy=policy
                )
            self.assertEqual(pol_payload["verdict_filename"], exp_file)
            self.assertTrue((pol_out / exp_file).is_file())
            self.assertFalse((pol_out / forbid_file).exists())
            pol_mirror = pol_base / "review-swarm" / "deadbeef"
            self.assertTrue((pol_mirror / exp_file).is_file())
            self.assertFalse((pol_mirror / forbid_file).exists())
            if kind == ActorKind.AUTONOMOUS_AGENT:
                self.assertEqual(
                    pol_payload["gerrit_json_path"],
                    pol_payload["verdict_json_path"],
                )
            else:
                self.assertNotIn("gerrit_json_path", pol_payload)

        no_out: dict[str, Any] = {
            "target_type": "git_commit",
            "target_id": "deadbeef",
            "review_scope": "full",
            "diff_text": del_diff,
        }
        review_swarm_cli.attach_cli_aggregation(no_out, str(raw_path), {})
        self.assertNotIn("report_md_path", no_out)
        self.assertEqual(no_out["aggregated"]["blocking_count"], 1)

        for blank_out in (None, "", "   "):
            payload_blank: dict[str, Any] = {
                "target_type": "git_commit",
                "target_id": "deadbeef",
                "review_scope": "full",
                "diff_text": del_diff,
                "output_dir": blank_out,
            }
            with mock.patch.object(
                review_swarm_cli, "persist_cli_aggregated_artifacts"
            ) as mock_persist:
                review_swarm_cli.attach_cli_aggregation(
                    payload_blank, str(raw_path), {}
                )
            mock_persist.assert_not_called()
            self.assertNotIn("report_md_path", payload_blank)

        for bad_out in (None, "", "   ", 123):
            with self.assertRaisesRegex(ValueError, "output_dir"):
                review_swarm_cli.persist_cli_aggregated_artifacts(
                    {"output_dir": bad_out}, {}, [], {}, {}
                )
        with self.assertRaisesRegex(ValueError, "output_dir"):
            review_swarm_cli.persist_cli_aggregated_artifacts({}, {}, [], {}, {})

        for bad_label, body, expected_type in (
            ("list_manifest.json", "[]", "list"),
            ("null_manifest.json", "null", "NoneType"),
        ):
            bad_manifest = self.root / bad_label
            bad_manifest.write_text(body, encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError,
                rf"{bad_label}.*got {expected_type}.*retry",
            ):
                review_swarm_cli.attach_cli_aggregation(
                    {"manifest_path": str(bad_manifest)}, str(raw_path), {}
                )

    def test_prepare_apply_and_finalize_swarm_wave_with_indexed_candidates(
        self,
    ) -> None:
        with TempGitRepo(self.root / "cli_repo") as repo:
            repo.write_file("old.cc", "void Keep() {\n  legacy_bug();\n}\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("chore: base\n", cwd=repo.path, check=True)
            subprocess.run(
                ["git", "mv", "old.cc", "new.cc"],
                cwd=str(repo.path),
                check=True,
                capture_output=True,
            )
            repo.git.commit("feat: rename\n", cwd=repo.path, check=True)
            sha = repo.head_sha()
            diff = subprocess.run(
                ["git", "-c", "core.quotePath=false", "show", "--format=", sha, "--"],
                cwd=str(repo.path),
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout
            manifest: dict[str, Any] = {
                "target_type": "git_commit",
                "target_id": sha,
                "commit_sha": sha,
                "repo_dir": str(repo.path),
                "review_scope": "full",
                "unified_diff": diff,
                "changed_lines_by_file": {"new.cc": [2]},
            }
            stage0 = [{
                "specialist": "stage0-deterministic",
                "finding_count": 1,
                "findings": [{
                    "file": "/COMMIT_MSG",
                    "line": 1,
                    "category": "commit",
                    "severity": "blocking",
                    "message": "Stage 0 stays excluded from Stage 2 candidates.",
                    "suggested_fix": "Fix.",
                }],
            }]
            raw = [{
                "specialist": "concurrency-and-safety-auditor",
                "duration_sec": 0.4,
                "checked_count": 1,
                "finding_count": 1,
                "findings": [{
                    "file": "new.cc",
                    "line": 2,
                    "category": "concurrency",
                    "severity": "blocking",
                    "message": "Legacy bug.",
                    "suggested_fix": "Lock.",
                }],
            }]
            norm, cands, removed = review_swarm_cli.prepare_stage2_candidates(
                manifest, stage0, raw
            )
            self.assertIsInstance(cands, tuple)
            self.assertEqual(len(cands), 1)
            self.assertIsInstance(cands[0], IndexedBlockingCandidate)
            self.assertEqual(cands[0].candidate_index, 0)
            self.assertEqual(cands[0].origin_ordinal, 0)
            self.assertEqual(cands[0].finding["file"], "new.cc")
            self.assertEqual(removed, {})

            verdict = {
                "decisions": [{
                    "candidate_index": 0,
                    "action": "downgrade_pre_existing",
                    "reason": "ren",
                }]
            }
            verified, s2_counts = review_swarm_cli.apply_manifest_stage2_verification(
                manifest, norm, verdict, indexed_candidates=cands
            )
            self.assertEqual(s2_counts["stage2_downgraded_pre_existing"], 1)
            v_default, c_default = review_swarm_cli.apply_manifest_stage2_verification(
                manifest, norm, verdict
            )
            self.assertEqual(c_default, s2_counts)
            self.assertEqual(v_default, verified)

            no_repo_manifest = {**manifest, "target_type": "gerrit_cl"}
            _, remote_counts = review_swarm_cli.apply_manifest_stage2_verification(
                no_repo_manifest, norm, verdict, indexed_candidates=cands
            )
            self.assertEqual(remote_counts["stage2_kept_blocking"], 1)
            self.assertEqual(remote_counts["stage2_downgraded_pre_existing"], 0)

            out_dir = self.root / "wave_out"
            cache_root = self.root / "wave_cache"
            status_doc = write_auditing_swarm_status(out_dir, manifest, [])
            agg = filter_and_aggregate_findings(
                verified, {"new.cc": [2]}, render_markdown=False
            )
            self.assertEqual(agg["markdown_report"], "")
            md_path, gj_path, met_path, metrics = (
                review_swarm_cli.finalize_swarm_wave(
                    out_dir, cache_root, manifest, status_doc,
                    stage0, raw, norm, agg, s2_counts, 0.5,
                )
            )
            self.assertTrue(md_path.is_file())
            self.assertTrue(gj_path.is_file())
            self.assertTrue(met_path.is_file())
            self.assertEqual(
                gj_path.name, resolve_expected_review_verdict_filename()
            )
            auto_dir = self.root / "wave_out_auto"
            auto_status = write_auditing_swarm_status(auto_dir, manifest, [])
            _, auto_verdict, _, _ = review_swarm_cli.finalize_swarm_wave(
                auto_dir, cache_root, manifest, auto_status,
                stage0, raw, norm, agg, s2_counts, 0.5,
                actor_policy=ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT
                ),
            )
            self.assertEqual(auto_verdict.name, GERRIT_REVIEW_PAYLOAD_FILENAME)
            self.assertFalse(
                (auto_dir / REVIEW_VERDICT_LOCAL_FILENAME).exists()
            )
            human_dir = self.root / "wave_out_human"
            human_status = write_auditing_swarm_status(human_dir, manifest, [])
            _, human_verdict, _, _ = review_swarm_cli.finalize_swarm_wave(
                human_dir, cache_root, manifest, human_status,
                stage0, raw, norm, agg, s2_counts, 0.5,
                verdict_filename=REVIEW_VERDICT_LOCAL_FILENAME,
            )
            self.assertEqual(human_verdict.name, REVIEW_VERDICT_LOCAL_FILENAME)
            self.assertFalse(
                (human_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).exists()
            )
            self.assertIn(
                "Swarm Telemetry & Agent Timing",
                md_path.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                metrics["stage_funnel"]["stage2_downgraded_pre_existing"], 1
            )
            status_after = json.loads(
                (out_dir / "review_swarm_status.json").read_text(encoding="utf-8")
            )
            self.assertEqual(status_after["state"], "completed")


if __name__ == "__main__":
    unittest.main()
