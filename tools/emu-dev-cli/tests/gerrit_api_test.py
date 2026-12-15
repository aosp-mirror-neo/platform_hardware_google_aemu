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

"""Unit tests for Gerrit REST API client and Git workspace helpers."""

from __future__ import annotations

import base64
from datetime import timedelta
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    ERROR_CODE_POLICY_DENIED,
    ERROR_CODE_PUSH_OPTION_DENIED,
    StateGateMode,
)
from core.errors import AuthError, ExecutionError, FormalGateError, UsageError
from core.git import FakeGitService, ProdGitService
from core.process import FakeProcessRunner, ProcessResult
from lib.gerrit_api import (
    GerritClient,
    GerritCommentMessage,
    GerritCommentThread,
    GerritReplyInput,
    decode_gerrit_patch,
    extract_source_snippet,
    parse_cl_identifier,
    render_comments_markdown,
    resolve_project_repo_path,
    strip_xssi_prefix,
    upload_cl,
)


class GerritApiTest(unittest.TestCase):
    """Tests observable contracts of GerritClient and CL resolution helpers."""

    def test_parse_cl_identifier_from_urls_and_ids(self) -> None:
        self.assertEqual(
            parse_cl_identifier(
                "https://googleplex-android-review.git.corp.google.com/c/platform/hardware/google/aemu/+/42659931?tab=comments"
            ),
            "42659931",
        )
        self.assertEqual(
            parse_cl_identifier(
                "https://googleplex-android-review.git.corp.google.com/c/platform/build/bazel/+/42629139/3"
            ),
            "42629139",
        )
        self.assertEqual(parse_cl_identifier("42659931"), "42659931")
        self.assertEqual(
            parse_cl_identifier("I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1"),
            "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1",
        )

    @mock.patch("subprocess.run")
    def test_parse_cl_identifier_from_head(self, mock_run: mock.MagicMock) -> None:
        mock_run.return_value = mock.MagicMock(
            returncode=0,
            stdout=(
                "feat(emu-dev-cli): add gerrit workflow\n\n"
                "Bug: 123456\n"
                "Test: unit tests\n"
                "Change-Id: I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1\n"
            ),
        )
        cid = parse_cl_identifier("HEAD", cwd=Path("."))
        self.assertEqual(cid, "I4113ef0106ca5bb1c3f8b1dc47b96be003ca0aa1")

    def test_strip_xssi_prefix_handles_gerrit_and_gosso_headers(self) -> None:
        raw_gerrit = ")]}'\n{\"_number\": 42659931}"
        self.assertEqual(strip_xssi_prefix(raw_gerrit), '{"_number": 42659931}')

        raw_gosso = (
            "2026/10/05 05:31:48 Establishing SSO session with googleplex-android-review...\n"
            ")]}'\n"
            '{"_number": 42659931}'
        )
        self.assertEqual(strip_xssi_prefix(raw_gosso), '{"_number": 42659931}')

    def test_get_comment_threads_reconstructs_and_filters_unresolved(self) -> None:
        client = GerritClient(token="fake-token")
        fake_comments = {
            "tools/emu-dev-cli/src/lib/resultstore_api.py": [
                {
                    "id": "root_resolved",
                    "patch_set": 2,
                    "line": 120,
                    "unresolved": True,
                    "updated": "2026-10-03 04:08:17.000000000",
                    "author": {"name": "groupagent-android-review", "email": "bot@google.com"},
                    "tag": "cl_review_agent",
                    "is_ai": True,
                    "message": "[Gerrit Review Agent] First issue",
                },
                {
                    "id": "reply_resolved",
                    "in_reply_to": "root_resolved",
                    "patch_set": 2,
                    "line": 120,
                    "unresolved": False,
                    "updated": "2026-10-05 01:37:49.000000000",
                    "author": {"name": "Erwin Jansen", "email": "jansene@google.com"},
                    "message": "Done",
                },
                {
                    "id": "root_unresolved",
                    "patch_set": 4,
                    "line": 170,
                    "range": {"start_line": 168, "end_line": 170},
                    "unresolved": True,
                    "updated": "2026-10-05 01:50:04.000000000",
                    "author": {"name": "groupagent-android-review", "email": "bot@google.com"},
                    "tag": "cl_review_agent",
                    "is_ai": True,
                    "commit_id": "52c6796fbd9fa882034a0ae9bc30b105d09909a3",
                    "message": "[Gerrit Review Agent] Python 3.8 Type Subscriptability",
                },
            ]
        }

        with mock.patch.object(
            client, "_request_json", side_effect=[fake_comments, {}]
        ):
            unresolved_threads = client.get_comment_threads(
                "42659931", include_resolved=False
            )
            self.assertEqual(len(unresolved_threads), 1)
            t = unresolved_threads[0]
            self.assertEqual(t.root_id, "root_unresolved")
            self.assertEqual(t.leaf_id, "root_unresolved")
            self.assertEqual(t.line, 170)
            self.assertEqual(t.patch_set, 4)
            self.assertTrue(t.unresolved)
            self.assertTrue(t.is_ai)

        with mock.patch.object(
            client, "_request_json", side_effect=[fake_comments, {}]
        ):
            all_threads = client.get_comment_threads(
                "42659931", include_resolved=True
            )
            self.assertEqual(len(all_threads), 2)
            resolved_t = [th for th in all_threads if th.root_id == "root_resolved"][0]
            self.assertFalse(resolved_t.unresolved)
            self.assertEqual(resolved_t.leaf_id, "reply_resolved")
            self.assertEqual(len(resolved_t.messages), 2)

    def test_post_review_replies_batches_by_patchset(self) -> None:
        client = GerritClient(
            token="fake-token",
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT),
        )
        replies = [
            GerritReplyInput(
                comment_id="c_ps2",
                file_path="src/foo.py",
                line=42,
                patch_set=2,
                message="Done in foo.py",
                resolve=True,
            ),
            GerritReplyInput(
                comment_id="c_ps3",
                file_path="src/bar.py",
                line=99,
                patch_set=3,
                message="Fixed bar.py",
                resolve=True,
            ),
        ]

        with mock.patch.object(client, "_request_json", return_value={}) as mock_req:
            client.post_review_replies(
                "42659931",
                replies=replies,
                top_message="Addressed review comments.",
            )
            self.assertEqual(mock_req.call_count, 3)
            calls = mock_req.call_args_list
            self.assertEqual(calls[0][0][0], "/a/changes/42659931/revisions/2/review")
            self.assertEqual(
                calls[0][1]["data"]["comments"]["src/foo.py"][0]["in_reply_to"],
                "c_ps2",
            )
            self.assertFalse(
                calls[0][1]["data"]["comments"]["src/foo.py"][0]["unresolved"]
            )
            self.assertEqual(calls[1][0][0], "/a/changes/42659931/revisions/3/review")
            self.assertEqual(
                calls[2][0][0], "/a/changes/42659931/revisions/current/review"
            )
            self.assertNotIn("labels", calls[2][1]["data"])

    def test_gerrit_client_blocks_code_review_voting_and_submit(self) -> None:
        client = GerritClient(token="fake-token")
        with self.assertRaises(PermissionError):
            client._request_json(
                "/a/changes/42659931/revisions/current/review",
                method="POST",
                data={"labels": {"Code-Review": 2}},
            )
        with self.assertRaises(PermissionError):
            client._request_json(
                "/a/changes/42659931/submit",
                method="POST",
                data={},
            )

    @mock.patch("urllib.request.urlopen")
    def test_gerrit_client_normalizes_corp_host_to_googlesource_for_rest_api(
        self, mock_urlopen: mock.MagicMock
    ) -> None:
        mock_resp = mock.MagicMock()
        mock_resp.read.return_value = b")]}'\n{}"
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        client = GerritClient(
            host="https://googleplex-android-review.git.corp.google.com",
            token="fake-token",
            urlopen=mock_urlopen,
        )
        client._request_json(
            "/a/changes/42713016/revisions/2/review",
            method="POST",
            data={"comments": {}},
        )
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "https://googleplex-android-review.googlesource.com/a/changes/42713016/revisions/2/review",
        )
        self.assertEqual(req.get_method(), "POST")

    @mock.patch("shutil.which", side_effect=lambda cmd: "/usr/bin/gob-curl" if cmd == "gob-curl" else None)
    @mock.patch("subprocess.run")
    @mock.patch("urllib.request.urlopen")
    def test_gerrit_client_falls_back_to_gob_curl_on_http_400_and_skips_repeat_urllib(
        self,
        mock_urlopen: mock.MagicMock,
        mock_run: mock.MagicMock,
        mock_which: mock.MagicMock,
    ) -> None:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://googleplex-android-review.googlesource.com/a/changes/",
            code=400,
            msg="Bad Request",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"Invalid authentication credentials"),
        )
        mock_run.return_value = mock.MagicMock(
            returncode=0,
            stdout=")]}'\n[{\"_number\": 43149874}]",
            stderr="",
        )

        client = GerritClient(token="service-account-token", urlopen=mock_urlopen)
        first = client._request_json("/a/changes/?q=status:open")
        second = client._request_json("/a/changes/43149874/detail")

        self.assertEqual(first, [{"_number": 43149874}])
        self.assertEqual(second, [{"_number": 43149874}])
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(mock_run.call_count, 2)

    @mock.patch("urllib.request.urlopen")
    def test_gerrit_client_raises_on_non_auth_http_error(
        self, mock_urlopen: mock.MagicMock
    ) -> None:
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://googleplex-android-review.googlesource.com/a/changes/99999999/detail",
            code=404,
            msg="Not Found",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"Not found: 99999999"),
        )
        client = GerritClient(token="fake-token", urlopen=mock_urlopen)
        with self.assertRaises(RuntimeError) as ctx:
            client._request_json("/a/changes/99999999/detail")
        self.assertIn("HTTP 404", str(ctx.exception))

    def test_wait_for_review_update_detects_new_comments_and_ai_completion(self) -> None:
        client = GerritClient(token="fake-token")
        fake_thread = GerritCommentThread(
            root_id="new_c1",
            leaf_id="new_c1",
            file_path="src/a.py",
            line=10,
            start_line=10,
            end_line=10,
            patch_set=4,
            commit_id="abc",
            unresolved=True,
            is_ai=True,
            author_name="groupagent-android-review",
            author_email="bot@google.com",
            updated="2026-10-05 02:00:00",
            messages=[
                GerritCommentMessage(
                    comment_id="new_c1",
                    author_name="groupagent-android-review",
                    author_email="bot@google.com",
                    patch_set=4,
                    updated="2026-10-05 02:00:00",
                    message="New issue found",
                    unresolved=True,
                    is_ai=True,
                )
            ],
        )

        detail_initial = {
            "_number": 42659931,
            "current_revision": "rev4",
            "revisions": {"rev4": {"_number": 4}},
            "messages": [],
            "labels": {},
        }
        clock_ticks = iter([0.0, 5.0, 10.0, 15.0])

        with mock.patch.object(
            client,
            "get_change_detail",
            side_effect=[detail_initial, detail_initial],
        ), mock.patch.object(
            client,
            "get_comment_threads",
            side_effect=[[], [fake_thread]],
        ):
            res = client.wait_for_review_update(
                "42659931",
                baseline_patchset=4,
                known_comment_ids=set(),
                timeout=timedelta(seconds=60),
                poll_interval=timedelta(seconds=5),
                sleep_fn=lambda _: None,
                clock_fn=lambda: next(clock_ticks),
            )
            self.assertEqual(res["status"], "new_comments")
            self.assertEqual(len(res["new_threads"]), 1)

    def test_wait_for_review_update_waits_for_ai_when_sticky_cr2_present(self) -> None:
        client = GerritClient(token="fake-token")
        detail_sticky_cr2_no_ai = {
            "_number": 42713016,
            "current_revision": "rev2",
            "revisions": {"rev2": {"_number": 2}},
            "messages": [
                {
                    "_revision_number": 1,
                    "author": {"name": "groupagent-android-emulator"},
                    "message": "PS1 review",
                }
            ],
            "labels": {"Code-Review": {"approved": {"name": "Reviewer"}}},
        }
        detail_sticky_cr2_with_ai = {
            "_number": 42713016,
            "current_revision": "rev2",
            "revisions": {"rev2": {"_number": 2}},
            "messages": [
                {
                    "_revision_number": 2,
                    "author": {"name": "groupagent-android-emulator"},
                    "message": "PS2 review",
                }
            ],
            "labels": {"Code-Review": {"approved": {"name": "Reviewer"}}},
        }
        clock_ticks = iter([0.0, 5.0, 10.0, 15.0])

        with mock.patch.object(
            client,
            "get_change_detail",
            side_effect=[detail_sticky_cr2_no_ai, detail_sticky_cr2_with_ai],
        ) as mock_detail, mock.patch.object(
            client,
            "get_comment_threads",
            side_effect=[[], []],
        ):
            res = client.wait_for_review_update(
                "42713016",
                baseline_patchset=2,
                known_comment_ids=set(),
                timeout=timedelta(seconds=60),
                poll_interval=timedelta(seconds=5),
                wait_for_ai=True,
                wait_for_approval=False,
                sleep_fn=lambda _: None,
                clock_fn=lambda: next(clock_ticks),
            )
            self.assertEqual(mock_detail.call_count, 2)
            self.assertIn(res["status"], ("approved", "ai_review_clean"))

    def test_resolve_project_repo_path_maps_platform_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            aemu_dir = ws / "hardware" / "google" / "aemu"
            aemu_dir.mkdir(parents=True)
            resolved = resolve_project_repo_path(
                "platform/hardware/google/aemu", workspace_root=ws
            )
            self.assertEqual(resolved, aemu_dir.resolve())

    def test_extract_source_snippet_blocks_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            secret_file = root / "secret.txt"
            secret_file.write_text("TOP_SECRET\n", encoding="utf-8")
            valid_file = repo_dir / "main.py"
            valid_file.write_text("print('ok')\n", encoding="utf-8")

            self.assertEqual(
                extract_source_snippet(repo_dir, "../secret.txt", line=1),
                "",
            )
            self.assertIn(
                "print('ok')",
                extract_source_snippet(repo_dir, "main.py", line=1),
            )

    def test_decode_gerrit_patch_handles_xssi_json_base64_and_plain_diff(self) -> None:
        unified_diff = (
            "From ee3efa4a69051f59bf1c9a8a270af2770dee141b Mon Sep 17 00:00:00 2001\n"
            "Subject: [PATCH] Fix UTF-8 diff 测试_🚀_é\n\n"
            "diff --git a/emulator/foo.cc b/emulator/foo.cc\n"
            "index 1111111..2222222 100644\n"
            "--- a/emulator/foo.cc\n"
            "+++ b/emulator/foo.cc\n"
            "@@ -1,2 +1,2 @@\n"
            "-return false;\n"
            "+return true; // 测试_🚀_é\n"
        )
        xssi_json_patch = ")]}'\n" + json.dumps(unified_diff)
        self.assertEqual(decode_gerrit_patch(xssi_json_patch), unified_diff)
        self.assertEqual(decode_gerrit_patch(unified_diff), unified_diff)

        b64_patch = base64.b64encode(unified_diff.encode("utf-8")).decode("ascii")
        self.assertEqual(decode_gerrit_patch(b64_patch), unified_diff)

        client = GerritClient(token="fake-token")
        with mock.patch.object(client, "_request_raw", return_value=xssi_json_patch):
            self.assertEqual(client.get_revision_patch("43137863"), unified_diff)

    def test_upload_cl_retries_with_no_verify_and_scopes_notify_owner(
        self,
    ) -> None:
        fake_git = FakeGitService(repo_root=Path("/tmp/repo"))
        fake_git.queue_repo_upload_response(
            returncode=1,
            stderr="ERROR: You must allow the pre-upload hook or use --no-verify.",
        )
        fake_git.queue_repo_upload_response(
            returncode=0, stdout="Upload succeeded"
        )
        policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        result = upload_cl(
            Path("/tmp/repo"), git_service=fake_git, actor_policy=policy
        )
        self.assertEqual(result["status"], "success")
        self.assertEqual(fake_git.config_values.get("push.negotiate"), "false")
        self.assertEqual(len(fake_git.repo_upload_calls), 2)
        first_call, retry_call = fake_git.repo_upload_calls
        self.assertEqual(
            first_call.args,
            (
                "upload", ".", "--cbr", "-y",
                "-o", "nokeycheck", "-o", "notify=OWNER",
                "--label", "Presubmit-Ready+1",
            ),
        )
        self.assertIs(first_call.actor_policy, policy)
        self.assertIn("notify=OWNER", retry_call.args)
        self.assertIn("--no-verify", retry_call.args)
        self.assertIn("--cbr", retry_call.args)

    def test_upload_cl_branch_current_only_false_no_verify_and_upstream_retry(
        self,
    ) -> None:
        repo_path = Path("/tmp/repo_测试_🚀_é")
        fake_git = FakeGitService(repo_root=repo_path)
        fake_git.queue_repo_upload_response(
            returncode=1,
            stderr="Run git branch --set-upstream-to m/emu-main-next first",
        )
        fake_git.queue_repo_upload_response(
            returncode=0, stdout="Uploaded 测试_🚀_é"
        )
        res = upload_cl(
            repo_path,
            presubmit=False,
            git_service=fake_git,
            branch_current_only=False,
            no_verify=True,
        )
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["repo_path"], str(repo_path))
        self.assertFalse(res["presubmit"])
        self.assertIn("测试_🚀_é", res["output"])
        self.assertEqual(len(fake_git.repo_upload_calls), 2)
        first_args = fake_git.repo_upload_calls[0].args
        self.assertNotIn("--cbr", first_args)
        self.assertNotIn("--label", first_args)
        self.assertIn("--no-verify", first_args)
        self.assertIn(
            ("git", "branch", "--set-upstream-to", "m/emu-main-next"),
            fake_git.recorded_commands,
        )

        fail_git = FakeGitService(repo_root=repo_path)
        fail_git.queue_repo_upload_response(
            returncode=1, stderr="Use --no-verify failed (测试_🚀_é)"
        )
        with self.assertRaisesRegex(RuntimeError, "测试_🚀_é"):
            upload_cl(repo_path, git_service=fail_git, no_verify=True)
        self.assertEqual(len(fail_git.repo_upload_calls), 1)

    def test_upload_cl_enforces_prod_git_service_pre_push_hook(self) -> None:
        runner = FakeProcessRunner()
        runner.queue_response(returncode=0, stdout="")
        policy = ActorPolicy.for_testing(actor_kind=ActorKind.GROUP_AGENT)

        def _deny_hook(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            raise ExecutionError("blocked by formal proof gate")

        git = ProdGitService(runner, actor_policy=policy, pre_push_hook=_deny_hook)
        with self.assertRaisesRegex(ExecutionError, "blocked by formal proof gate"):
            upload_cl(Path("/tmp/repo"), git_service=git, actor_policy=policy)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0].args[:2], ("git", "config"))

        ok_runner = FakeProcessRunner()
        ok_runner.queue_response(returncode=0, stdout="")
        ok_runner.queue_response(returncode=0, stdout="done")
        ok = upload_cl(
            Path("/tmp/repo"),
            process_runner=ok_runner,
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN),
        )
        self.assertEqual(ok["status"], "success")
        self.assertEqual(ok_runner.calls[1].args[0:2], ("repo", "upload"))

        def _deny_auth_hook(inv, pol, *, cwd=None) -> None:
            del inv, pol, cwd
            raise AuthError("restricted actor denied")

        auth_runner = FakeProcessRunner()
        auth_runner.queue_response(returncode=0, stdout="")
        auth_git = ProdGitService(
            auth_runner,
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN),
            pre_push_hook=_deny_auth_hook,
        )
        with self.assertRaisesRegex(AuthError, "restricted actor denied"):
            upload_cl(Path("/tmp/repo"), git_service=auth_git)

    def test_upload_cl_rejects_blank_repo_path(self) -> None:
        fake_git = FakeGitService(repo_root=Path("/tmp/repo"))
        for bad_path in ("", "   ", Path("   ")):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(UsageError):
                    upload_cl(bad_path, git_service=fake_git)
        self.assertEqual(fake_git.repo_upload_calls, [])

    def test_upload_cl_fails_fast_on_timeout_without_retrying(self) -> None:
        repo_path = Path("/tmp/repo_测试_🚀_é")
        zero_timeout_git = FakeGitService(repo_root=repo_path)
        zero_timeout_git.queue_repo_upload_response(
            returncode=0, timed_out=True, stderr="deadline exceeded"
        )
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            upload_cl(repo_path, git_service=zero_timeout_git)
        self.assertEqual(len(zero_timeout_git.repo_upload_calls), 1)

        retry_hint_git = FakeGitService(repo_root=repo_path)
        retry_hint_git.queue_repo_upload_response(
            returncode=124,
            timed_out=True,
            stderr=(
                "Run git branch --set-upstream-to m/main or pass --no-verify"
            ),
        )
        with self.assertRaisesRegex(RuntimeError, "timed out.*124"):
            upload_cl(repo_path, git_service=retry_hint_git)
        self.assertEqual(len(retry_hint_git.repo_upload_calls), 1)

    @mock.patch(
        "shutil.which",
        side_effect=lambda cmd: "/usr/bin/gob-curl" if cmd == "gob-curl" else None,
    )
    def test_gerrit_client_cli_fallback_via_process_runner_handles_timeout_and_error(
        self, _mock_which: mock.MagicMock
    ) -> None:
        runner = FakeProcessRunner()
        runner.queue_response(returncode=124, timed_out=True, stderr="timed out")
        runner.queue_response(returncode=0, stdout=")]}'\n{\"ok\": \"测试_🚀_é\"}")
        client = GerritClient(token=None, runner=runner)
        client._urllib_auth_failed = True
        errors: list[str] = []
        self.assertIsNone(
            client._run_cli_request(["/usr/bin/gob-curl"], "gob-curl", errors)
        )
        self.assertEqual(errors, ["gob-curl TimeoutExpired"])
        self.assertEqual(runner.calls[0].input_text, "")
        resp = client._request_json("/a/changes/43250001")
        self.assertEqual(resp, {"ok": "测试_🚀_é"})
        self.assertEqual(runner.calls[1].input_text, "")

    @mock.patch("shutil.which", side_effect=lambda cmd: "/usr/bin/gob-curl" if cmd == "gob-curl" else None)
    @mock.patch("subprocess.run")
    def test_post_empty_204_response_via_gob_curl_returns_empty_dict(
        self, mock_run: mock.MagicMock, _mock_which: mock.MagicMock
    ) -> None:
        mock_run.return_value = mock.MagicMock(returncode=0, stdout="", stderr="")
        client = GerritClient(token=None)
        client._urllib_auth_failed = True
        resp = client._request_json(
            "/a/changes/43216799/reviewers/rkir%40google.com/delete",
            method="POST",
            data={"notify": "OWNER"},
        )
        self.assertEqual(resp, {})
        self.assertIn("--compressed", mock_run.call_args[0][0])

    @mock.patch("http.client.HTTPSConnection")
    def test_keepalive_pooling_gzip_decompression_and_reconnect_retry(
        self, mock_https_cls: mock.MagicMock
    ) -> None:
        raw_payload = ")]}'\n" + json.dumps({"subject": "测试_🚀_é", "_number": 43250001}, ensure_ascii=False)
        gz_bytes = gzip.compress(raw_payload.encode("utf-8"))

        ok_resp_1 = mock.MagicMock(status=200, reason="OK")
        ok_resp_1.getheader.side_effect = lambda k, default="": "gzip" if k.lower() == "content-encoding" else default
        ok_resp_1.read.return_value = gz_bytes

        ok_resp_2 = mock.MagicMock(status=200, reason="OK")
        ok_resp_2.getheader.return_value = ""
        ok_resp_2.read.return_value = b")]}'\n{\"ok\": true}"

        conn1 = mock.MagicMock()
        conn1.getresponse.side_effect = [
            ok_resp_1,
            http.client.RemoteDisconnected("Remote end closed connection"),
        ]
        conn2 = mock.MagicMock()
        conn2.getresponse.return_value = ok_resp_2
        mock_https_cls.side_effect = [conn1, conn2]

        client = GerritClient(token="fake-token")
        first = client._request_json("/a/changes/43250001")
        self.assertEqual(first["subject"], "测试_🚀_é")
        sent_headers = conn1.request.call_args_list[0][1]["headers"]
        self.assertEqual(sent_headers.get("Accept-Encoding"), "gzip")
        self.assertEqual(sent_headers.get("Connection"), "keep-alive")

        second = client._request_json("/a/changes/43250001")
        self.assertEqual(second, {"ok": True})
        self.assertEqual(mock_https_cls.call_count, 2)
        conn1.close.assert_called_once()

    @mock.patch("shutil.which", side_effect=lambda cmd: "/usr/bin/gob-curl" if cmd == "gob-curl" else None)
    @mock.patch("subprocess.run")
    @mock.patch("lib.gerrit_api.OAuthTokenManager.acquire_token", return_value=None)
    def test_negative_oauth_token_caching_skips_repeat_token_fetch(
        self,
        mock_acquire_token: mock.MagicMock,
        mock_run: mock.MagicMock,
        _mock_which: mock.MagicMock,
    ) -> None:
        mock_run.return_value = mock.MagicMock(returncode=0, stdout=")]}'\n[]", stderr="")
        client = GerritClient(token=None)
        self.assertEqual(client._request_json("/a/changes/?q=status:open"), [])
        self.assertEqual(client._request_json("/a/changes/?q=status:open"), [])
        self.assertTrue(client._urllib_auth_failed)
        self.assertEqual(mock_acquire_token.call_count, 1)

    def test_gerrit_client_actor_policy_enforces_mutations_and_change_edits(self) -> None:
        reply = GerritReplyInput(comment_id="c1", file_path="a.py", line=1, patch_set=1, message="Done.")
        auto_advisory = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT, state_gate_mode=StateGateMode.ADVISORY
        )
        locked_human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True
        )
        unlocked_human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        ambiguous = ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS)
        failed_role = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT, can_mutate_remote=False
        )

        # Interactive review calls succeed for unlocked HUMAN; change edits remain blocked.
        human_client = GerritClient(token="fake-token", actor_policy=unlocked_human)
        with mock.patch.object(human_client, "_request_json", return_value={}) as mock_json, mock.patch.object(
            human_client, "_request_raw", return_value=""
        ) as mock_raw:
            human_client.post_review_replies("42659931", [reply])
            self.assertTrue(human_client.set_revision_file_reviewed("42659931", "a.py", reviewed=True))
            self.assertEqual(mock_json.call_count, 1)
            self.assertEqual(mock_raw.call_count, 1)
            mock_raw.reset_mock()
            for fn in (
                lambda: human_client.save_change_edit_file("42659931", "a.py", "x"),
                lambda: human_client.set_commit_message("42659931", "feat: x"),
                lambda: human_client.publish_change_edit("42659931"),
                lambda: human_client.discard_change_edit("42659931"),
                # Per-call looser override must NOT relax stricter bound HUMAN policy.
                lambda: human_client.save_change_edit_file(
                    "42659931", "a.py", "x", actor_policy=auto_advisory
                ),
                lambda: human_client.set_commit_message(
                    "42659931", "feat: x", actor_policy=auto_advisory
                ),
                lambda: human_client.publish_change_edit("42659931", actor_policy=auto_advisory),
                lambda: human_client.discard_change_edit("42659931", actor_policy=auto_advisory),
            ):
                with self.assertRaises(AuthError) as cm:
                    fn()
                self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
            mock_raw.assert_not_called()

        # Locked HUMAN, AMBIGUOUS, and failed role agent are blocked on ALL 6 methods,
        # even when a looser per-call actor_policy is supplied.
        for denied_policy in (locked_human, ambiguous, failed_role):
            client = GerritClient(token="fake-token", actor_policy=denied_policy)
            with mock.patch.object(client, "_request_json") as mock_json, mock.patch.object(
                client, "_request_raw"
            ) as mock_raw:
                for fn in (
                    lambda: client.post_review_replies("42659931", [reply]),
                    lambda: client.post_review_replies("42659931", [reply], actor_policy=auto_advisory),
                    lambda: client.set_revision_file_reviewed("42659931", "a.py", reviewed=True),
                    lambda: client.set_revision_file_reviewed(
                        "42659931", "a.py", reviewed=True, actor_policy=auto_advisory
                    ),
                    lambda: client.save_change_edit_file("42659931", "a.py", "x"),
                    lambda: client.set_commit_message("42659931", "feat: x"),
                    lambda: client.publish_change_edit("42659931"),
                    lambda: client.discard_change_edit("42659931"),
                ):
                    with self.assertRaises(AuthError) as cm:
                        fn()
                    self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
                mock_json.assert_not_called()
                mock_raw.assert_not_called()

        enforce_client = GerritClient(
            token="fake-token",
            actor_policy=ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT, state_gate_mode=StateGateMode.ENFORCE
            ),
        )
        with mock.patch.object(enforce_client, "_request_json", return_value={}) as mock_json:
            enforce_client.post_review_replies("42659931", [reply])
            enforce_client.post_review_replies("42659931", [reply], actor_policy=unlocked_human)
            self.assertEqual(mock_json.call_count, 2)
            with self.assertRaises(AuthError):
                enforce_client.post_review_replies("42659931", [reply], actor_policy=locked_human)
        for fn in (
            lambda: enforce_client.save_change_edit_file("42659931", "a.py", "x"),
            lambda: enforce_client.save_change_edit_file(
                "42659931", "a.py", "x", actor_policy=auto_advisory
            ),
            lambda: enforce_client.set_commit_message("42659931", "feat: x"),
            lambda: enforce_client.set_commit_message(
                "42659931", "feat: x", actor_policy=auto_advisory
            ),
            lambda: enforce_client.publish_change_edit("42659931"),
            lambda: enforce_client.publish_change_edit("42659931", actor_policy=auto_advisory),
            lambda: enforce_client.discard_change_edit("42659931"),
            lambda: enforce_client.discard_change_edit("42659931", actor_policy=auto_advisory),
        ):
            with self.assertRaises(FormalGateError) as cm:
                fn()
            self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)

        advisory_client = GerritClient(
            token="fake-token",
            actor_policy=ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT, state_gate_mode=StateGateMode.ADVISORY
            ),
        )
        with mock.patch.object(advisory_client, "_request_raw", return_value="{}") as mock_raw:
            self.assertEqual(advisory_client.save_change_edit_file("42659931", "a.py", "x")["status"], "ok")
            self.assertEqual(advisory_client.set_commit_message("42659931", "feat: x")["status"], "ok")
            self.assertEqual(advisory_client.publish_change_edit("42659931")["status"], "ok")
            self.assertEqual(advisory_client.discard_change_edit("42659931")["status"], "ok")
            self.assertEqual(mock_raw.call_count, 4)

    def test_upload_cl_respects_notify_none_and_blocks_disallowed_options(self) -> None:
        for kind in (ActorKind.HUMAN, ActorKind.AMBIGUOUS):
            git = FakeGitService()
            git.queue_repo_upload_response(returncode=0, stdout="Upload succeeded")
            policy = ActorPolicy.for_testing(actor_kind=kind)
            res = upload_cl(
                Path("/tmp/repo"),
                notify="NONE",
                git_service=git,
                actor_policy=policy,
            )
            self.assertEqual(res["notify"], "NONE")
            self.assertEqual(git.config_values.get("push.negotiate"), "false")
            self.assertIn("notify=NONE", git.repo_upload_calls[0].args)

            for kwargs in ({"notify": "ALL"}, {"extra_options": ("submit",)}):
                with self.assertRaises(AuthError) as cm:
                    upload_cl(
                        Path("/tmp/repo"),
                        git_service=git,
                        actor_policy=policy,
                        **kwargs,
                    )
                self.assertEqual(cm.exception.error_code, ERROR_CODE_PUSH_OPTION_DENIED)

        # AUTONOMOUS_AGENT + ENFORCE blocks gate bypass and suppresses --no-verify retries.
        enforce_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        enforce_runner = FakeProcessRunner()
        enforce_runner.queue_response(returncode=0, stdout="")  # git config
        enforce_runner.register_prefix(
            ["repo", "upload"],
            ProcessResult(
                args=("repo",),
                returncode=1,
                stderr="Hook failed; use --no-verify to bypass",
            ),
        )
        with mock.patch.dict("os.environ", {"AEMU_SKIP_REVIEW_SWARM": "1"}):
            with self.assertRaises(ExecutionError):
                upload_cl(
                    Path("/tmp/repo"),
                    process_runner=enforce_runner,
                    actor_policy=enforce_policy,
                )
        with self.assertRaises(RuntimeError):
            upload_cl(
                Path("/tmp/repo"),
                process_runner=enforce_runner,
                actor_policy=enforce_policy,
            )
        self.assertFalse(any("--no-verify" in call.args for call in enforce_runner.calls))

        # ADVISORY allows automatic --no-verify retry when repo upload suggests it.
        advisory_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        advisory_git = FakeGitService()
        advisory_git.queue_repo_upload_response(
            returncode=1,
            stderr="Hook failed; pass --no-verify to upload anyway",
        )
        advisory_git.queue_repo_upload_response(
            returncode=0,
            stdout="Upload succeeded with --no-verify",
        )
        adv_res = upload_cl(
            Path("/tmp/repo"),
            git_service=advisory_git,
            actor_policy=advisory_policy,
        )
        self.assertEqual(adv_res["status"], "success")
        self.assertEqual(len(advisory_git.repo_upload_calls), 2)
        self.assertIn("--no-verify", advisory_git.repo_upload_calls[1].args)

        # Bound ENFORCE on ProdGitService monotonically overrides None or ADVISORY actor_policy
        # before any `.git/config` mutation or `--no-verify` retry.
        for override_pol in (None, advisory_policy):
            bound_runner = FakeProcessRunner()
            bound_git = ProdGitService(
                bound_runner,
                default_cwd=Path("/tmp/repo"),
                actor_policy=enforce_policy,
            )
            with mock.patch.dict("os.environ", {"AEMU_SKIP_REVIEW_SWARM": "1"}):
                with self.assertRaises(ExecutionError):
                    upload_cl(
                        Path("/tmp/repo"),
                        git_service=bound_git,
                        actor_policy=override_pol,
                    )
            self.assertEqual(bound_runner.calls, [])

            bound_retry_runner = FakeProcessRunner()
            bound_retry_runner.queue_response(returncode=0, stdout="")  # git config
            bound_retry_runner.queue_response(
                returncode=1,
                stderr="Hook failed; use --no-verify to bypass",
            )
            bound_retry_git = ProdGitService(
                bound_retry_runner,
                default_cwd=Path("/tmp/repo"),
                actor_policy=enforce_policy,
            )
            with mock.patch.dict("os.environ", {}, clear=False):
                os.environ.pop("AEMU_SKIP_REVIEW_SWARM", None)
                with self.assertRaisesRegex(
                    RuntimeError,
                    r"StateGateMode\.ENFORCE suppressed '--no-verify' retry",
                ):
                    upload_cl(
                        Path("/tmp/repo"),
                        git_service=bound_retry_git,
                        actor_policy=override_pol,
                    )
            self.assertFalse(
                any("--no-verify" in call.args for call in bound_retry_runner.calls)
            )

    def test_render_comments_markdown_local_only_suppresses_stage_only(
            self) -> None:
        thread = GerritCommentThread(
            root_id="c1",
            leaf_id="c1",
            file_path="src/foo.py",
            line=10,
            start_line=10,
            end_line=10,
            patch_set=4,
            commit_id="deadbeef",
            unresolved=True,
            is_ai=False,
            author_name="Reviewer",
            author_email="reviewer@google.com",
            updated="2026-10-05 01:50:04",
            messages=[
                GerritCommentMessage(
                    comment_id="c1",
                    author_name="Reviewer",
                    author_email="reviewer@google.com",
                    patch_set=4,
                    updated="2026-10-05 01:50:04",
                    message="Please extract helper.",
                    unresolved=True,
                    is_ai=False,
                )
            ],
        )
        change = {
            "_number": 42659931,
            "subject": "feat: test",
            "branch": "main"
        }
        default_md = render_comments_markdown(change, [thread],
                                              queue_file="/tmp/q.json")
        self.assertIn("Command to Record Reply", default_md)
        self.assertIn("--stage-only", default_md)

        local_md = render_comments_markdown(change, [thread],
                                            queue_file="/tmp/q.json",
                                            local_only=True)
        self.assertNotIn("Command to Record Reply", local_md)
        self.assertNotIn("--stage-only", local_md)
        self.assertNotIn("emu-dev-cli gerrit reply", local_md)
        self.assertIn("Please extract helper.", local_md)


if __name__ == "__main__":
    unittest.main()
