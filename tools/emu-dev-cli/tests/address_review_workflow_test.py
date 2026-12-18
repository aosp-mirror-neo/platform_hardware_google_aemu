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

"""Unit tests for the `address-review` declarative workflow and its verifiers."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from lib.gerrit_api import GerritCommentMessage, GerritCommentThread
from workflows.address_review import (
    prepare_review_batch,
    verify_fixes,
    verify_upload_and_resolve,
)


def _make_sample_thread(
    comment_id: str = "c1",
    message: str = "Use from __future__ import annotations",
    patch_set: int = 4,
) -> GerritCommentThread:
    return GerritCommentThread(
        root_id=comment_id,
        leaf_id=comment_id,
        file_path="src/foo.py",
        line=10,
        start_line=10,
        end_line=10,
        patch_set=patch_set,
        commit_id="deadbeef",
        unresolved=True,
        is_ai=True,
        author_name="groupagent-android-review",
        author_email="bot@google.com",
        updated="2026-10-05 01:50:04",
        messages=[
            GerritCommentMessage(
                comment_id=comment_id,
                author_name="groupagent-android-review",
                author_email="bot@google.com",
                patch_set=patch_set,
                updated="2026-10-05 01:50:04",
                message=message,
                unresolved=True,
                is_ai=True,
            )
        ],
    )


class AddressReviewWorkflowTest(unittest.TestCase):
    """Tests `prepare_review_batch`, `verify_fixes`, and `verify_upload_and_resolve`."""

    @mock.patch("workflows.address_review.prepare_review_batch.fetch_and_checkout_cl")
    @mock.patch("workflows.address_review.prepare_review_batch.resolve_project_repo_path")
    @mock.patch("workflows.address_review.prepare_review_batch.GerritClient")
    def test_prepare_review_batch_writes_queue_and_dossier(
        self,
        mock_client_cls: mock.MagicMock,
        mock_resolve_repo: mock.MagicMock,
        mock_checkout: mock.MagicMock,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            (repo_dir / "src").mkdir()
            (repo_dir / "src" / "foo.py").write_text(
                "import os\n" * 15, encoding="utf-8"
            )
            mock_resolve_repo.return_value = repo_dir
            mock_checkout.return_value = {
                "status": "success",
                "action": "already_on_change",
                "repo_path": str(repo_dir),
                "head_sha": "deadbeef",
            }

            mock_client = mock_client_cls.return_value
            mock_client.get_change_detail.return_value = {
                "_number": 42659931,
                "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
                "project": "platform/hardware/google/aemu",
                "branch": "main",
                "subject": "feat(emu-dev-cli): support new CI test identifiers",
                "current_revision": "deadbeef",
                "revisions": {"deadbeef": {"_number": 4}},
            }
            mock_client.get_comment_threads.return_value = [_make_sample_thread()]

            q_file = Path(tmp) / "queue.json"
            d_file = Path(tmp) / "dossier.md"
            r_file = Path(tmp) / "primary_repo.txt"

            rc = prepare_review_batch.prepare_batch(
                cl="42659931",
                all_open=False,
                queue_file=q_file,
                dossier_file=d_file,
                repo_out_file=r_file,
                workspace_root=repo_dir,
                checkout=True,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(q_file.is_file())
            self.assertTrue(d_file.is_file())
            self.assertEqual(r_file.read_text(encoding="utf-8").strip(), str(repo_dir))

            q_data = json.loads(q_file.read_text(encoding="utf-8"))
            self.assertEqual(len(q_data["cls"]), 1)
            self.assertEqual(q_data["cls"][0]["cl_number"], 42659931)
            self.assertEqual(len(q_data["cls"][0]["unresolved_threads"]), 1)
            self.assertIn("Use from __future__ import annotations", d_file.read_text(encoding="utf-8"))

    def test_verify_fixes_enforces_staged_replies_and_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "queue.json"
            q_data = {
                "mode": "single",
                "cls": [
                    {
                        "cl_number": 42659931,
                        "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
                        "repo_path": str(tmp),
                        "unresolved_threads": [
                            {
                                "root_id": "c1",
                                "leaf_id": "c1",
                                "file_path": "src/foo.py",
                                "line": 10,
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

            rc_missing = verify_fixes.verify_all_fixes(
                queue_file=q_file,
                test_cmd="true",
            )
            self.assertEqual(rc_missing, 1)

            q_data["cls"][0]["unresolved_threads"][0]["staged_reply"] = (
                "Done: added future annotations."
            )
            q_file.write_text(json.dumps(q_data), encoding="utf-8")

            rc_fail_test = verify_fixes.verify_all_fixes(
                queue_file=q_file,
                test_cmd="false",
            )
            self.assertEqual(rc_fail_test, 1)

            rc_ok = verify_fixes.verify_all_fixes(
                queue_file=q_file,
                test_cmd="true",
            )
            self.assertEqual(rc_ok, 0)

    @mock.patch("workflows.address_review.verify_upload_and_resolve.upload_cl")
    @mock.patch("workflows.address_review.verify_upload_and_resolve.GerritClient")
    def test_verify_upload_and_resolve_loops_on_new_comments_and_completes_when_clean(
        self,
        mock_client_cls: mock.MagicMock,
        mock_upload: mock.MagicMock,
    ) -> None:
        mock_upload.return_value = {
            "status": "success",
            "repo_path": "/tmp/repo",
            "presubmit": True,
            "output": "Uploaded",
        }
        mock_client = mock_client_cls.return_value
        mock_client.post_review_replies.return_value = [{}]
        mock_client.get_change_detail.return_value = {
            "_number": 42659931,
            "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
            "project": "platform/hardware/google/aemu",
            "branch": "main",
            "subject": "feat: test",
            "current_revision": "rev5",
            "revisions": {"rev5": {"_number": 5}},
        }

        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "queue.json"
            d_file = Path(tmp) / "dossier.md"
            q_data = {
                "mode": "single",
                "cls": [
                    {
                        "cl_number": 42659931,
                        "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
                        "project": "platform/hardware/google/aemu",
                        "repo_path": str(tmp),
                        "patch_set": 4,
                        "unresolved_threads": [
                            {
                                "root_id": "c1",
                                "leaf_id": "c1",
                                "file_path": "src/foo.py",
                                "line": 10,
                                "patch_set": 4,
                                "staged_reply": "Done: fixed import.",
                                "resolve": True,
                                "published": False,
                            }
                        ],
                    }
                ],
            }
            q_file.write_text(json.dumps(q_data), encoding="utf-8")

            new_thread = _make_sample_thread(
                comment_id="c2",
                message="Please also add a unit test for the edge case.",
                patch_set=5,
            )
            mock_client.wait_for_review_update.return_value = {
                "status": "new_comments",
                "new_threads": [new_thread],
                "unresolved_threads": [new_thread],
                "detail": mock_client.get_change_detail.return_value,
            }

            auto_policy = ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT,
                state_gate_mode=StateGateMode.ENFORCE,
            )
            rc_loop = verify_upload_and_resolve.upload_resolve_and_poll(
                queue_file=q_file,
                dossier_file=d_file,
                skip_upload=False,
                wait_timeout_sec=30,
                poll_interval_sec=1,
                actor_policy=auto_policy,
            )
            self.assertEqual(rc_loop, 2)
            refreshed_q = json.loads(q_file.read_text(encoding="utf-8"))
            self.assertEqual(
                refreshed_q["cls"][0]["unresolved_threads"][0]["leaf_id"], "c2"
            )
            self.assertIn(
                "Please also add a unit test for the edge case.",
                d_file.read_text(encoding="utf-8"),
            )

            refreshed_q["cls"][0]["unresolved_threads"][0]["staged_reply"] = (
                "Done: added edge case unit test."
            )
            q_file.write_text(json.dumps(refreshed_q), encoding="utf-8")
            mock_client.wait_for_review_update.return_value = {
                "status": "ai_review_clean",
                "new_threads": [],
                "unresolved_threads": [],
                "detail": mock_client.get_change_detail.return_value,
            }

            rc_done = verify_upload_and_resolve.upload_resolve_and_poll(
                queue_file=q_file,
                dossier_file=d_file,
                skip_upload=False,
                wait_timeout_sec=30,
                poll_interval_sec=1,
                actor_policy=auto_policy,
            )
            self.assertEqual(rc_done, 0)

    @mock.patch("workflows.address_review.verify_upload_and_resolve.upload_cl")
    @mock.patch(
        "workflows.address_review.verify_upload_and_resolve.GerritClient")
    def test_verify_upload_and_resolve_respects_can_review_gerrit_policy(
        self,
        mock_client_cls: mock.MagicMock,
        mock_upload: mock.MagicMock,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "queue.json"
            d_file = Path(tmp) / "dossier.md"
            q_file.write_text('{"mode": "single", "cls": []}',
                              encoding="utf-8")
            denied_policies = (
                ActorPolicy.for_testing(
                    actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True),
                ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS),
                ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT,
                    can_mutate_remote=False),
            )
            for policy in denied_policies:
                stderr_buf = io.StringIO()
                with mock.patch("sys.stderr", stderr_buf):
                    rc = verify_upload_and_resolve.upload_resolve_and_poll(
                        queue_file=q_file,
                        dossier_file=d_file,
                        actor_policy=policy,
                    )
                self.assertEqual(rc, 1)
                self.assertIn(
                    "emu-dev-cli workflow address-review-local init",
                    stderr_buf.getvalue(),
                )
            mock_client_cls.assert_not_called()
            mock_upload.assert_not_called()

            # Unlocked verified HUMAN passes the can_review_gerrit gate.
            human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
            rc_ok = verify_upload_and_resolve.upload_resolve_and_poll(
                queue_file=q_file,
                dossier_file=d_file,
                wait_timeout_sec=0,
                actor_policy=human_policy,
            )
            self.assertEqual(rc_ok, 0)
            mock_client_cls.assert_called_once()

    @mock.patch("workflows.address_review.prepare_review_batch.GerritClient")
    def test_prepare_batch_propagates_404_error(
            self, mock_client_cls: mock.MagicMock) -> None:
        mock_client = mock_client_cls.return_value
        mock_client.get_change_detail.side_effect = RuntimeError(
            "HTTP 404 Not Found")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "404 Not Found"):
                prepare_review_batch.prepare_batch(
                    cl="42659931",
                    queue_file=Path(tmp) / "q.json",
                    dossier_file=Path(tmp) / "d.md",
                    workspace_root=tmp,
                )

    @mock.patch(
        "workflows.address_review.prepare_review_batch.fetch_and_checkout_cl")
    @mock.patch(
        "workflows.address_review.prepare_review_batch.resolve_project_repo_path"
    )
    @mock.patch("workflows.address_review.prepare_review_batch.GerritClient")
    def test_prepare_batch_local_only_omits_stage_only_instructions(
        self,
        mock_client_cls: mock.MagicMock,
        mock_resolve_repo: mock.MagicMock,
        _mock_checkout: mock.MagicMock,
    ) -> None:
        mock_client = mock_client_cls.return_value
        mock_client.get_change_detail.return_value = {
            "_number": 42659931,
            "change_id": "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
            "project": "platform/hardware/google/aemu",
            "branch": "main",
            "subject": "feat: test",
            "current_revision": "deadbeef",
            "revisions": {
                "deadbeef": {
                    "_number": 4
                }
            },
        }
        mock_client.get_comment_threads.return_value = [_make_sample_thread()]
        with tempfile.TemporaryDirectory() as tmp:
            mock_resolve_repo.return_value = Path(tmp)
            d_file = Path(tmp) / "dossier.md"
            rc = prepare_review_batch.prepare_batch(
                cl="42659931",
                queue_file=Path(tmp) / "queue.json",
                dossier_file=d_file,
                workspace_root=tmp,
                local_only=True,
            )
            self.assertEqual(rc, 0)
            dossier_text = d_file.read_text(encoding="utf-8")
            self.assertNotIn("--stage-only", dossier_text)
            self.assertNotIn("Command to Record Reply", dossier_text)

    def test_prepare_review_batch_main_parses_local_only_flags(self) -> None:
        for flag_args, expected_local in (
            (["--local-only", "true"], True),
            (["--local-only", "false"], False),
            (["--local-only"], True),
        ):
            with self.subTest(flag_args=flag_args):
                argv = [
                    "prepare_review_batch.py",
                    "--cl",
                    "42659931",
                    "--queue-file",
                    "/tmp/q.json",
                    "--dossier-file",
                    "/tmp/d.md",
                    *flag_args,
                ]
                with (
                        mock.patch("sys.argv", argv),
                        mock.patch(
                            "workflows.address_review.prepare_review_batch.prepare_batch",
                            return_value=0,
                        ) as mock_prep,
                ):
                    rc = prepare_review_batch.main()
                self.assertEqual(rc, 0)
                self.assertEqual(mock_prep.call_args.kwargs["local_only"],
                                 expected_local)

    def test_verify_fixes_main_parses_local_only_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "queue.json"
            q_file.write_text(
                json.dumps({
                    "mode":
                    "single",
                    "cls": [{
                        "cl_number":
                        42659931,
                        "repo_path":
                        str(tmp),
                        "unresolved_threads": [{
                            "root_id": "c1",
                            "leaf_id": "c1",
                            "file_path": "src/foo.py",
                            "line": 10,
                            "staged_reply": "",
                        }],
                    }],
                }),
                encoding="utf-8",
            )
            for flag_args, expected_rc in (
                (["--local-only", "true"], 0),
                (["--local-only", "false"], 1),
                (["--local-only"], 0),
            ):
                with self.subTest(flag_args=flag_args):
                    argv = [
                        "verify_fixes.py",
                        "--queue-file",
                        str(q_file),
                        "--test-cmd",
                        "true",
                        *flag_args,
                    ]
                    with mock.patch("sys.argv", argv):
                        self.assertEqual(verify_fixes.main(), expected_rc)

    def test_verify_fixes_local_only_skips_staged_replies_and_runs_tests(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_file = Path(tmp) / "queue.json"
            q_file.write_text(
                json.dumps({
                    "mode":
                    "single",
                    "cls": [{
                        "cl_number":
                        42659931,
                        "repo_path":
                        str(tmp),
                        "unresolved_threads": [{
                            "root_id": "c1",
                            "leaf_id": "c1",
                            "file_path": "src/foo.py",
                            "line": 10,
                            "staged_reply": "",
                        }],
                    }],
                }),
                encoding="utf-8",
            )
            self.assertEqual(
                verify_fixes.verify_all_fixes(q_file,
                                              test_cmd="true",
                                              local_only=True),
                0,
            )
            self.assertEqual(
                verify_fixes.verify_all_fixes(q_file,
                                              test_cmd="false",
                                              local_only=True),
                1,
            )

    def test_workflow_yaml_spec_structure_and_local_discovery(self) -> None:
        from commands.workflow import list_available_workflows
        from workflows.core import load_yaml

        spec_path = (
            Path(__file__).resolve().parent.parent
            / "workflows"
            / "address_review"
            / "workflow.yaml"
        )
        spec = load_yaml(spec_path)
        self.assertEqual(spec["name"], "address-review")
        self.assertNotIn("local-only",
                         [a["name"] for a in spec.get("args", [])])
        self.assertNotIn("--local-only", json.dumps(spec))
        steps = spec["steps"]
        self.assertEqual(len(steps), 4)
        self.assertEqual(steps[1]["workflow"], "amend-commit")
        self.assertEqual(steps[2]["loop_to_step"], 0)
        self.assertEqual(steps[2]["loop_exit_code"], 2)

        local_spec_path = (Path(__file__).resolve().parent.parent /
                           "workflows" / "address_review_local" /
                           "workflow.yaml")
        local_spec = load_yaml(local_spec_path)
        self.assertEqual(local_spec["name"], "address-review-local")
        local_steps = local_spec["steps"]
        self.assertEqual(len(local_steps), 3)
        self.assertEqual(local_steps[1]["workflow"], "amend-commit")
        self.assertIsNone(local_steps[2]["verifier_cmd"])
        self.assertNotIn("verify_upload_and_resolve", json.dumps(local_spec))
        self.assertIn("address-review-local", list_available_workflows())

    def test_init_workflow_session_expands_all_open_and_local_only_args(
            self) -> None:
        from workflows.core.yaml_runner import init_workflow_session

        workflows_dir = Path(__file__).resolve().parent.parent / "workflows"
        for wf_dir_name, expect_local_only in (
            ("address_review_local", True),
            ("address_review", False),
        ):
            with self.subTest(workflow=wf_dir_name):
                spec_path = workflows_dir / wf_dir_name / "workflow.yaml"
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    captured_cmds: list[list[str]] = []

                    def fake_check_output(cmd: list[str], **_kwargs: object) -> str:
                        captured_cmds.append(list(cmd))
                        return str(tmp_path)

                    with (
                        mock.patch(
                            "workflows.core.yaml_runner.get_workflow_cache_dir",
                            return_value=tmp_path / "cache",
                        ),
                        mock.patch(
                            "workflows.core.yaml_runner.resolve_default_state_base_dir",
                            return_value=tmp_path / "state",
                        ),
                        mock.patch(
                            "workflows.core.yaml_runner.subprocess.check_output",
                            side_effect=fake_check_output,
                        ),
                    ):
                        state_id = init_workflow_session(
                            spec_path,
                            ["--cl", "42659931", "--all-open", "true"],
                        )
                    self.assertTrue(state_id)
                    self.assertEqual(len(captured_cmds), 1)
                    cmd = captured_cmds[0]
                    self.assertNotIn("{all_open}", cmd)
                    idx = cmd.index("--all-open")
                    self.assertEqual(cmd[idx + 1], "true")
                    if expect_local_only:
                        lo_idx = cmd.index("--local-only")
                        self.assertEqual(cmd[lo_idx + 1], "true")
                    else:
                        self.assertNotIn("--local-only", cmd)


if __name__ == "__main__":
    unittest.main()
