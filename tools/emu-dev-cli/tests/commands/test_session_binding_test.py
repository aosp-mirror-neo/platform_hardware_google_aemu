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
"""Comprehensive unit tests for session binding, snapshots, backfill, and ledger."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock

from commands.harness import ledger as ledger_mod
from commands.harness import session_binding as sb
from commands.harness import workflow_cli_parser as parser_mod
from commands.harness import workflow_snapshots as snap_mod
from commands.harness import workflow_state_backfill as backfill_mod
from commands.harness import workflow_yaml_patch as yaml_patch_mod
from commands.harness.constants import (
    HookDecision,
    LedgerEventKind,
    MAX_STOP_CONTINUATIONS,
)
from commands.harness.ledger import (
    SessionLedgerStore,
    append_ledger_event,
    exclusive_file_lock,
    get_harness_base_dir,
    sanitize_conversation_id,
)
from lib.path_utils import read_json_dict
from lib.workflow_execution_lease import SessionExecutionLease
from lib.workflow_lease_os import (
    atomic_write_json_0600,
    companion_path,
    flock_fd,
    open_lock_fd,
)
from lib.workflow_state_summary import (
    COMPANION_SUFFIXES,
    MAX_STATE_YAML_BYTES,
    STATE_LOCK_SUFFIX,
    SUMMARY_SUFFIX,
    WorkflowSummaryRecord,
    extract_workflow_summary,
    parse_yaml_state_text,
)
from workflows.core.state_store import (
    WorkflowStateStore,
    load_state_file_atomic,
    save_state_file_atomic,
)


def _write_state_yaml(
    state_root: Path,
    workflow_name: str,
    state_id: str,
    yaml_text: str,
    *,
    write_summary: bool = False,
) -> Path:
    """Writes raw YAML directly to `<state_root>/<workflow_name>/STATE-<id>.yaml`."""
    wf_dir = state_root / workflow_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    path = wf_dir / f"STATE-{state_id}.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    if write_summary:
        summary = extract_workflow_summary(path)
        if summary is not None:
            record = WorkflowSummaryRecord(
                state=summary["state"],
                step=summary["step"],
                retries=summary["retries"],
                stuck_reason=summary["stuck_reason"],
                conversation_id=summary["conversation_id"],
                created_at_ns=summary["created_at_ns"],
                yaml_mtime_ns=summary["yaml_mtime_ns"],
                yaml_size_bytes=summary["yaml_size_bytes"],
                has_call_stack=summary["has_call_stack"],
                is_sub_workflow=summary["is_sub_workflow"],
            )
            atomic_write_json_0600(companion_path(path, SUMMARY_SUFFIX),
                                   record.to_dict())
    return path


class LedgerLockingAndPersistenceTest(unittest.TestCase):
    """Covers `exclusive_file_lock`, `SessionLedgerStore`, and event stats."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ledger_lock_test_")
        self.addCleanup(tmp.cleanup)
        self.base_dir = Path(tmp.name)
        self.store = SessionLedgerStore(base_dir=self.base_dir / "harness")

    def test_sanitize_and_base_dir_helpers(self) -> None:
        self.assertEqual(sanitize_conversation_id(None), "default")
        self.assertEqual(sanitize_conversation_id("   "), "default")
        self.assertEqual(sanitize_conversation_id("!!!"), "default")
        self.assertEqual(sanitize_conversation_id("conv_a-1!"), "conv_a-1")

        env_dir = self.base_dir / "env_harness"
        with mock.patch.dict(os.environ,
                             {"EMU_DEV_CLI_HARNESS_DIR": str(env_dir)}):
            self.assertEqual(get_harness_base_dir(), env_dir)
        expected_dir = self.base_dir / ".cache" / "emu-dev-cli" / "harness"
        real_chmod = os.chmod

        def _fail_target_chmod(
            target: Any,
            mode: int,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            if Path(target) == expected_dir:
                raise OSError("ro")
            real_chmod(target, mode, *args, **kwargs)

        with (
                mock.patch.dict(os.environ, {"EMU_DEV_CLI_HARNESS_DIR": ""}),
                mock.patch.object(Path, "home", return_value=self.base_dir),
                mock.patch.object(os, "chmod", side_effect=_fail_target_chmod),
        ):
            resolved = get_harness_base_dir()
        self.assertEqual(resolved, expected_dir)

    def test_exclusive_file_lock_retry_and_timeout(self) -> None:
        lock_file = self.base_dir / "locks" / "contention.lock"
        # First acquisition creates a 1-byte lock file and succeeds.
        with exclusive_file_lock(lock_file):
            self.assertEqual(lock_file.stat().st_size, 1)

        # Hold the OS lock via a separate descriptor to force contention timeout.
        holder_fd = open_lock_fd(lock_file, create=True)
        self.assertTrue(flock_fd(holder_fd, acquire=True, shared=False))
        try:
            with self.assertRaises(TimeoutError) as err_ctx:
                with exclusive_file_lock(lock_file, timeout_sec=0.02):
                    pass  # pragma: no cover
            err_text = str(err_ctx.exception)
            self.assertIn("0.02s", err_text)
            self.assertIn(str(lock_file), err_text)
            self.assertIn("exclusive file lock", err_text)

            # Release the holder lock from a background thread during retry loop.
            def _release_soon() -> None:
                time.sleep(0.015)
                flock_fd(holder_fd, acquire=False)

            t = threading.Thread(target=_release_soon)
            t.start()
            with exclusive_file_lock(lock_file, timeout_sec=1.0):
                pass
            t.join()
        finally:
            flock_fd(holder_fd, acquire=False)
            os.close(holder_fd)

    def test_load_save_mutate_events_list_and_clear(self) -> None:
        conv = "conv-ledger-1"
        # Absent ledger initializes defaults.
        fresh = self.store.load(conv)
        self.assertEqual(fresh["bound_workflow_state_ids"], [])
        self.assertEqual(fresh["pending_workflow_launches"], [])
        self.assertIsNone(fresh["last_continued_watermark"])

        # Corrupt and non-dict JSON files fall back to defaults safely.
        self.store.ledger_path(conv).write_text("{corrupt", encoding="utf-8")
        self.assertEqual(self.store.load(conv)["stop_continuations"], 0)
        self.store.ledger_path(conv).write_text("[]", encoding="utf-8")
        self.assertEqual(self.store.load(conv)["stop_continuations"], 0)

        # Returning False from mutate skips disk write.
        self.store.ledger_path(conv).unlink()
        self.store.mutate(conv, lambda _l: False)
        self.assertFalse(self.store.ledger_path(conv).exists())

        # Exercise all LedgerEventKind stat increments & event trimming.
        for kind in (
                LedgerEventKind.GUARDRAIL_BLOCKED,
                LedgerEventKind.CODE_GUARDRAIL_BLOCKED,
                LedgerEventKind.GUARDRAIL_ALLOWED,
                LedgerEventKind.COMMAND_REWRITTEN,
                LedgerEventKind.DIAGNOSTIC_INJECTED,
                LedgerEventKind.CONCURRENCY_TEST_WARNING,
                LedgerEventKind.CODE_ADVISORY_ISSUED,
                LedgerEventKind.WORKFLOW_UPDATED,
        ):
            self.store.record_event(conv, kind, f"msg-{kind.value}")
        ledger = self.store.register_emulator_launch(conv, "avd1", "launch")
        # Duplicate AVD launch does not duplicate active_emulators entry.
        ledger = self.store.register_emulator_launch(conv, "avd1", "launch")
        self.assertEqual(len(ledger["active_emulators"]), 1)
        self.assertEqual(ledger["stats"]["emulators_launched"], 2)
        ledger = self.store.register_emulator_teardown(conv, "kill")
        self.assertEqual(ledger["active_emulators"], [])

        # Trim events beyond MAX_LEDGER_EVENTS on save.
        for idx in range(60):
            append_ledger_event(ledger, LedgerEventKind.WORKFLOW_UPDATED,
                                f"e{idx}", {"i": idx})
        self.store.save(conv, ledger)
        reloaded = self.store.load(conv)
        self.assertEqual(len(reloaded["events"]), ledger_mod.MAX_LEDGER_EVENTS)

        # list_all_ledgers ignores dotfiles, .lock files, and non-dict JSON.
        (self.store.sessions_dir / ".hidden.json").write_text("{}",
                                                              encoding="utf-8")
        (self.store.sessions_dir / "bad.json").write_text("[]",
                                                          encoding="utf-8")
        listed = self.store.list_all_ledgers()
        self.assertEqual([d["conversation_id"] for d in listed], [conv])

        # clear(conv) removes .json while keeping .lock sentinel intact.
        self.assertTrue(self.store.lock_path(conv).is_file())
        self.assertEqual(self.store.clear(conv), 1)
        self.assertFalse(self.store.ledger_path(conv).exists())
        self.assertTrue(self.store.lock_path(conv).is_file())
        self.assertEqual(self.store.clear(conv), 0)

        # clear(None) removes all non-dot .json ledgers and keeps .lock files.
        self.store.record_event("c1", LedgerEventKind.WORKFLOW_UPDATED, "a")
        self.store.record_event("c2", LedgerEventKind.WORKFLOW_UPDATED, "b")
        removed = self.store.clear()
        self.assertGreaterEqual(removed, 2)
        self.assertEqual(self.store.list_all_ledgers(), [])
        self.assertTrue(self.store.lock_path("c1").is_file())

        # Missing sessions_dir returns [] / 0 cleanly.
        empty_store = SessionLedgerStore(base_dir=self.base_dir / "missing")
        empty_store.sessions_dir.rmdir()
        self.assertEqual(empty_store.list_all_ledgers(), [])
        self.assertEqual(empty_store.clear(), 0)


class WorkflowCliParserTest(unittest.TestCase):
    """Covers CLI detection, payload output extraction, and async detection."""

    def test_detect_mutating_workflow_and_gerrit_resume_commands(self) -> None:
        self.assertIsNone(parser_mod.detect_mutating_workflow_invocation(""))
        self.assertIsNone(parser_mod.detect_mutating_workflow_invocation("   "))
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(
                'echo "emu-dev-cli workflow create-commit init"'))
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(
                "emu-dev-cli --version workflow create-commit init"))
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(
                "emu-dev-cli --help"))
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation("emu-dev-cli"))
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(
                "emu-dev-cli workflow"))
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(
                "python3 -m unittest tests/harness_test.py"))

        # Read-only & help invocations are strictly excluded.
        for readonly_cmd in (
                "emu-dev-cli workflow list",
                "emu-dev-cli --json workflow ui --port 8080",
                "emu-dev-cli workflow status",
                "emu-dev-cli workflow show",
                "emu-dev-cli workflow delete --state abc",
                "emu-dev-cli workflow create-commit --help",
                "emu-dev-cli workflow create-commit -h",
                "emu-dev-cli gerrit list",
                "emu-dev-cli gerrit comments 123",
                "emu-dev-cli gerrit ui",
                "emu-dev-cli gerrit wait 123",
                "emu-dev-cli gerrit stack",
                "emu-dev-cli gerrit resume --help",
                "emu-dev-cli gerrit",
                "emu-dev-cli status",
        ):
            self.assertIsNone(
                parser_mod.detect_mutating_workflow_invocation(readonly_cmd),
                msg=readonly_cmd,
            )

        # Pre-subcommand global flags, env wrappers, and python launchers.
        inv1 = parser_mod.detect_mutating_workflow_invocation(
            "cd /repo && FOO=1 env -u BAR -i BAZ=2 python3 -u "
            "/opt/emu/src/__main__.py --json -v --log-file /tmp/x.log "
            "workflow create-commit init --repo .")
        self.assertIsNotNone(inv1)
        assert inv1 is not None
        self.assertEqual(inv1.kind, "workflow_run")
        self.assertEqual(inv1.workflow_name, "create-commit")
        self.assertEqual(inv1.workflow_family, ("create-commit",))
        self.assertFalse(inv1.is_resume)

        # Windows executable + `--` separator + `--state=STATE-id`.
        inv2 = parser_mod.detect_mutating_workflow_invocation(
            r'C:\bin\emu-dev-cli.exe --log-file=/tmp/y.log -x '
            "workflow create-commit -- --state=STATE-abc123")
        assert inv2 is not None
        self.assertEqual(inv2.kind, "workflow_resume")
        self.assertEqual(inv2.explicit_state_id, "abc123")
        self.assertTrue(inv2.is_resume)

        # workflow approve and workflow resume (with and without --workflow).
        inv_app = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli workflow approve --state s1 --workflow create-commit "
            "--feedback '-h ok'")
        assert inv_app is not None
        self.assertEqual(inv_app.kind, "workflow_approve")
        self.assertEqual(inv_app.workflow_family, ("create-commit",))
        self.assertEqual(inv_app.explicit_state_id, "s1")

        inv_res = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli workflow resume --state s2")
        assert inv_res is not None
        self.assertEqual(inv_res.kind, "workflow_resume")
        self.assertEqual(inv_res.workflow_family, ())
        self.assertEqual(inv_res.explicit_state_id, "s2")

        # gerrit resume with URL, shortlink, Change-Id, HEAD, and --state.
        inv_g_url = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli --json gerrit resume --no-wake "
            "https://googleplex-android-review.git.corp.google.com/c/aemu/+/43965368"
        )
        assert inv_g_url is not None
        self.assertEqual(inv_g_url.kind, "gerrit_resume")
        self.assertEqual(inv_g_url.target_cl, "43965368")
        self.assertEqual(inv_g_url.workflow_family,
                         parser_mod.GERRIT_RESUME_WORKFLOW_FAMILY)

        inv_g_short = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli gerrit resume ag/98765")
        assert inv_g_short is not None
        self.assertEqual(inv_g_short.target_cl, "98765")

        inv_g_head = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli gerrit resume HEAD")
        assert inv_g_head is not None
        self.assertEqual(inv_g_head.target_cl, "")

        inv_g_cid = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli gerrit resume Ideadbeef1234 --state st9")
        assert inv_g_cid is not None
        self.assertEqual(inv_g_cid.target_cl, "Ideadbeef1234")
        self.assertEqual(inv_g_cid.explicit_state_id, "st9")

        # Unbalanced quote falls back to whitespace split without raising,
        # and POSIX-escaped quote with backslash falls back safely on win retry.
        inv_quote = parser_mod.detect_mutating_workflow_invocation(
            'emu-dev-cli workflow create-commit --prompt "unclosed')
        assert inv_quote is not None
        self.assertEqual(inv_quote.workflow_name, "create-commit")
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(r'echo "a \" b"'))

    def test_output_extraction_state_ids_and_async_detection(self) -> None:
        # Multi-shape nested output extraction and depth clamping.
        deep: Any = "too-deep"
        for _ in range(10):
            deep = {"output": deep}
        self.assertEqual(parser_mod.extract_tool_output_text({"result": deep}),
                         "")
        self.assertEqual(parser_mod.extract_tool_output_text({"result": 123}),
                         "")
        self.assertEqual(
            parser_mod.extract_tool_output_text({"stdout": "top-stdout"}),
            "top-stdout",
        )
        multi = {
            "result": {
                "stdout": "line1",
                "stderr": "STATE-id1.yaml"
            },
            "tool_response": {
                "content": [
                    {
                        "type": "text",
                        "text": "Resumed session id2"
                    },
                    {
                        "message": '{"state_id": "id3"}'
                    },
                ]
            },
        }
        extracted = parser_mod.extract_tool_output_text(multi)
        self.assertIn("line1", extracted)
        self.assertEqual(
            parser_mod.extract_state_ids_from_text(extracted),
            ["id1", "id3", "id2"],
        )
        self.assertEqual(parser_mod.extract_state_ids_from_text(""), [])
        self.assertEqual(
            parser_mod.extract_state_ids_from_text(
                "--state=../evil (state=good_1)"),
            ["good_1"],
        )

        # Correlation ID extraction from payload and toolCall.
        self.assertEqual(
            parser_mod.extract_correlation_id({"tool_use_id": "u1"}), "u1")
        self.assertEqual(
            parser_mod.extract_correlation_id({"toolCall": {
                "id": "tc1"
            }}), "tc1")
        self.assertEqual(parser_mod.extract_correlation_id({}), "")

        # Async backgrounded vs synchronous failure/completion detection.
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({"result": ""}))
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({
                "error": "exit status 1",
                "result": "running in background",
            }))
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({
                "result": {
                    "is_error": True,
                    "backgrounded": True
                },
            }))
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({
                "result": {
                    "error": "boom",
                    "backgrounded": True
                },
            }))
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({
                "tool_response": {
                    "output": {
                        "exit_code": 1,
                        "running": True
                    }
                },
            }))
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({
                "result": {
                    "status": "completed",
                    "task_id": "t1"
                },
            }))
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({
                "result": "Command exited with code 0.\nrunning in background",
            }))
        self.assertTrue(
            parser_mod.is_async_backgrounded_tool_response({
                "result": {
                    "backgrounded": True
                },
            }))
        self.assertTrue(
            parser_mod.is_async_backgrounded_tool_response({
                "tool_response": {
                    "status": "running"
                },
            }))
        self.assertTrue(
            parser_mod.is_async_backgrounded_tool_response({
                "result": {
                    "command_id": "cmd-1"
                },
            }))
        self.assertTrue(
            parser_mod.is_async_backgrounded_tool_response({
                "result":
                    "Command is still running in the background (TaskId: t1).",
            }))


class SnapshotStoreAndBackfillTest(unittest.TestCase):
    """Covers `PreToolSnapshotStore`, `PendingWorkflowLaunchLease`, and backfill."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="snap_backfill_test_")
        self.addCleanup(tmp.cleanup)
        self.base_dir = Path(tmp.name)
        self.store = SessionLedgerStore(base_dir=self.base_dir / "harness")
        self.state_root = self.base_dir / "state"
        self.state_root.mkdir(parents=True, exist_ok=True)

    def test_snapshot_store_dual_key_ttl_eviction_and_isolation(self) -> None:
        snap_store = snap_mod.PreToolSnapshotStore(self.base_dir / "harness",
                                                   max_entries=2,
                                                   ttl_sec=7200)
        t0 = 1_700_000_000 * 1_000_000_000

        # Dual-key registration when call_id is absent and command was rewritten.
        raw_cmd = "bazel test //a:b && emu-dev-cli workflow create-commit init"
        eff_cmd = ("bazel test --test_output=errors //a:b && "
                   "emu-dev-cli workflow create-commit init")
        entry = snap_store.record(
            "conv-A",
            {},
            raw_cmd,
            eff_cmd,
            pre_tool_state_ids=["old1"],
            pre_tool_state_meta={"old1": (100, 50)},
            tool_start_ns=t0,
            now_ns=t0,
        )
        self.assertEqual(entry.pre_tool_state_ids, frozenset({"old1"}))

        # Sibling conversation cannot see conv-A's snapshot.
        self.assertIsNone(
            snap_store.consume("conv-B", {}, eff_cmd, now_ns=t0 + 1000))

        # Alive across 7199s (2h - 1s); consuming via raw_cmd evicts eff_cmd too.
        got = snap_store.consume("conv-A", {},
                                 raw_cmd,
                                 now_ns=t0 + 7199 * 1_000_000_000)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got.entry_id, entry.entry_id)
        self.assertIsNone(
            snap_store.consume("conv-A", {},
                               eff_cmd,
                               now_ns=t0 + 7199 * 1_000_000_000))

        # Call-ID isolation, replacement of duplicate key, max_entries eviction,
        # and TTL expiration pruning.
        snap_store.record(
            "conv-A",
            {"call_id": "c1"},
            raw_cmd,
            raw_cmd,
            pre_tool_state_ids=[],
            pre_tool_state_meta={},
            now_ns=t0,
        )
        # Replacing same call_id cleans prior entry cleanly.
        snap_store.record(
            "conv-A",
            {"call_id": "c1"},
            raw_cmd,
            raw_cmd,
            pre_tool_state_ids=["replaced"],
            pre_tool_state_meta={},
            now_ns=t0 + 10,
        )
        snap_store.record(
            "conv-A",
            {"call_id": "c2"},
            raw_cmd,
            raw_cmd,
            pre_tool_state_ids=["s2"],
            pre_tool_state_meta={},
            now_ns=t0 + 20,
        )
        # Third entry evicts oldest (c1) because max_entries=2.
        snap_store.record(
            "conv-A",
            {"call_id": "c3"},
            raw_cmd,
            raw_cmd,
            pre_tool_state_ids=["s3"],
            pre_tool_state_meta={},
            now_ns=t0 + 30,
        )
        self.assertIsNone(
            snap_store.consume("conv-A", {"call_id": "c1"},
                               raw_cmd,
                               now_ns=t0 + 40))

        # Inject both a dangling index entry and an unlisted alias for an active
        # entry, verifying pruning cleans both cleanly.
        disk = read_json_dict(snap_store.store_path)
        assert disk is not None
        active_eid = next(iter(disk["entries"]))
        disk["index"]["unlisted-alias"] = active_eid
        disk["index"]["dangling-key"] = "nonexistent-id"
        atomic_write_json_0600(snap_store.store_path, disk)
        self.assertIsNone(
            snap_store.consume(
                "conv-A",
                {"call_id": "c2"},
                raw_cmd,
                now_ns=t0 + 7205 * 1_000_000_000,
            ))
        after = read_json_dict(snap_store.store_path)
        assert after is not None
        self.assertEqual(after["entries"], {})
        self.assertEqual(after["index"], {})

        # PendingWorkflowLaunchLease validation branches.
        self.assertIsNone(snap_mod.PendingWorkflowLaunchLease.from_dict("bad"))
        self.assertIsNone(
            snap_mod.PendingWorkflowLaunchLease.from_dict({"expires_at_ns": 0}))
        self.assertEqual(snap_mod._parse_state_meta_map("not-a-map"), {})
        self.assertEqual(snap_mod._parse_state_meta_map({"a": [1]}), {})

    def test_yaml_injection_variants_and_atomic_backfill(self) -> None:
        # Exercise inline-comment helper directly.
        self.assertEqual(backfill_mod._strip_yaml_inline_comment(""), "")
        self.assertEqual(backfill_mod._strip_yaml_inline_comment('"a # b"'),
                         '"a # b"')
        self.assertEqual(backfill_mod._strip_yaml_inline_comment("# only"), "")
        self.assertEqual(backfill_mod._strip_yaml_inline_comment("{a: 1} # c"),
                         "{a: 1}")
        self.assertEqual(
            backfill_mod._strip_yaml_inline_comment("null # comment"), "null")
        self.assertEqual(backfill_mod._strip_yaml_inline_comment("plain"),
                         "plain")

        cases = [
            # 1. Standard block metadata with nested block scalar & 4-space indent.
            (
                "block4",
                "state: RUNNING\nstep: 1\nstuck_reason: |\n  metadata:\n"
                "    conversation_id: fake\nmetadata:\n  # comment\n\n"
                "    repo: /tmp/a\nnext_key: 1\n",
            ),
            # 2. Existing empty conversation_id with multiline continuation.
            (
                "empty_conv",
                "state: RUNNING\nstep: 0\nmetadata:\n"
                '  conversation_id:\n    ""\n  repo: /tmp/b\n',
            ),
            # 3. Empty inline flow & null metadata.
            ("empty_flow", "state: RUNNING\nstep: 0\nmetadata: {}\n"),
            ("null_meta", "state: RUNNING\nstep: 0\nmetadata: null\n"),
            # 4. Non-empty flow metadata with and without conversation_id.
            ("flow_add", 'state: RUNNING\nstep: 0\nmetadata: {cl: "42"}\n'),
            (
                "flow_rep",
                'state: RUNNING\nstep: 0\nmetadata: {cl: "42", conversation_id: ""}\n',
            ),
            # 5. Missing metadata at EOF and before `...` document end marker.
            ("no_meta_eof", "state: RUNNING\nstep: 2\n"),
            ("no_meta_end", "state: RUNNING\nstep: 2\n...\n"),
        ]
        for sid, yaml_text in cases:
            path = _write_state_yaml(
                self.state_root,
                "create-commit",
                sid,
                yaml_text,
                write_summary=True,
            )
            before_summary = extract_workflow_summary(path)
            assert before_summary is not None
            before_created = before_summary["created_at_ns"]

            ok = backfill_mod.backfill_workflow_conversation_id(
                path,
                "conv:测试_🚀_é",
            )
            self.assertTrue(ok, msg=sid)

            # Summary cache matches exact committed stat (no self-invalidation).
            summary_path = companion_path(path, SUMMARY_SUFFIX)
            rec = WorkflowSummaryRecord.from_dict(read_json_dict(summary_path))
            assert rec is not None
            self.assertTrue(rec.matches_stat(os.stat(path)), msg=sid)
            self.assertEqual(rec.conversation_id, "conv:测试_🚀_é", msg=sid)
            self.assertEqual(rec.created_at_ns, before_created, msg=sid)

            # Deleting .summary.json proves live YAML carries conversation_id too.
            summary_path.unlink()
            live = extract_workflow_summary(path)
            assert live is not None
            self.assertEqual(live["conversation_id"], "conv:测试_🚀_é", msg=sid)

        # Idempotent backfill with missing summary resyncs summary; already
        # synced returns True without rewriting; foreign owner is rejected.
        p_idemp = self.state_root / "create-commit" / "STATE-block4.yaml"
        self.assertTrue(
            backfill_mod.backfill_workflow_conversation_id(
                p_idemp, "conv:测试_🚀_é"))
        self.assertTrue(
            backfill_mod.backfill_workflow_conversation_id(
                p_idemp, "conv:测试_🚀_é"))
        self.assertFalse(
            backfill_mod.backfill_workflow_conversation_id(
                p_idemp, "conv-OTHER"))

        # Empty conversation_id, missing file, malformed YAML, and read error.
        self.assertFalse(
            backfill_mod.backfill_workflow_conversation_id(p_idemp, "  "))
        self.assertFalse(
            backfill_mod.backfill_workflow_conversation_id(
                self.state_root / "missing.yaml", "conv-1"))
        bad_yaml = _write_state_yaml(self.state_root, "create-commit", "bad",
                                     "- not a mapping\n")
        self.assertFalse(
            backfill_mod.backfill_workflow_conversation_id(bad_yaml, "conv-1"))
        unreadable = _write_state_yaml(self.state_root, "create-commit", "ro",
                                       "state: RUNNING\nstep: 0\n")
        real_read_text = Path.read_text

        def _fail_on_target(self_path: Path, *args: Any, **kwargs: Any) -> str:
            if self_path == unreadable:
                raise OSError("read failed")
            return real_read_text(self_path, *args, **kwargs)

        with (
                mock.patch.object(
                    backfill_mod,
                    "load_yaml_state_dict",
                    return_value={
                        "state": "RUNNING",
                        "step": 0
                    },
                ),
                mock.patch.object(Path, "read_text", _fail_on_target),
        ):
            self.assertFalse(
                backfill_mod.backfill_workflow_conversation_id(
                    unreadable, "conv-1"))


class SessionBindingAndStopOrchestrationTest(unittest.TestCase):
    """Covers binding predicates, CL matching, lease resolution, and Stop."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="session_binding_test_")
        self.addCleanup(tmp.cleanup)
        self.base_dir = Path(tmp.name)
        self.store = SessionLedgerStore(base_dir=self.base_dir / "harness")
        self.state_root = self.base_dir / "state"
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.wf_store = WorkflowStateStore(state_base_dir=self.state_root)

    def test_is_workflow_bound_to_session_truth_table(self) -> None:
        self.assertTrue(
            sb.is_workflow_bound_to_session(
                {
                    "state_id": "s1",
                    "conversation_id": "c1"
                }, "c1", []))
        self.assertFalse(
            sb.is_workflow_bound_to_session(
                {
                    "state_id": "s1",
                    "conversation_id": "c1"
                }, "c2", ["s1"]))
        self.assertFalse(
            sb.is_workflow_bound_to_session(
                {
                    "state_id": "s1",
                    "conversation_id": "c1"
                }, "", ["s1"]))
        self.assertFalse(
            sb.is_workflow_bound_to_session(
                {
                    "state_id": "s1",
                    "conversation_id": ""
                }, "", []))
        self.assertTrue(
            sb.is_workflow_bound_to_session(
                {
                    "state_id": "s1",
                    "conversation_id": ""
                }, "", ["s1"]))
        self.assertFalse(
            sb.is_workflow_bound_to_session(
                {
                    "state_id": "s1",
                    "conversation_id": ""
                }, "c1", []))
        self.assertTrue(
            sb.is_workflow_bound_to_session(
                {
                    "state_id": "s1",
                    "conversation_id": ""
                }, "c1", ["s1"]))

    def test_target_cl_matching_via_yaml_queue_and_text_fallback(self) -> None:
        # YAML metadata.cl match.
        p1 = self.wf_store.save_session_state(
            "cl1",
            {
                "state": "RUNNING",
                "step": 0,
                "metadata": {
                    "cl": "43965368"
                }
            },
            workflow_name="address-review",
        )
        self.assertTrue(backfill_mod.session_matches_target_cl(p1, "cl1", ""))
        self.assertTrue(
            backfill_mod.session_matches_target_cl(p1, "cl1", "43965368"))
        self.assertFalse(
            backfill_mod.session_matches_target_cl(p1, "cl1", "99999999"))

        # Sibling queue-<id>.json match.
        p2 = self.wf_store.save_session_state(
            "cl2",
            {
                "state": "RUNNING",
                "step": 0,
                "metadata": {}
            },
            workflow_name="address-review-local",
        )
        (p2.parent / "queue-cl2.json").write_text(
            json.dumps({"cls": [{
                "cl_number": "77777",
                "change_id": "Iabc"
            }]}),
            encoding="utf-8",
        )
        self.assertTrue(
            backfill_mod.session_matches_target_cl(p2, "cl2", "77777"))
        self.assertTrue(
            backfill_mod.session_matches_target_cl(p2, "cl2", "Iabc"))

        # Raw text fallback when load_yaml_state_dict omits untracked `cl`.
        with mock.patch.object(backfill_mod,
                               "load_yaml_state_dict",
                               return_value={}):
            self.assertTrue(
                backfill_mod.session_matches_target_cl(p1, "cl1", "43965368"))

    def test_binding_explicit_foreign_fallback_and_pending_lease(self) -> None:
        # Non-mutating commands return None without side effects.
        self.assertIsNone(
            sb.record_pre_tool_workflow_snapshot(
                {"conversationId": "c1"},
                "emu-dev-cli workflow list",
                "emu-dev-cli workflow list",
                store=self.store,
                state_root=self.state_root,
            ))
        self.assertIsNone(
            sb.bind_post_tool_workflow_session(
                {"conversationId": "c1"},
                "emu-dev-cli workflow list",
                store=self.store,
                state_root=self.state_root,
            ))

        # Foreign-owned explicit --state is rejected and does NOT create a lease.
        self.wf_store.save_session_state(
            "foreign1",
            {
                "state": "RUNNING",
                "step": 1,
                "metadata": {
                    "conversation_id": "conv-OWNER"
                },
            },
            workflow_name="create-commit",
        )
        bound = sb.bind_post_tool_workflow_session(
            {
                "conversationId": "conv-INTRUDER",
                "result": {
                    "backgrounded": True
                },
            },
            "emu-dev-cli workflow create-commit --state=foreign1",
            store=self.store,
            state_root=self.state_root,
        )
        self.assertIsNone(bound)
        intruder_ledger = self.store.load("conv-INTRUDER")
        self.assertEqual(intruder_ledger["bound_workflow_state_ids"], [])
        self.assertEqual(intruder_ledger["pending_workflow_launches"], [])

        # Sibling ledger claim blocks claiming an unbound state_id.
        self.wf_store.save_session_state(
            "sib1",
            {
                "state": "RUNNING",
                "step": 1,
                "metadata": {}
            },
            workflow_name="create-commit",
        )
        self.store.mutate(
            "conv-SIB",
            lambda l: l.setdefault("bound_workflow_state_ids", []).append("sib1"
                                                                         ),
        )
        self.assertIsNone(
            sb.bind_post_tool_workflow_session(
                {
                    "conversationId": "conv-OTHER",
                    "result": "STATE-sib1"
                },
                "emu-dev-cli workflow create-commit --state=sib1",
                store=self.store,
                state_root=self.state_root,
            ))

        # Empty conversation_id can bind into default ledger without backfilling.
        self.wf_store.save_session_state(
            "emptyconv1",
            {
                "state": "RUNNING",
                "step": 0,
                "metadata": {}
            },
            workflow_name="create-commit",
        )
        bound_empty = sb.bind_post_tool_workflow_session(
            {
                "result": (
                    "Ignored missing --state=ghost999 then "
                    "Please run 'emu-dev-cli workflow create-commit --state=emptyconv1'"
                )
            },
            "emu-dev-cli workflow create-commit init",
            store=self.store,
            state_root=self.state_root,
        )
        self.assertEqual(bound_empty, "emptyconv1")
        self.assertIn(
            "emptyconv1",
            self.store.load("")["bound_workflow_state_ids"],
        )

        # Resolve pending launch leases: stale pruning, explicit lease, fallback.
        t0 = time.time_ns()
        self.store.mutate(
            "conv-L",
            lambda l: l.__setitem__("pending_workflow_launches", [
                {
                    "bad": True
                },
                snap_mod.PendingWorkflowLaunchLease(
                    workflow_family=("create-commit",),
                    target_cl="",
                    pre_tool_state_meta={},
                    tool_start_ns=t0 - 200_000_000_000,
                    expires_at_ns=t0 - 1,
                ).to_dict(),
                snap_mod.PendingWorkflowLaunchLease(
                    workflow_family=("create-commit",),
                    target_cl="",
                    pre_tool_state_meta={},
                    tool_start_ns=t0,
                    expires_at_ns=t0 + 120_000_000_000,
                    explicit_state_id="exp1",
                ).to_dict(),
                snap_mod.PendingWorkflowLaunchLease(
                    workflow_family=("create-commit",),
                    target_cl="",
                    pre_tool_state_meta={
                        "sib1": (1, 1),
                        "emptyconv1": (1, 1)
                    },
                    tool_start_ns=t0,
                    expires_at_ns=t0 + 120_000_000_000,
                ).to_dict(),
            ]),
        )
        # Before exp1 or fallback materialize, both unexpired leases remain.
        rem = sb.resolve_pending_launch_leases("conv-L",
                                               store=self.store,
                                               state_root=self.state_root,
                                               now_ns=t0)
        self.assertEqual(len(rem), 2)

        # Materialize exp1 and a new fallback workflow.
        self.wf_store.save_session_state(
            "exp1",
            {
                "state": "RUNNING",
                "step": 1,
                "metadata": {}
            },
            workflow_name="create-commit",
        )
        rem2 = sb.resolve_pending_launch_leases(
            "conv-L",
            store=self.store,
            state_root=self.state_root,
            now_ns=t0 + 5_000_000,
        )
        self.assertEqual(len(rem2), 1)
        self.assertIn("exp1",
                      self.store.load("conv-L")["bound_workflow_state_ids"])

        # PreInvocation lines format canonical --state=<id> command.
        lines = sb.build_pre_invocation_workflow_lines(
            "conv-L", store=self.store, state_root=self.state_root, now_ns=t0)
        self.assertTrue(
            any("emu-dev-cli workflow create-commit --state=exp1" in ln
                for ln in lines))
        self.assertEqual(
            sb.build_pre_invocation_workflow_lines("conv-NONE",
                                                   store=self.store,
                                                   state_root=self.state_root),
            [],
        )

    def test_stop_hook_watermark_runner_lease_and_discover_default_root(
            self) -> None:
        with mock.patch.dict(
                os.environ,
            {"EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(self.state_root)}):
            self.assertEqual(sb.get_workflow_state_root(),
                             self.state_root.resolve())
            self.assertEqual(sb.discover_active_workflows(), [])

        self.assertFalse(
            sb._watermark_advanced(None, {
                "state_id": "a",
                "step": 1
            }))
        self.assertTrue(
            sb._watermark_advanced({
                "state_id": "a",
                "step": 1
            }, {
                "state_id": "b",
                "step": 0
            }))
        self.assertFalse(
            sb._watermark_advanced({
                "state_id": "a",
                "step": 1
            }, {
                "state_id": "a",
                "step": 1
            }))
        self.assertTrue(
            sb._watermark_advanced({
                "state_id": "a",
                "step": 1
            }, {
                "state_id": "a",
                "step": 2
            }))

        conv = "conv-stop-1"
        state_path = self.wf_store.save_session_state(
            "st1",
            {
                "state": "RUNNING",
                "step": 1,
                "metadata": {
                    "conversation_id": conv
                },
            },
            workflow_name="create-commit",
        )
        # First idle Stop -> CONTINUE (1/3), watermark=(st1, 1).
        out1 = sb.evaluate_stop_hook(
            {"conversationId": conv},
            store=self.store,
            state_root=self.state_root,
        )
        self.assertEqual(out1["decision"], HookDecision.CONTINUE.value)
        self.assertIn("--state=st1", out1["reason"])
        self.assertNotIn(" run --state", out1["reason"])
        self.assertEqual(self.store.load(conv)["stop_continuations"], 1)

        # Active runner holding .run.lock -> STOP while preserving counter=1.
        with SessionExecutionLease(state_path, session_id="st1") as lease:
            self.assertTrue(lease.acquired)
            bg_out = sb.evaluate_stop_hook(
                {"conversationId": conv},
                store=self.store,
                state_root=self.state_root,
            )
            self.assertEqual(bg_out["decision"], HookDecision.STOP.value)
            self.assertEqual(self.store.load(conv)["stop_continuations"], 1)
            self.assertEqual(
                self.store.load(conv)["last_continued_watermark"],
                {
                    "state_id": "st1",
                    "step": 1
                },
            )

        # Idle again at same step -> 2/3, 3/3, then capped STOP preserving 3.
        for expected in range(2, MAX_STOP_CONTINUATIONS + 1):
            cont = sb.evaluate_stop_hook(
                {"conversationId": conv},
                store=self.store,
                state_root=self.state_root,
            )
            self.assertEqual(cont["decision"], HookDecision.CONTINUE.value)
            self.assertEqual(
                self.store.load(conv)["stop_continuations"], expected)
        capped = sb.evaluate_stop_hook(
            {"conversationId": conv},
            store=self.store,
            state_root=self.state_root,
        )
        self.assertEqual(capped["decision"], HookDecision.STOP.value)
        self.assertEqual(
            self.store.load(conv)["stop_continuations"], MAX_STOP_CONTINUATIONS)

        # Advancing step to 2 resets counter and allows CONTINUE (1/3) again.
        self.wf_store.save_session_state(
            "st1",
            {
                "state": "RUNNING",
                "step": 2,
                "metadata": {
                    "conversation_id": conv
                },
            },
            workflow_name="create-commit",
        )
        adv = sb.evaluate_stop_hook(
            {"conversationId": conv},
            store=self.store,
            state_root=self.state_root,
        )
        self.assertEqual(adv["decision"], HookDecision.CONTINUE.value)
        self.assertEqual(self.store.load(conv)["stop_continuations"], 1)

        # Completing workflow resets counter=0 and watermark=None.
        self.wf_store.save_session_state(
            "st1",
            {
                "state": "DONE",
                "step": 2,
                "metadata": {
                    "conversation_id": conv
                },
            },
            workflow_name="create-commit",
        )
        done = sb.evaluate_stop_hook(
            {"conversationId": conv},
            store=self.store,
            state_root=self.state_root,
        )
        self.assertEqual(done["decision"], HookDecision.STOP.value)
        self.assertEqual(self.store.load(conv)["stop_continuations"], 0)
        self.assertIsNone(self.store.load(conv)["last_continued_watermark"])

    def test_fallback_resume_branches(self) -> None:
        # Exercise remaining fallback branches in find_matching_fallback_summary.
        t0 = time.time_ns()
        p_unchanged = self.wf_store.save_session_state(
            "r1",
            {
                "state": "RUNNING",
                "step": 1,
                "metadata": {}
            },
            workflow_name="address-review",
        )
        s_r1 = extract_workflow_summary(p_unchanged)
        assert s_r1 is not None
        # Unchanged baseline tuple -> no match.
        self.assertIsNone(
            backfill_mod.find_matching_fallback_summary(
                [s_r1],
                workflow_family=("address-review",),
                target_cl="",
                is_resume=True,
                pre_tool_state_ids=frozenset({"r1"}),
                pre_tool_state_meta={
                    "r1": (s_r1["yaml_mtime_ns"], s_r1["yaml_size_bytes"])
                },
                tool_start_ns=t0,
                conv_id="c1",
                sibling_claimed=set(),
            ))
        # Pre-existing without meta baseline is skipped on resume.
        self.assertIsNone(
            backfill_mod.find_matching_fallback_summary(
                [s_r1],
                workflow_family=("address-review",),
                target_cl="",
                is_resume=True,
                pre_tool_state_ids=frozenset({"r1"}),
                pre_tool_state_meta={},
                tool_start_ns=t0,
                conv_id="c1",
                sibling_claimed=set(),
            ))
        # Workflow family mismatch skipped; foreign owner skipped on resume.
        self.assertIsNone(
            backfill_mod.find_matching_fallback_summary(
                [s_r1],
                workflow_family=("other-wf",),
                target_cl="",
                is_resume=False,
                pre_tool_state_ids=frozenset(),
                pre_tool_state_meta={},
                tool_start_ns=0,
                conv_id="c1",
                sibling_claimed=set(),
            ))
        foreign = dict(s_r1)
        foreign["conversation_id"] = "other-conv"
        self.assertIsNone(
            backfill_mod.find_matching_fallback_summary(
                [foreign],  # type: ignore[list-item]
                workflow_family=("address-review",),
                target_cl="",
                is_resume=True,
                pre_tool_state_ids=frozenset(),
                pre_tool_state_meta={},
                tool_start_ns=0,
                conv_id="c1",
                sibling_claimed=set(),
            ))
        # Fresh-run skips pre-existing and old timestamps.
        self.assertIsNone(
            backfill_mod.find_matching_fallback_summary(
                [s_r1],
                workflow_family=("address-review",),
                target_cl="",
                is_resume=False,
                pre_tool_state_ids=frozenset(),
                pre_tool_state_meta={},
                tool_start_ns=s_r1["created_at_ns"] + 50_000_000,
                conv_id="c1",
                sibling_claimed=set(),
            ))
        # Resume without meta baseline also rejects stale creation timestamps.
        self.assertIsNone(
            backfill_mod.find_matching_fallback_summary(
                [s_r1],
                workflow_family=("address-review",),
                target_cl="",
                is_resume=True,
                pre_tool_state_ids=frozenset(),
                pre_tool_state_meta={},
                tool_start_ns=s_r1["created_at_ns"] + 50_000_000,
                conv_id="c1",
                sibling_claimed=set(),
            ))
        # Pre-tool snapshot handles snake_case `conversation_id`, and a second
        # backgrounded bind prunes expired leases while retaining active ones.
        cmd = "emu-dev-cli workflow fix-build"
        snap = sb.record_pre_tool_workflow_snapshot(
            {"conversation_id": "conv-snake"},
            cmd,
            cmd,
            store=self.store,
            state_root=self.state_root,
            now_ns=t0,
        )
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.conversation_id, "conv-snake")
        self.store.mutate(
            "conv-snake",
            lambda led: led.__setitem__(
                "pending_workflow_launches",
                [
                    sb.PendingWorkflowLaunchLease(
                        workflow_family=("fix-build",),
                        target_cl="",
                        pre_tool_state_meta={},
                        tool_start_ns=t0,
                        expires_at_ns=t0 + 60_000_000_000,
                    ).to_dict(),
                    sb.PendingWorkflowLaunchLease(
                        workflow_family=("fix-build",),
                        target_cl="",
                        pre_tool_state_meta={},
                        tool_start_ns=t0 - 10,
                        expires_at_ns=t0 - 1,
                    ).to_dict(),
                ],
            ),
        )
        bound = sb.bind_post_tool_workflow_session(
            {
                "conversation_id": "conv-snake",
                "tool_response": {
                    "status": "running",
                    "task_id": "bg-2",
                },
            },
            cmd,
            store=self.store,
            state_root=self.state_root,
            now_ns=t0 + 1_000_000,
        )
        self.assertIsNone(bound)
        leases = self.store.load("conv-snake")["pending_workflow_launches"]
        self.assertEqual(len(leases), 2)


class SessionBindingReviewRegressionTest(unittest.TestCase):
    """Targeted regression tests for CL 1a-1 review findings."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="sb_regression_")
        self.addCleanup(tmp.cleanup)
        self.base_dir = Path(tmp.name)
        self.store = SessionLedgerStore(base_dir=self.base_dir / "harness")
        self.state_root = self.base_dir / "workflows" / "state"
        self.wf_store = WorkflowStateStore(state_base_dir=self.state_root)

    def test_concurrent_backfill_and_save_state_file_atomic(self) -> None:
        # Both in-process threads and a separate OS process share STATE_LOCK_SUFFIX.
        self.assertIn(STATE_LOCK_SUFFIX, COMPANION_SUFFIXES)
        state_file = self.wf_store.save_session_state(
            "race1",
            {
                "state": "RUNNING",
                "step": 0,
                "metadata": {
                    "cl": "42"
                },
            },
            workflow_name="fix-build",
        )
        lock_file = companion_path(state_file, STATE_LOCK_SUFFIX)
        self.assertTrue(lock_file.is_file())

        # Cross-process contention: hold canonical .state.lock via workflow_state_store
        # while a child process writes step updates and parent runs backfill.
        errors: list[str] = []

        def _thread_saver() -> None:
            try:
                for step in range(1, 15):
                    self.wf_store.update_session_state(
                        "race1",
                        lambda st, s=step: st.__setitem__("step", s),
                        workflow_name="fix-build",
                    )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                errors.append(f"saver:{exc}")

        def _thread_backfiller() -> None:
            try:
                for _ in range(15):
                    ok = backfill_mod.backfill_workflow_conversation_id(
                        state_file, "conv-race")
                    if not ok:
                        errors.append("backfill returned False")
            except Exception as exc:  # pylint: disable=broad-exception-caught
                errors.append(f"backfill:{exc}")

        t1 = threading.Thread(target=_thread_saver)
        t2 = threading.Thread(target=_thread_backfiller)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(errors, [])

        # Child process running save_state_file_atomic concurrently with backfill.
        repo_root = Path(__file__).resolve().parents[2]
        worker = self.base_dir / "state_race_worker.py"
        worker.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            f"for p in ({str(repo_root / 'src')!r}, {str(repo_root)!r}):\n"
            "    sys.path.insert(0, p)\n"
            "from workflows.core.state_store import save_state_file_atomic\n"
            "sf = Path(sys.argv[1])\n"
            "for step in range(15, 25):\n"
            "    save_state_file_atomic(sf, {'state': 'RUNNING', 'step': step, "
            "'metadata': {'cl': '42'}})\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [sys.executable, str(worker),
             str(state_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            for _ in range(10):
                self.assertTrue(
                    backfill_mod.backfill_workflow_conversation_id(
                        state_file, "conv-race"))
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, msg=f"out={out}\nerr={err}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        # Verify zero lost metadata / no stale .summary.json cache poisoning.
        summary_path = companion_path(state_file, SUMMARY_SUFFIX)
        rec = WorkflowSummaryRecord.from_dict(read_json_dict(summary_path))
        assert rec is not None
        self.assertTrue(rec.matches_stat(os.stat(state_file)))
        self.assertEqual(rec.conversation_id, "conv-race")
        self.assertEqual(rec.step, 24)
        loaded = load_state_file_atomic(state_file)
        self.assertEqual(loaded["step"], 24)
        self.assertEqual(loaded.metadata["conversation_id"], "conv-race")

        # Missing file load raises FileNotFoundError without creating .state.lock.
        missing = self.state_root / "fix-build" / "STATE-missing99.yaml"
        with self.assertRaises(FileNotFoundError):
            load_state_file_atomic(missing)
        self.assertFalse(companion_path(missing, STATE_LOCK_SUFFIX).exists())

        # Oversized YAML fails closed in backfill before reading file contents.
        big = _write_state_yaml(self.state_root, "fix-build", "big",
                                "state: RUNNING\nstep: 0\n")
        fake_stat = mock.Mock(st_size=MAX_STATE_YAML_BYTES + 1, st_mtime_ns=1)
        real_stat = os.stat
        with mock.patch.object(
                os,
                "stat",
                side_effect=lambda p, *a, **kw: fake_stat
                if Path(p) == big else real_stat(p, *a, **kw),
        ):
            self.assertFalse(
                backfill_mod.backfill_workflow_conversation_id(big, "conv-x"))

        # delete_session co-deletes STATE_LOCK_SUFFIX too.
        self.assertTrue(
            self.wf_store.delete_session("race1", workflow_name="fix-build"))
        self.assertFalse(lock_file.exists())

    def test_pre_stamped_env_background_launch_resolves_immediately(
        self,) -> None:
        # Simulate workflow launched with EMU_DEV_CLI_CONVERSATION_ID pre-stamped.
        conv = "conv-prestamped"
        cmd = "emu-dev-cli workflow fix-build"
        t0 = time.time_ns()
        sb.record_pre_tool_workflow_snapshot(
            {"conversationId": conv},
            cmd,
            cmd,
            store=self.store,
            state_root=self.state_root,
            now_ns=t0,
        )
        # Backgrounded tool returns before STATE-*.yaml materializes.
        self.assertIsNone(
            sb.bind_post_tool_workflow_session(
                {
                    "conversationId": conv,
                    "tool_response": {
                        "backgrounded": True,
                        "task_id": "t-bg1",
                    },
                },
                cmd,
                store=self.store,
                state_root=self.state_root,
                now_ns=t0 + 1_000_000,
            ))
        self.assertEqual(
            len(self.store.load(conv)["pending_workflow_launches"]), 1)

        # Workflow materializes with conversation_id ALREADY set to `conv`.
        self.wf_store.save_session_state(
            "ps1",
            {
                "state": "RUNNING",
                "step": 0,
                "created_at_ns": t0 + 5_000_000,
                "metadata": {
                    "conversation_id": conv
                },
            },
            workflow_name="fix-build",
        )
        # Pending launch lease resolves immediately (no 120s deadlock).
        remaining = backfill_mod.resolve_pending_launch_leases(
            conv,
            store=self.store,
            state_root=self.state_root,
            now_ns=t0 + 10_000_000,
        )
        self.assertEqual(remaining, [])
        ledger = self.store.load(conv)
        self.assertEqual(ledger["bound_workflow_state_ids"], ["ps1"])
        self.assertEqual(ledger["pending_workflow_launches"], [])

        # A second concurrent fresh launch in the SAME conversation does NOT
        # re-claim already-bound `ps1`.
        self.assertIsNone(
            backfill_mod.find_matching_fallback_summary(
                [
                    extract_workflow_summary(
                        self.state_root / "fix-build" / "STATE-ps1.yaml")
                ],  # type: ignore[list-item]
                workflow_family=("fix-build",),
                target_cl="",
                is_resume=False,
                pre_tool_state_ids=frozenset(),
                pre_tool_state_meta={},
                tool_start_ns=t0,
                conv_id=conv,
                sibling_claimed=set(),
                self_bound_ids=["ps1"],
            ))

    def test_flow_mapping_yaml_variants_and_fail_closed(self) -> None:
        # Trailing comma, inline comment containing `{ref}`, whitespace-only
        # conversation_id, quoted braces/escapes, single-quoted apostrophes,
        # list values, and nested `conversation_id` must all produce valid YAML.
        valid_cases = [
            (
                "trailing_comma",
                'state: RUNNING\nstep: 1\nmetadata: {cl: "42",}\n',
                None,
            ),
            (
                "comment_with_brace",
                'state: RUNNING\nstep: 1\nmetadata: {cl: "42"} # see {ref}\n',
                None,
            ),
            (
                "ws_conv_double",
                'state: RUNNING\nstep: 1\nmetadata: {cl: "42", conversation_id: "   "}\n',
                None,
            ),
            (
                "ws_conv_single",
                "state: RUNNING\nstep: 1\nmetadata: {cl: '42', conversation_id: '  '}\n",
                None,
            ),
            (
                "null_conv",
                'state: RUNNING\nstep: 1\nmetadata: {cl: "42", conversation_id: null}\n',
                None,
            ),
            (
                "nested_conv",
                'state: RUNNING\nstep: 1\nmetadata: {nested: {conversation_id: ""}, tags: [a, b]}\n',
                "nested",
            ),
            (
                "quoted_brace_and_escape",
                'state: RUNNING\nstep: 1\nmetadata: {note: "a\\"}\'b", s: \'it\'\'s\'}\n',
                None,
            ),
            (
                "null_with_comment",
                'state: RUNNING\nstep: 1\nmetadata: null # placeholder {x}\n',
                None,
            ),
        ]
        for sid, raw, check_nested in valid_cases:
            path = _write_state_yaml(self.state_root, "fix-build", sid, raw)
            ok = backfill_mod.backfill_workflow_conversation_id(
                path, "conv-flow")
            self.assertTrue(ok, msg=sid)
            parsed = parse_yaml_state_text(path.read_text(encoding="utf-8"))
            assert parsed is not None, sid
            self.assertEqual(parsed["metadata"]["conversation_id"],
                             "conv-flow",
                             msg=sid)
            if check_nested:
                self.assertEqual(
                    parsed["metadata"]["nested"]["conversation_id"], "")

        # Unit coverage for direct edge cases in `workflow_yaml_patch`.
        self.assertEqual(
            yaml_patch_mod.strip_yaml_inline_comment('  # comment only'), "")
        self.assertEqual(
            yaml_patch_mod.strip_yaml_inline_comment('"a#b" # tail'), '"a#b"')
        self.assertEqual(
            yaml_patch_mod.strip_yaml_inline_comment('"unterminated'),
            '"unterminated',
        )
        self.assertEqual(yaml_patch_mod._unquote_yaml_scalar('"\\x"'), "\\x")
        self.assertEqual(yaml_patch_mod._unquote_yaml_scalar("'it''s'"), "it's")
        # Non-mapping/multiline/malformed metadata lines MUST fail closed with None.
        bad_yamls = [
            'state: RUNNING\nmetadata: {\n  cl: "42"\n}\n',
            'state: RUNNING\nmetadata: { # }\n  cl: "42"\n}\n',
            'state: RUNNING\nmetadata: {cl: "42"} trailing\n',
            'state: RUNNING\nmetadata: {cl: "unterminated\n',
            'state: RUNNING\nmetadata: {bare_entry_no_colon}\n',
            'state: RUNNING\nmetadata: {cl: [1, 2}\n',
            'state: RUNNING\nmetadata: {cl: "42", conversation_id: "owned"}\n',
            'state: RUNNING\nmetadata: "scalar"\n',
            'state: RUNNING\nmetadata: *alias\n',
        ]
        for raw in bad_yamls:
            self.assertIsNone(
                yaml_patch_mod.inject_conversation_id_yaml(raw, "conv-flow"),
                msg=raw,
            )
        # Direct malformed inner strings on `_update_flow_mapping`.
        self.assertIsNone(
            yaml_patch_mod._update_flow_mapping('{a: "unterminated}', '"c"'))
        self.assertIsNone(yaml_patch_mod._update_flow_mapping('{a: 1}}', '"c"'))
        self.assertIsNone(
            yaml_patch_mod._update_flow_mapping('{a: 1], b: 2}', '"c"'))
        self.assertIsNone(
            yaml_patch_mod._update_flow_mapping('{no_colon, b: 2}', '"c"'))
        self.assertIsNone(
            yaml_patch_mod._update_flow_mapping('{a: [1, 2}', '"c"'))
        self.assertIsNone(yaml_patch_mod._extract_flow_mapping('{a: "bad}')[0])
        self.assertEqual(yaml_patch_mod._scan_quoted_end("'unclosed", 0), -1)

        # Backfill leaves multiline flow YAML completely untouched.
        ml_raw = 'state: RUNNING\nstep: 1\nmetadata: {\n  cl: "42"\n}\n'
        ml_path = _write_state_yaml(self.state_root, "fix-build", "mlflow",
                                    ml_raw)
        self.assertFalse(
            backfill_mod.backfill_workflow_conversation_id(ml_path, "conv-x"))
        self.assertEqual(ml_path.read_text(encoding="utf-8"), ml_raw)

    def test_foreign_explicit_state_no_fallthrough_and_drops_lease(
        self,) -> None:
        self.wf_store.save_session_state(
            "foreign1",
            {
                "state": "RUNNING",
                "step": 1,
                "metadata": {
                    "conversation_id": "conv-owner"
                },
            },
            workflow_name="fix-build",
        )
        self.wf_store.save_session_state(
            "unbound_stdout",
            {
                "state": "RUNNING",
                "step": 0,
                "metadata": {}
            },
            workflow_name="fix-build",
        )
        # Explicit --state=foreign1 must NOT fall through to stdout token.
        bound = sb.bind_post_tool_workflow_session(
            {
                "conversationId": "conv-other",
                "result": "Hint: unrelated STATE-unbound_stdout",
            },
            "emu-dev-cli workflow fix-build --state=foreign1",
            store=self.store,
            state_root=self.state_root,
        )
        self.assertIsNone(bound)
        self.assertEqual(
            self.store.load("conv-other")["bound_workflow_state_ids"], [])

        # Missing explicit --state returns None, waits via pending lease when async.
        t0 = time.time_ns()
        res = sb.bind_post_tool_workflow_session(
            {
                "conversationId": "conv-other",
                "tool_response": {
                    "backgrounded": True,
                    "stdout": "unrelated STATE-unbound_stdout",
                },
            },
            "emu-dev-cli workflow fix-build --state=late_foreign",
            store=self.store,
            state_root=self.state_root,
            now_ns=t0,
        )
        self.assertIsNone(res)
        self.assertEqual(
            len(self.store.load("conv-other")["pending_workflow_launches"]), 1)

        # While file doesn't exist, explicit lease stays pending.
        rem = backfill_mod.resolve_pending_launch_leases(
            "conv-other",
            store=self.store,
            state_root=self.state_root,
            now_ns=t0 + 1_000_000,
        )
        self.assertEqual(len(rem), 1)

        # Duplicate explicit lease in same pass where first wins is also dropped.
        self.wf_store.save_session_state(
            "dup_exp",
            {
                "state": "RUNNING",
                "step": 0,
                "metadata": {}
            },
            workflow_name="fix-build",
        )
        dup_l1 = snap_mod.PendingWorkflowLaunchLease(
            workflow_family=("fix-build",),
            target_cl="",
            pre_tool_state_meta={},
            tool_start_ns=t0,
            expires_at_ns=t0 + 60_000_000_000,
            explicit_state_id="dup_exp",
        ).to_dict()
        dup_l2 = snap_mod.PendingWorkflowLaunchLease(
            workflow_family=("fix-build",),
            target_cl="",
            pre_tool_state_meta={},
            tool_start_ns=t0 + 1,
            expires_at_ns=t0 + 60_000_000_000,
            explicit_state_id="dup_exp",
        ).to_dict()
        self.store.mutate(
            "conv-dup",
            lambda led: led.__setitem__("pending_workflow_launches",
                                        [dup_l1, dup_l2]),
        )
        rem_dup = backfill_mod.resolve_pending_launch_leases(
            "conv-dup",
            store=self.store,
            state_root=self.state_root,
            now_ns=t0 + 1_000_000,
        )
        self.assertEqual(rem_dup, [])
        self.assertEqual(
            self.store.load("conv-dup")["pending_workflow_launches"], [])

        # Explicit --state=<unbound> binds and returns state_id directly.
        self.assertEqual(
            sb.bind_post_tool_workflow_session(
                {"conversationId": "conv-claim-exp"},
                "emu-dev-cli workflow fix-build --state=unbound_stdout",
                store=self.store,
                state_root=self.state_root,
            ),
            "unbound_stdout",
        )

        # Once `late_foreign` materializes owned by another conversation, the
        # explicit lease is dropped immediately instead of waiting 120s
        # (also exercises default env-resolved `state_root=None`).
        self.wf_store.save_session_state(
            "late_foreign",
            {
                "state": "RUNNING",
                "step": 0,
                "metadata": {
                    "conversation_id": "conv-owner"
                },
            },
            workflow_name="fix-build",
        )
        with mock.patch.dict(
                os.environ,
            {"EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(self.state_root)},
        ):
            rem_after = backfill_mod.resolve_pending_launch_leases(
                "conv-other",
                store=self.store,
                now_ns=t0 + 2_000_000,
            )
        self.assertEqual(rem_after, [])
        self.assertEqual(
            self.store.load("conv-other")["pending_workflow_launches"], [])

    def test_structured_async_precedence_and_win32_quotes(self) -> None:
        # Structured async indicators override `exit status` inside partial logs.
        payload = {
            "tool_response": {
                "backgrounded": True,
                "task_id": "bg-42",
                "stdout": "substep failed with exit status 1; retrying...",
            },
        }
        self.assertTrue(parser_mod.is_async_backgrounded_tool_response(payload))
        # Synchronous text without structured indicator still rejects exit status.
        self.assertFalse(
            parser_mod.is_async_backgrounded_tool_response({
                "result": "Command exited with code 1\nrunning in background",
            }))
        # Windows (`os.name == "nt"`) tokenization strips matching quotes.
        with mock.patch.object(parser_mod.os, "name", "nt"):
            inv = parser_mod.detect_mutating_workflow_invocation(
                r'"C:\bin\emu-dev-cli.exe" workflow fix-build "--state=win1"')
        assert inv is not None
        self.assertEqual(inv.workflow_name, "fix-build")
        self.assertEqual(inv.explicit_state_id, "win1")

    def test_stop_hook_auto_resumes_retry_state(self) -> None:
        self.wf_store.save_session_state(
            "retry1",
            {
                "state": "RETRY",
                "step": 2,
                "retries": 1,
                "metadata": {
                    "conversation_id": "conv-retry"
                },
            },
            workflow_name="fix-build",
        )
        decision = sb.evaluate_stop_hook(
            {"conversationId": "conv-retry"},
            store=self.store,
            state_root=self.state_root,
        )
        self.assertEqual(decision["decision"], HookDecision.CONTINUE.value)
        self.assertIn("emu-dev-cli workflow fix-build --state=retry1",
                      decision["reason"])
        self.assertIn("RETRY", decision["reason"])

    def test_gerrit_resume_leading_host_option_and_shortlink_matching(
            self) -> None:
        inv1 = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli gerrit --host https://gerrit.example.com "
            "resume 43965368")
        assert inv1 is not None
        self.assertEqual(inv1.kind, "gerrit_resume")
        self.assertEqual(inv1.target_cl, "43965368")

        inv2 = parser_mod.detect_mutating_workflow_invocation(
            "emu-dev-cli gerrit --host=https://gerrit.example.com "
            "resume ag/43965368")
        assert inv2 is not None
        self.assertEqual(inv2.target_cl, "43965368")

        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(
                "emu-dev-cli gerrit --help resume 43965368"))
        self.assertIsNone(
            parser_mod.detect_mutating_workflow_invocation(
                "emu-dev-cli gerrit --unknown resume 43965368"))

        sf = self.wf_store.save_session_state(
            "shortlink1",
            {
                "state": "RUNNING",
                "step": 1,
                "metadata": {
                    "cl": "ag/43965368"
                },
            },
            workflow_name="address-review",
        )
        self.assertTrue(
            backfill_mod.session_matches_target_cl(sf, "shortlink1",
                                                   "43965368"))
        self.assertTrue(
            backfill_mod.session_matches_target_cl(sf, "shortlink1",
                                                   "cl/43965368"))
        self.assertFalse(
            backfill_mod.session_matches_target_cl(sf, "shortlink1", "999999"))

    def test_non_ascii_utf8_paths_roundtrip_binding_and_stop(self) -> None:
        utf8_root = self.base_dir / "täst_中文_🚀"
        ledger_dir = utf8_root / "harness"
        state_root = utf8_root / "states"
        cli_bin = utf8_root / "bin" / "emu-dev-cli"
        lock_file = utf8_root / "locks" / "utf8.lock"

        with exclusive_file_lock(lock_file):
            self.assertTrue(lock_file.is_file())

        cmd = f'"{cli_bin}" workflow fix-build'
        inv = parser_mod.detect_mutating_workflow_invocation(cmd)
        assert inv is not None
        self.assertEqual(inv.workflow_name, "fix-build")

        utf8_store = SessionLedgerStore(ledger_dir)
        wf_store = WorkflowStateStore(state_root)
        snap_entry = sb.record_pre_tool_workflow_snapshot(
            {
                "conversationId": "conv-utf8-path",
                "tool_use_id": "call-utf8-1",
            },
            cmd,
            cmd,
            store=utf8_store,
            state_root=state_root,
        )
        self.assertIsNotNone(snap_entry)
        self.assertTrue((ledger_dir / "pre_tool_snapshots.json").is_file())

        wf_store.save_session_state(
            "u1",
            {
                "state": "RUNNING",
                "step": 0
            },
            workflow_name="fix-build",
        )
        bound = sb.bind_post_tool_workflow_session(
            {
                "conversationId": "conv-utf8-path",
                "tool_use_id": "call-utf8-1",
                "tool_input": {
                    "command": cmd
                },
                "result": "Initialized session STATE-u1",
            },
            cmd,
            store=utf8_store,
            state_root=state_root,
        )
        self.assertEqual(bound, "u1")

        decision = sb.evaluate_stop_hook(
            {"conversationId": "conv-utf8-path"},
            store=utf8_store,
            state_root=state_root,
        )
        self.assertEqual(decision["decision"], HookDecision.CONTINUE.value)
        self.assertIn("emu-dev-cli workflow fix-build --state=u1",
                      decision["reason"])


if __name__ == "__main__":
    unittest.main()
