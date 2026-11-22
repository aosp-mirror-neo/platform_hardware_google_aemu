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
"""Unit tests for Gerrit domain services (Queue, VoteSubmit, InlineQA, Diff) and UI handler."""

from datetime import datetime, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from commands.gerrit.handlers.ui_handler import (
    make_gerrit_ui_handler,
    render_static_gerrit_ui_html,
)
from commands.gerrit.services.diff_parser import (
    AEMU_MAP_BASE_URL,
    GerritDiffService,
    build_aemu_map_commit_url,
    build_code_search_file_url,
    classify_commit_type,
    classify_risk_and_load,
    extract_symbol_from_code_line,
    parse_unified_diff_files,
)
from commands.gerrit.services.inline_qa_service import (
    GerritInlineQaService,
    build_code_followup_prompt,
    build_code_question_prompt,
    parse_code_questions_from_transcript_lines,
)
from commands.gerrit.services.queue_service import (
    GerritQueueService,
    enrich_change_for_ui,
    extract_bug_ids_from_change,
    is_agent_or_bot_email,
    is_team_review_agent,
)
from commands.gerrit.services.vote_submit_service import (
    GerritVoteSubmitService,
    OWNER_NOTIFY_HANDLING,
    ReviewBatchConfig,
)
from commands.gerrit.ui_server import GerritUIService
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    ERROR_CODE_POLICY_DENIED,
    HostUidClassification,
    PrincipalResolution,
    StateGateMode,
)
from core.errors import AuthError, FormalGateError
from core.process import ProcessResult, SubprocessRunner
from testlib.gerrit_fakes import make_fake_change

AUTONOMOUS_POLICY = ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT)


class GerritDiffServiceTest(unittest.TestCase):
    """Tests for GerritDiffService and diff parsing helpers."""

    def test_parse_unified_diff_files_with_unicode(self):
        diff_text = (
            "diff --git a/src/测试_🚀_é.cc b/src/测试_🚀_é.cc\n"
            "index 1111111..2222222 100644\n"
            "--- a/src/测试_🚀_é.cc\n"
            "+++ b/src/测试_🚀_é.cc\n"
            "@@ -10,2 +10,3 @@ void run()\n"
            " int x = 1;\n"
            "-int old_val = 2;\n"
            "+int new_val = 3; // 🎃_é\n"
            "+int extra = 4;\n"
        )
        files = parse_unified_diff_files(diff_text)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["file"], "src/测试_🚀_é.cc")
        self.assertEqual(files[0]["additions"], 2)
        self.assertEqual(files[0]["deletions"], 1)
        lines = files[0]["lines"]
        self.assertTrue(any("🎃_é" in r.get("text", "") for r in lines))

    def test_classify_commit_type_and_risk_and_load(self):
        commit_type = classify_commit_type(
            {"subject": "refactor(gerrit): Decompose UI monolith"}
        )
        self.assertEqual(commit_type["id"], "cleanup")

        bugfix_type = classify_commit_type(
            {"subject": "fix: Resolve crash on startup"}
        )
        self.assertEqual(bugfix_type["id"], "bugfix")

        load = classify_risk_and_load(
            {
                "subject": "docs: Update README",
                "insertions": 10,
                "deletions": 2,
                "current_revision": "r1",
                "revisions": {"r1": {"files": {"README.md": {}}}},
            }
        )
        self.assertEqual(load["tier"], "low")

        cs_url = build_code_search_file_url(
            "platform/hardware/google/aemu", "studio-main", "src/foo_test.cc", 42
        )
        self.assertIn("src/foo_test.cc", cs_url)
        self.assertIn("l=42", cs_url)

        map_url = build_aemu_map_commit_url(
            "ag/43351736",
            [
                "/COMMIT_MSG",
                "/MERGE_LIST",
                "emulator/net/async_socket_adapter.cc",
                "/emulator/net/async_socket_adapter.h",
                "emulator/net/async_socket_adapter.cc",
                "src/测试_🚀_é.cc",
            ],
        )
        self.assertEqual(
            map_url,
            f"{AEMU_MAP_BASE_URL}#ag=43351736&files="
            "emulator/net/async_socket_adapter.cc,"
            "emulator/net/async_socket_adapter.h,"
            "src/%E6%B5%8B%E8%AF%95_%F0%9F%9A%80_%C3%A9.cc",
        )
        self.assertEqual(
            build_aemu_map_commit_url(43351736, ["/COMMIT_MSG", "/dev/null"]),
            f"{AEMU_MAP_BASE_URL}#ag=43351736",
        )

    def test_extract_symbol_from_code_line(self):
        self.assertEqual(
            extract_symbol_from_code_line("void HandleRequest(int fd) {"),
            "HandleRequest",
        )
        self.assertEqual(
            extract_symbol_from_code_line("def compute_metrics(items):"),
            "compute_metrics",
        )


class GerritQueueServiceTest(unittest.TestCase):
    """Tests for GerritQueueService and queue classification helpers."""

    def test_agent_detection_and_enrich_change(self):
        self.assertTrue(
            is_agent_or_bot_email("groupagent-android-emulator-heavy@google.com")
        )
        self.assertTrue(
            is_team_review_agent("groupagent-android-emulator-heavy@google.com")
        )
        self.assertFalse(is_agent_or_bot_email("jansene@google.com"))

        now = datetime(2026, 10, 28, 22, 0, 0, tzinfo=timezone.utc)
        change_obj = make_fake_change(43351736)
        enriched = enrich_change_for_ui(change_obj, "jansene@google.com", now_dt=now)
        self.assertTrue(enriched["is_agent_cl"])
        self.assertEqual(enriched["required_cr2_count"], 2)
        self.assertEqual(enriched["human_cr2_count"], 1)
        self.assertTrue(enriched["approved_by_viewer"])
        self.assertEqual(
            enriched["aemu_map_url"],
            "http://go/aemu-map#ag=43351736&files=tools/emu-dev-cli/src/commands/gerrit/ui_server.py",
        )

    def test_extract_bug_ids_from_change(self):
        change = {
            "subject": "fix: Handle b/485291270 in UI",
            "current_revision": "r1",
            "revisions": {
                "r1": {
                    "commit": {
                        "message": "fix: Handle bug\n\nBug: 485291270, b/123456\n"
                    }
                }
            },
        }
        self.assertEqual(extract_bug_ids_from_change(change), ["485291270", "123456"])

    def test_apply_session_approvals_updates_submittable(self):
        with patch.object(
            GerritQueueService, "_detect_auth_email", return_value="jansene@google.com"
        ):
            svc = GerritQueueService(default_viewer="jansene@google.com")
            with svc._session_lock:
                svc._session_approved_cls.add(43351736)
                svc._session_votes[43351736] = {"Code-Review": 2}
            items = [
                {
                    "number": 43351736,
                    "subject": "refactor(cli): Test Unicode 测试_🚀_é",
                    "status": "NEW",
                    "wip": False,
                    "mergeable": True,
                    "unresolved_comment_count": 0,
                    "code_review": 0,
                    "presubmit_ready": 1,
                    "presubmit_status": "PASS",
                    "has_negative_cr": False,
                    "submittable": False,
                }
            ]
            svc._apply_session_approvals(items, "jansene@google.com")
            self.assertTrue(items[0]["approved_by_viewer"])


class GerritVoteSubmitServiceTest(unittest.TestCase):
    """Tests for GerritVoteSubmitService and strict notify='OWNER' enforcement."""

    def test_owner_notify_constant(self):
        self.assertEqual(OWNER_NOTIFY_HANDLING, "OWNER")

    def test_cast_batch_vote_enforces_owner_notify(self):
        with patch.object(
            GerritVoteSubmitService,
            "_detect_auth_email",
            return_value="jansene@google.com",
        ):
            svc = GerritVoteSubmitService(
                default_viewer="jansene@google.com",
                actor_policy=AUTONOMOUS_POLICY,
            )
            with (
                patch("shutil.which", return_value="/usr/bin/gob-curl"),
                patch.object(
                    svc,
                    "_post_single_vote",
                    return_value={"cl": "43351736", "ok": True},
                ) as mock_post,
            ):
                res = svc.cast_batch_vote(
                    [43351736],
                    code_review=1,
                    presubmit_ready=1,
                    message="Verified modular services 测试_🚀_é",
                )
                self.assertEqual(res["status"], "ok")
                mock_post.assert_called_once()
                _, cid, payload_json, cr_hint = mock_post.call_args[0]
                self.assertEqual(cid, "43351736")
                self.assertEqual(cr_hint, 1)
                payload = json.loads(payload_json)
                self.assertEqual(payload["notify"], "OWNER")
                self.assertEqual(payload["labels"]["Code-Review"], 1)
                self.assertEqual(payload["labels"]["Presubmit-Ready"], 1)

    def test_post_inline_comment_enforces_owner_notify_and_unresolved(self):
        with patch.object(
            GerritVoteSubmitService,
            "_detect_auth_email",
            return_value="jansene@google.com",
        ):
            svc = GerritVoteSubmitService(
                default_viewer="jansene@google.com",
                actor_policy=AUTONOMOUS_POLICY,
            )
            with patch.object(
                svc, "_post_review_payload", return_value={"comments": {}}
            ) as mock_post:
                res = svc.post_inline_comment(
                    43351736,
                    file_path="src/测试_🚀_é.py",
                    line=42,
                    message="Please use BaseRefactoringEngine here.",
                )
                self.assertEqual(res["status"], "ok")
                mock_post.assert_called_once()
                cl_id, rev, payload = mock_post.call_args[0]
                self.assertEqual(cl_id, "43351736")
                self.assertEqual(rev, "current")
                self.assertEqual(payload["notify"], "OWNER")
                comments = payload["comments"]["src/测试_🚀_é.py"]
                self.assertEqual(len(comments), 1)
                self.assertTrue(comments[0]["unresolved"])
                self.assertEqual(comments[0]["line"], 42)


class GerritInlineQaServiceTest(unittest.TestCase):
    """Tests for GerritInlineQaService and transcript parsing."""

    def test_prompt_generation_and_transcript_parsing_with_unicode(self):
        prompt = build_code_question_prompt(
            cl_number=43351736,
            file_path="src/测试_🚀_é.py",
            start_line=10,
            end_line=12,
            question="How are services composed in 测试_🚀_é?",
            code_snippet="class GerritUIService:",
        )
        self.assertIn("43351736", prompt)
        self.assertIn("src/测试_🚀_é.py", prompt)
        self.assertIn("How are services composed in 测试_🚀_é?", prompt)

        lines = [
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "step_index": 1,
                    "content": prompt,
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 2,
                    "content": "They are composed via GerritQueueService and GerritDiffService.",
                },
                ensure_ascii=False,
            ),
        ]
        parsed = parse_code_questions_from_transcript_lines(lines, conv_id="conv-123")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["cl"], 43351736)
        self.assertEqual(parsed[0]["file_path"], "src/测试_🚀_é.py")
        self.assertIn("GerritQueueService", parsed[0]["reply"])

        followup = build_code_followup_prompt(
            cl_number=43351736,
            file_path="src/测试_🚀_é.py",
            start_line=10,
            end_line=12,
            question="And what about notify='OWNER'?",
        )
        self.assertIn("And what about notify='OWNER'?", followup)


class GerritUIServiceFacadeAndHandlerTest(unittest.TestCase):
    """Tests for the GerritUIService facade and HTTP handler factory."""

    def test_facade_composes_domain_services(self):
        with patch.object(
            GerritUIService, "_detect_auth_email", return_value="jansene@google.com"
        ):
            facade = GerritUIService(default_viewer="jansene@google.com")
            self.assertIsInstance(facade.queue_service, GerritQueueService)
            self.assertIsInstance(facade.vote_submit_service, GerritVoteSubmitService)
            self.assertIsInstance(facade.inline_qa_service, GerritInlineQaService)
            self.assertIsInstance(facade.diff_service, GerritDiffService)

            handler_cls = make_gerrit_ui_handler(facade)
            self.assertTrue(hasattr(handler_cls, "do_GET"))
            self.assertTrue(hasattr(handler_cls, "do_POST"))

            html = render_static_gerrit_ui_html({"items": [], "total": 0})
            self.assertIn("<!DOCTYPE html>", html)
            self.assertIn("buildAemuMapCommitUrl", html)
            self.assertIn("openAemuMapLink", html)
            self.assertIn("aemu-map-pill", html)

    def test_gerrit_ui_service_pure_composition_and_context_propagation(self):
        from commands.gerrit.services import (
            DiffService,
            GerritWorkspaceContext,
            InlineQaService,
            ReviewQueueService,
            VoteSubmitService,
        )

        self.assertEqual(GerritUIService.__bases__, (object,))
        ctx = GerritWorkspaceContext(
            default_viewer="tester_测试_🚀_é@google.com",
            default_query="status:open",
            auth_email="tester_测试_🚀_é@google.com",
        )
        diff_svc = DiffService(context=ctx)
        queue_svc = ReviewQueueService(context=ctx, diff_service=diff_svc)
        vote_svc = VoteSubmitService(context=ctx, queue_service=queue_svc)
        qa_svc = InlineQaService(
            context=ctx, diff_service=diff_svc, queue_service=queue_svc
        )
        facade = GerritUIService(
            context=ctx,
            diff_service=diff_svc,
            queue_service=queue_svc,
            vote_submit_service=vote_svc,
            inline_qa_service=qa_svc,
        )
        self.assertIs(facade.context, ctx)
        self.assertIs(facade.diff_service, diff_svc)
        self.assertIs(facade.queue_service, queue_svc)
        self.assertIs(facade.vote_submit_service, vote_svc)
        self.assertIs(facade.inline_qa_service, qa_svc)

        facade.default_viewer = "updated_测试@google.com"
        self.assertEqual(ctx.default_viewer, "updated_测试@google.com")
        self.assertEqual(diff_svc.default_viewer, "updated_测试@google.com")
        self.assertEqual(queue_svc.default_viewer, "updated_测试@google.com")
        self.assertEqual(vote_svc.default_viewer, "updated_测试@google.com")
        self.assertEqual(qa_svc.default_viewer, "updated_测试@google.com")

    def test_parse_bug_render_output_and_fetch_bug_details_endpoint(self):
        import tempfile
        from commands.gerrit.handlers.ui_handler import _GerritRouteEndpoints
        from commands.gerrit.services import parse_bug_render_output

        raw_render = (
            "Issue ID: 499640155\n"
            "Reporter: reporter_测试@google.com\n"
            "Assignee: jansene@google.com\n"
            "Verifier: verifier@google.com\n"
            "Component ID: 1016880\n"
            "Status: ASSIGNED\n"
            "Type: BUG\n"
            "Priority: P1\n"
            "Found In: 36.1.0\n"
            "In Prod: true\n"
            "Title: [webrtc] Hovercard overlay for bug IDs 测试_🚀_é\n"
            "\n"
            "\n"
            "Description (reported by reporter_测试@google.com on 2026-04-06 23:44:27 UTC)\n"
            "===============================================================================\n"
            "When hovering over b/499640155 in the Gerrit UI, display a rich card overlay\n"
            "with priority, status, assignee, component, and description preview 测试_🚀_é.\n"
            "\n"
            "\n"
            "Severity: S1\n"
            "CCs: cc1@google.com, cc2@google.com\n"
            "Created Time: 2026-04-06T23:44:27.498Z\n"
            "Modified Time: 2026-04-20T18:10:00.123Z\n"
            "Gerrit changes: https://android-review.googlesource.com/c/platform/hardware/google/aemu/+/43486125\n"
            "Blocked By: 111222333\n"
            "Blocking: 444555666\n"
        )
        parsed = parse_bug_render_output(raw_render, fallback_id="499640155")
        self.assertEqual(parsed["id"], "499640155")
        self.assertEqual(parsed["priority"], "P1")
        self.assertEqual(parsed["severity"], "S1")
        self.assertEqual(parsed["status"], "ASSIGNED")
        self.assertEqual(parsed["type"], "BUG")
        self.assertEqual(parsed["assignee"], "jansene@google.com")
        self.assertEqual(parsed["reporter"], "reporter_测试@google.com")
        self.assertEqual(parsed["verifier"], "verifier@google.com")
        self.assertEqual(parsed["component_id"], "1016880")
        self.assertEqual(
            parsed["component_full_name"],
            "Android > Non-OS Projects > Enterprise > Bedstead",
        )
        self.assertEqual(parsed["cc"], ["cc1@google.com", "cc2@google.com"])
        self.assertEqual(parsed["blocked_by"], ["111222333"])
        self.assertEqual(parsed["blocking"], ["444555666"])
        self.assertIn("43486125", parsed["gerrit_changes"][0])
        self.assertIn("hovering over b/499640155", parsed["description"])
        self.assertIn("测试_🚀_é", parsed["description"])
        self.assertTrue(parsed["details_loaded"])

        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch.object(
                GerritUIService, "_detect_auth_email", return_value="joshuaduong@google.com"
            ):
                facade = GerritUIService(default_viewer="joshuaduong@google.com")
            facade.queue_service._bug_cache_path = Path(tmp_dir) / "bugs.json"
            with patch("subprocess.run") as mock_run, patch("os.path.exists", return_value=True):
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = raw_render
                details = facade.fetch_bug_details("b/499640155")
                self.assertTrue(details["ok"])
                self.assertEqual(details["bug"]["id"], "499640155")
                self.assertEqual(details["bug"]["severity"], "S1")
                self.assertTrue(details["bug"]["details_loaded"])
                cached_details = facade.fetch_bug_details("499640155")
                self.assertTrue(cached_details["cached"])
                self.assertEqual(cached_details["bug"]["title"], details["bug"]["title"])
                self.assertEqual(mock_run.call_count, 1)

            from core.web.router import WebRequest

            recorded = {}

            class _DummyHandler:
                def send_json(self, payload, status=200):
                    recorded["status"] = status
                    recorded["payload"] = payload

            endpoints = _GerritRouteEndpoints(facade)
            dummy = _DummyHandler()
            endpoints.get_bug_details(
                dummy, WebRequest.from_get("/api/gerrit/bug", "id=499640155")
            )
            self.assertEqual(recorded["status"], 200)
            self.assertTrue(recorded["payload"]["ok"])
            self.assertEqual(recorded["payload"]["bug"]["id"], "499640155")
            self.assertEqual(recorded["payload"]["bug"]["severity"], "S1")

            endpoints.get_bug_details(
                dummy, WebRequest.from_get("/api/gerrit/bug", "id=not-a-bug")
            )
            self.assertEqual(recorded["status"], 400)

    def test_vote_submit_service_enforces_actor_policy_across_mutations(self):
        from unittest.mock import MagicMock

        with patch.object(GerritVoteSubmitService, "_detect_auth_email", return_value=""):
            unlocked_human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
            locked_human = ActorPolicy.for_testing(
                actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True
            )
            ambiguous = ActorPolicy.for_testing(actor_kind=ActorKind.AMBIGUOUS)
            failed_role = ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT, can_mutate_remote=False
            )

            # High-risk / autonomous-only remote mutations fail closed for unlocked HUMAN too.
            for policy in (unlocked_human, locked_human, ambiguous, failed_role):
                svc = GerritVoteSubmitService(actor_policy=policy)
                mock_client = MagicMock()
                svc.client = mock_client
                for fn in (
                    lambda: svc.rerun_presubmit_checks(43351736),
                    lambda: svc.cast_batch_vote([43351736], code_review=1),
                    lambda: svc.submit_changes([43351736]),
                    lambda: svc.post_swarm_review(43351736),
                    lambda: svc.send_reviewer_chat_dm(43351736, "jansene", "Hi"),
                    lambda: svc.rebase_change(43351736),
                    lambda: svc.abandon_change(43351736),
                    lambda: svc.restore_change(43351736),
                    lambda: svc.set_work_in_progress(43351736, True),
                    lambda: svc.cherry_pick_change(43351736, "studio-main"),
                    lambda: svc.revert_change(43351736),
                    lambda: svc.create_follow_up_change(43351736, "studio-main", "feat: next"),
                    lambda: svc.save_change_edit(43351736, "a.py", "x"),
                    lambda: svc.save_commit_message(43351736, "feat: x"),
                    lambda: svc.publish_change_edit(43351736),
                    lambda: svc.discard_change_edit(43351736),
                ):
                    with self.assertRaises(AuthError) as cm:
                        fn()
                    self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
                mock_client._request_json.assert_not_called()
                mock_client.save_change_edit_file.assert_not_called()
                mock_client.set_commit_message.assert_not_called()
                mock_client.publish_change_edit.assert_not_called()
                mock_client.discard_change_edit.assert_not_called()

            # Interactive notify=OWNER review mutations fail closed when locked/ambiguous/unverified.
            for policy in (locked_human, ambiguous, failed_role):
                svc = GerritVoteSubmitService(actor_policy=policy)
                mock_client = MagicMock()
                svc.client = mock_client
                for fn in (
                    lambda: svc.modify_reviewer(43351736, "add", "jansene"),
                    lambda: svc.assign_second_human_reviewer(43351736, "jansene"),
                    lambda: svc.modify_reviewers_batch([43351736], "add", "jansene"),
                    lambda: svc.modify_attention_set(43351736, "remove", "jansene"),
                    lambda: svc.modify_star(43351736, starred=True),
                    lambda: svc.post_inline_comment(43351736, "a.py", 1, "Comment"),
                    lambda: svc.reply_inline_comment(43351736, "c1", "a.py", "Done."),
                    lambda: svc.set_topic(43351736, "topic"),
                ):
                    with self.assertRaises(AuthError) as cm:
                        fn()
                    self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
                mock_client._request_json.assert_not_called()

            # Unlocked verified HUMAN can run notify=OWNER interactive review actions.
            human_svc = GerritVoteSubmitService(actor_policy=unlocked_human)
            h_client = MagicMock()
            h_client._request_json.return_value = {}
            human_svc.client = h_client
            with patch.object(human_svc, "fetch_single_enriched_change", return_value=None):
                self.assertEqual(human_svc.modify_reviewer(43351736, "add", "jansene")["status"], "ok")
                self.assertEqual(human_svc.assign_second_human_reviewer(43351736, "jansene")["status"], "ok")
                self.assertEqual(human_svc.modify_attention_set(43351736, "remove", "jansene")["status"], "ok")
                self.assertEqual(human_svc.modify_star(43351736, starred=True)["status"], "ok")
                self.assertEqual(human_svc.post_inline_comment(43351736, "a.py", 1, "Comment")["status"], "ok")
                self.assertEqual(human_svc.reply_inline_comment(43351736, "c1", "a.py", "Done.")["status"], "ok")
                self.assertEqual(human_svc.set_topic(43351736, "topic")["status"], "ok")
            self.assertGreaterEqual(h_client._request_json.call_count, 7)

            enforce_svc = GerritVoteSubmitService(
                actor_policy=ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT,
                    state_gate_mode=StateGateMode.ENFORCE,
                )
            )
            with patch.object(
                enforce_svc, "_resolve_change_patchset_and_project", return_value=(2, "platform/hardware/google/aemu")
            ), patch.object(
                enforce_svc, "cast_batch_vote", return_value={"status": "ok"}
            ):
                rerun_res = enforce_svc.rerun_presubmit_checks(43351736, targets=["linux"])
                self.assertTrue(rerun_res["ok"])
            with patch("shutil.which", return_value="/usr/bin/gob-curl"), patch.object(
                enforce_svc, "_post_single_submit", return_value={"cl": "43351736", "ok": True}
            ):
                self.assertEqual(enforce_svc.submit_changes([43351736])["status"], "ok")
            for fn in (
                lambda: enforce_svc.save_change_edit(43351736, "a.py", "x"),
                lambda: enforce_svc.save_commit_message(43351736, "feat: x"),
                lambda: enforce_svc.publish_change_edit(43351736),
                lambda: enforce_svc.discard_change_edit(43351736),
            ):
                with self.assertRaises(FormalGateError) as cm:
                    fn()
                self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)

            advisory_svc = GerritVoteSubmitService(
                actor_policy=ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT,
                    state_gate_mode=StateGateMode.ADVISORY,
                )
            )
            advisory_client = MagicMock()
            advisory_client.save_change_edit_file.return_value = {"status": "ok"}
            advisory_client.set_commit_message.return_value = {"status": "ok"}
            advisory_client.publish_change_edit.return_value = {"status": "ok"}
            advisory_client.discard_change_edit.return_value = {"status": "ok"}
            advisory_svc.client = advisory_client
            self.assertEqual(advisory_svc.save_change_edit(43351736, "a.py", "x")["status"], "ok")
            self.assertEqual(advisory_svc.save_commit_message(43351736, "feat: x")["status"], "ok")
            self.assertEqual(advisory_svc.publish_change_edit(43351736)["status"], "ok")
            self.assertEqual(advisory_svc.discard_change_edit(43351736)["status"], "ok")

            # Verify _resolve_chat_sender_email delegates to resolve_host_principal
            human_principal = PrincipalResolution(
                uid=1001,
                kernel_username="alice",
                classification=HostUidClassification.VERIFIED_UNPRIVILEGED_HUMAN,
            )
            role_principal = PrincipalResolution(
                uid=2000,
                kernel_username="groupagent-emu",
                classification=HostUidClassification.VERIFIED_ROLE_AGENT,
            )
            with patch("clients.chat_service.resolve_host_principal", return_value=human_principal):
                self.assertEqual(enforce_svc._resolve_chat_sender_email(), "alice@google.com")
            with patch("clients.chat_service.resolve_host_principal", return_value=role_principal):
                self.assertEqual(enforce_svc._resolve_chat_sender_email(), "")

            # Exercise real ProdChatNotificationService (no class mock) up to SubprocessRunner.run
            fake_gchat_out = json.dumps({
                "space_name": "spaces/DM123",
                "message_name": "spaces/DM123/messages/m1",
            })
            with patch(
                "commands.gerrit.services.vote_submit_service._resolve_gchat_cli_bin",
                return_value="/usr/bin/gchat",
            ), patch.object(
                SubprocessRunner,
                "run",
                return_value=ProcessResult(args=("/usr/bin/gchat",), returncode=0, stdout=fake_gchat_out),
            ) as mock_run:
                dm_res = enforce_svc.send_reviewer_chat_dm(43351736, "jansene", "Hi")
                self.assertEqual(dm_res["recipient"], "jansene@google.com")
                self.assertEqual(dm_res["space_name"], "spaces/DM123")
                mock_run.assert_called_once()

    def test_vote_submit_service_init_does_not_mutate_injected_context_or_client(self):
        from commands.gerrit.services.context import GerritWorkspaceContext
        from lib.gerrit_api import GerritClient

        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        unbound_client = GerritClient(host="https://android-review.googlesource.com")
        bound_ctx = GerritWorkspaceContext(
            host="https://android-review.googlesource.com",
            client=unbound_client,
            actor_policy=human_policy,
        )
        svc = GerritVoteSubmitService(
            context=bound_ctx,
            actor_policy=AUTONOMOUS_POLICY,
        )
        # Must not overwrite stricter policy on bound context or mutate client.actor_policy.
        self.assertIs(bound_ctx.actor_policy, human_policy)
        self.assertIsNone(unbound_client.actor_policy)
        self.assertFalse(svc._actor_policy().can_mutate_remote)
        with self.assertRaises(AuthError) as cm:
            svc.abandon_change(43351736)
        self.assertEqual(cm.exception.error_code, ERROR_CODE_POLICY_DENIED)

    def test_gerrit_ui_service_injected_autonomous_context_fails_closed_under_human_policy(
        self,
    ):
        from unittest.mock import MagicMock
        from commands.gerrit.services.context import GerritWorkspaceContext

        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        locked_human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN, remote_mutation_disabled=True
        )
        mock_client = MagicMock()
        mock_client.set_revision_file_reviewed.return_value = True
        autonomous_ctx = GerritWorkspaceContext(
            host="https://android-review.googlesource.com",
            client=mock_client,
            actor_policy=AUTONOMOUS_POLICY,
        )
        ui_svc = GerritUIService(context=autonomous_ctx, actor_policy=human_policy)
        self.assertIs(autonomous_ctx.actor_policy, AUTONOMOUS_POLICY)
        with self.assertRaises(AuthError) as vote_cm:
            ui_svc.abandon_change(43351736)
        self.assertEqual(vote_cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        self.assertTrue(ui_svc.set_file_reviewed(43351736, "a.py", reviewed=True))
        mock_client.set_revision_file_reviewed.assert_called_once()
        mock_client._request_json.assert_not_called()

        # Locked human override fails closed for both file-reviewed toggles and abandon.
        mock_client.reset_mock()
        locked_ui = GerritUIService(context=autonomous_ctx, actor_policy=locked_human)
        with self.assertRaises(AuthError) as diff_cm:
            locked_ui.set_file_reviewed(43351736, "a.py", reviewed=True)
        self.assertEqual(diff_cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        with self.assertRaises(AuthError) as batch_cm:
            locked_ui.set_files_reviewed_batch(43351736, ["a.py"], reviewed=True)
        self.assertEqual(batch_cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        with self.assertRaises(AuthError) as locked_vote_cm:
            locked_ui.abandon_change(43351736)
        self.assertEqual(locked_vote_cm.exception.error_code, ERROR_CODE_POLICY_DENIED)
        mock_client.set_revision_file_reviewed.assert_not_called()
        mock_client._request_json.assert_not_called()

    def test_ui_server_post_returns_403_for_human_actor_policy(self):
        from http.server import ThreadingHTTPServer
        import threading
        import urllib.error
        import urllib.request

        with patch.object(GerritUIService, "_detect_auth_email", return_value=""):
            human_ui = GerritUIService(
                default_viewer="alice@google.com",
                actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN),
            )
        handler_cls = make_gerrit_ui_handler(human_ui, ui_token="tok-123")
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/gerrit/abandon",
                data=json.dumps({"cl": "43351736"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Sidecar-Token": "tok-123"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(http_err.exception.code, 403)
            body = json.loads(http_err.exception.read().decode("utf-8"))
            self.assertEqual(body["error_code"], ERROR_CODE_POLICY_DENIED)
        finally:
            server.shutdown()
            server.server_close()

    def test_ui_server_post_returns_403_for_formal_gate_on_change_edit(self):
        from http.server import ThreadingHTTPServer
        import threading
        import urllib.error
        import urllib.request

        with patch.object(GerritUIService, "_detect_auth_email", return_value=""):
            enforce_ui = GerritUIService(
                default_viewer="alice@google.com",
                actor_policy=ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT,
                    state_gate_mode=StateGateMode.ENFORCE,
                ),
            )
        handler_cls = make_gerrit_ui_handler(enforce_ui, ui_token="tok-123")
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for endpoint, payload in (
                ("/api/gerrit/save-edit", {"cl": "43351736", "file_path": "a.py", "content": "x"}),
                ("/api/gerrit/edit-commit-message", {"cl": "43351736", "message": "new msg"}),
                ("/api/gerrit/publish-edit", {"cl": "43351736"}),
                ("/api/gerrit/discard-edit", {"cl": "43351736"}),
            ):
                with self.subTest(endpoint=endpoint):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{endpoint}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Sidecar-Token": "tok-123"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as http_err:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(http_err.exception.code, 403)
                    body = json.loads(http_err.exception.read().decode("utf-8"))
                    self.assertEqual(body["error_code"], ERROR_CODE_POLICY_DENIED)
                    self.assertIn("ENFORCE", body["error"])
                    self.assertTrue(body["remediation"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
