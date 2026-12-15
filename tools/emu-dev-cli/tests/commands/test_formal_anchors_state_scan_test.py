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
"""Unit tests for `commands.formal.{anchors_cmd,state_scan_cmd}`."""

from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

TOOL_DIR = Path(__file__).resolve().parents[2]
for _extra in (TOOL_DIR / "tests", TOOL_DIR / "src"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from commands.formal.anchors_cmd import FormalVerifyAnchorsCommand
from commands.formal.common import open_commit_provider
from commands.formal.state_scan_cmd import FormalCheckStateScanCommand
from core.context import ExecutionContext
from core.errors import UsageError
from lib.formal.anchors import FileCoverageDisposition
from lib.formal.receipt_anchor_codec import disposition_to_dict
from lib.formal.state_scan import (
    StateScanAnchorRef,
    StateScanEntry,
    StateScanPackageSummary,
    StateScanReport,
    StateScanTotals,
    compute_span_sha256,
    render_state_scan_markdown,
    serialize_state_scan_json,
)
from testlib.formal_fakes import (
    make_file_disposition,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "测试_🚀_é"


def _parse_and_run(cmd: Any, argv: list[str], ctx: ExecutionContext) -> Any:
    parser = argparse.ArgumentParser(prog=cmd.name)
    cmd.configure_parser(parser)
    return cmd.execute(parser.parse_args(argv), ctx)


def _make_state_repo(
    rel_path: str,
    *,
    v1: str = "def transition(x):\n    return x\n",
    v2: str = "def transition(x):\n    return x + 1\n",
) -> tuple[TempGitRepo, str, str]:
    repo = TempGitRepo()
    repo.init()
    c1 = repo.commit_file(rel_path, v1, "initial state")
    c2 = repo.commit_file(rel_path, v2, "update state")
    return repo, c1, c2


def _make_renamed_repo(old_rel: str, new_rel: str) -> tuple[TempGitRepo, str]:
    repo = TempGitRepo()
    repo.init()
    lines = [f"def helper_{i}(x):\n    return x + {i}\n" for i in range(10)]
    base = "def transition(x):\n    return x\n\n" + "\n".join(lines)
    updated = "def transition(x):\n    return x + 1\n\n" + "\n".join(lines)
    repo.commit_file(old_rel, base, "initial")
    repo.git.run_git(["mv", old_rel, new_rel], cwd=repo.path, check=True)
    repo.write_file(new_rel, updated)
    repo.git.add([new_rel], cwd=repo.path, check=True)
    repo.git.commit("rename and update transition", cwd=repo.path, check=True)
    return repo, repo.head_sha()


def _transition_disposition(rel: str) -> FileCoverageDisposition:
    """Anchors `transition` over the line-2 hunk made by `_make_state_repo`."""
    return make_file_disposition(
        rel,
        stateful_hunks=(make_stateful_hunk(
            rel,
            pre_removed_lines=(2,),
            post_added_lines=(2,),
            old_start=2,
            old_count=1,
            new_start=2,
            new_count=1,
        ),),
        anchors=(make_symbol_anchor(rel, "transition", 1, 2),),
    )


def _sample_state_scan_report(rel: str, src_text: str,
                              commit_sha: str) -> StateScanReport:
    sha = compute_span_sha256(src_text, 1, 2)
    return StateScanReport(
        title="Core FSM State Scan",
        commit_sha=commit_sha,
        packages=(StateScanPackageSummary(
            package_id="core-fsm",
            display_name="Core FSM",
            package_paths=(rel,),
            p0_count=1,
            p1_count=0,
            p2_count=0,
            excluded_count=0,
        ),),
        entries=(StateScanEntry(
            entry_id="S-1",
            package_id="core-fsm",
            severity="P0",
            category="explicit_state_machine",
            state_carrier="Fsm.state",
            disposition="confirmed",
            trigger_event="concurrent reset",
            failure_mode="stale state observed",
            structural_fix="serialize transitions",
            anchors=(StateScanAnchorRef(
                file_path=rel,
                start_line=1,
                end_line=2,
                symbol_name="Fsm",
                expected_span_sha256=sha,
            ),),
        ),),
        declared_totals=StateScanTotals(p0_count=1,
                                        p1_count=0,
                                        p2_count=0,
                                        total_confirmed=1),
    )


class FormalVerifyAnchorsCommandTest(unittest.TestCase):
    """Covers `formal verify-anchors` modes, rename auto-diff, and validation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.real_ctx = ExecutionContext.create_default()

    def test_inline_auto_diff_passes(self) -> None:
        rel = f"src/anchor_{UNICODE_TAG}.py"
        repo, _c1, c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)

        res = _parse_and_run(
            FormalVerifyAnchorsCommand(),
            [
                "--repo",
                str(repo.path),
                "--commit",
                "HEAD",
                "--target-file",
                rel,
                "--old-path",
                rel,
                "--anchor",
                "transition:1:2",
                "--auto-diff",
                "--required-file",
                rel,
            ],
            self.real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertEqual(res.data["commit_ref"], c2)
        self.assertIn("PASS", res.markdown_table)

    def test_inline_scope_qualified_cpp_symbol_passes(self) -> None:
        rel = "src/fsm.cc"
        repo, _c1, _c2 = _make_state_repo(
            rel,
            v1="void Fsm::step() {\n  state_ = 1;\n}\n",
            v2="void Fsm::step() {\n  state_ = 2;\n}\n",
        )
        self.addCleanup(repo.cleanup)

        res = _parse_and_run(
            FormalVerifyAnchorsCommand(),
            [
                "--repo",
                str(repo.path),
                "--target-file",
                rel,
                "--anchor",
                "Fsm::step:1:3",
                "--auto-diff",
            ],
            self.real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertEqual(res.data["checked_files"], [rel])

    def test_detects_missing_symbol_unless_token_check_disabled(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cmd = FormalVerifyAnchorsCommand()

        res_bad = _parse_and_run(
            cmd,
            [
                "--repo",
                str(repo.path),
                "--target-file",
                rel,
                "--anchor",
                "missing_sym:1:2",
                "--auto-diff",
            ],
            self.real_ctx,
        )
        self.assertFalse(res_bad.ok)
        self.assertIn("missing_sym", res_bad.markdown_table)

        res_skip = _parse_and_run(
            cmd,
            [
                "--repo",
                str(repo.path),
                "--target-file",
                rel,
                "--anchor",
                "missing_sym:1:2",
                "--auto-diff",
                "--no-verify-symbol-tokens",
            ],
            self.real_ctx,
        )
        self.assertTrue(res_skip.ok)

    def test_coverage_map_wrapped_and_bare_json(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        disp = _transition_disposition(rel)
        cov_wrapped = self.tmp / "cov_wrapped.json"
        cov_wrapped.write_text(
            json.dumps({"dispositions": {rel: disposition_to_dict(disp)}}),
            encoding="utf-8",
        )
        cov_bare = self.tmp / "cov_bare.json"
        cov_bare.write_text(json.dumps({rel: disposition_to_dict(disp)}),
                            encoding="utf-8")
        cmd = FormalVerifyAnchorsCommand()

        self.assertTrue(
            _parse_and_run(
                cmd, ["--repo", str(repo.path), "--coverage-map", str(cov_wrapped)],
                self.real_ctx).ok)
        self.assertTrue(
            _parse_and_run(
                cmd, ["--repo", str(repo.path), "--coverage-map", str(cov_bare)],
                self.real_ctx).ok)

    def test_disposition_file_diff_and_forbid_degraded_boundary(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cmd = FormalVerifyAnchorsCommand()
        disp = _transition_disposition(rel)
        disp_file = self.tmp / "disp.json"
        disp_file.write_text(json.dumps(disposition_to_dict(disp)),
                             encoding="utf-8")
        diff_file = self.tmp / "a.diff"
        diff_file.write_text(
            f"diff --git a/{rel} b/{rel}\n"
            f"--- a/{rel}\n+++ b/{rel}\n"
            "@@ -2,1 +2,1 @@\n-    return x\n+    return x + 1\n",
            encoding="utf-8",
        )
        self.assertTrue(
            _parse_and_run(
                cmd,
                [
                    "--repo",
                    str(repo.path),
                    "--disposition-file",
                    str(disp_file),
                    "--diff-file",
                    str(diff_file),
                ],
                self.real_ctx,
            ).ok)

        deg_file = self.tmp / "deg.json"
        deg_disp = make_file_disposition(
            rel,
            disposition_kind="degraded_boundary",
            proof_mode="inconclusive_boundary",
            anchors=(),
            boundary_reason="Native syscall boundary covered via runtime test",
        )
        deg_file.write_text(json.dumps(disposition_to_dict(deg_disp)),
                            encoding="utf-8")
        self.assertFalse(
            _parse_and_run(
                cmd,
                [
                    "--repo",
                    str(repo.path),
                    "--disposition-file",
                    str(deg_file),
                    "--forbid-degraded-boundary",
                ],
                self.real_ctx,
            ).ok)

    def test_auto_diff_detects_git_rename_via_old_path(self) -> None:
        old_rel, new_rel = "src/old_anchor.py", "src/new_anchor.py"
        repo, head_sha = _make_renamed_repo(old_rel, new_rel)
        self.addCleanup(repo.cleanup)

        res = _parse_and_run(
            FormalVerifyAnchorsCommand(),
            [
                "--repo",
                str(repo.path),
                "--commit",
                head_sha,
                "--target-file",
                new_rel,
                "--old-path",
                old_rel,
                "--anchor",
                "transition:1:2",
                "--auto-diff",
                "--required-file",
                new_rel,
            ],
            self.real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertEqual(res.data["checked_files"], [new_rel])

    def test_worktree_mode_with_injected_provider(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cmd = FormalVerifyAnchorsCommand(
            provider_factory=lambda r, c, w, b: open_commit_provider(
                r, c, worktree=w, base_ref=b))

        res = _parse_and_run(
            cmd,
            [
                "--repo",
                str(repo.path),
                "--worktree",
                "--target-file",
                rel,
                "--anchor",
                "transition:1:2",
                "--no-enclosing-span",
                "--require-full-line-coverage",
            ],
            self.real_ctx,
        )
        self.assertTrue(res.ok)

    def test_rejects_invalid_required_file_paths(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cmd = FormalVerifyAnchorsCommand()

        for bad_req in ("../escape.py", "/abs/path.py", "", "a\x00b"):
            with self.subTest(required_file=bad_req):
                with self.assertRaises(UsageError):
                    _parse_and_run(
                        cmd,
                        [
                            "--repo",
                            str(repo.path),
                            "--target-file",
                            rel,
                            "--anchor",
                            "transition:1:2",
                            "--auto-diff",
                            "--required-file",
                            bad_req,
                        ],
                        self.real_ctx,
                    )

    def test_required_file_pathspec_magic_treated_literally(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)

        res = _parse_and_run(
            FormalVerifyAnchorsCommand(),
            [
                "--repo",
                str(repo.path),
                "--target-file",
                rel,
                "--anchor",
                "transition:1:2",
                "--auto-diff",
                "--required-file",
                f":(exclude){rel}",
            ],
            self.real_ctx,
        )

        self.assertFalse(res.ok)
        self.assertIn(f"{rel}#0", res.data["covered_hunks"])
        self.assertTrue(
            any(v["file_path"] == f":(exclude){rel}"
                for v in res.data["violations"]))

    def test_rejects_invalid_input_source_combinations(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cmd = FormalVerifyAnchorsCommand()
        bad_cov = self.tmp / "bad_cov.json"
        bad_cov.write_text('{"x": {"bad": true}}', encoding="utf-8")

        for bad_argv in (
            ["--repo", str(repo.path)],
            [
                "--repo",
                str(repo.path),
                "--coverage-map",
                str(bad_cov),
                "--disposition-file",
                str(bad_cov),
            ],
            ["--repo", str(repo.path), "--coverage-map", str(bad_cov)],
            ["--repo", str(repo.path), "--disposition-file", str(bad_cov)],
            ["--repo", str(repo.path), "--target-file", "../escape.py"],
        ):
            with self.subTest(argv=bad_argv):
                with self.assertRaises(UsageError):
                    _parse_and_run(cmd, bad_argv, self.real_ctx)

    def test_rejects_inline_flags_combined_with_file_sources(self) -> None:
        rel = "src/anchor.py"
        repo, _c1, _c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        disp_dict = disposition_to_dict(_transition_disposition(rel))
        cov_file = self.tmp / "cov.json"
        cov_file.write_text(json.dumps({rel: disp_dict}), encoding="utf-8")
        disp_file = self.tmp / "disp.json"
        disp_file.write_text(json.dumps(disp_dict), encoding="utf-8")
        cmd = FormalVerifyAnchorsCommand()
        file_sources = (
            ["--coverage-map", str(cov_file)],
            ["--disposition-file", str(disp_file)],
        )
        inline_flags = (
            ["--target-file", rel],
            ["--old-path", rel],
            ["--anchors-file", str(cov_file)],
            ["--anchor", "missing:1:2"],
        )

        for file_source, inline_flag in itertools.product(
                file_sources, inline_flags):
            argv = ["--repo", str(repo.path), *file_source, *inline_flag]
            with self.subTest(file_source=file_source[0],
                              inline_flag=inline_flag[0]):
                with self.assertRaisesRegex(UsageError,
                                            "only one anchor source"):
                    _parse_and_run(cmd, argv, self.real_ctx)


class FormalCheckStateScanCommandTest(unittest.TestCase):
    """Covers `formal check-state-scan` JSON, Markdown, and flag validation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.real_ctx = ExecutionContext.create_default()

    def _make_fixture(self) -> tuple[TempGitRepo, StateScanReport]:
        rel = f"src/pkg_{UNICODE_TAG}/fsm.py"
        src_text = "class Fsm:\n    state = 0\n"
        repo, _c1, c2 = _make_state_repo(rel,
                                         v1="class Fsm:\n    state = -1\n",
                                         v2=src_text)
        self.addCleanup(repo.cleanup)
        return repo, _sample_state_scan_report(rel, src_text, c2)

    def test_json_report_with_repo_and_commit_passes(self) -> None:
        repo, report = self._make_fixture()
        json_file = self.tmp / f"scan_{UNICODE_TAG}.json"
        json_file.write_text(serialize_state_scan_json(report),
                             encoding="utf-8")

        res = _parse_and_run(
            FormalCheckStateScanCommand(),
            [
                "--report",
                str(json_file),
                "--repo",
                str(repo.path),
                "--commit",
                "HEAD",
                "--min-subsystems",
                "1",
                "--require-anchor-text-source",
            ],
            self.real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertEqual(res.data["detected_format"], "json")
        self.assertIn("PASS", res.markdown_table)

    def test_json_report_falls_back_to_embedded_commit_sha(self) -> None:
        repo, report = self._make_fixture()
        json_file = self.tmp / "scan.json"
        json_file.write_text(serialize_state_scan_json(report),
                             encoding="utf-8")
        cmd = FormalCheckStateScanCommand(
            provider_factory=lambda r, c, w, b: open_commit_provider(
                r, c, worktree=w, base_ref=b))

        res = _parse_and_run(
            cmd,
            [
                "--report",
                str(json_file),
                "--repo",
                str(repo.path),
                "--min-subsystems",
                "1",
            ],
            self.real_ctx,
        )
        self.assertTrue(res.ok, res)

    def test_json_report_without_commit_sha_requires_commit_or_worktree(
        self,) -> None:
        repo, report = self._make_fixture()
        report_without_sha = dataclasses.replace(report, commit_sha="")
        json_file = self.tmp / "scan_no_sha.json"
        json_file.write_text(serialize_state_scan_json(report_without_sha),
                             encoding="utf-8")
        cmd = FormalCheckStateScanCommand()
        base_argv = [
            "--report",
            str(json_file),
            "--repo",
            str(repo.path),
            "--min-subsystems",
            "1",
        ]

        with self.assertRaises(UsageError) as err:
            _parse_and_run(cmd, base_argv, self.real_ctx)
        self.assertIn("--commit", err.exception.remediation)
        self.assertIn("--worktree", err.exception.remediation)

        for snapshot_flags in (["--commit", "HEAD"], ["--worktree"]):
            with self.subTest(snapshot_flags=snapshot_flags):
                res = _parse_and_run(cmd, [*base_argv, *snapshot_flags],
                                     self.real_ctx)
                self.assertTrue(res.ok, res)

    def test_worktree_auto_detects_extensionless_json(self) -> None:
        repo, report = self._make_fixture()
        noext_json = self.tmp / "scan_noext"
        noext_json.write_text(serialize_state_scan_json(report),
                              encoding="utf-8")

        res = _parse_and_run(
            FormalCheckStateScanCommand(),
            [
                "--report",
                str(noext_json),
                "--repo",
                str(repo.path),
                "--worktree",
                "--min-subsystems",
                "1",
            ],
            self.real_ctx,
        )
        self.assertTrue(res.ok, res)

    def test_markdown_report_valid_and_invalid(self) -> None:
        repo, report = self._make_fixture()
        cmd = FormalCheckStateScanCommand()
        md_file = self.tmp / "scan.md"
        md_file.write_text(render_state_scan_markdown(report), encoding="utf-8")

        res_ok = _parse_and_run(
            cmd,
            [
                "--report",
                str(md_file),
                "--repo",
                str(repo.path),
                "--min-subsystems",
                "1",
            ],
            self.real_ctx,
        )
        self.assertTrue(res_ok.ok, res_ok)
        self.assertEqual(res_ok.data["detected_format"], "markdown")

        bad_md = self.tmp / "bad.txt"
        bad_md.write_text("# Not a valid state scan\n", encoding="utf-8")
        res_fail = _parse_and_run(
            cmd, ["--report", str(bad_md), "--format", "markdown"],
            self.real_ctx)
        self.assertFalse(res_fail.ok)
        self.assertIn("ERROR", res_fail.markdown_table)

    def test_rejects_worktree_or_commit_without_repo(self) -> None:
        json_file = self.tmp / "dummy.json"
        json_file.write_text("{}", encoding="utf-8")
        cmd = FormalCheckStateScanCommand()

        with self.assertRaises(UsageError):
            _parse_and_run(cmd, ["--report", str(json_file), "--worktree"],
                           self.real_ctx)
        with self.assertRaises(UsageError):
            _parse_and_run(
                cmd, ["--report", str(json_file), "--commit", "HEAD"],
                self.real_ctx)

    def test_rejects_invalid_subsystem_bounds(self) -> None:
        json_file = self.tmp / "dummy.json"
        json_file.write_text("{}", encoding="utf-8")

        with self.assertRaises(UsageError):
            _parse_and_run(
                FormalCheckStateScanCommand(),
                [
                    "--report",
                    str(json_file),
                    "--min-subsystems",
                    "10",
                    "--max-subsystems",
                    "2",
                ],
                self.real_ctx,
            )


if __name__ == "__main__":
    unittest.main()
