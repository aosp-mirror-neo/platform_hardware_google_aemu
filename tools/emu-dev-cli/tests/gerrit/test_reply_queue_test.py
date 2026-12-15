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
"""Unit tests for `commands.gerrit.reply_queue` and `lib.gerrit_policy` exports."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

from commands.gerrit.reply_queue import (
    build_direct_reply,
    publish_replies_from_queue,
    stage_reply_in_queue,
)
from core.actor_policy import ActorKind, ActorPolicy, ERROR_CODE_POLICY_DENIED
from core.errors import AuthError
import lib.gerrit_policy as gerrit_policy
from lib.gerrit_api import GerritClient, GerritCommentThread


def _thread(root_id: str, leaf_id: str, *, line: int = 12) -> GerritCommentThread:
    return GerritCommentThread(
        root_id=root_id,
        leaf_id=leaf_id,
        file_path="src/测试_🚀_é.py",
        line=line,
        start_line=line,
        end_line=line,
        patch_set=3,
        commit_id="abc123",
        unresolved=True,
        is_ai=False,
        author_name="Reviewer",
        author_email="reviewer@google.com",
        updated="2026-11-20 00:00:00",
    )


class ReplyQueueTest(unittest.TestCase):
    """Covers build_direct_reply, stage_reply_in_queue, publish_replies_from_queue."""

    def test_stage_only_remediation_exported_in_gerrit_policy(self) -> None:
        self.assertIn("STAGE_ONLY_POLICY_REMEDIATION", gerrit_policy.__all__)
        self.assertIn("--stage-only", gerrit_policy.STAGE_ONLY_POLICY_REMEDIATION)

    def test_build_direct_reply_matches_root_or_leaf_and_defaults_message(self) -> None:
        client = MagicMock(spec=GerritClient)
        client.get_comment_threads.return_value = [_thread("r1", "l1", line=42)]

        res = build_direct_reply(client, "42659931", "r1", message="", resolve=False)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.comment_id, "l1")
        self.assertEqual(res.file_path, "src/测试_🚀_é.py")
        self.assertEqual(res.line, 42)
        self.assertEqual(res.patch_set, 3)
        self.assertEqual(res.message, "Done.")
        self.assertFalse(res.resolve)

        leaf_res = build_direct_reply(
            client, "42659931", "l1", message="Ack 测试_🚀_é", resolve=True
        )
        self.assertIsNotNone(leaf_res)
        assert leaf_res is not None
        self.assertEqual(leaf_res.comment_id, "l1")
        self.assertEqual(leaf_res.file_path, "src/测试_🚀_é.py")
        self.assertEqual(leaf_res.line, 42)
        self.assertEqual(leaf_res.patch_set, 3)
        self.assertEqual(leaf_res.message, "Ack 测试_🚀_é")
        self.assertTrue(leaf_res.resolve)

        self.assertIsNone(
            build_direct_reply(client, "42659931", "missing", message="x", resolve=True)
        )

    def test_stage_reply_in_queue_updates_only_matching_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "queue.json"
            payload = {
                "cls": [
                    {
                        "cl_number": None,
                        "change_id": None,
                        "unresolved_threads": [
                            {"root_id": "r1", "leaf_id": "l1", "staged_reply": "", "resolve": True}
                        ],
                    },
                    {
                        "cl_number": 42659931,
                        "change_id": "I123",
                        "unresolved_threads": [
                            {"root_id": "r2", "leaf_id": "l2", "staged_reply": "", "resolve": True}
                        ],
                    },
                ]
            }
            q_path.write_text(json.dumps(payload), encoding="utf-8")

            # Must not match missing cl_number/change_id against literal "None".
            self.assertFalse(
                stage_reply_in_queue(q_path, "None", comment_id="r1", message="x", resolve=True)
            )
            # Matching CL with non-matching comment_id must return False and leave file intact.
            before_non_match = q_path.read_text(encoding="utf-8")
            self.assertFalse(
                stage_reply_in_queue(
                    q_path, "42659931", comment_id="missing_id", message="noop", resolve=False
                )
            )
            self.assertEqual(q_path.read_text(encoding="utf-8"), before_non_match)

            # Match by cl_number + root_id.
            self.assertTrue(
                stage_reply_in_queue(
                    q_path, "42659931", comment_id="r2", message="Fixed 测试_🚀_é", resolve=False
                )
            )
            updated = json.loads(q_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["cls"][1]["unresolved_threads"][0]["staged_reply"], "Fixed 测试_🚀_é")
            self.assertFalse(updated["cls"][1]["unresolved_threads"][0]["resolve"])

            # Match by change_id fallback + leaf_id.
            self.assertTrue(
                stage_reply_in_queue(
                    q_path, "I123", comment_id="l2", message="Leaf update", resolve=True
                )
            )
            updated2 = json.loads(q_path.read_text(encoding="utf-8"))
            self.assertEqual(updated2["cls"][1]["unresolved_threads"][0]["staged_reply"], "Leaf update")
            self.assertTrue(updated2["cls"][1]["unresolved_threads"][0]["resolve"])

    def test_publish_skips_missing_cl_and_leaves_skipped_threads_unpublished(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "queue.json"
            payload = {
                "cls": [
                    {
                        # Missing both cl_number and change_id: must be skipped cleanly.
                        "unresolved_threads": [
                            {"root_id": "rx", "leaf_id": "lx", "staged_reply": "Should skip"}
                        ],
                    },
                    {
                        "cl_number": 42659931,
                        "unresolved_threads": [
                            {
                                "root_id": "",
                                "leaf_id": "",
                                "staged_reply": "Empty comment id must stay unpublished",
                                "published": False,
                            },
                            {
                                "root_id": "r_done",
                                "leaf_id": "l_done",
                                "staged_reply": "Already published",
                                "published": True,
                            },
                            {
                                "root_id": "r_ok",
                                "leaf_id": "l_ok",
                                "file_path": "a.py",
                                "line": 10,
                                "patch_set": 2,
                                "staged_reply": "Addressed 测试_🚀_é.",
                                "resolve": True,
                                "published": False,
                            },
                            {
                                # Empty leaf_id falls back to root_id; blank staged_reply defaults to "Done.".
                                "root_id": "r_fallback",
                                "leaf_id": "",
                                "file_path": "b.py",
                                "staged_reply": "   ",
                                "resolve": False,
                                "published": False,
                            },
                        ],
                    },
                    {
                        # Missing cl_number falls back to change_id.
                        "change_id": "Iabc123",
                        "unresolved_threads": [
                            {
                                "root_id": "r_cid",
                                "leaf_id": "l_cid",
                                "file_path": "c.py",
                                "line": 7,
                                "patch_set": 4,
                                "staged_reply": "By change_id",
                                "published": False,
                            }
                        ],
                    },
                ]
            }
            q_path.write_text(json.dumps(payload), encoding="utf-8")

            client = GerritClient(
                token="fake",
                actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT),
            )
            posted: list[tuple[str, list[object], str | None]] = []

            def fake_post(cl_num: str, replies: list[object], top_message: str | None = None):
                posted.append((cl_num, replies, top_message))
                return [{}]

            client.post_review_replies = fake_post  # type: ignore[method-assign]
            count = publish_replies_from_queue(q_path, client, top_message="All fixed.")
            self.assertEqual(count, 3)
            self.assertEqual(len(posted), 2)
            self.assertEqual(posted[0][0], "42659931")
            self.assertEqual(len(posted[0][1]), 2)
            self.assertEqual(posted[0][2], "All fixed.")

            rep0, rep1 = posted[0][1]
            self.assertEqual(rep0.comment_id, "l_ok")
            self.assertEqual(rep0.file_path, "a.py")
            self.assertEqual(rep0.line, 10)
            self.assertEqual(rep0.patch_set, 2)
            self.assertEqual(rep0.message, "Addressed 测试_🚀_é.")
            self.assertTrue(rep0.resolve)

            self.assertEqual(rep1.comment_id, "r_fallback")
            self.assertEqual(rep1.file_path, "b.py")
            self.assertEqual(rep1.line, 0)
            self.assertEqual(rep1.patch_set, 1)
            self.assertEqual(rep1.message, "Done.")
            self.assertFalse(rep1.resolve)

            self.assertEqual(posted[1][0], "Iabc123")
            rep2 = posted[1][1][0]
            self.assertEqual(rep2.comment_id, "l_cid")
            self.assertEqual(rep2.file_path, "c.py")
            self.assertEqual(rep2.line, 7)
            self.assertEqual(rep2.patch_set, 4)
            self.assertEqual(rep2.message, "By change_id")
            self.assertTrue(rep2.resolve)

            saved = json.loads(q_path.read_text(encoding="utf-8"))
            self.assertNotIn("published", saved["cls"][0]["unresolved_threads"][0])
            threads = saved["cls"][1]["unresolved_threads"]
            self.assertFalse(threads[0]["published"])
            self.assertTrue(threads[1]["published"])
            self.assertTrue(threads[2]["published"])
            self.assertTrue(threads[3]["published"])
            self.assertTrue(saved["cls"][2]["unresolved_threads"][0]["published"])

    def test_publish_persists_partial_progress_if_later_cl_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "queue.json"
            payload = {
                "cls": [
                    {
                        "cl_number": 42659931,
                        "unresolved_threads": [
                            {
                                "root_id": "r1",
                                "leaf_id": "l1",
                                "file_path": "a.py",
                                "line": 5,
                                "patch_set": 1,
                                "staged_reply": "First CL ok",
                                "published": False,
                            }
                        ],
                    },
                    {
                        "cl_number": 42659932,
                        "unresolved_threads": [
                            {
                                "root_id": "r2",
                                "leaf_id": "l2",
                                "file_path": "b.py",
                                "line": 9,
                                "patch_set": 2,
                                "staged_reply": "Second CL fails",
                                "published": False,
                            }
                        ],
                    },
                ]
            }
            q_path.write_text(json.dumps(payload), encoding="utf-8")

            client = GerritClient(
                token="fake",
                actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT),
            )

            def flaky_post(cl_num: str, replies: list[object], top_message: str | None = None):
                del replies, top_message
                if cl_num == "42659932":
                    raise RuntimeError("transient network failure")
                return [{}]

            client.post_review_replies = flaky_post  # type: ignore[method-assign]
            with self.assertRaisesRegex(RuntimeError, "transient network failure"):
                publish_replies_from_queue(q_path, client)

            saved = json.loads(q_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["cls"][0]["unresolved_threads"][0]["published"])
            self.assertFalse(saved["cls"][1]["unresolved_threads"][0]["published"])

    def test_publish_empty_or_all_published_returns_zero_without_posting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "queue.json"
            q_path.write_text(json.dumps({"cls": []}), encoding="utf-8")
            client = MagicMock(spec=GerritClient)
            self.assertEqual(publish_replies_from_queue(q_path, client), 0)
            client.post_review_replies.assert_not_called()

    def test_publish_respects_actor_policy_review_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "queue.json"
            initial = json.dumps({
                "cls": [
                    {
                        "cl_number": 42659931,
                        "unresolved_threads": [
                            {"root_id": "r1", "leaf_id": "l1", "staged_reply": "Done.", "published": False}
                        ],
                    }
                ]
            })
            q_path.write_text(initial, encoding="utf-8")
            denied_policies = (
                ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True),
                ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS),
                ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT, can_mutate_remote=False
                ),
            )
            for policy in denied_policies:
                client = GerritClient(token="fake", actor_policy=policy)
                client._request_json = MagicMock(side_effect=AssertionError("must not request"))
                with self.assertRaises(AuthError) as cm:
                    publish_replies_from_queue(q_path, client)
                self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
                client._request_json.assert_not_called()
                self.assertEqual(q_path.read_text(encoding="utf-8"), initial)

            # Unlocked verified HUMAN can publish notify=OWNER queued replies.
            human_client = GerritClient(
                token="fake",
                actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN),
            )
            human_client._request_json = MagicMock(return_value={})
            self.assertEqual(publish_replies_from_queue(q_path, human_client), 1)
            human_client._request_json.assert_called_once()
            saved = json.loads(q_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["cls"][0]["unresolved_threads"][0]["published"])

    def test_publish_whitespace_cl_number_falls_back_to_change_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q_path = Path(tmp) / "queue.json"
            payload = {
                "cls": [
                    {
                        "cl_number": "   ",
                        "change_id": " Iws123 ",
                        "unresolved_threads": [
                            {
                                "root_id": "r_ws",
                                "leaf_id": "l_ws",
                                "file_path": "ws.py",
                                "line": 3,
                                "patch_set": 1,
                                "staged_reply": "Fallback 测试_🚀_é",
                                "published": False,
                            }
                        ],
                    },
                    {
                        "cl_number": "   ",
                        "change_id": "   ",
                        "unresolved_threads": [
                            {
                                "root_id": "r_blank",
                                "leaf_id": "l_blank",
                                "staged_reply": "Must skip",
                                "published": False,
                            }
                        ],
                    },
                ]
            }
            q_path.write_text(json.dumps(payload), encoding="utf-8")
            client = GerritClient(
                token="fake",
                actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT),
            )
            posted: list[tuple[str, list[object]]] = []

            def fake_post(cl_num: str, replies: list[object], top_message: str | None = None):
                del top_message
                posted.append((cl_num, replies))
                return [{}]

            client.post_review_replies = fake_post  # type: ignore[method-assign]
            self.assertEqual(publish_replies_from_queue(q_path, client), 1)
            self.assertEqual(len(posted), 1)
            self.assertEqual(posted[0][0], "Iws123")
            saved = json.loads(q_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["cls"][0]["unresolved_threads"][0]["published"])
            self.assertFalse(saved["cls"][1]["unresolved_threads"][0]["published"])


if __name__ == "__main__":
    unittest.main()
