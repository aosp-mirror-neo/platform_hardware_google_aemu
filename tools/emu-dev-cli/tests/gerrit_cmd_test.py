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

"""Unit tests for the `emu-dev-cli gerrit` command suite."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands import gerrit
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    StateGateMode,
)
from core.context import ExecutionContext
from core.errors import AuthError, ExecutionError
from core.git import FakeGitService
from core.process import ProcessResult
from lib.gerrit_api import GerritCommentMessage, GerritCommentThread

AUTONOMOUS_POLICY = ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="emu-dev-cli")
    parser.add_argument("--json", action="store_true")
    subparsers = parser.add_subparsers(dest="subcommand")
    gerrit.register_parser(subparsers)
    return parser


class GerritCommandTest(unittest.TestCase):
    """Tests CLI subcommands under `emu-dev-cli gerrit`."""

    @mock.patch("commands.gerrit.cmd.GerritClient")
    def test_gerrit_list_renders_table_and_json(
        self, mock_client_cls: mock.MagicMock
    ) -> None:
        mock_client = mock_client_cls.return_value
        mock_client.list_open_changes.return_value = [
            {
                "number": 42659931,
                "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
                "project": "platform/hardware/google/aemu",
                "branch": "main",
                "subject": "feat(emu-dev-cli): support new CI test identifiers",
                "status": "NEW",
                "current_revision": "52c6796fbd9fa882034a0ae9bc30b105d09909a3",
                "patch_set": 4,
                "unresolved_comment_count": 1,
                "code_review": 0,
                "presubmit_verified": 1,
                "updated": "2026-10-05 01:50:04",
                "url": "https://googleplex-android-review.git.corp.google.com/c/platform/hardware/google/aemu/+/42659931",
            }
        ]

        parser = _build_parser()
        args = parser.parse_args(["--json", "gerrit", "list", "--unresolved-only"])
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            args._command_instance.execute(args)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "success")
        self.assertEqual(len(payload["changes"]), 1)
        self.assertEqual(payload["changes"][0]["number"], 42659931)

    @mock.patch("commands.gerrit.cmd.GerritClient")
    def test_gerrit_comments_outputs_dossier(
        self, mock_client_cls: mock.MagicMock
    ) -> None:
        mock_client = mock_client_cls.return_value
        mock_client.get_change_detail.return_value = {
            "_number": 42659931,
            "subject": "feat(emu-dev-cli): support new CI test identifiers",
            "project": "platform/hardware/google/aemu",
            "branch": "main",
            "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
            "current_revision": "52c6796fbd9fa882034a0ae9bc30b105d09909a3",
            "revisions": {
                "52c6796fbd9fa882034a0ae9bc30b105d09909a3": {"_number": 4}
            },
        }
        mock_client.get_comment_threads.return_value = [
            GerritCommentThread(
                root_id="c1",
                leaf_id="c1",
                file_path="src/lib/resultstore_api.py",
                line=170,
                start_line=170,
                end_line=170,
                patch_set=4,
                commit_id="52c6796",
                unresolved=True,
                is_ai=True,
                author_name="groupagent-android-review",
                author_email="bot@google.com",
                updated="2026-10-05 01:50:04",
                messages=[
                    GerritCommentMessage(
                        comment_id="c1",
                        author_name="groupagent-android-review",
                        author_email="bot@google.com",
                        patch_set=4,
                        updated="2026-10-05 01:50:04",
                        message="Use from __future__ import annotations",
                        unresolved=True,
                        is_ai=True,
                    )
                ],
            )
        ]

        parser = _build_parser()
        args = parser.parse_args(["gerrit", "comments", "42659931"])
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            args._command_instance.execute(args)
        output = buf.getvalue()
        self.assertIn("CL 42659931", output)
        self.assertIn("Use from __future__ import annotations", output)

    @mock.patch("commands.gerrit.cmd.GerritClient")
    def test_gerrit_reply_stage_and_publish_from_queue(
        self, mock_client_cls: mock.MagicMock
    ) -> None:
        mock_client = mock_client_cls.return_value
        mock_client.post_review_replies.return_value = [{}]

        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "queue.json"
            q_data = {
                "mode": "single",
                "cls": [
                    {
                        "cl_number": 42659931,
                        "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
                        "unresolved_threads": [
                            {
                                "root_id": "c1",
                                "leaf_id": "c1",
                                "file_path": "src/foo.py",
                                "line": 170,
                                "patch_set": 4,
                                "staged_reply": "",
                                "resolve": True,
                                "published": False,
                            }
                        ],
                    }
                ],
            }
            q_file.write_text(json.dumps(q_data), encoding="utf-8")

            parser = _build_parser()
            stage_args = parser.parse_args(
                [
                    "gerrit",
                    "reply",
                    "42659931",
                    "--comment-id",
                    "c1",
                    "--message",
                    "Done: added future annotations",
                    "--queue-file",
                    str(q_file),
                    "--stage-only",
                ]
            )
            ctx = ExecutionContext.for_testing(actor_policy=AUTONOMOUS_POLICY)
            with mock.patch("sys.stdout", io.StringIO()):
                stage_args._command_instance.execute(stage_args, ctx)

            updated = json.loads(q_file.read_text(encoding="utf-8"))
            self.assertEqual(
                updated["cls"][0]["unresolved_threads"][0]["staged_reply"],
                "Done: added future annotations",
            )
            mock_client.post_review_replies.assert_not_called()

            pub_args = parser.parse_args(
                ["gerrit", "reply", "--from-queue", str(q_file)]
            )
            with mock.patch("sys.stdout", io.StringIO()):
                pub_args._command_instance.execute(pub_args, ctx)

            mock_client.post_review_replies.assert_called_once()
            published_q = json.loads(q_file.read_text(encoding="utf-8"))
            self.assertTrue(
                published_q["cls"][0]["unresolved_threads"][0]["published"]
            )

    @mock.patch("commands.gerrit.cmd.GerritClient")
    def test_gerrit_wait_outputs_outcome(
        self, mock_client_cls: mock.MagicMock
    ) -> None:
        mock_client = mock_client_cls.return_value
        mock_client.get_change_detail.return_value = {
            "_number": 42659931,
            "current_revision": "abcd",
            "revisions": {"abcd": {"_number": 5}},
        }
        mock_client.wait_for_review_update.return_value = {
            "status": "new_comments",
            "new_threads": [],
            "unresolved_threads": [
                GerritCommentThread(
                    root_id="c2",
                    leaf_id="c2",
                    file_path="src/foo.py",
                    line=10,
                    start_line=10,
                    end_line=10,
                    patch_set=5,
                    commit_id="abcd",
                    unresolved=True,
                    is_ai=True,
                    author_name="groupagent-android-review",
                    author_email="bot@google.com",
                    updated="2026-10-05 02:00:00",
                )
            ],
            "detail": {"_number": 42659931},
        }

        parser = _build_parser()
        args = parser.parse_args(
            [
                "--json",
                "gerrit",
                "wait",
                "42659931",
                "--timeout",
                "10",
                "--require-presubmit",
            ]
        )
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            args._command_instance.execute(args)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["event"], "new_comments")
        self.assertEqual(payload["unresolved_count"], 1)
        mock_client.wait_for_review_update.assert_called_once()
        self.assertTrue(
            mock_client.wait_for_review_update.call_args.kwargs.get(
                "require_presubmit"
            )
        )

    @mock.patch("commands.gerrit.cmd.find_sessions_for_cl")
    @mock.patch("commands.gerrit.cmd.resume_workflow_session")
    def test_gerrit_resume_finds_and_resumes_session(
        self,
        mock_resume: mock.MagicMock,
        mock_find: mock.MagicMock,
    ) -> None:
        mock_find.return_value = [
            {
                "state_id": "abc12345",
                "workflow_name": "address-review",
                "conversation_id": "conv-uuid-1234",
                "status": "DONE",
            }
        ]
        mock_resume.return_value = (
            True,
            "Session resumed.",
            {
                "state_id": "abc12345",
                "workflow_name": "address-review",
                "conversation_id": "conv-uuid-1234",
                "wake_status": "agentapi_sent",
            },
        )

        parser = _build_parser()
        args = parser.parse_args(["--json", "gerrit", "resume", "42659931"])
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            args._command_instance.execute(args)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["state_id"], "abc12345")
        self.assertEqual(payload["wake_status"], "agentapi_sent")

    def test_queue_service_uses_role_agent_prefixes(self) -> None:
        from commands.gerrit.services.queue_service import (
            is_agent_or_bot_email,
        )
        from core.actor_policy import ROLE_AGENT_PREFIXES

        for prefix in ROLE_AGENT_PREFIXES:
            self.assertTrue(is_agent_or_bot_email(f"{prefix}sample@google.com"))
        self.assertFalse(is_agent_or_bot_email("alice@google.com", "Alice"))

    def test_main_register_global_flags_parses_enforce_formal_state_gate(
        self,
    ) -> None:
        import argparse
        import importlib.util

        main_path = Path(__file__).absolute().parents[1] / "src" / "__main__.py"
        spec = importlib.util.spec_from_file_location("emu_main_test_mod", main_path)
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        module.register_global_flags(parser)
        default_ns = parser.parse_args([])
        self.assertFalse(default_ns.enforce_formal_state_gate)
        flagged_ns = parser.parse_args(["--enforce-formal-state-gate"])
        self.assertTrue(flagged_ns.enforce_formal_state_gate)

    @mock.patch("commands.gerrit.cmd.GerritClient")
    def test_gerrit_reply_allows_human_and_blocks_locked_or_ambiguous(
        self, mock_client_cls: mock.MagicMock
    ) -> None:
        parser = _build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "queue.json"
            initial_q = json.dumps({
                "mode": "single",
                "cls": [{
                    "cl_number": "42659931",
                    "unresolved_threads": [
                        {"root_id": "c1", "leaf_id": "c1", "staged_reply": "", "published": False}
                    ],
                }],
            })
            q_file.write_text(initial_q, encoding="utf-8")
            denied_policies = (
                ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True),
                ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS),
                ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT, can_mutate_remote=False
                ),
            )
            for denied in denied_policies:
                ctx = ExecutionContext.for_testing(tmp, actor_policy=denied)
                for argv in (
                    ["gerrit", "reply", "42659931", "--message", "Done."],
                    [
                        "gerrit",
                        "reply",
                        "42659931",
                        "--comment-id",
                        "c1",
                        "--message",
                        "Done.",
                        "--queue-file",
                        str(q_file),
                        "--stage-only",
                    ],
                    ["gerrit", "reply", "--from-queue", str(q_file)],
                ):
                    parsed = parser.parse_args(argv)
                    with self.assertRaises(AuthError) as cm:
                        parsed._command_instance.execute(parsed, ctx)
                    self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
            mock_client_cls.assert_not_called()
            self.assertEqual(q_file.read_text(encoding="utf-8"), initial_q)

            # Unlocked verified HUMAN can run interactive gerrit reply (notify=OWNER).
            human_ctx = ExecutionContext.for_testing(
                tmp, actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
            )
            stage_args = parser.parse_args([
                "gerrit", "reply", "42659931", "--comment-id", "c1",
                "--message", "Fixed.", "--queue-file", str(q_file), "--stage-only",
            ])
            with mock.patch("sys.stdout", io.StringIO()):
                stage_res = stage_args._command_instance.execute(stage_args, human_ctx)
            self.assertTrue(stage_res.ok)
            self.assertEqual(
                json.loads(q_file.read_text(encoding="utf-8"))["cls"][0]["unresolved_threads"][0]["staged_reply"],
                "Fixed.",
            )
            post_args = parser.parse_args(["gerrit", "reply", "42659931", "--message", "Done."])
            with mock.patch("sys.stdout", io.StringIO()):
                post_res = post_args._command_instance.execute(post_args, human_ctx)
            self.assertTrue(post_res.ok)
            mock_client_cls.return_value.post_review_replies.assert_called_once()

    def test_gerrit_upload_enforces_push_option_and_gate_policies(self) -> None:
        parser = _build_parser()
        human_git = FakeGitService()
        human_git.queue_repo_upload_response(returncode=0, stdout="Upload succeeded")
        human_ctx = ExecutionContext.for_testing(
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN),
            services={"git_service": human_git},
        )
        ok_args = parser.parse_args(
            ["gerrit", "upload", "--repo", "/tmp/repo", "--notify", "NONE"]
        )
        with mock.patch("sys.stdout", io.StringIO()):
            res = ok_args._command_instance.execute(ok_args, human_ctx)
        self.assertTrue(res.ok)
        self.assertEqual(human_git.config_values.get("push.negotiate"), "false")
        self.assertEqual(len(human_git.repo_upload_calls), 1)
        self.assertIn("notify=NONE", human_git.repo_upload_calls[0].args)

        for bad_argv in (
            ["gerrit", "upload", "--repo", "/tmp/repo", "--notify", "ALL"],
            ["gerrit", "upload", "--repo", "/tmp/repo", "-o", "submit"],
        ):
            bad_args = parser.parse_args(bad_argv)
            with self.assertRaises(AuthError) as cm:
                bad_args._command_instance.execute(bad_args, human_ctx)
            self.assertEqual(cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)

        enforce_git = FakeGitService()
        enforce_git.queue_repo_upload_response(
            returncode=1,
            stderr="Pre-upload hook failed; pass --no-verify to skip",
        )
        enforce_ctx = ExecutionContext.for_testing(
            actor_policy=ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT,
                state_gate_mode=StateGateMode.ENFORCE,
            ),
            services={"git_service": enforce_git},
        )
        bypass_args = parser.parse_args(["gerrit", "upload", "--repo", "/tmp/repo"])
        with mock.patch.dict("os.environ", {"AEMU_SKIP_REVIEW_SWARM": "1"}):
            with self.assertRaises(ExecutionError):
                bypass_args._command_instance.execute(bypass_args, enforce_ctx)

        # Under ENFORCE, repo upload failure suggesting --no-verify must NOT retry with --no-verify.
        with mock.patch("sys.stderr", io.StringIO()):
            fail_res = bypass_args._command_instance.execute(bypass_args, enforce_ctx)
        self.assertFalse(fail_res.ok)
        self.assertEqual(len(enforce_git.repo_upload_calls), 1)
        self.assertNotIn("--no-verify", enforce_git.repo_upload_calls[0].args)

    @mock.patch("commands.gerrit.ui_server.serve_gerrit_ui", return_value=0)
    def test_gerrit_ui_command_forwards_ctx_actor_policy(
        self, mock_serve: mock.MagicMock
    ) -> None:
        parser = _build_parser()
        ui_args = parser.parse_args(["gerrit", "ui", "--no-browser"])
        restricted_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            can_mutate_remote=False,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        ctx = ExecutionContext.for_testing(actor_policy=restricted_policy)
        res = ui_args._command_instance.execute(ui_args, ctx)
        self.assertTrue(res.ok)
        mock_serve.assert_called_once()
        self.assertIs(mock_serve.call_args.kwargs["actor_policy"], restricted_policy)


if __name__ == "__main__":
    unittest.main()

