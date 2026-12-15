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

"""Unit tests for the Android Emulator Custom Agent Harness (`emu-dev-cli harness`)."""

import contextlib
import errno
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Any, Dict, Iterator, Tuple
import unittest
from unittest import mock
import yaml

from commands.harness.code_guardrails import (
    absl_mutex_lock_advisories,
    grpc_utils_advisories,
)
from commands.harness.constants import (
    HookDecision,
    HookEvent,
    MAX_STOP_CONTINUATIONS,
)
from commands.harness.guardrails import (
    dispatch_hook_event,
    evaluate_gerrit_command,
    evaluate_git_commit_command,
)
from commands.harness.ledger import SessionLedgerStore
from commands.harness.mcp_server import handle_mcp_jsonrpc_request
from commands.harness.plugin_installer import (
    PLUGIN_EXECUTABLE_MODE,
    get_harness_plugin_status,
    install_harness_plugin,
    resolve_bundled_plugin_source_dir,
    uninstall_harness_plugin,
)
from commands.harness.presets import list_harness_presets
from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from install.plugin_bundle_stamp import PLUGIN_OWNER_ONLY_EXECUTABLE_MODE


class HarnessGuardrailTest(unittest.TestCase):
    """Tests PreToolUse, PostToolUse, PreInvocation, and Stop hook guardrails."""

    def setUp(self) -> None:
        env_patcher = mock.patch.dict(os.environ, {"EMU_HARNESS_NO_TITLE": "1"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)
        self.ledger_store = SessionLedgerStore(base_dir=self.base_path / "harness")
        self.workflow_state_root = self.base_path / "workflows" / "state"
        self.workflow_state_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_git_commit_guardrail_blocks_non_semantic_inline_message(self) -> None:
        verdict = evaluate_git_commit_command('git commit -m "fix broken build"')
        self.assertIsNotNone(verdict)
        allowed, reason = verdict  # type: ignore[misc]
        self.assertFalse(allowed)
        self.assertIn("Semantic Commit", reason)

    def test_git_commit_guardrail_allows_amend_no_edit(self) -> None:
        verdict = evaluate_git_commit_command("git commit --amend --no-edit")
        self.assertIsNotNone(verdict)
        allowed, _ = verdict  # type: ignore[misc]
        self.assertTrue(allowed)

    def test_git_commit_guardrail_allows_valid_unicode_commit_file(self) -> None:
        msg_file = self.base_path / "commit_msg_测试_🚀.txt"
        msg_file.write_text(
            "feat(harness): Support UTF-8 paths 测试_🚀_é\n\n"
            "Ensure commit message validation handles non-ASCII filenames and\n"
            "descriptions across Linux, macOS, and Windows.\n\n"
            "Bug: 485291270\n"
            "Test: python3 -m unittest tests/harness_test.py\n"
            "Change-Id: I1234567890abcdef1234567890abcdef12345678\n",
            encoding="utf-8",
        )
        verdict = evaluate_git_commit_command(f'git commit -F "{msg_file}"')
        self.assertIsNotNone(verdict)
        allowed, reason = verdict  # type: ignore[misc]
        self.assertTrue(allowed, msg=reason)

    def test_git_commit_guardrail_blocks_invalid_commit_file(self) -> None:
        msg_file = self.base_path / "bad_commit.txt"
        msg_file.write_text(
            "feat: lowercase description without body.\n\n"
            "Bug: 485291270\n"
            "Test: pytest\n",
            encoding="utf-8",
        )
        verdict = evaluate_git_commit_command(f'git commit -F "{msg_file}"')
        self.assertIsNotNone(verdict)
        allowed, reason = verdict  # type: ignore[misc]
        self.assertFalse(allowed)
        self.assertIn("capital letter", reason)
        self.assertIn("explanatory body", reason)

    def test_gerrit_guardrail_blocks_unsafe_commands_and_missing_notify_owner(self) -> None:
        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        locked_human = human_policy.with_overrides(disable_remote_mutation=True)
        ambiguous_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AMBIGUOUS
        )
        auto_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )

        for pol in (locked_human, ambiguous_policy):
            for cmd in (
                "gerrit vote 43134925 Code-Review=1",
                "gerrit reply 43134925",
                "gerrit comments publish 43134925",
                "gerrit comments publish --notify=OWNER 43134925",
                'gob-curl -X POST -d \'{"message":"LGTM","notify":"OWNER"}\' '
                "https://googleplex-android-review.git.corp.google.com/a/changes/123/revisions/current/review",
            ):
                verdict = evaluate_gerrit_command(cmd, actor_policy=pol)
                self.assertIsNotNone(verdict, msg=f"{pol.actor_kind}: {cmd}")
                self.assertFalse(verdict[0], msg=cmd)  # type: ignore[index]

        cases = (
            ("gerrit vote 43134925 Code-Review=1", False),
            ("gerrit comments publish 43134925", False),
            ("gerrit comments publish --notify=OWNER 43134925", True),
            ('gob-curl -X POST -d \'{"message":"LGTM"}\' '
             "https://googleplex-android-review.git.corp.google.com/a/changes/123/revisions/current/review", False),
            ('gob-curl -X POST -d \'{"message":"LGTM","notify":"OWNER"}\' '
             "https://googleplex-android-review.git.corp.google.com/a/changes/123/revisions/current/review", True),
            ("emu-dev-cli gerrit reply 43134925 --comment-id c1 --resolve "
             '--message "Done 测试_🚀_é"', True),
            ('gob-curl -X POST -d \'{"message":"Done 测试_🚀_é","notify":"OWNER"}\' '
             "https://googleplex-android-review.git.corp.google.com/a/changes/123/revisions/1/review", True),
            ("gerrit submit 43134925", False),
        )
        for pol in (human_policy, auto_policy):
            for cmd, expected_allowed in cases:
                with self.subTest(actor=pol.actor_kind, cmd=cmd):
                    verdict = evaluate_gerrit_command(cmd, actor_policy=pol)
                    self.assertIsNotNone(verdict)
                    self.assertEqual(verdict[0], expected_allowed)  # type: ignore[index]

    def test_pre_tool_and_post_tool_update_session_ledger(self) -> None:
        conv_id = "conv-test-123"
        deny_out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": conv_id,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": 'git commit -m "wip"'},
                },
            },
            store=self.ledger_store,
        )
        self.assertEqual(deny_out["decision"], HookDecision.DENY.value)

        dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": conv_id,
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": "emu-dev-cli launch emulator -- -avd Pixel_Fold_API_35"
                    },
                },
            },
            store=self.ledger_store,
        )
        ledger = self.ledger_store.load(conv_id)
        self.assertEqual(ledger["stats"]["guardrails_blocked"], 1)
        self.assertEqual(ledger["stats"]["emulators_launched"], 1)
        self.assertEqual(len(ledger["active_emulators"]), 1)
        self.assertEqual(ledger["active_emulators"][0]["avd"], "Pixel_Fold_API_35")

        dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": conv_id,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "adb -s emulator-5554 emu kill"},
                },
            },
            store=self.ledger_store,
        )
        ledger_after = self.ledger_store.load(conv_id)
        self.assertEqual(len(ledger_after["active_emulators"]), 0)

    def test_pre_invocation_and_stop_hook_workflow_continuation(self) -> None:
        conv_id = "conv-wf-999"
        wf_dir = self.workflow_state_root / "create-commit"
        wf_dir.mkdir(parents=True, exist_ok=True)
        state_file = wf_dir / "STATE-abc12345.yaml"
        state_file.write_text(
            yaml.safe_dump({
                "workflow_name": "create-commit",
                "state_id": "abc12345",
                "status": "RUNNING",
                "current_step": 1,
                "retries": 0,
                "metadata": {"conversation_id": conv_id},
            }),
            encoding="utf-8",
        )

        pre_inv = dispatch_hook_event(
            HookEvent.PRE_INVOCATION.value,
            {"conversationId": conv_id},
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertIn("injectSteps", pre_inv)
        ephemeral = pre_inv["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("create-commit", ephemeral)
        self.assertIn("abc12345", ephemeral)

        for _ in range(MAX_STOP_CONTINUATIONS):
            stop_out = dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": conv_id},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )
            self.assertEqual(stop_out["decision"], HookDecision.CONTINUE.value)

        final_stop = dispatch_hook_event(
            HookEvent.STOP.value,
            {"conversationId": conv_id},
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(final_stop["decision"], HookDecision.STOP.value)

    def test_code_guardrail_blocks_raw_cc_binary_in_goldfish(self) -> None:
        deny_out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-code-1",
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": "/work/goldfish/emulator/foo/BUILD.bazel",
                        "Content": 'cc_binary(\n    name = "foo_tool",\n    srcs = ["main.cc"],\n)\n',
                    },
                },
            },
            store=self.ledger_store,
        )
        self.assertEqual(deny_out["decision"], HookDecision.DENY.value)
        self.assertIn("cc_binary_with_manifest", deny_out["reason"])

        allow_plugin = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-code-1",
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": "/work/goldfish/emulator/foo/BUILD.bazel",
                        "Content": 'cc_binary(\n    name = "libplugin.so",\n    linkshared = True,\n)\n',
                    },
                },
            },
            store=self.ledger_store,
        )
        self.assertEqual(allow_plugin["decision"], HookDecision.ALLOW.value)

    def test_code_guardrail_blocks_raw_fstream_and_statusor_hungarian(self) -> None:
        deny_fstream = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-code-2",
                "toolCall": {
                    "name": "edit_file",
                    "args": {
                        "Path": "/work/goldfish/emulator/net/client.cc",
                        "Replacement": 'std::ifstream in("测试_🚀.ini");\n',
                    },
                },
            },
            store=self.ledger_store,
        )
        self.assertEqual(deny_fstream["decision"], HookDecision.DENY.value)
        self.assertIn("android::base::file", deny_fstream["reason"])

        deny_statusor = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-code-2",
                "toolCall": {
                    "name": "edit_file",
                    "args": {
                        "Path": "/work/goldfish/emulator/net/client.cc",
                        "Replacement": "auto config_or = LoadConfig();\n",
                    },
                },
            },
            store=self.ledger_store,
        )
        self.assertEqual(deny_statusor["decision"], HookDecision.DENY.value)
        self.assertIn("TotW 181", deny_statusor["reason"])

    def _file_edit_hooks(
        self, conv_id: str, tool: str, args: Dict[str, Any], result: str = "Created file."
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Runs the PreToolUse and PostToolUse hooks for one file edit."""
        tool_call = {"name": tool, "args": args}
        pre = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {"conversationId": conv_id, "toolCall": tool_call},
            store=self.ledger_store,
        )
        post = dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {"conversationId": conv_id, "toolCall": tool_call, "result": result, "error": ""},
            store=self.ledger_store,
        )
        return pre, post

    def test_grpc_advisories_allow_the_edit_and_append_guidance(self) -> None:
        conv_id = "conv-grpc-advisory"
        battery_cc = "/work/goldfish/emulator/plugin/grpc/services/v2/battery/测试_🚀_é.cc"
        raw_reactor = (
            "class CustomBatteryStream final\n"
            "    : public ::grpc::ServerWriteReactor<BatteryState> {\n"
            " public:\n"
            "  void OnDone() override { delete this; }\n"
            "};\n"
        )
        status_switch = (
            "switch (status.code()) {\n"
            "  case absl::StatusCode::kInvalidArgument:\n"
            "    return grpc::Status(grpc::StatusCode::INVALID_ARGUMENT, \"bad\");\n"
            "  default:\n"
            "    return grpc::Status::OK;\n"
            "}\n"
        )

        pre, post = self._file_edit_hooks(
            conv_id, "write_file", {"Path": battery_cc, "Content": raw_reactor}
        )
        self.assertEqual(pre, {"decision": HookDecision.ALLOW.value})
        advisory = post["overwriteResult"]
        self.assertTrue(advisory.startswith("Created file.\n\n[AEMU Harness Code Advisory]"))
        self.assertIn("Non-blocking: the edit was applied", advisory)
        self.assertIn("'CustomBatteryStream' subclasses raw 'grpc::ServerWriteReactor'", advisory)
        self.assertIn("StateStreamWriter", advisory)
        self.assertIn("emulator/plugin/grpc/AGENTS.md", advisory)
        self.assertNotIn("Blocked by", advisory)

        pre, post = self._file_edit_hooks(
            conv_id,
            "edit_file",
            {
                "Path": battery_cc,
                "Replacement": raw_reactor
                + raw_reactor.replace("CustomBatteryStream", "Other")
                + status_switch
                + "return ToGrpcStatus(status);\n",
            },
            result="Made 1 replacement.",
        )
        self.assertEqual(pre["decision"], HookDecision.ALLOW.value)
        advisory = post["overwriteResult"]
        self.assertEqual(advisory.count("[AEMU Harness Code Advisory]"), 1)
        self.assertEqual(advisory.count("\n  * "), 2)
        self.assertIn("'grpc::ServerWriteReactor' (+1 more)", advisory)
        self.assertIn("'switch (status.code())' (+1 more)", advisory)
        self.assertIn("AbslStatusToGrpcStatus", advisory)
        self.assertIn("absl_status_translate.h", advisory)

        ledger = self.ledger_store.load(conv_id)
        self.assertEqual(ledger["stats"]["code_advisories"], 2)
        self.assertEqual(ledger["stats"]["guardrails_blocked"], 0)

        valid_header = (
            "template <typename Reactor = ::grpc::ServerWriteReactor<SystemState>>\n"
            "using SystemStateWriter = ::android::emulation::control::StateStreamWriter<\n"
            "    SystemState, int, StateChangeEventSource, 128, true, Reactor>;\n"
            "class SystemServiceImpl final {\n"
            " public:\n"
            "  ::grpc::ServerWriteReactor<SystemState>* StreamSystemState(\n"
            "      ::grpc::CallbackServerContext* context,\n"
            "      const ::google::protobuf::Empty* request);\n"
            "};\n"
            "return AbslStatusToGrpcStatus(status);\n"
        )
        _, post = self._file_edit_hooks(
            conv_id,
            "write_file",
            {"Path": battery_cc.replace("测试_🚀_é", "system_service_impl"), "Content": valid_header},
        )
        self.assertEqual(post, {})
        failed = dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": conv_id,
                "toolCall": {"name": "write_file", "args": {"Path": battery_cc, "Content": raw_reactor}},
                "result": "",
                "error": "permission denied",
            },
            store=self.ledger_store,
        )
        self.assertEqual(failed, {})
        self.assertEqual(
            grpc_utils_advisories(
                "/work/goldfish/emulator/libs/grpc_utils/include/android/emulation/control/"
                "simple_async_grpc.h",
                "class WithSimpleQueueWriter : public grpc::ServerWriteReactor<T> {};\n",
            ),
            [],
        )

    def test_absl_mutex_advisory_allows_the_edit_and_suggests_the_reference_form(self) -> None:
        conv_id = "conv-absl-mutex"
        goldfish_cc = "/work/goldfish/emulator/clipboard/测试_🚀_é/clipboard_agent.cc"
        pre, post = self._file_edit_hooks(
            conv_id,
            "edit_file",
            {
                "Path": goldfish_cc,
                "Replacement": "  absl::MutexLock clip_lock(&clip_mutex_);  // guards clip_\n",
            },
            result="Made 1 replacement.",
        )
        self.assertEqual(pre, {"decision": HookDecision.ALLOW.value})
        advisory = post["overwriteResult"]
        self.assertTrue(advisory.startswith("Made 1 replacement.\n\n[AEMU Harness Code Advisory]"))
        self.assertIn("'absl::MutexLock clip_lock(&clip_mutex_);'", advisory)
        self.assertIn("Prefer the reference form: 'absl::MutexLock clip_lock(clip_mutex_);'", advisory)

        legacy_file = "".join(
            f"void F{i}() {{ absl::MutexLock lock(&mu_{i}); }}\n" for i in range(40)
        )
        _, post = self._file_edit_hooks(
            conv_id, "write_file", {"Path": goldfish_cc, "Content": legacy_file}
        )
        advisory = post["overwriteResult"]
        self.assertEqual(advisory.count("\n  * "), 1)
        self.assertIn("'void F0() { absl::MutexLock lock(&mu_0); }' (+39 more)", advisory)

        _, post = self._file_edit_hooks(
            conv_id,
            "edit_file",
            {
                "Path": "/work/goldfish/emulator/plugin/grpc/services/v2/clipboard_service.cc",
                "Replacement": (
                    "class ClipStream : public grpc::ServerWriteReactor<ClipData> {};\n"
                    "absl::MutexLock lock(&mu_);\n"
                ),
            },
        )
        advisory = post["overwriteResult"]
        self.assertEqual(advisory.count("[AEMU Harness Code Advisory]"), 1)
        self.assertEqual(advisory.count("\n  * "), 2)

        advised = {
            "this member": (
                "absl::ReaderMutexLock lock(&this->mu_);",
                "absl::ReaderMutexLock lock(this->mu_);",
            ),
            "object member, brace init": (
                "::absl::WriterMutexLock lock{ &state.mu_ };",
                "::absl::WriterMutexLock lock{ state.mu_ };",
            ),
            "condition overload": (
                "absl::MutexLock lock(&mu_, absl::Condition(&ready_));",
                "absl::MutexLock lock(mu_, absl::Condition(&ready_));",
            ),
            "unqualified after using": (
                "using absl::ReleasableMutexLock;\nReleasableMutexLock lock(&mu_);",
                "ReleasableMutexLock lock(mu_);",
            ),
            "split across lines": ("absl::MutexLock lock(\n    &mu_);", "absl::MutexLock lock( mu_);"),
        }
        for case, (content, suggestion) in advised.items():
            advice = absl_mutex_lock_advisories(goldfish_cc, content)
            self.assertEqual(len(advice), 1, msg=case)
            self.assertIn(f"Prefer the reference form: '{suggestion}'", advice[0], msg=case)

        no_advice = {
            "reference form": "absl::MutexLock clip_lock(clip_mutex_);",
            "reference condition overload": (
                "absl::MutexLock lock(this->mu_, absl::Condition(&ready_));"
            ),
            "MutexLockMaybe": "absl::MutexLockMaybe lock(&mu_);\nMutexLockMaybe other(mu_ptr);",
            "line comment": "// absl::MutexLock lock(&mu_);",
            "block comment": "/* Old: absl::MutexLock lock(&mu_);\n */",
            "rvalue references": (
                "MutexLock(MutexLock&&) = delete;\nvoid Take(absl::MutexLock&& lock);"
            ),
        }
        for case, content in no_advice.items():
            self.assertEqual(absl_mutex_lock_advisories(goldfish_cc, content), [], msg=case)

        for path in (
            "/work/emulator/external/qemu/android/android-emu/android/console.cpp",
            "/work/emulator/hardware/google/aemu/base/include/aemu/base/events/EventWaiter.h",
        ):
            self.assertEqual(
                absl_mutex_lock_advisories(path, "absl::MutexLock lock(&mu_);"), [], msg=path
            )

    def test_absl_mutex_advisory_follows_the_checkout_abseil_pin(self) -> None:
        pointer_form = "absl::MutexLock lock(&mu_);"
        workspace = self.base_path / "emu_测试_🚀"
        goldfish = workspace / "hardware" / "generic" / "goldfish"
        (goldfish / "emulator").mkdir(parents=True, exist_ok=True)
        (goldfish / "emulator" / "BUILD.bazel").write_text("", encoding="utf-8")
        (goldfish / "MODULE.bazel").write_text("# Placeholder.\n", encoding="utf-8")
        source = str(goldfish / "emulator" / "libs" / "lock.cc")

        (workspace / "MODULE.bazel").write_text(
            'bazel_dep(name = "abseil-cpp", version = "20250512.1")\n', encoding="utf-8"
        )
        self.assertEqual(absl_mutex_lock_advisories(source, pointer_form), [])

        (workspace / "MODULE.bazel").write_text(
            'bazel_dep(name = "abseil-cpp", version = "20260526.0")\n', encoding="utf-8"
        )
        self.assertEqual(len(absl_mutex_lock_advisories(source, pointer_form)), 1)

    def test_pre_invocation_injects_grpc_playbook_context_when_working_in_grpc_plugin(self) -> None:
        conv_id = "conv-grpc-pre-inv"
        unrelated = dispatch_hook_event(
            HookEvent.PRE_INVOCATION.value,
            {
                "conversationId": conv_id,
                "activeFile": "/work/goldfish/emulator/net/http_client.cc",
                "prompt": "Fix timeout handling in HttpClient",
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(unrelated, {})

        grpc_inv = dispatch_hook_event(
            HookEvent.PRE_INVOCATION.value,
            {
                "conversationId": conv_id,
                "activeFile": (
                    "/work/goldfish/emulator/plugin/grpc/services/v2/"
                    "battery/battery_service_impl.cc"
                ),
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertIn("injectSteps", grpc_inv)
        msg = grpc_inv["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("emulator/plugin/grpc/AGENTS.md", msg)
        self.assertIn("//emulator/libs/grpc_utils", msg)
        self.assertIn("StateStreamWriter", msg)
        self.assertIn("SimpleServerLambdaReader", msg)
        self.assertIn("AbslStatusToGrpcStatus", msg)

    def test_pre_tool_command_auto_rewrite_overwrite(self) -> None:
        conv_id = "conv-rewrite-1"
        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        locked_human = human_policy.with_overrides(disable_remote_mutation=True)
        ambiguous_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AMBIGUOUS
        )
        auto_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )

        for deny_pol in (locked_human, ambiguous_policy):
            denied_out = dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": conv_id,
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "gerrit comments publish 43134925"},
                    },
                },
                store=self.ledger_store,
                actor_policy=deny_pol,
            )
            self.assertEqual(denied_out["decision"], HookDecision.DENY.value)
            self.assertNotIn("overwrite", denied_out)

        for allow_pol in (human_policy, auto_policy):
            gerrit_out = dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": conv_id,
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "gerrit comments publish 43134925"},
                    },
                },
                store=self.ledger_store,
                actor_policy=allow_pol,
            )
            self.assertEqual(gerrit_out["decision"], HookDecision.ALLOW.value)
            self.assertEqual(
                gerrit_out["overwrite"]["CommandLine"],
                "gerrit comments publish --notify=OWNER 43134925",
            )

        bazel_out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": conv_id,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "bazel test //emulator/libs/file:all"},
                },
            },
            store=self.ledger_store,
            actor_policy=human_policy,
        )
        self.assertEqual(bazel_out["decision"], HookDecision.ALLOW.value)
        self.assertEqual(
            bazel_out["overwrite"]["CommandLine"],
            "bazel test --test_output=errors //emulator/libs/file:all",
        )
        ledger = self.ledger_store.load(conv_id)
        self.assertEqual(ledger["stats"]["commands_rewritten"], 3)

    def test_post_tool_failure_enrichment_overwrite_result(self) -> None:
        conv_id = "conv-diag-1"
        post_out = dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": conv_id,
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "bazel test //emulator/net:client_test"},
                },
                "error": "exit status 1",
                "result": (
                    "emulator/net/client.cc:12:10: fatal error: "
                    "'goldfish/http/web_server.h' file not found\n"
                    "WARNING: ThreadSanitizer: data race (pid=1234)\n"
                ),
            },
            store=self.ledger_store,
        )
        self.assertIn("overwriteResult", post_out)
        self.assertIn("[AEMU Harness Auto-Diagnostic]", post_out["overwriteResult"])
        self.assertIn("//emulator/libs/http:web_server", post_out["overwriteResult"])
        self.assertIn("--config=tsan", post_out["overwriteResult"])
        ledger = self.ledger_store.load(conv_id)
        self.assertEqual(ledger["stats"]["diagnostics_injected"], 1)


# Sidecar entry points that `install_harness_plugin` marks executable.
SIDECAR_SCRIPT_RELPATHS: Tuple[str, ...] = (
    "sidecars/aemu_harness_ui/server.py",
    "sidecars/aemu_gerrit_ui/server.py",
)
# The x20-backed `~/.gemini/config` of an Otto capsule only accepts these modes.
OWNER_ONLY_MODES = frozenset({0o600, 0o700})


@contextlib.contextmanager
def owner_only_filesystem() -> Iterator[None]:
    """Makes `os.chmod` fail with EINVAL for modes with group/other bits, like x20."""
    real_chmod = os.chmod

    def owner_only_chmod(path: Any, mode: int, **kwargs: Any) -> None:
        if mode not in OWNER_ONLY_MODES:
            raise OSError(errno.EINVAL, "Invalid argument", os.fspath(path))
        real_chmod(path, mode, **kwargs)

    with mock.patch("os.chmod", side_effect=owner_only_chmod):
        yield


class HarnessPluginInstallerAndSidecarTest(unittest.TestCase):
    """Tests plugin installation, status verification, and sidecar state helpers."""

    def setUp(self) -> None:
        env_patcher = mock.patch.dict(os.environ, {"EMU_HARNESS_NO_TITLE": "1"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_install_verify_and_uninstall_harness_plugin(self) -> None:
        target_plugin_dir = self.base_path / "plugins" / "aemu-harness"
        report = install_harness_plugin(
            target_dir=target_plugin_dir,
            cli_command="/custom/bin/emu-dev-cli",
        )
        self.assertTrue(report["installed"], msg=str(report))

        status = get_harness_plugin_status(target_dir=target_plugin_dir)
        self.assertTrue(status["installed"])
        self.assertEqual(status["missing_files"], [])

        hooks_json = json.loads(
            (target_plugin_dir / "hooks.json").read_text(encoding="utf-8")
        )
        pre_tool_cmd = hooks_json["aemu-harness"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("/custom/bin/emu-dev-cli harness hook --event pre-tool", pre_tool_cmd)
        self.assertEqual(hooks_json["aemu-harness"]["PreToolUse"][0]["matcher"], "*")
        self.assertEqual(hooks_json["aemu-harness"]["PostToolUse"][0]["matcher"], "*")

        mcp_json = json.loads(
            (target_plugin_dir / "mcp_config.json").read_text(encoding="utf-8")
        )
        mcp_srv = mcp_json["mcpServers"]["aemu-harness-mcp"]
        self.assertEqual(mcp_srv["command"], "/custom/bin/emu-dev-cli")
        self.assertEqual(mcp_srv["args"], ["harness", "mcp-server"])

        sidecar_server = target_plugin_dir / "sidecars" / "aemu_harness_ui" / "server.py"
        spec = importlib.util.spec_from_file_location("aemu_harness_sidecar", sidecar_server)
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        ledger_data = module.load_ledger_data("conv-sidecar-test")
        self.assertEqual(ledger_data["conversation_id"], "conv-sidecar-test")

        valid_check = module.validate_commit_message_live(
            "feat(harness): Add live commit sandbox\n\n"
            "Validate commit messages in real time inside the AuxPane.\n\n"
            "Bug: 485291270\n"
            "Test: python3 -m unittest tests/harness_test.py\n"
        )
        self.assertTrue(valid_check["valid"], msg=str(valid_check))
        invalid_check = module.validate_commit_message_live("wip")
        self.assertFalse(invalid_check["valid"])

        uninstall_report = uninstall_harness_plugin(target_dir=target_plugin_dir)
        self.assertTrue(uninstall_report["removed"])
        self.assertFalse(target_plugin_dir.exists())

    def test_install_harness_plugin_on_owner_only_filesystem(self) -> None:
        target_plugin_dir = self.base_path / "config_测试_🚀_é" / "plugins" / "aemu-harness"
        with owner_only_filesystem():
            report = install_harness_plugin(
                target_dir=target_plugin_dir,
                cli_command="/custom/bin/emu-dev-cli",
            )
        self.assertTrue(report["installed"], msg=str(report))
        status = get_harness_plugin_status(target_dir=target_plugin_dir)
        self.assertEqual(status["missing_files"], [])
        if os.name == "posix":
            for rel in SIDECAR_SCRIPT_RELPATHS:
                mode = stat.S_IMODE((target_plugin_dir / rel).stat().st_mode)
                self.assertEqual(mode, PLUGIN_OWNER_ONLY_EXECUTABLE_MODE, msg=rel)

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks and fchmod")
    def test_harness_and_init_with_symlinked_x20_gemini_config(self) -> None:
        from commands.init_cmd import run_init

        home_dir = self.base_path / "home_otto"
        x20_config = self.base_path / "x20_store" / "otto" / ".gemini" / "config"
        x20_config.mkdir(parents=True, mode=0o700)
        (home_dir / ".gemini").mkdir(parents=True, mode=0o700)
        os.symlink(str(x20_config), str(home_dir / ".gemini" / "config"))

        real_chmod = os.chmod
        real_fchmod = os.fchmod

        def _x20_chmod(path: Any, mode: int, **kwargs: Any) -> None:
            if mode not in OWNER_ONLY_MODES:
                raise OSError(errno.EINVAL, "Invalid argument", os.fspath(path))
            real_chmod(path, mode, **kwargs)

        def _x20_fchmod(fd: int, mode: int) -> None:
            if (mode & 0o077) != 0:
                raise OSError(errno.EINVAL, "Invalid argument")
            real_fchmod(fd, mode)

        with mock.patch.dict(os.environ, {"HOME": str(home_dir)}), \
             mock.patch("os.chmod", side_effect=_x20_chmod), \
             mock.patch("os.fchmod", side_effect=_x20_fchmod):
            report = install_harness_plugin(cli_command="/custom/bin/emu-dev-cli")
            self.assertTrue(report["installed"], msg=str(report))
            plugin_in_x20 = x20_config / "plugins" / "aemu-harness"
            self.assertTrue((plugin_in_x20 / "plugin.json").is_file())
            self.assertTrue((x20_config / "config.json").is_file())
            for rel in SIDECAR_SCRIPT_RELPATHS:
                mode = stat.S_IMODE((plugin_in_x20 / rel).stat().st_mode)
                self.assertEqual(mode, PLUGIN_OWNER_ONLY_EXECUTABLE_MODE, msg=rel)

            status = get_harness_plugin_status()
            self.assertTrue(status["installed"], msg=str(status))
            self.assertEqual(status["missing_files"], [])
            self.assertEqual(status["refresh_due"], "not_due")

            uninst = uninstall_harness_plugin()
            self.assertTrue(uninst["removed"], msg=str(uninst))
            self.assertFalse(plugin_in_x20.exists())
            self.assertTrue((home_dir / ".gemini" / "config").is_symlink())

            # `emu-dev-cli init` writes SKILL.md and installs aemu-harness through symlink.
            with mock.patch(
                "commands.init_cmd.load_config",
                return_value={"source_directories": [{"path": str(self.base_path)}]},
            ):
                init_res = run_init(mock.MagicMock(json=True, pstack_skills=None))
            self.assertEqual(init_res.exit_code, 0, msg=str(init_res))
            self.assertTrue(
                (x20_config / "skills" / "emu_dev_cli" / "SKILL.md").is_file()
            )
            self.assertTrue(
                (home_dir / ".gemini" / "skills" / "emu_dev_cli" / "SKILL.md").is_file()
            )
            self.assertTrue((plugin_in_x20 / "plugin.json").is_file())

    def test_install_harness_plugin_ignores_source_file_modes(self) -> None:
        source_plugin_dir = self.base_path / "bundle"
        readme = source_plugin_dir / "README.md"
        rule = source_plugin_dir / "rules" / "AGENTS.md"
        logo = source_plugin_dir / "assets" / "logo.svg"
        manifest = source_plugin_dir / "plugin.json"
        rule.parent.mkdir(parents=True)
        logo.parent.mkdir(parents=True)
        readme.write_text("# README 测试_🚀_é\n", encoding="utf-8")
        rule.write_text("# 测试_🚀_é\n", encoding="utf-8")
        logo.write_text("<svg></svg>\n", encoding="utf-8")
        manifest.write_text('{"name": "aemu-harness", "version": "0.1.1"}\n', encoding="utf-8")
        copied_sources = (readme, rule, logo)
        for source_file in (*copied_sources, manifest):
            os.chmod(source_file, 0o644)
        target_plugin_dir = self.base_path / "plugins" / "aemu-harness"

        with owner_only_filesystem():
            # What `harness install` hit on x20 while it still used `shutil.copy2`.
            with self.assertRaises(OSError) as copy2_failure:
                shutil.copy2(readme, self.base_path / "copy2_probe.md")
            self.assertEqual(copy2_failure.exception.errno, errno.EINVAL)
            report = install_harness_plugin(
                target_dir=target_plugin_dir,
                source_plugin_dir=source_plugin_dir,
                cli_command="/custom/bin/emu-dev-cli",
            )

        self.assertTrue(report["installed"], msg=str(report))
        for source_file in copied_sources:
            installed_file = target_plugin_dir / source_file.relative_to(source_plugin_dir)
            self.assertEqual(installed_file.read_bytes(), source_file.read_bytes())
        self.assertTrue(
            (target_plugin_dir / "sidecars" / "aemu_harness_ui" / "web_security.py").is_file()
        )

    @unittest.skipUnless(os.name == "posix", "requires POSIX permission bits")
    def test_install_harness_plugin_marks_sidecar_scripts_executable(self) -> None:
        target_plugin_dir = self.base_path / "plugins" / "aemu-harness"
        report = install_harness_plugin(
            target_dir=target_plugin_dir,
            cli_command="/custom/bin/emu-dev-cli",
        )
        self.assertTrue(report["installed"], msg=str(report))
        for rel in SIDECAR_SCRIPT_RELPATHS:
            mode = stat.S_IMODE((target_plugin_dir / rel).stat().st_mode)
            self.assertEqual(mode, PLUGIN_EXECUTABLE_MODE, msg=rel)

    def test_install_harness_plugin_tolerates_filesystem_without_chmod(self) -> None:
        target_plugin_dir = self.base_path / "plugins" / "aemu-harness"
        chmod_unsupported = OSError(errno.EPERM, "Operation not permitted")
        with mock.patch("os.chmod", side_effect=chmod_unsupported):
            report = install_harness_plugin(
                target_dir=target_plugin_dir,
                cli_command="/custom/bin/emu-dev-cli",
            )
        self.assertTrue(report["installed"], msg=str(report))
        status = get_harness_plugin_status(target_dir=target_plugin_dir)
        self.assertEqual(status["missing_files"], [])

    def test_mcp_server_jsonrpc_initialize_list_and_call(self) -> None:
        init_res = handle_mcp_jsonrpc_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        self.assertIsNotNone(init_res)
        self.assertEqual(init_res["result"]["serverInfo"]["name"], "aemu-harness-mcp")  # type: ignore[index]

        list_res = handle_mcp_jsonrpc_request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        self.assertIsNotNone(list_res)
        tool_names = [t["name"] for t in list_res["result"]["tools"]]  # type: ignore[index]
        self.assertIn("aemu_validate_commit_message", tool_names)
        self.assertIn("aemu_search_reusable_libs", tool_names)

        libs_res = handle_mcp_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "aemu_search_reusable_libs",
                    "arguments": {"query": "http"},
                },
            }
        )
        self.assertIsNotNone(libs_res)
        self.assertFalse(libs_res["result"]["isError"])  # type: ignore[index]
        payload = json.loads(libs_res["result"]["content"][0]["text"])  # type: ignore[index]
        targets = [lib["bazel_target"] for lib in payload["libraries"]]
        self.assertIn("//emulator/libs/http:web_server", targets)

    def test_progressive_disclosure_rules_and_swarm_presets(self) -> None:
        presets = list_harness_presets()
        self.assertGreaterEqual(len(presets), 3)
        review_preset = list_harness_presets("parallel-code-review")
        self.assertEqual(len(review_preset), 1)
        self.assertIn("aemu-code-reviewer", review_preset[0]["prompt"])

    def test_resolve_bundled_plugin_source_dir_falls_back_to_source_directory(self) -> None:
        from unittest.mock import patch

        fake_workspace = self.base_path / "workspace"
        fake_plugin_dir = (
            fake_workspace
            / "hardware"
            / "google"
            / "aemu"
            / "tools"
            / "emu-dev-cli"
            / "harness"
            / "plugin"
        )
        fake_plugin_dir.mkdir(parents=True, exist_ok=True)
        (fake_plugin_dir / "plugin.json").write_text('{"name":"aemu-harness"}\n', encoding="utf-8")

        fake_installed_file = (
            self.base_path
            / "empty_install"
            / "lib"
            / "install"
            / "plugin_bundle_installer.py"
        )
        fake_installed_file.parent.mkdir(parents=True, exist_ok=True)
        fake_installed_file.write_text("# stub\n", encoding="utf-8")

        with patch(
            "install.plugin_bundle_installer.__file__", str(fake_installed_file)
        ), patch(
            "install.plugin_bundle_installer.Path.home",
            return_value=self.base_path / "empty_home",
        ), patch(
            "install.plugin_bundle_installer.Path.cwd",
            return_value=self.base_path / "empty_cwd",
        ), patch(
            "install.plugin_bundle_installer.get_source_directory",
            side_effect=lambda branch: str(fake_workspace) if branch == "emu-main-next" else None,
        ):
            resolved = resolve_bundled_plugin_source_dir()
            self.assertEqual(resolved, fake_plugin_dir)

    def test_install_harness_plugin_accepts_string_target_dir(self) -> None:
        target_str = str(self.base_path / "str_target" / "aemu-harness")
        report = install_harness_plugin(target_dir=target_str)
        self.assertTrue(report["installed"], msg=str(report))
        self.assertTrue(Path(target_str, "plugin.json").is_file())
        reviewer_md = Path(target_str, "agents", "aemu-code-reviewer.md").read_text(encoding="utf-8")
        self.assertIn("- read_file", reviewer_md)
        self.assertNotIn("- view_file", reviewer_md)
        self.assertNotIn("- code_search", reviewer_md)
        deny_multi = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-multi-edit",
                "toolCall": {
                    "name": "multi_replace_file_content",
                    "args": {
                        "TargetFile": "/work/goldfish/emulator/net/client.cc",
                        "ReplacementChunks": [
                            {"ReplacementContent": 'std::ifstream in("测试_🚀_é.ini");\n'}
                        ],
                    },
                },
            },
            store=SessionLedgerStore(base_dir=self.base_path / "harness"),
        )
        self.assertEqual(deny_multi["decision"], HookDecision.DENY.value)

    def _write_valid_doc_commit_msg(self) -> Path:
        msg_file = self.base_path / "valid_msg.txt"
        msg_file.write_text(
            "docs(grpc): Update gRPC agent playbook\n\n"
            "Document reactor invariants and concurrency tests.\n\n"
            "Bug: 485291270\n"
            "Test: emu-dev-cli docs lint\n"
            "Change-Id: I1234567890abcdef1234567890abcdef12345678\n",
            encoding="utf-8",
        )
        return msg_file

    def test_goldfish_doc_drift_guardrails_on_edit_and_commit(self) -> None:
        ledger_store = SessionLedgerStore(base_dir=self.base_path / "harness")
        goldfish = self.base_path / "hardware" / "generic" / "goldfish"
        grpc_dir = goldfish / "emulator" / "plugin" / "grpc"
        grpc_dir.mkdir(parents=True, exist_ok=True)
        (goldfish / "AGENTS.md").write_text(
            "# Goldfish Root Playbook\n\n"
            "**Scope:** `hardware/generic/goldfish/**`\n"
            "- [gRPC](emulator/plugin/grpc/AGENTS.md)\n",
            encoding="utf-8",
        )
        (grpc_dir / "BUILD.bazel").write_text(
            'cc_library(\n    name = "grpc_plugin",\n)\n',
            encoding="utf-8",
        )
        (grpc_dir / "AGENTS.md").write_text(
            "# gRPC Playbook\n\n"
            "**Scope:** `hardware/generic/goldfish/emulator/plugin/grpc/**`\n"
            "Uses `//emulator/plugin/grpc:grpc_plugin`.\n",
            encoding="utf-8",
        )
        arch_path = grpc_dir / "ARCHITECTURE.md"
        arch_path.write_text(
            "# Component: gRPC\n\n"
            "**Location:** `emulator/plugin/grpc/`\n"
            "See [`AGENTS.md`](AGENTS.md).\n",
            encoding="utf-8",
        )

        deny_bad_target = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-doc-drift",
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": str(grpc_dir / "AGENTS.md"),
                        "Content": (
                            "# gRPC Playbook\n\n"
                            "Uses `//emulator/plugin/grpc:deleted_target`.\n"
                        ),
                    },
                },
            },
            store=ledger_store,
        )
        self.assertEqual(deny_bad_target["decision"], HookDecision.DENY.value)
        self.assertIn("deleted_target", deny_bad_target["reason"])

        deny_strip_agents = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-doc-drift",
                "toolCall": {
                    "name": "edit_file",
                    "args": {
                        "Path": str(arch_path),
                        "Target": "See [`AGENTS.md`](AGENTS.md).\n",
                        "Replacement": "No playbook link.\n",
                    },
                },
            },
            store=ledger_store,
        )
        self.assertEqual(deny_strip_agents["decision"], HookDecision.DENY.value)
        self.assertIn("AGENTS.md", deny_strip_agents["reason"])

        (grpc_dir / "AGENTS.md").write_text(
            "# gRPC Playbook\n\nBroken link to [missing](deleted_header.h).\n",
            encoding="utf-8",
        )
        msg_file = self._write_valid_doc_commit_msg()
        commit_cmd = f'git -C "{goldfish}" commit -F "{msg_file}"'
        verdict_blocked = evaluate_git_commit_command(commit_cmd)
        self.assertIsNotNone(verdict_blocked)
        self.assertFalse(verdict_blocked[0])  # type: ignore[index]
        self.assertIn("Documentation Drift Guardrail", verdict_blocked[1])  # type: ignore[index]
        self.assertIn("deleted_header.h", verdict_blocked[1])  # type: ignore[index]

        (grpc_dir / "AGENTS.md").write_text(
            "# gRPC Playbook\n\n"
            "**Scope:** `hardware/generic/goldfish/emulator/plugin/grpc/**`\n"
            "Uses `//emulator/plugin/grpc:grpc_plugin` and [arch](ARCHITECTURE.md).\n",
            encoding="utf-8",
        )
        verdict_ok = evaluate_git_commit_command(commit_cmd)
        self.assertIsNotNone(verdict_ok)
        self.assertTrue(verdict_ok[0], msg=verdict_ok[1])  # type: ignore[index]

    def test_goldfish_doc_drift_ignores_non_goldfish_emulator_subdir(self) -> None:
        ledger_store = SessionLedgerStore(base_dir=self.base_path / "harness")
        vendor_google = self.base_path / "studio-main" / "tools" / "vendor" / "google"
        (vendor_google / "emulator" / "ui").mkdir(parents=True, exist_ok=True)
        (vendor_google / "optional-plugins" / "lightbuild").mkdir(
            parents=True, exist_ok=True
        )
        (vendor_google / "optional-plugins" / "lightbuild" / "AGENTS.md").write_text(
            "# Studio Plugin\n\nUses `//tools/adt/idea/missing_pkg:target`.\n",
            encoding="utf-8",
        )
        msg_file = self.base_path / "studio_commit_msg.txt"
        msg_file.write_text(
            "[Lightbuild] Update Studio plugin playbook\n"
            "\n"
            "Explain plugin target references without touching goldfish.\n"
            "\n"
            "Bug: 485291270\n"
            "Test: bazel test //tools/vendor/google/...\n"
            "Change-Id: I1234567890abcdef1234567890abcdef12345678\n",
            encoding="utf-8",
        )
        vendor_commit_cmd = f'cd "{vendor_google}" && git commit -F "{msg_file}"'
        verdict_vendor = evaluate_git_commit_command(vendor_commit_cmd)
        self.assertIsNotNone(verdict_vendor)
        self.assertTrue(verdict_vendor[0], msg=verdict_vendor[1])  # type: ignore[index]

        allow_vendor_edit = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-doc-drift",
                "toolCall": {
                    "name": "write_file",
                    "args": {
                        "Path": str(vendor_google / "emulator" / "AGENTS.md"),
                        "Content": "# Studio Emulator UI\n\nUses `//tools/missing:pkg`.\n",
                    },
                },
            },
            store=ledger_store,
        )
        self.assertEqual(allow_vendor_edit["decision"], HookDecision.ALLOW.value)

    def test_goldfish_doc_drift_detects_standalone_non_ascii_clone(self) -> None:
        standalone_gf = self.base_path / "qemu_next_测试_🚀_é"
        (standalone_gf / "emulator").mkdir(parents=True, exist_ok=True)
        (standalone_gf / "MODULE.bazel").write_text("# goldfish\n", encoding="utf-8")
        (standalone_gf / "emulator" / "BUILD.bazel").write_text("", encoding="utf-8")
        (standalone_gf / "emulator" / "AGENTS.md").write_text(
            "# Standalone Playbook\n\nBroken link to [missing](gone.h).\n",
            encoding="utf-8",
        )
        msg_file = self._write_valid_doc_commit_msg()
        standalone_cmd = f'git -C "{standalone_gf}" commit -F "{msg_file}"'
        verdict_standalone = evaluate_git_commit_command(standalone_cmd)
        self.assertIsNotNone(verdict_standalone)
        self.assertFalse(verdict_standalone[0])  # type: ignore[index]
        self.assertIn("gone.h", verdict_standalone[1])  # type: ignore[index]

    def test_harness_hook_cli_dispatcher_emits_pure_json_without_summary(self) -> None:
        import argparse
        import io
        from unittest.mock import patch

        from commands.harness import register_parser
        from core.dispatcher import CliDispatcher, OutputRenderer

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="subcommand")
        register_parser(subparsers)
        parsed = parser.parse_args(["harness", "hook", "--event", "pre-tool"])

        stdin_payload = json.dumps(
            {
                "conversationId": "conv_hook_测试_🚀_é",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "echo 测试_🚀_é"},
                },
            },
            ensure_ascii=False,
        )
        fake_stdin = io.StringIO(stdin_payload)
        fake_stdout = io.StringIO()
        fake_stderr = io.StringIO()
        dispatcher = CliDispatcher(
            renderer=OutputRenderer(stdout=fake_stdout, stderr=fake_stderr)
        )

        with patch("sys.stdin", fake_stdin), patch("sys.stdout", fake_stdout), patch(
            "commands.harness.guardrails.SessionLedgerStore",
            return_value=SessionLedgerStore(base_dir=self.base_path / "harness"),
        ):
            exit_code = dispatcher.dispatch(parsed)

        self.assertEqual(exit_code, 0)
        raw_out = fake_stdout.getvalue()
        self.assertNotIn("✅", raw_out)
        self.assertNotIn("SUCCESS", raw_out)
        self.assertNotIn("\x1b", raw_out)
        self.assertEqual(len(raw_out.strip().splitlines()), 1)
        self.assertEqual(json.loads(raw_out), {"decision": HookDecision.ALLOW.value})

    def test_run_harness_hook_falls_back_to_allow_on_unhandled_exception(self) -> None:
        import argparse
        import io
        from unittest.mock import patch

        from commands.harness import register_parser
        from core.dispatcher import CliDispatcher, OutputRenderer

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="subcommand")
        register_parser(subparsers)
        parsed = parser.parse_args(["harness", "hook", "--event", "pre-tool"])

        fake_stdin = io.StringIO('{"conversationId": "conv_err_测试_🚀_é"}')
        fake_stdout = io.StringIO()
        fake_stderr = io.StringIO()
        dispatcher = CliDispatcher(
            renderer=OutputRenderer(stdout=fake_stdout, stderr=fake_stderr)
        )

        with patch("sys.stdin", fake_stdin), patch("sys.stdout", fake_stdout), patch(
            "commands.harness.dispatch_hook_event",
            side_effect=RuntimeError("simulated ledger failure"),
        ), self.assertLogs("commands.harness", level="WARNING") as log_ctx:
            exit_code = dispatcher.dispatch(parsed)

        self.assertEqual(exit_code, 0)
        raw_out = fake_stdout.getvalue()
        self.assertNotIn("✅", raw_out)
        self.assertEqual(len(raw_out.strip().splitlines()), 1)
        self.assertEqual(json.loads(raw_out), {"decision": HookDecision.ALLOW.value})
        self.assertTrue(
            any("simulated ledger failure" in entry for entry in log_ctx.output)
        )


class HarnessSessionBindingAndWorkflowResumeTest(unittest.TestCase):
    """37-state WorkflowResume.tla conformance and session-binding tests."""

    def setUp(self) -> None:
        env_patcher = mock.patch.dict(os.environ, {"EMU_HARNESS_NO_TITLE": "1"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory(prefix="harness_resume_")
        self.addCleanup(self.temp_dir.cleanup)
        self.base_path = Path(self.temp_dir.name)
        self.ledger_store = SessionLedgerStore(base_dir=self.base_path / "harness")
        self.workflow_state_root = self.base_path / "workflows" / "state"
        self.workflow_state_root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _enumerate_workflow_resume_tla_states() -> list[tuple[Any, ...]]:
        """Enumerates all 37 reachable states of WorkflowResume.tla (MaxStep=2, MaxCont=1)."""
        from collections import deque

        max_step, max_cont = 2, 1
        init = ("NONE", 0, "IN_TURN", 0, "NONE", 0, True)
        seen = {init}
        queue = deque([init])
        ordered: list[tuple[Any, ...]] = [init]
        while queue:
            ys, ystep, phase, cont, dec, seen_c, pre_ok = queue.popleft()
            nexts: list[tuple[Any, ...]] = []
            if phase == "IN_TURN" and ys == "NONE":
                nexts.append(("INIT", 0, phase, cont, dec, seen_c, pre_ok))
            if phase == "IN_TURN" and ys in {"INIT", "RUNNING"} and ystep < max_step:
                nexts.append(("RUNNING", ystep + 1, phase, cont, dec, seen_c, pre_ok))
            if phase == "IN_TURN" and ys == "RUNNING":
                nexts.append(("WAITING_HUMAN", ystep, phase, cont, dec, seen_c, pre_ok))
                nexts.append(("STUCK", ystep, phase, cont, dec, seen_c, pre_ok))
            if phase == "IN_TURN" and ys == "RUNNING" and ystep == max_step:
                nexts.append(("DONE", ystep, phase, cont, dec, seen_c, pre_ok))
            if phase == "IN_TURN":
                disc_st = "" if ys == "NONE" else ys
                is_run = disc_st in {"RUNNING", "RETRY"}
                if is_run and cont < max_cont:
                    nexts.append((ys, ystep, "IN_TURN", cont + 1, "CONTINUE", cont, pre_ok))
                else:
                    nexts.append((ys, ystep, "STOPPED", 0, "STOP", cont, pre_ok))
            if phase == "STOPPED" and ys != "DONE":
                new_ys = "RUNNING" if ys in {"WAITING_HUMAN", "STUCK"} else ys
                nexts.append((new_ys, ystep, "IN_TURN", cont, "NONE", seen_c, True))
            if phase == "STOPPED" and ys == "DONE":
                nexts.append((ys, ystep, phase, cont, dec, seen_c, pre_ok))
            for nxt in nexts:
                if nxt not in seen:
                    seen.add(nxt)
                    ordered.append(nxt)
                    queue.append(nxt)
        return ordered

    def test_workflow_resume_tla_all_37_states_and_reachability_witness(self) -> None:
        from commands.harness import session_binding as sb
        from workflows.core.state_store import WorkflowStateStore

        states = self._enumerate_workflow_resume_tla_states()
        self.assertEqual(len(states), 37)
        active_statuses = {"INIT", "RUNNING", "RETRY", "WAITING_HUMAN", "STUCK"}

        with mock.patch.object(sb, "MAX_STOP_CONTINUATIONS", 1):
            for idx, state_tuple in enumerate(states):
                ys, ystep, phase, cont, _dec, _seen_c, _pre_ok = state_tuple
                conv_id = f"conv-tla-{idx}"
                case_root = self.base_path / f"tla_case_{idx}"
                case_root.mkdir(parents=True, exist_ok=True)
                wf_store = WorkflowStateStore(state_base_dir=case_root)
                sid = f"tla{idx}"
                if ys != "NONE":
                    wf_store.save_session_state(
                        sid,
                        {
                            "state": ys,
                            "step": ystep,
                            "retries": 0,
                            "metadata": {"conversation_id": conv_id},
                        },
                        workflow_name="create-commit",
                    )
                self.ledger_store.mutate(
                    conv_id,
                    lambda l, c=cont, s=sid, st=ystep: l.update({
                        "stop_continuations": c,
                        "last_continued_watermark": (
                            {"state_id": s, "step": st} if c > 0 else None
                        ),
                    }),
                )

                if phase == "IN_TURN":
                    stop_out = dispatch_hook_event(
                        HookEvent.STOP.value,
                        {"conversationId": conv_id},
                        store=self.ledger_store,
                        state_root=case_root,
                    )
                    expected_continue = ys in {"RUNNING", "RETRY"} and cont < 1
                    if expected_continue:
                        self.assertEqual(
                            stop_out["decision"],
                            HookDecision.CONTINUE.value,
                            msg=f"state={state_tuple}",
                        )
                        self.assertIn(
                            f"emu-dev-cli workflow create-commit --state={sid}",
                            stop_out["reason"],
                        )
                        self.assertNotIn(" run --state", stop_out["reason"])
                    else:
                        if ys == "RUNNING":
                            self.assertEqual(cont, 1, msg=f"state={state_tuple}")
                        self.assertEqual(
                            stop_out["decision"],
                            HookDecision.STOP.value,
                            msg=f"state={state_tuple}",
                        )
                else:
                    pre_out = dispatch_hook_event(
                        HookEvent.PRE_INVOCATION.value,
                        {"conversationId": conv_id},
                        store=self.ledger_store,
                        state_root=case_root,
                    )
                    if ys in active_statuses:
                        self.assertIn("injectSteps", pre_out, msg=f"state={state_tuple}")
                        msg = pre_out["injectSteps"][0]["ephemeralMessage"]
                        self.assertIn(f"state={sid}", msg)
                        self.assertIn(f"status={ys}", msg)
                        self.assertIn(f"step={ystep}", msg)
                        self.assertIn(
                            f"emu-dev-cli workflow create-commit --state={sid}",
                            msg,
                        )
                        self.assertNotIn(" run --state", msg)
                    else:
                        self.assertEqual(pre_out, {}, msg=f"state={state_tuple}")

        witness_conv = "conv-witness"
        wf_store = WorkflowStateStore(state_base_dir=self.workflow_state_root)
        wf_store.save_session_state(
            "w1",
            {"state": "INIT", "step": 0, "metadata": {"conversation_id": witness_conv}},
            workflow_name="create-commit",
        )
        self.assertEqual(
            dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": witness_conv},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )["decision"],
            HookDecision.STOP.value,
        )
        wf_store.save_session_state(
            "w1",
            {"state": "RUNNING", "step": 1, "metadata": {"conversation_id": witness_conv}},
            workflow_name="create-commit",
        )
        cont = dispatch_hook_event(
            HookEvent.STOP.value,
            {"conversationId": witness_conv},
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(cont["decision"], HookDecision.CONTINUE.value)
        wf_store.save_session_state(
            "w1",
            {"state": "DONE", "step": 2, "metadata": {"conversation_id": witness_conv}},
            workflow_name="create-commit",
        )
        done = dispatch_hook_event(
            HookEvent.STOP.value,
            {"conversationId": witness_conv},
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(done["decision"], HookDecision.STOP.value)
        self.assertEqual(self.ledger_store.load(witness_conv)["stop_continuations"], 0)

    def test_cross_process_and_thread_file_lock_concurrency(self) -> None:
        import subprocess
        import sys
        import threading

        from commands.harness.constants import LedgerEventKind
        from commands.harness.session_binding import PreToolSnapshotStore

        conv_thr = "conv-conc-threads"
        num_threads, per_thread = 6, 8
        errors: list[Exception] = []

        def _worker(tid: int) -> None:
            try:
                for idx in range(per_thread):
                    self.ledger_store.record_event(
                        conv_thr,
                        LedgerEventKind.GUARDRAIL_ALLOWED,
                        f"t{tid}-{idx}",
                    )
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(
            self.ledger_store.load(conv_thr)["stats"]["commits_verified"],
            num_threads * per_thread,
        )

        conv_proc = "conv-conc-procs"
        num_procs, per_proc = 4, 5
        harness_dir = str(self.base_path / "harness")
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        worker_script = self.base_path / "conc_worker.py"
        worker_script.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            f"sys.path.insert(0, {src_dir!r})\n"
            "from commands.harness.constants import LedgerEventKind\n"
            "from commands.harness.ledger import SessionLedgerStore\n"
            "from commands.harness.session_binding import PreToolSnapshotStore\n"
            "pid_tag = sys.argv[1]\n"
            f"store = SessionLedgerStore(base_dir=Path({harness_dir!r}))\n"
            f"snaps = PreToolSnapshotStore(base_dir=Path({harness_dir!r}))\n"
            f"for i in range({per_proc}):\n"
            f"    store.record_event({conv_proc!r}, LedgerEventKind.GUARDRAIL_ALLOWED, f'p{{pid_tag}}-{{i}}')\n"
            f"    snaps.record({conv_proc!r}, {{'call_id': f'p{{pid_tag}}-{{i}}'}}, 'cmd', 'cmd', "
            "pre_tool_state_ids=[], pre_tool_state_meta={})\n",
            encoding="utf-8",
        )
        procs = [
            subprocess.Popen([sys.executable, str(worker_script), str(p)])
            for p in range(num_procs)
        ]
        try:
            exit_codes = [proc.wait(timeout=30) for proc in procs]
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        self.assertEqual(exit_codes, [0] * num_procs)

        self.assertEqual(
            self.ledger_store.load(conv_proc)["stats"]["commits_verified"],
            num_procs * per_proc,
        )
        snap_store = PreToolSnapshotStore(base_dir=self.base_path / "harness")
        consumed = 0
        for p in range(num_procs):
            for i in range(per_proc):
                entry = snap_store.consume(
                    conv_proc, {"call_id": f"p{p}-{i}"}, "cmd"
                )
                if entry is not None:
                    consumed += 1
        self.assertEqual(consumed, num_procs * per_proc)

    def test_backgrounded_wait_ms_lease_and_watermark_preservation(self) -> None:
        from lib.workflow_execution_lease import SessionExecutionLease
        from workflows.core.state_store import WorkflowStateStore

        conv = "conv-bg-lease"
        wf_store = WorkflowStateStore(state_base_dir=self.workflow_state_root)
        cmd = "emu-dev-cli workflow create-commit init --repo ."

        self.assertEqual(
            dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": conv,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                },
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )["decision"],
            HookDecision.ALLOW.value,
        )

        dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": conv,
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "error": "exit status 1",
                "result": "Command exited with code 1.",
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(self.ledger_store.load(conv)["pending_workflow_launches"], [])

        dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": conv,
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": conv,
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "result": "Command is still running in the background (TaskId: bg-1).",
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(len(self.ledger_store.load(conv)["pending_workflow_launches"]), 1)

        self.assertEqual(
            dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": conv},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )["decision"],
            HookDecision.STOP.value,
        )

        state_path = wf_store.save_session_state(
            "bg1",
            {"state": "RUNNING", "step": 1, "metadata": {}},
            workflow_name="create-commit",
        )
        with SessionExecutionLease(state_path, session_id="bg1") as lease:
            self.assertTrue(lease.acquired)
            self.assertEqual(
                dispatch_hook_event(
                    HookEvent.STOP.value,
                    {"conversationId": conv},
                    store=self.ledger_store,
                    state_root=self.workflow_state_root,
                )["decision"],
                HookDecision.STOP.value,
            )
            ledger_mid = self.ledger_store.load(conv)
            self.assertIn("bg1", ledger_mid["bound_workflow_state_ids"])
            self.assertEqual(ledger_mid["pending_workflow_launches"], [])

        c1 = dispatch_hook_event(
            HookEvent.STOP.value,
            {"conversationId": conv},
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(c1["decision"], HookDecision.CONTINUE.value)
        self.assertEqual(self.ledger_store.load(conv)["stop_continuations"], 1)

        with SessionExecutionLease(state_path, session_id="bg1"):
            bg_yield = dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": conv},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )
            self.assertEqual(bg_yield["decision"], HookDecision.STOP.value)
            self.assertEqual(self.ledger_store.load(conv)["stop_continuations"], 1)
            self.assertEqual(
                self.ledger_store.load(conv)["last_continued_watermark"],
                {"state_id": "bg1", "step": 1},
            )

        for expected in range(2, MAX_STOP_CONTINUATIONS + 1):
            res = dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": conv},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )
            self.assertEqual(res["decision"], HookDecision.CONTINUE.value)
            self.assertEqual(self.ledger_store.load(conv)["stop_continuations"], expected)
        self.assertEqual(
            dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": conv},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )["decision"],
            HookDecision.STOP.value,
        )
        self.assertEqual(
            self.ledger_store.load(conv)["stop_continuations"],
            MAX_STOP_CONTINUATIONS,
        )

    def test_coarse_tick_gerrit_resume_multi_shape_output_and_ttl(self) -> None:
        from commands.harness.session_binding import PreToolSnapshotStore
        from workflows.core.state_store import WorkflowStateStore

        wf_store = WorkflowStateStore(state_base_dir=self.workflow_state_root)
        target_path = wf_store.save_session_state(
            "rev_target",
            {"state": "DONE", "step": 2, "metadata": {"cl": "43965368"}},
            workflow_name="address-review-local",
        )
        other_path = wf_store.save_session_state(
            "rev_other",
            {"state": "DONE", "step": 2, "metadata": {"cl": "99999999"}},
            workflow_name="address-review-local",
        )
        orig_stat = os.stat(target_path)

        conv = "conv-gerrit-resume"
        cmd = "emu-dev-cli --json -v gerrit resume 43965368"
        dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": conv,
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )

        wf_store.save_session_state(
            "rev_target",
            {
                "state": "RUNNING",
                "step": 0,
                "iteration": 1,
                "metadata": {"cl": "43965368", "note": "extra-bytes-for-size-delta"},
            },
            workflow_name="address-review-local",
        )
        os.utime(target_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        wf_store.save_session_state(
            "rev_other",
            {"state": "RUNNING", "step": 0, "metadata": {"cl": "99999999", "x": "1"}},
            workflow_name="address-review-local",
        )
        self.assertTrue(other_path.is_file())

        dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": conv,
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "tool_response": {"output": {"stdout": "ok (truncated)"}},
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertIn("rev_target", self.ledger_store.load(conv)["bound_workflow_state_ids"])
        self.assertNotIn("rev_other", self.ledger_store.load(conv)["bound_workflow_state_ids"])

        wf_store.save_session_state(
            "shape1",
            {"state": "RUNNING", "step": 1, "metadata": {}},
            workflow_name="create-commit",
        )
        dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": "conv-shape",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "emu-dev-cli workflow create-commit init"},
                },
                "tool_response": {
                    "content": [{"type": "text", "text": "Run --state=shape1 now"}]
                },
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertIn("shape1", self.ledger_store.load("conv-shape")["bound_workflow_state_ids"])

        snaps = PreToolSnapshotStore(base_dir=self.base_path / "harness")
        t0 = 1_700_000_000 * 1_000_000_000
        snaps.record(
            "conv-ttl-a", {}, "emu-dev-cli workflow create-commit init",
            "emu-dev-cli workflow create-commit init",
            pre_tool_state_ids=["x"], pre_tool_state_meta={"x": (1, 2)}, now_ns=t0,
        )
        snaps.record(
            "conv-ttl-b", {}, "emu-dev-cli workflow create-commit init",
            "emu-dev-cli workflow create-commit init",
            pre_tool_state_ids=["y"], pre_tool_state_meta={"y": (3, 4)}, now_ns=t0,
        )
        got_a = snaps.consume(
            "conv-ttl-a", {}, "emu-dev-cli workflow create-commit init",
            now_ns=t0 + 7199 * 1_000_000_000,
        )
        self.assertIsNotNone(got_a)
        assert got_a is not None
        self.assertEqual(got_a.pre_tool_state_ids, frozenset({"x"}))
        got_b = snaps.consume(
            "conv-ttl-b", {}, "emu-dev-cli workflow create-commit init",
            now_ns=t0 + 7199 * 1_000_000_000,
        )
        self.assertIsNotNone(got_b)
        assert got_b is not None
        self.assertEqual(got_b.pre_tool_state_ids, frozenset({"y"}))

    def test_dual_key_rewrite_denied_snapshot_isolation_and_non_hijacking(self) -> None:
        from commands.harness.session_binding import PreToolSnapshotStore
        from lib.workflow_state_summary import extract_workflow_summary
        from workflows.core.state_store import WorkflowStateStore

        wf_store = WorkflowStateStore(state_base_dir=self.workflow_state_root)

        wf_store.save_session_state(
            "term_wf",
            {"state": "RUNNING", "step": 1, "metadata": {}},
            workflow_name="create-commit",
        )
        self.assertEqual(
            dispatch_hook_event(
                HookEvent.PRE_INVOCATION.value,
                {"conversationId": ""},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            ),
            {},
        )
        self.assertEqual(
            dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": ""},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )["decision"],
            HookDecision.STOP.value,
        )

        for ro_cmd in (
            "emu-dev-cli workflow list",
            "emu-dev-cli workflow ui --no-browser",
            "emu-dev-cli workflow status",
            "emu-dev-cli workflow create-commit --help",
            "emu-dev-cli gerrit list",
            "emu-dev-cli gerrit stack",
        ):
            dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": "conv-ro",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": ro_cmd}},
                },
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )
            dispatch_hook_event(
                HookEvent.POST_TOOL.value,
                {
                    "conversationId": "conv-ro",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": ro_cmd}},
                    "result": "STATE-term_wf",
                },
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )
        self.assertEqual(self.ledger_store.load("conv-ro")["bound_workflow_state_ids"], [])
        self.assertEqual(self.ledger_store.load("conv-ro")["events"], [])

        snaps = PreToolSnapshotStore(base_dir=self.base_path / "harness")
        deny_out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-deny",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": 'git commit -m "wip" && emu-dev-cli workflow create-commit init'
                    },
                },
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(deny_out["decision"], HookDecision.DENY.value)
        self.assertIsNone(
            snaps.consume(
                "conv-deny",
                {},
                'git commit -m "wip" && emu-dev-cli workflow create-commit init',
            )
        )

        raw_cmd = "bazel test //a:b && emu-dev-cli workflow create-commit init"
        pre_rw = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-rw",
                "toolCall": {"name": "run_command", "args": {"CommandLine": raw_cmd}},
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(pre_rw["decision"], HookDecision.ALLOW.value)
        rewritten_cmd = pre_rw["overwrite"]["CommandLine"]
        self.assertNotEqual(rewritten_cmd, raw_cmd)

        fresh_path = wf_store.save_session_state(
            "fresh_rw",
            {"state": "RUNNING", "step": 1, "metadata": {}},
            workflow_name="create-commit",
        )
        dispatch_hook_event(
            HookEvent.POST_TOOL.value,
            {
                "conversationId": "conv-rw",
                "toolCall": {"name": "run_command", "args": {"CommandLine": raw_cmd}},
                "result": "ok (truncated stdout)",
            },
            store=self.ledger_store,
            state_root=self.workflow_state_root,
        )
        self.assertEqual(
            self.ledger_store.load("conv-rw")["bound_workflow_state_ids"],
            ["fresh_rw"],
        )
        self.assertIsNone(snaps.consume("conv-rw", {}, rewritten_cmd))
        self.assertEqual(
            extract_workflow_summary(
                self.workflow_state_root / "create-commit" / "STATE-term_wf.yaml"
            )["conversation_id"],  # type: ignore[index]
            "",
        )

        with mock.patch.dict(
            os.environ,
            {
                "EMU_DEV_CLI_CONVERSATION_ID": "",
                "JETSKI_CONVERSATION_ID": "",
                "ANTIGRAVITY_CONVERSATION_ID": "",
            },
            clear=False,
        ):
            loaded = wf_store.load_session_state("fresh_rw", workflow_name="create-commit")
            assert loaded is not None
            self.assertEqual(loaded.metadata.get("conversation_id"), "conv-rw")
            loaded["step"] = 2
            wf_store.save_session_state("fresh_rw", loaded, workflow_name="create-commit")
            after = extract_workflow_summary(fresh_path)
            assert after is not None
            self.assertEqual(after["conversation_id"], "conv-rw")
            self.assertEqual(after["step"], 2)

        bad_dir = self.workflow_state_root / "create-commit"
        (bad_dir / "STATE-corrupt.yaml").write_text(":::[unclosed\n", encoding="utf-8")
        (bad_dir / "STATE-list.yaml").write_text("- item1\n- item2\n", encoding="utf-8")
        (bad_dir / "STATE-huge.yaml").write_text("x" * 1_100_000, encoding="utf-8")
        self.assertEqual(
            dispatch_hook_event(
                HookEvent.PRE_INVOCATION.value,
                {"conversationId": "conv-malformed"},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            ),
            {},
        )
        self.assertEqual(
            dispatch_hook_event(
                HookEvent.STOP.value,
                {"conversationId": "conv-malformed"},
                store=self.ledger_store,
                state_root=self.workflow_state_root,
            )["decision"],
            HookDecision.STOP.value,
        )

    def test_gerrit_hook_global_flags_redaction_and_mutating_clis(self) -> None:
        human_policy = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        rw_out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-gerrit-global",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            "gerrit --host=https://android-review.googlesource.com "
                            "comments publish --change=123 --message \"--notify=OWNER\""
                        )
                    },
                },
            },
            store=self.ledger_store,
            actor_policy=auto_policy,
        )
        self.assertEqual(rw_out["decision"], HookDecision.ALLOW.value)
        self.assertIn(
            "comments publish --notify=OWNER --change=123",
            rw_out["overwrite"]["CommandLine"],
        )

        secret_out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-redact",
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            "gob-curl -X POST -d @/tmp/secret_body_tok "
                            "https://user:supersecret@android-review.googlesource.com/a/changes/1?tok=supersecret"
                        )
                    },
                },
            },
            store=self.ledger_store,
            actor_policy=human_policy,
        )
        self.assertEqual(secret_out["decision"], HookDecision.DENY.value)
        self.assertNotIn("secret_body_tok", secret_out["reason"])
        self.assertNotIn("supersecret", secret_out["reason"])

        for cmd in (
            "gerrit commit-message set --change=123 --message=hi",
            "critique mail --cl=123",
        ):
            out = dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": "conv-mut-cli",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                },
                store=self.ledger_store,
                actor_policy=human_policy,
            )
            self.assertEqual(out["decision"], HookDecision.DENY.value, msg=cmd)

        for pol, bypass_cmd in (
            (human_policy, 'curl -X POST "https://$HOST/a/changes/1/submit"'),
            (human_policy, 'curl -b "@$COOKIE" https://android-review.googlesource.com/a/changes/1'),
            (human_policy, "curl --$FLAG /tmp/curl_cfg.txt http://127.0.0.1:8080"),
            (human_policy, 'curl -X POST -H "Host: $TARGET" http://127.0.0.1:8080/a/changes/1'),
            (auto_policy, 'gerrit "$SUB" 123'),
            (auto_policy, 'gerrit comments "$ACT" --change=123'),
            (human_policy, 'git "--git-dir=$D" push goog HEAD:refs/for/main'),
            (human_policy, 'git "-cuser.email=$E" commit -m "wip"'),
            (human_policy, "git push {-v,-o} --help goog HEAD:refs/for/main"),
            (human_policy, "repo upload {-q,--topic} --help ."),
        ):
            out = dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": "conv-dyn-bypass",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": bypass_cmd}},
                },
                store=self.ledger_store,
                actor_policy=pol,
            )
            self.assertEqual(out["decision"], HookDecision.DENY.value, msg=bypass_cmd)

    def _init_upload_e2e_workspace(
        self, name: str
    ) -> tuple[Path, Path, str, str, str, ActorPolicy, Path]:
        from testlib.git_repo import TempGitRepo

        ws = self.base_path / name
        (ws / ".repo").mkdir(parents=True)
        repo_obj = TempGitRepo(
            ws / "tools" / "täst_中文_🚀", ref_format="files"
        ).init(
            initial_commit_msg="docs: Base\n\nBody.\n\nBug: 1\nTest: unit",
            initial_branch="main",
        )
        base_oid = repo_obj.head_sha()
        repo_obj.git.run_git(
            [
                "remote",
                "add",
                "goog",
                "https://googleplex-android.googlesource.com/platform/test",
            ],
            cwd=repo_obj.path,
            check=True,
        )
        repo_obj.update_ref("refs/remotes/goog/main", base_oid)
        repo_obj.update_ref("refs/remotes/goog/studio-main", base_oid)
        repo_obj.set_config("branch.main.remote", "goog")
        repo_obj.set_config("branch.main.merge", "refs/heads/main")
        c1 = repo_obj.commit_file(
            "a.py",
            "x = 1\n",
            "feat: One\n\nBody.\n\nBug: 1\nTest: unit",
        )
        c2 = repo_obj.commit_file(
            "b.py",
            "y = 2\n",
            "feat: Two\n\nBody.\n\nBug: 1\nTest: unit",
        )
        (ws / ".repo" / "manifest.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<manifest>\n"
            '  <remote name="goog" fetch="https://googleplex-android.googlesource.com/"/>\n'
            '  <default remote="goog" revision="main"/>\n'
            '  <project path="tools/täst_中文_🚀" name="platform/test"/>\n'
            "</manifest>\n",
            encoding="utf-8",
        )
        human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN,
            can_mutate_remote=False,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        cache = self.base_path / f"{name}_cache"
        return ws, repo_obj.path, base_oid, c1, c2, human, cache

    @staticmethod
    def _seed_clean_swarm_payload(
        repo: Path, commit: str, cache: Path, actor_policy: ActorPolicy
    ) -> None:
        from commands.harness.review_swarm import prepare_review_swarm_bundle

        bundle = prepare_review_swarm_bundle(
            commit=commit,
            repo_dir=repo,
            cache_root=cache,
            actor_policy=actor_policy,
        )
        out_dir = Path(bundle["output_dir"])
        (out_dir / bundle["verdict_filename"]).write_text(
            json.dumps({"notify": "OWNER", "comments": {}}), encoding="utf-8"
        )

    def test_upload_skip_env_does_not_bypass_range_resolution(self) -> None:
        from commands.harness.upload_guardrails import (
            evaluate_upload_command,
            resolve_command_repo_dir,
        )

        ws, proj, _, _, _, human, cache = self._init_upload_e2e_workspace(
            "ws_skip_täst_中文_🚀"
        )
        # Pre-subcommand `repo --no-pager upload` locates the project dir.
        self.assertEqual(
            resolve_command_repo_dir(
                "repo --no-pager upload --topic t tools/täst_中文_🚀",
                default_cwd=ws,
            ),
            proj.resolve(),
        )
        # `AEMU_SKIP_REVIEW_SWARM=1` must NOT bypass 0-refspec or missing project.
        with mock.patch.dict(os.environ, {"AEMU_SKIP_REVIEW_SWARM": "1"}):
            bad_zero = evaluate_upload_command(
                "git push --repo=goog",
                default_cwd=proj,
                review_swarm_cache_root=cache,
                actor_policy=human,
            )
            self.assertIsNotNone(bad_zero)
            assert bad_zero is not None
            self.assertFalse(bad_zero[0])
            self.assertIn("[UPLOAD_", bad_zero[1])
            bad_proj = evaluate_upload_command(
                "repo --no-pager upload bogus/missing",
                default_cwd=ws,
                review_swarm_cache_root=cache,
                actor_policy=human,
            )
            self.assertIsNotNone(bad_proj)
            assert bad_proj is not None
            self.assertFalse(bad_proj[0])
            self.assertIn("[UPLOAD_REPO_PROJECT_NOT_FOUND]", bad_proj[1])

            # `AEMU_SKIP_REVIEW_SWARM=1` must NOT bypass empty `git push` range refusal.
            with mock.patch(
                "commands.harness.upload_guardrails.resolve_upload_commit_ranges",
                return_value=(),
            ):
                empty_push = evaluate_upload_command(
                    "git push goog HEAD:refs/for/main",
                    default_cwd=proj,
                    review_swarm_cache_root=cache,
                    actor_policy=human,
                )
            self.assertIsNotNone(empty_push)
            assert empty_push is not None
            self.assertFalse(empty_push[0])
            self.assertIn(
                "Pass an explicit '<src>:refs/for/<branch>' refspec or "
                "configure 'remote.<name>.push'.",
                empty_push[1],
            )

    def test_upload_multi_refspec_and_zero_refspec_git_push_e2e(self) -> None:
        from commands.harness.upload_guardrails import evaluate_upload_command
        from testlib.git_repo import TempGitRepo

        _, proj, _, c1, c2, human, cache = self._init_upload_e2e_workspace(
            "ws_multi_täst_中文_🚀"
        )
        self._seed_clean_swarm_payload(proj, c2, cache, human)
        v_partial = evaluate_upload_command(
            "git push goog HEAD~1:refs/for/main HEAD:refs/for/studio-main",
            default_cwd=proj,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertIsNotNone(v_partial)
        assert v_partial is not None
        self.assertFalse(v_partial[0])

        self._seed_clean_swarm_payload(proj, c1, cache, human)
        v_multi_ok = evaluate_upload_command(
            "git push goog HEAD~1:refs/for/main HEAD:refs/for/studio-main",
            default_cwd=proj,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertTrue(v_multi_ok and v_multi_ok[0], msg=str(v_multi_ok))
        assert v_multi_ok is not None
        self.assertIn("2 target commits", v_multi_ok[1])

        # Valid 0-refspec via `remote.goog.push` passes with `--repo=goog`.
        TempGitRepo(proj).set_config(
            "remote.goog.push", "HEAD:refs/for/main%wip"
        )
        v_zero_ok = evaluate_upload_command(
            "git push --repo=goog",
            default_cwd=proj,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertTrue(v_zero_ok and v_zero_ok[0], msg=str(v_zero_ok))

    def test_upload_audit_reads_actor_policy_verdict_file_e2e(self) -> None:
        from commands.harness.upload_guardrails import evaluate_upload_command

        _, proj, _, _, c2, human, cache = self._init_upload_e2e_workspace(
            "ws_verdict_policy"
        )
        auto = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ADVISORY,
        )

        def evaluate(policy: ActorPolicy) -> tuple[bool, str]:
            verdict = evaluate_upload_command(
                "git push goog HEAD:refs/for/main",
                default_cwd=proj,
                review_swarm_cache_root=cache,
                actor_policy=policy,
            )
            self.assertIsNotNone(verdict)
            assert verdict is not None
            return verdict

        self._seed_clean_swarm_payload(proj, c2, cache, human)
        v_human = evaluate(human)
        self.assertTrue(v_human[0], msg=str(v_human))
        # A local-only verdict never satisfies an autonomous upload.
        v_auto_block = evaluate(auto)
        self.assertFalse(v_auto_block[0])
        self.assertIn("has not been audited", v_auto_block[1])

        self._seed_clean_swarm_payload(proj, c2, cache, auto)
        v_auto_ok = evaluate(auto)
        self.assertTrue(v_auto_ok[0], msg=str(v_auto_ok))

    def test_upload_non_head_ahead_branch_repo_upload_e2e(self) -> None:
        from commands.harness.upload_guardrails import evaluate_upload_command
        from testlib.git_repo import TempGitRepo

        ws, proj, base_oid, _, c2, human, cache = (
            self._init_upload_e2e_workspace("ws_branch_täst_中文_🚀")
        )
        self._seed_clean_swarm_payload(proj, c2, cache, human)
        repo_obj = TempGitRepo(proj)
        repo_obj.create_branch(
            "täst_中文_🚀", start_point=base_oid, checkout=True
        )
        c_topic = repo_obj.commit_file(
            "topic.py",
            "z = 3\n",
            "feat: Topic\n\nBody.\n\nBug: 1\nTest: unit",
        )
        repo_obj.git.run_git(["checkout", "main"], cwd=proj, check=True)
        v_branch_deny = evaluate_upload_command(
            "repo --no-pager upload tools/täst_中文_🚀",
            default_cwd=ws,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertIsNotNone(v_branch_deny)
        assert v_branch_deny is not None
        self.assertFalse(v_branch_deny[0])
        self._seed_clean_swarm_payload(proj, c_topic, cache, human)
        v_branch_ok = evaluate_upload_command(
            "repo --no-pager upload tools/täst_中文_🚀",
            default_cwd=ws,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertTrue(v_branch_ok and v_branch_ok[0], msg=str(v_branch_ok))
        assert v_branch_ok is not None
        self.assertIn("2 target commits", v_branch_ok[1])

    def test_upload_bare_repo_projects_gitdir_audits_directly_e2e(self) -> None:
        from commands.harness.review_targets import resolve_git_repo_dir
        from commands.harness.upload_guardrails import evaluate_upload_command
        from testlib.git_repo import TempGitRepo

        ws, proj, _, _, c2, human, cache = self._init_upload_e2e_workspace(
            "ws_bare_gitdir"
        )
        # Clone a bare repo under `<ws>/.repo/projects/tools/demo.git` with no
        # `tools/demo/.git` checkout; `resolve_git_repo_dir` must inspect
        # `demo.git` directly instead of falling back to `proj` (`tools/...`).
        demo_git = ws / ".repo" / "projects" / "tools" / "demo.git"
        demo_git.parent.mkdir(parents=True, exist_ok=True)
        TempGitRepo(proj).git.run_git(
            ["clone", "--bare", str(proj), str(demo_git)],
            cwd=ws,
            check=True,
        )
        base_oid = TempGitRepo(proj).git.rev_parse(
            "HEAD~2", cwd=proj, check=True
        )
        TempGitRepo(proj).git.run_git(
            [
                "--git-dir",
                str(demo_git),
                "remote",
                "add",
                "goog",
                "sso://googleplex-android/platform/demo",
            ],
            cwd=ws,
            check=True,
        )
        TempGitRepo(proj).git.run_git(
            [
                "--git-dir",
                str(demo_git),
                "update-ref",
                "refs/remotes/goog/main",
                base_oid,
            ],
            cwd=ws,
            check=True,
        )
        self.assertEqual(resolve_git_repo_dir(demo_git), demo_git.resolve())

        v_block = evaluate_upload_command(
            f'git --git-dir="{demo_git}" push goog HEAD:refs/for/main',
            default_cwd=ws,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertIsNotNone(v_block)
        assert v_block is not None
        self.assertFalse(v_block[0])
        self.assertIn(str(demo_git.resolve()), v_block[1])

        self._seed_clean_swarm_payload(demo_git, c2, cache, human)
        v_ok = evaluate_upload_command(
            f'git --git-dir="{demo_git}" push goog HEAD:refs/for/main',
            default_cwd=ws,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertTrue(v_ok and v_ok[0], msg=str(v_ok))

        # Orphaned linked-worktree gitdir also audits directly via `--git-dir`.
        wt_dir = TempGitRepo(proj).add_worktree(
            ws / "orphan_wt", branch="wt-orphan", start_point=c2
        )
        wt_sha = TempGitRepo(wt_dir).commit_file(
            "wt.py",
            "w = 1\n",
            "feat: WT commit\n\nBody.\n\nBug: 1\nTest: unit",
        )
        wt_gd = Path(
            (wt_dir / ".git")
            .read_text(encoding="utf-8")
            .split("gitdir:", 1)[1]
            .strip()
        ).resolve()
        (wt_dir / ".git").unlink()
        self.assertEqual(resolve_git_repo_dir(wt_gd), wt_gd)
        # Symlinked and relative paths to orphaned worktree gitdir also resolve.
        from commands.harness.review_targets import _probe_bare_or_gitdir

        sym_wt_gd = ws / "sym_orphan_wt_gd"
        os.symlink(wt_gd, sym_wt_gd)
        self.assertEqual(_probe_bare_or_gitdir(sym_wt_gd), wt_gd)
        self.assertEqual(resolve_git_repo_dir(sym_wt_gd), wt_gd)
        orig_cwd = os.getcwd()
        try:
            os.chdir(ws)
            self.assertEqual(
                _probe_bare_or_gitdir(Path("sym_orphan_wt_gd")), wt_gd
            )
        finally:
            os.chdir(orig_cwd)
        self._seed_clean_swarm_payload(wt_gd, wt_sha, cache, human)
        v_wt_ok = evaluate_upload_command(
            f'git --git-dir="{wt_gd}" push goog HEAD:refs/for/main',
            default_cwd=ws,
            review_swarm_cache_root=cache,
            actor_policy=human,
        )
        self.assertTrue(v_wt_ok and v_wt_ok[0], msg=str(v_wt_ok))

    def test_post_tool_test_sleep_advisory_non_blocking(self) -> None:
        conv_id = "conv-test-sleep-advisory"
        write_payload = {
            "conversationId": conv_id,
            "toolCall": {
                "name": "write_file",
                "args": {
                    "Path": "/work/repo/tests/sample_测试_🚀_é_test.py",
                    "Content": "import time\ndef test_wait():\n    time.sleep(0.5)\n",
                },
            },
            "result": "Created file.",
            "error": "",
        }
        pre = dispatch_hook_event(
            HookEvent.PRE_TOOL.value, write_payload, store=self.ledger_store
        )
        post = dispatch_hook_event(
            HookEvent.POST_TOOL.value, write_payload, store=self.ledger_store
        )
        self.assertEqual(pre, {"decision": HookDecision.ALLOW.value})
        advisory = post["overwriteResult"]
        self.assertIn("[AEMU Harness Code Advisory]", advisory)
        self.assertIn("test sleep (time.sleep)", advisory)
        self.assertNotIn("Blocked by", advisory)

        # Production file and comment-only test file emit no test-sleep advisory.
        for path_str, content in (
            ("/work/repo/src/worker.py", "import time\ntime.sleep(0.5)\n"),
            ("/work/repo/tests/clean_test.py", "# Avoid time.sleep(1) in tests.\nassert True\n"),
        ):
            empty_post = dispatch_hook_event(
                HookEvent.POST_TOOL.value,
                {
                    "conversationId": conv_id,
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": path_str, "Content": content},
                    },
                    "result": "Created file.",
                    "error": "",
                },
                store=self.ledger_store,
            )
            self.assertEqual(empty_post, {}, path_str)


if __name__ == "__main__":
    unittest.main()
