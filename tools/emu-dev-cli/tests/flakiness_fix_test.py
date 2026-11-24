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

"""Unit tests for 'emu-dev-cli flakiness fix'."""

import argparse
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from clients.buganizer_service import BuganizerIssue
from commands import flakiness
from core.actor_policy import ActorKind, ActorPolicy
from core.context import ExecutionContext, FakeServiceFactory
from core.errors import AuthError, ExecutionError
from core.git import FakeGitService, ProdGitService
from core.process import FakeProcessRunner


class FlakinessFixTest(unittest.TestCase):

    def setUp(self):
        self.parser = argparse.ArgumentParser()
        self.parser.add_argument("--json", action="store_true")
        subparsers = self.parser.add_subparsers(dest="subcommand")
        flakiness.register_parser(subparsers)
        self.ctx = ExecutionContext.for_testing()

    def test_handle_flakiness_fix_resolved_from_bug(self):
        self.ctx.fake_buganizer_service.seed_issue(
            BuganizerIssue(
                issue_id="123456789",
                title="[Flaky Test] @goldfish//emulator/libs/async:loop_handoff_test failing on emulator_linux_x64_tsan (20.0% flake rate)",
                component_id=1016880,
                status="ASSIGNED",
            )
        )
        args = self.parser.parse_args(
            [
                "flakiness",
                "fix",
                "--bug",
                "123456789",
                "--iterations",
                "50",
                "--dry-run",
            ]
        )
        cmd = flakiness.FlakinessFixCommand()
        res = cmd.execute(args, self.ctx)
        self.assertTrue(res.ok)
        data = res.data
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["bug_id"], "123456789")
        self.assertEqual(
            data["test_target"],
            "@goldfish//emulator/libs/async:loop_handoff_test",
        )

    def test_handle_flakiness_fix_unresolved_target_error(self):
        self.ctx.fake_buganizer_service.seed_issue(
            BuganizerIssue(
                issue_id="999999",
                title="Some other unrelated bug without bazel target",
                component_id=1016880,
                status="ASSIGNED",
            )
        )
        args = self.parser.parse_args(
            [
                "flakiness",
                "fix",
                "--bug",
                "999999",
                "--dry-run",
            ]
        )
        cmd = flakiness.FlakinessFixCommand()
        with self.assertRaises(ExecutionError) as ctx_err:
            cmd.execute(args, self.ctx)
        self.assertEqual(ctx_err.exception.error_code, "UNRESOLVED_TEST_TARGET")

    def test_handle_flakiness_fix_dry_run_explicit_test(self):
        args = self.parser.parse_args(
            [
                "flakiness",
                "fix",
                "--bug",
                "123456789",
                "--test",
                "//emulator/videobridge:in_process_media_provider_test",
                "--iterations",
                "50",
                "--dry-run",
            ]
        )
        cmd = flakiness.FlakinessFixCommand()
        res = cmd.execute(args, self.ctx)
        self.assertTrue(res.ok)
        data = res.data
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["bug_id"], "123456789")
        self.assertEqual(
            data["test_target"],
            "//emulator/videobridge:in_process_media_provider_test",
        )

    def test_handle_flakiness_fix_success_upload(self):
        self.ctx.fake_buganizer_service.seed_issue(
            BuganizerIssue(
                issue_id="123456789",
                title="[Flaky Test] @goldfish//emulator/libs/async:loop_handoff_test",
                component_id=1016880,
                status="ASSIGNED",
            )
        )
        self.ctx.fake_process_runner.queue_response(
            returncode=0, stdout="PASSED 50/50 iterations"
        )
        args = self.parser.parse_args(
            [
                "flakiness",
                "fix",
                "--bug",
                "b/123456789",
                "--iterations",
                "50",
                "--upload",
            ]
        )
        cmd = flakiness.FlakinessFixCommand()
        res = cmd.execute(args, self.ctx)
        self.assertTrue(res.ok)
        data = res.data
        self.assertTrue(data["test_passed"])
        self.assertEqual(data["bug_id"], "123456789")
        self.assertEqual(
            data["test_target"],
            "@goldfish//emulator/libs/async:loop_handoff_test",
        )
        self.assertTrue(data["upload"])
        self.assertTrue(data["uploaded"])
        # Verify upload delegated through GitService.run_repo_upload with required flags.
        self.assertEqual(len(self.ctx.fake_git_service.repo_upload_calls), 1)
        call = self.ctx.fake_git_service.repo_upload_calls[0]
        self.assertEqual(call.repo_dir, Path("/fake/repo").resolve())
        self.assertEqual(
            call.args,
            (
                "upload",
                ".",
                "--cbr",
                "-y",
                "-o",
                "nokeycheck",
                "-o",
                "notify=OWNER",
                "--no-verify",
            ),
        )
        self.assertIn("--cbr", call.args)
        self.assertNotIn("--label", call.args)
        self.assertIs(call.actor_policy, self.ctx.actor_policy)

    def test_handle_flakiness_fix_failure(self):
        self.ctx.fake_buganizer_service.seed_issue(
            BuganizerIssue(
                issue_id="123456789",
                title="[Flaky Test] @goldfish//emulator/libs/async:loop_handoff_test",
                component_id=1016880,
                status="ASSIGNED",
            )
        )
        self.ctx.fake_process_runner.queue_response(
            returncode=1, stdout="FAILED on iteration 12"
        )
        args = self.parser.parse_args(
            [
                "flakiness",
                "fix",
                "--bug",
                "b/123456789",
                "--iterations",
                "50",
                "--upload",
            ]
        )
        cmd = flakiness.FlakinessFixCommand()
        res = cmd.execute(args, self.ctx)
        self.assertFalse(res.ok)
        data = res.data
        self.assertFalse(data["test_passed"])

    def test_handle_flakiness_fix_upload_failure_does_not_report_false_green(self):
        self.ctx.fake_buganizer_service.seed_issue(
            BuganizerIssue(
                issue_id="123456789",
                title="[Flaky Test] @goldfish//emulator/libs/async:loop_handoff_test",
                component_id=1016880,
                status="ASSIGNED",
            )
        )
        # 1. Bazel stress test passes; 2. git status shows Unicode dirty file;
        # 3. repo upload fails inside GitService.run_repo_upload.
        self.ctx.fake_process_runner.queue_response(
            returncode=0, stdout="PASSED 50/50 iterations"
        )
        self.ctx.fake_process_runner.queue_response(
            returncode=0, stdout=" M emulator/libs/async/测试_🚀_é.cc\n"
        )
        self.ctx.fake_git_service.queue_repo_upload_response(
            returncode=1, stderr="ERROR: no branches ready for upload (测试_🚀_é)"
        )
        args = self.parser.parse_args(
            [
                "flakiness",
                "fix",
                "--bug",
                "b/123456789",
                "--iterations",
                "50",
                "--upload",
            ]
        )
        cmd = flakiness.FlakinessFixCommand()
        res = cmd.execute(args, self.ctx)
        self.assertFalse(res.ok)
        self.assertEqual(res.exit_code, 1)
        self.assertTrue(res.data["test_passed"])
        self.assertTrue(res.data["patch_applied"])
        self.assertFalse(res.data["uploaded"])
        self.assertIn("❌ UPLOAD FAILED", res.data["markdown_table"])
        self.assertIn("测试_🚀_é", res.data["markdown_table"])
        self.assertEqual(len(self.ctx.fake_git_service.repo_upload_calls), 1)

    def test_handle_flakiness_fix_upload_propagates_policy_error(self):
        policy = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)
        git_runner = FakeProcessRunner()
        git_runner.queue_response(returncode=0, stdout="/tmp/subrepo\n")  # top_level
        git_runner.queue_response(returncode=0, stdout="")  # push.negotiate

        def _deny_hook(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            raise AuthError("upload blocked by policy gate")

        prod_git = ProdGitService(
            git_runner, actor_policy=policy, pre_push_hook=_deny_hook
        )
        proc_runner = FakeProcessRunner()
        proc_runner.queue_response(returncode=0, stdout="PASSED 50/50")
        proc_runner.queue_response(returncode=0, stdout=" M file.cc\n")
        factory = FakeServiceFactory(
            process_runner=proc_runner,
            git_service=prod_git,
            actor_policy=policy,
        )
        ctx = ExecutionContext.for_testing(factory=factory)
        ctx.fake_buganizer_service.seed_issue(
            BuganizerIssue(
                issue_id="123456789",
                title="[Flaky Test] @goldfish//emulator/libs/async:loop_handoff_test",
                component_id=1016880,
                status="ASSIGNED",
            )
        )
        args = self.parser.parse_args(
            [
                "flakiness",
                "fix",
                "--bug",
                "b/123456789",
                "--iterations",
                "50",
                "--upload",
            ]
        )
        with self.assertRaisesRegex(AuthError, "upload blocked by policy gate"):
            flakiness.FlakinessFixCommand().execute(args, ctx)

    def test_handle_flakiness_fix_resolves_subrepo_from_superproject_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            super_root = Path(tmpdir).resolve()
            goldfish_dir = super_root / "hardware" / "generic" / "goldfish"
            (goldfish_dir / ".git").mkdir(parents=True)
            fake_git = FakeGitService(inside_work_tree=False)
            fake_git.queue_repo_upload_response(returncode=0, stdout="ok")
            proc_runner = FakeProcessRunner()
            proc_runner.queue_response(returncode=0, stdout="PASSED 50/50")
            proc_runner.queue_response(returncode=0, stdout=" M file.cc\n")
            ctx = ExecutionContext.for_testing(
                factory=FakeServiceFactory(
                    process_runner=proc_runner, git_service=fake_git
                )
            )
            ctx.fake_buganizer_service.seed_issue(
                BuganizerIssue(
                    issue_id="123456789",
                    title="[Flaky Test] @goldfish//emulator/libs/async:loop_handoff_test",
                    component_id=1016880,
                    status="ASSIGNED",
                )
            )
            args = self.parser.parse_args(
                [
                    "flakiness",
                    "fix",
                    "--bug",
                    "b/123456789",
                    "--iterations",
                    "50",
                    "--upload",
                ]
            )
            with patch(
                "lib.git_transaction.Path.cwd", return_value=super_root
            ):
                res = flakiness.FlakinessFixCommand().execute(args, ctx)
            self.assertTrue(res.ok)
            self.assertEqual(len(fake_git.repo_upload_calls), 1)
            self.assertEqual(
                fake_git.repo_upload_calls[0].repo_dir, goldfish_dir
            )


if __name__ == "__main__":
    unittest.main()
