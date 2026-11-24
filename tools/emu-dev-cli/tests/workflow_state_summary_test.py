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
"""Unit and integration tests for `workflow_state_summary` and `state_store`."""

from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import threading
from typing import Any, TypeVar
import unittest
from unittest import mock

from lib.path_utils import read_json_dict
from lib import workflow_lease_os as lease_os_mod
from lib import workflow_runner_lease as lease_mod
from lib import workflow_state_summary as wss
from workflows.core import state_store as state_store_mod
from workflows.core.state_store import (
    WorkflowState,
    WorkflowStateStore,
    load_state_file_atomic,
    save_state_file_atomic,
)
from workflows.core.steps import WorkflowStepFactory
from workflows.core.yaml_runner import (
    detect_active_conversation_id,
    execute_workflow_step,
    init_workflow_session,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

_T = TypeVar("_T")


def _require(test_case: unittest.TestCase, value: _T | None) -> _T:
    """Asserts `value` is not `None` and narrows its static type."""
    test_case.assertIsNotNone(value)
    if value is None:  # pragma: no cover - unreachable after assertIsNotNone
        raise AssertionError("Expected non-None value")
    return value


class WorkflowStateSummaryPathAndModelTest(unittest.TestCase):
    """Covers tokens, state-root precedence, and `WorkflowSummaryRecord`."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wss_model_test_")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)

    def test_is_safe_state_token_accepts_valid_and_rejects_traversal(
            self) -> None:
        self.assertTrue(wss.is_safe_state_token("abc-123_4.5"))
        for bad in ("", ".", "..", "../evil", "a/b", "a\\b", "has space",
                    "a:b"):
            self.assertFalse(wss.is_safe_state_token(bad), msg=f"bad={bad!r}")

    def test_non_ascii_utf8_state_base_dir_roundtrip(self) -> None:
        utf8_root = self.tmp_dir / "täst_中文_🚀"
        store = WorkflowStateStore(utf8_root)
        state_file = store.save_session_state(
            "utf8_sid",
            WorkflowState(
                state="RUNNING",
                step=2,
                metadata={"conversation_id": "conv-utf8"},
            ),
            workflow_name="demo-wf",
        )
        self.assertTrue(state_file.is_file())
        self.assertTrue(
            lease_os_mod.companion_path(state_file,
                                        wss.SUMMARY_SUFFIX).is_file())
        with store.acquire_active_runner_lease("utf8_sid", "demo-wf") as lease:
            self.assertTrue(lease.acquired)
            self.assertTrue(lease.lock_path.is_file())
            self.assertTrue(lease.lease_path.is_file())
            probe = lease_mod.probe_runner_lease(state_file)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe.runner_pid, os.getpid())
            active = wss.list_workflow_summaries(utf8_root)
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]["state_id"], "utf8_sid")
            self.assertEqual(active[0]["conversation_id"], "conv-utf8")
            self.assertTrue(active[0]["is_runner_active"])
            self.assertFalse(active[0]["is_auto_resumable"])
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )
        idle = wss.list_workflow_summaries(utf8_root)
        self.assertEqual(len(idle), 1)
        self.assertFalse(idle[0]["is_runner_active"])
        self.assertTrue(idle[0]["is_auto_resumable"])

    def test_resolve_default_state_base_dir_prefers_explicit_dir(self) -> None:
        explicit = self.tmp_dir / "explicit_root"
        with mock.patch.dict(
                os.environ,
            {
                "EMU_DEV_CLI_WORKFLOW_STATE_DIR":
                    str(self.tmp_dir / "env_root"),
                "XDG_CACHE_HOME":
                    str(self.tmp_dir / "xdg_root"),
            },
                clear=False,
        ):
            resolved = wss.resolve_default_state_base_dir(explicit,
                                                          create=False)
        self.assertEqual(resolved, explicit.resolve())
        self.assertFalse(explicit.exists())

    def test_resolve_default_state_base_dir_honors_env_override_and_create(
        self,) -> None:
        env_root = self.tmp_dir / "env_root"
        with mock.patch.dict(
                os.environ,
            {
                "EMU_DEV_CLI_WORKFLOW_STATE_DIR": str(env_root),
                "XDG_CACHE_HOME": str(self.tmp_dir / "xdg_root"),
            },
                clear=False,
        ):
            resolved = wss.resolve_default_state_base_dir(create=True)
        self.assertEqual(resolved, env_root.resolve())
        self.assertTrue(env_root.is_dir())

    def test_resolve_default_state_base_dir_honors_xdg_cache_home(self) -> None:
        xdg_root = self.tmp_dir / "xdg_root"
        with mock.patch.dict(
                os.environ,
            {
                "EMU_DEV_CLI_WORKFLOW_STATE_DIR": "",
                "XDG_CACHE_HOME": str(xdg_root),
            },
                clear=False,
        ):
            resolved = wss.resolve_default_state_base_dir(create=False)
        self.assertEqual(
            resolved,
            xdg_root.resolve() / "emu-dev-cli" / "workflows" / "state",
        )

    def test_resolve_default_state_base_dir_falls_back_to_home_cache(
        self,) -> None:
        fake_home = self.tmp_dir / "home"
        with mock.patch.dict(
                os.environ,
            {
                "EMU_DEV_CLI_WORKFLOW_STATE_DIR": "",
                "XDG_CACHE_HOME": ""
            },
                clear=False,
        ), mock.patch.object(Path, "home", return_value=fake_home):
            resolved = wss.resolve_default_state_base_dir(create=False)
        self.assertEqual(
            resolved,
            fake_home / ".cache" / "emu-dev-cli" / "workflows" / "state",
        )

    def test_companion_path_generates_sibling_sidecar_paths(self) -> None:
        state_file = self.tmp_dir / "wf" / "STATE-sess1.yaml"
        self.assertEqual(
            lease_os_mod.companion_path(state_file, wss.SUMMARY_SUFFIX),
            self.tmp_dir / "wf" / "STATE-sess1.summary.json",
        )
        self.assertEqual(
            lease_os_mod.companion_path(state_file,
                                        lease_os_mod.RUN_LOCK_SUFFIX),
            self.tmp_dir / "wf" / "STATE-sess1.run.lock",
        )
        self.assertEqual(
            lease_os_mod.companion_path(state_file, lease_os_mod.LEASE_SUFFIX),
            self.tmp_dir / "wf" / "STATE-sess1.lease.json",
        )

    def test_summary_record_round_trip_and_invalid_schema_rejection(
            self) -> None:
        rec = wss.WorkflowSummaryRecord(
            state="RUNNING",
            step=0,
            retries=1,
            stuck_reason="",
            conversation_id="conv-1",
            created_at_ns=123456,
            yaml_mtime_ns=789,
            yaml_size_bytes=42,
            has_call_stack=True,
            is_sub_workflow=False,
        )
        self.assertTrue(rec.is_display_active)
        self.assertEqual(wss.WorkflowSummaryRecord.from_dict(rec.to_dict()),
                         rec)

        # Missing optional numeric fields default cleanly to 0.
        minimal = _require(
            self,
            wss.WorkflowSummaryRecord.from_dict({
                "state": "running",
                "step": "2"
            }),
        )
        self.assertEqual(minimal.state, "RUNNING")
        self.assertEqual(minimal.step, 2)
        self.assertEqual(minimal.retries, 0)
        self.assertEqual(minimal.created_at_ns, 0)
        self.assertEqual(minimal.yaml_mtime_ns, 0)
        self.assertEqual(minimal.yaml_size_bytes, 0)

        for bad_payload in (
                None,
            [],
            {
                "step": 0
            },
            {
                "state": 123,
                "step": 0
            },
            {
                "state": "RUNNING",
                "step": None
            },
            {
                "state": "RUNNING",
                "step": True
            },
            {
                "state": "RUNNING",
                "step": -1
            },
            {
                "state": "RUNNING",
                "step": 1.5
            },
            {
                "state": "RUNNING",
                "step": "not-an-int"
            },
            {
                "state": "RUNNING",
                "step": float("inf")
            },
            {
                "state": "RUNNING",
                "step": 0,
                "retries": -1
            },
            {
                "state": "RUNNING",
                "step": 0,
                "retries": float("inf")
            },
            {
                "state": "RUNNING",
                "step": 0,
                "created_at_ns": -10
            },
            {
                "state": "RUNNING",
                "step": 0,
                "yaml_mtime_ns": -1
            },
            {
                "state": "RUNNING",
                "step": 0,
                "yaml_size_bytes": -1
            },
        ):
            self.assertIsNone(
                wss.WorkflowSummaryRecord.from_dict(bad_payload),
                msg=f"bad_payload={bad_payload!r}",
            )

    def test_build_summary_record_normalizes_aliases_and_sub_workflow_flags(
        self,) -> None:
        legacy_rec = wss.build_summary_record(
            {
                "status": "waiting_human",
                "current_step": 0,
                "retries": None,
                "stuck_reason": None,
                "metadata": {
                    "conversation_id": " conv-legacy ",
                    "_call_stack": ["root"],
                },
            },
            yaml_mtime_ns=100,
            yaml_size_bytes=50,
            fallback_created_at_ns=999,
        )
        self.assertEqual(legacy_rec.state, "WAITING_HUMAN")
        self.assertEqual(legacy_rec.step, 0)
        self.assertEqual(legacy_rec.retries, 0)
        self.assertEqual(legacy_rec.stuck_reason, "")
        self.assertEqual(legacy_rec.conversation_id, "conv-legacy")
        self.assertEqual(legacy_rec.created_at_ns, 999)
        self.assertTrue(legacy_rec.has_call_stack)
        self.assertFalse(legacy_rec.is_sub_workflow)
        self.assertTrue(legacy_rec.is_display_active)

        child_rec = wss.build_summary_record({
            "state": "DONE",
            "step": 3,
            "metadata": {
                "_parent_state_id": "parent-1"
            },
        })
        self.assertTrue(child_rec.is_sub_workflow)
        self.assertFalse(child_rec.is_display_active)

        # Multi-frame _call_stack without _parent_state_id marks sub-workflow.
        stack_only_child = wss.build_summary_record({
            "state": "RUNNING",
            "step": 1,
            "metadata": {
                "_call_stack": ["root", "child"]
            },
        })
        self.assertTrue(stack_only_child.is_sub_workflow)
        self.assertTrue(stack_only_child.has_call_stack)

    def test_optional_summary_and_extract_parameters_are_keyword_only(
            self) -> None:
        with self.assertRaisesRegex(TypeError, "positional argument"):
            wss.build_summary_record({"state": "RUNNING"},
                                     100)  # type: ignore[misc]
        with self.assertRaisesRegex(TypeError, "positional argument"):
            wss.extract_workflow_summary(
                self.tmp_dir / "STATE-x.yaml",
                True  # type: ignore[misc]
            )


class StateStoreSidecarIntegrationTest(unittest.TestCase):
    """Verifies atomic summary sidecar sync, staleness parity, and listing."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wss_store_test_")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.store = WorkflowStateStore(self.tmp_dir)

    def test_atomic_save_eliminates_self_invalidation_and_reads_sidecar_only(
        self,) -> None:
        state_file = self.store.save_session_state(
            "sess1",
            WorkflowState(
                state="RUNNING",
                step=0,
                retries=1,
                metadata={
                    "conversation_id": "conv-1",
                    "_call_stack": ["root"]
                },
            ),
            workflow_name="demo-wf",
        )
        summary_path = lease_os_mod.companion_path(state_file,
                                                   wss.SUMMARY_SUFFIX)
        self.assertTrue(summary_path.is_file())
        if sys.platform != "win32":
            self.assertEqual(os.stat(state_file).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(summary_path).st_mode & 0o777, 0o600)

        with mock.patch.object(
                wss,
                "load_yaml_state_dict",
                side_effect=AssertionError(
                    "fresh summary must not re-parse YAML"),
        ):
            summary = _require(self, wss.extract_workflow_summary(state_file))
        self.assertEqual(
            set(summary.keys()),
            set(wss.WorkflowSummaryDict.__annotations__.keys()),
        )
        self.assertEqual(summary["state"], "RUNNING")
        self.assertEqual(summary["step"], 0)
        self.assertTrue(summary["has_call_stack"])
        self.assertFalse(summary["is_sub_workflow"])
        self.assertTrue(summary["is_display_active"])
        self.assertTrue(summary["is_auto_resumable"])

    def test_external_yaml_edit_triggers_live_yaml_fallback(self) -> None:
        state_file = self.store.save_session_state(
            "ext1",
            WorkflowState(state="RUNNING",
                          step=0,
                          metadata={"conversation_id": "c1"}),
            workflow_name="demo-wf",
        )
        state_file.write_text(
            "state: WAITING_HUMAN\nstep: 3\nretries: 0\n"
            "metadata:\n  conversation_id: conv-edited\n",
            encoding="utf-8",
        )
        summary = _require(self, wss.extract_workflow_summary(state_file))
        self.assertEqual(summary["state"], "WAITING_HUMAN")
        self.assertEqual(summary["step"], 3)
        self.assertEqual(summary["conversation_id"], "conv-edited")
        self.assertTrue(summary["is_display_active"])
        self.assertFalse(summary["is_auto_resumable"])

    def test_extract_filters_missing_parent_and_multi_frame_call_stack_children(
        self,) -> None:
        self.assertIsNone(
            wss.extract_workflow_summary(self.tmp_dir / "wf" /
                                         "STATE-missing.yaml"))
        child_by_parent = self.store.save_session_state(
            "child1",
            WorkflowState(
                state="RUNNING",
                step=0,
                metadata={"_parent_state_id": "parent1"},
            ),
            workflow_name="demo-wf",
        )
        child_by_stack = self.store.save_session_state(
            "child2",
            WorkflowState(
                state="RUNNING",
                step=1,
                metadata={"_call_stack": ["root", "child"]},
            ),
            workflow_name="demo-wf",
        )
        for child_file in (child_by_parent, child_by_stack):
            self.assertIsNone(
                wss.extract_workflow_summary(child_file,
                                             include_sub_workflows=False))
            included = _require(
                self,
                wss.extract_workflow_summary(child_file,
                                             include_sub_workflows=True),
            )
            self.assertTrue(included["is_sub_workflow"])

    def test_created_at_ns_is_immutable_across_subsequent_saves(self) -> None:
        state_file = self.store.save_session_state(
            "immut1",
            WorkflowState(state="INIT", step=0),
            workflow_name="demo-wf",
        )
        first = _require(self, wss.extract_workflow_summary(state_file))
        original_created = first["created_at_ns"]
        self.assertGreater(original_created, 0)

        self.store.save_session_state(
            "immut1",
            WorkflowState(
                state="RUNNING",
                step=1,
                created_at_ns=original_created + 999_999,
            ),
            workflow_name="demo-wf",
        )
        second = _require(self, wss.extract_workflow_summary(state_file))
        self.assertEqual(second["created_at_ns"], original_created)
        self.assertEqual(
            load_state_file_atomic(state_file)["created_at_ns"],
            original_created)

    def test_dual_yaml_json_conversation_id_sync_preserved_when_turn2_unset(
        self,) -> None:
        state_file = self.store.save_session_state(
            "sync1",
            WorkflowState(
                state="RUNNING",
                step=0,
                metadata={"conversation_id": "conv-turn1"},
            ),
            workflow_name="demo-wf",
        )
        self.store.save_session_state(
            "sync1",
            WorkflowState(state="RUNNING", step=1, metadata={}),
            workflow_name="demo-wf",
        )
        reloaded = load_state_file_atomic(state_file)
        self.assertEqual(reloaded.metadata.get("conversation_id"), "conv-turn1")
        summary = _require(self, wss.extract_workflow_summary(state_file))
        self.assertEqual(summary["conversation_id"], "conv-turn1")

    def test_external_yaml_conversation_id_edit_survives_subsequent_save(
        self,) -> None:
        state_file = self.store.save_session_state(
            "ext_conv",
            WorkflowState(
                state="RUNNING",
                step=0,
                metadata={"conversation_id": "conv-old"},
            ),
            workflow_name="demo-wf",
        )
        # External edit invalidates .summary.json (mtime_ns, size_bytes).
        state_file.write_text(
            "state: RUNNING\nstep: 1\nretries: 0\n"
            "metadata:\n  conversation_id: conv-externally-edited\n",
            encoding="utf-8",
        )
        save_state_file_atomic(
            state_file, WorkflowState(state="RUNNING", step=2, metadata={}))
        reloaded = load_state_file_atomic(state_file)
        self.assertEqual(reloaded.metadata.get("conversation_id"),
                         "conv-externally-edited")
        summary = _require(self, wss.extract_workflow_summary(state_file))
        self.assertEqual(summary["conversation_id"], "conv-externally-edited")

    def test_fresh_unbound_session_save_skips_redundant_yaml_reparse(
        self,) -> None:
        state_file = self.store.save_session_state(
            "unbound1",
            WorkflowState(state="RUNNING", step=0, metadata={}),
            workflow_name="demo-wf",
        )
        first = _require(self, wss.extract_workflow_summary(state_file))
        with mock.patch.object(
                state_store_mod.yaml,
                "safe_load",
                side_effect=AssertionError(
                    "fresh summary must skip YAML re-parse"),
        ):
            save_state_file_atomic(
                state_file, WorkflowState(state="RUNNING", step=1, metadata={}))
        second = _require(self, wss.extract_workflow_summary(state_file))
        self.assertEqual(second["created_at_ns"], first["created_at_ns"])
        self.assertEqual(second["conversation_id"], "")

    def test_concurrent_replace_between_yaml_and_summary_keeps_staleness(
        self,) -> None:
        state_file = self.store.save_session_state(
            "race_stat",
            WorkflowState(state="INIT", step=0),
            workflow_name="demo-wf",
        )
        real_write_json = state_store_mod.atomic_write_json_0600
        injected = {"done": False}

        def _concurrent_overwrite_before_summary(target: Path,
                                                 payload: Any) -> Path:
            # Simulates Process B overwriting STATE-<id>.yaml with RUNNING
            # after Process A's atomic_write_file_0600 replaced the file but
            # before Process A commits its WAITING_HUMAN .summary.json.
            if not injected["done"]:
                injected["done"] = True
                state_file.write_text(
                    "state: RUNNING\nstep: 9\nretries: 0\n"
                    "stuck_reason: ''\n"
                    "metadata:\n  conversation_id: conv-process-b\n",
                    encoding="utf-8",
                )
                prev_mtime = os.stat(state_file).st_mtime_ns
                os.utime(
                    state_file,
                    ns=(prev_mtime + 1_000_000, prev_mtime + 1_000_000),
                )
            return real_write_json(target, payload)

        with mock.patch.object(
                state_store_mod,
                "atomic_write_json_0600",
                side_effect=_concurrent_overwrite_before_summary,
        ):
            save_state_file_atomic(
                state_file,
                WorkflowState(state="WAITING_HUMAN", step=1),
            )

        summary_path = lease_os_mod.companion_path(state_file,
                                                   wss.SUMMARY_SUFFIX)
        stale_rec = _require(
            self,
            wss.WorkflowSummaryRecord.from_dict(read_json_dict(summary_path)),
        )
        self.assertFalse(stale_rec.matches_stat(os.stat(state_file)))
        resolved = _require(self, wss.extract_workflow_summary(state_file))
        self.assertEqual(resolved["state"], "RUNNING")
        self.assertEqual(resolved["step"], 9)
        self.assertEqual(resolved["conversation_id"], "conv-process-b")

    def test_infinity_numeric_values_in_yaml_and_summary_fail_closed(
        self,) -> None:
        inf_yaml = self.tmp_dir / "wf-inf" / "STATE-inf.yaml"
        inf_yaml.parent.mkdir(parents=True, exist_ok=True)
        inf_yaml.write_text("state: RUNNING\nstep: .inf\nretries: .inf\n",
                            encoding="utf-8")
        inf_summary_path = lease_os_mod.companion_path(inf_yaml,
                                                       wss.SUMMARY_SUFFIX)
        inf_summary_path.write_text('{"state": "RUNNING", "step": Infinity}',
                                    encoding="utf-8")
        summary = _require(self, wss.extract_workflow_summary(inf_yaml))
        self.assertEqual(summary["step"], 0)
        self.assertEqual(summary["retries"], 0)
        self.assertEqual(len(wss.list_workflow_summaries(self.tmp_dir)), 1)

    def test_save_preserves_yaml_fields_when_summary_sidecar_was_deleted(
        self,) -> None:
        state_file = self.store.save_session_state(
            "yaml_only",
            WorkflowState(
                state="RUNNING",
                step=1,
                metadata={"conversation_id": "conv-yaml-only"},
            ),
            workflow_name="wf-edge",
        )
        summary_path = lease_os_mod.companion_path(state_file,
                                                   wss.SUMMARY_SUFFIX)
        orig_rec = _require(
            self,
            wss.WorkflowSummaryRecord.from_dict(read_json_dict(summary_path)),
        )
        summary_path.unlink()

        save_state_file_atomic(
            state_file, WorkflowState(state="RUNNING", step=2, metadata={}))
        rebuilt = _require(
            self,
            wss.WorkflowSummaryRecord.from_dict(read_json_dict(summary_path)),
        )
        self.assertEqual(rebuilt.created_at_ns, orig_rec.created_at_ns)
        self.assertEqual(rebuilt.conversation_id, "conv-yaml-only")

    def test_load_hydrates_summary_fields_for_non_dict_or_invalid_created_at(
        self,) -> None:
        state_file = self.store.save_session_state(
            "nondict",
            WorkflowState(
                state="RUNNING",
                step=1,
                metadata={"conversation_id": "conv-sidecar"},
            ),
            workflow_name="wf-edge",
        )
        orig = _require(self, wss.extract_workflow_summary(state_file))

        state_file.write_text("just a scalar\n", encoding="utf-8")
        hydrated = load_state_file_atomic(state_file)
        self.assertEqual(hydrated["created_at_ns"], orig["created_at_ns"])
        self.assertEqual(hydrated.metadata.get("conversation_id"),
                         "conv-sidecar")

        # Negative/bool created_at_ns in YAML also backfills from .summary.json.
        state_file.write_text("state: RUNNING\nstep: 1\ncreated_at_ns: -5\n",
                              encoding="utf-8")
        hydrated_neg = load_state_file_atomic(state_file)
        self.assertEqual(hydrated_neg["created_at_ns"], orig["created_at_ns"])

    def test_delete_session_co_deletes_summary_lock_and_lease_companions(
        self,) -> None:
        state_file = self.store.save_session_state(
            "del1",
            WorkflowState(state="RUNNING", step=1),
            workflow_name="demo-wf",
        )
        with self.store.acquire_active_runner_lease("del1", "demo-wf"):
            pass
        lease_os_mod.companion_path(state_file,
                                    lease_os_mod.LEASE_SUFFIX).write_text(
                                        '{"runner_pid": 999999}',
                                        encoding="utf-8")
        self.assertTrue(
            self.store.delete_session("del1", workflow_name="demo-wf"))
        self.assertFalse(state_file.exists())
        for suffix in wss.COMPANION_SUFFIXES:
            self.assertFalse(
                lease_os_mod.companion_path(state_file, suffix).exists())

    def test_list_workflow_summaries_filters_sorts_and_limits(self) -> None:
        self.assertEqual(
            wss.list_workflow_summaries(self.tmp_dir / "does-not-exist"), [])
        yml_file = self.tmp_dir / "wf-a" / "STATE-old.yml"
        yml_file.parent.mkdir(parents=True, exist_ok=True)
        yml_file.write_text(
            "state: DONE\nstep: 5\nmetadata:\n  conversation_id: conv-1\n",
            encoding="utf-8",
        )
        os.utime(yml_file, ns=(1_000_000_000, 1_000_000_000))

        s1 = self.store.save_session_state(
            "s1",
            WorkflowState(state="RUNNING",
                          step=1,
                          metadata={"conversation_id": "conv-1"}),
            workflow_name="wf-a",
        )
        os.utime(s1, ns=(2_000_000_000, 2_000_000_000))
        s2 = self.store.save_session_state(
            "s2",
            WorkflowState(state="RUNNING",
                          step=2,
                          metadata={"conversation_id": "conv-2"}),
            workflow_name="wf-b",
        )
        os.utime(s2, ns=(3_000_000_000, 3_000_000_000))
        s3 = self.store.save_session_state(
            "s3",
            WorkflowState(state="RETRY", step=0, metadata={}),
            workflow_name="wf-c",
        )
        os.utime(s3, ns=(4_000_000_000, 4_000_000_000))

        self.assertEqual(wss.list_workflow_summaries(self.tmp_dir, limit=0), [])
        self.assertEqual(wss.list_workflow_summaries(self.tmp_dir, limit=-3),
                         [])

        filtered = wss.list_workflow_summaries(self.tmp_dir,
                                               conversation_id="conv-1",
                                               active_only=True)
        self.assertEqual([w["state_id"] for w in filtered], ["s3", "s1"])
        self.assertEqual(
            [
                w["state_id"]
                for w in wss.list_workflow_summaries(self.tmp_dir, limit=1)
            ],
            ["s3"],
        )
        all_conv1 = wss.list_workflow_summaries(self.tmp_dir,
                                                conversation_id="conv-1")
        self.assertIn("old", [w["state_id"] for w in all_conv1])


class YamlRunnerLeaseIntegrationTest(unittest.TestCase):
    """Covers `yaml_runner` lease binding and conversation env detection."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wss_runner_sidecar_")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.store = WorkflowStateStore(self.tmp_dir)

    def test_detect_active_conversation_id_honors_emu_dev_cli_env_fallback(
        self,) -> None:
        with mock.patch.dict(
                os.environ,
            {
                "ANTIGRAVITY_CONVERSATION_ID": "",
                "JETSKI_CONVERSATION_ID": "",
                "EMU_DEV_CLI_CONVERSATION_ID": "conv-cli-fallback",
            },
                clear=False,
        ):
            self.assertEqual(detect_active_conversation_id(),
                             "conv-cli-fallback")

        with mock.patch.dict(
                os.environ,
            {
                "ANTIGRAVITY_CONVERSATION_ID": "",
                "JETSKI_CONVERSATION_ID": "conv-jetski",
                "EMU_DEV_CLI_CONVERSATION_ID": "conv-cli-fallback",
            },
                clear=False,
        ):
            self.assertEqual(detect_active_conversation_id(), "conv-jetski")

    def test_execute_workflow_step_rejects_contended_session_until_release(
        self,) -> None:
        wf_yaml = self.tmp_dir / "demo_wf.yaml"
        wf_yaml.write_text(
            "name: demo-wf\nsteps:\n  - step: 0\n    prompt: Step 0\n",
            encoding="utf-8",
        )
        sid = init_workflow_session(wf_yaml, state_base_dir=self.tmp_dir)
        state_file = self.tmp_dir / "demo-wf" / f"STATE-{sid}.yaml"

        held = threading.Event()
        release = threading.Event()

        def _hold_lease() -> None:
            with self.store.acquire_active_runner_lease(sid, "demo-wf"):
                held.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_lease)
        holder.start()
        self.assertTrue(held.wait(timeout=5.0))
        try:
            err_buf = io.StringIO()
            rc_contended = execute_workflow_step(wf_yaml,
                                                 sid,
                                                 state_base_dir=self.tmp_dir,
                                                 error_stream=err_buf)
            self.assertEqual(rc_contended, 1)
            err_msg = err_buf.getvalue()
            self.assertIn("already executing", err_msg)
            self.assertIn(f"PID {os.getpid()}", err_msg)
            self.assertIn(".run.lock", err_msg)
            self.assertIn(f"emu-dev-cli workflow demo-wf --state={sid}",
                          err_msg)
        finally:
            release.set()
            holder.join(timeout=5.0)

        rc_ok = execute_workflow_step(wf_yaml,
                                      sid,
                                      state_base_dir=self.tmp_dir,
                                      output_stream=io.StringIO())
        self.assertEqual(rc_ok, 0)
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )

    def test_execute_workflow_step_holds_live_lease_without_fd_leak(
        self,) -> None:
        probe_script = self.tmp_dir / "check_lease.py"
        marker_file = self.tmp_dir / "verifier_ran.marker"
        wf_state_dir = self.tmp_dir / "active-probe-wf"
        probe_script.write_text(
            textwrap.dedent(f"""\
                import os, pathlib, sys
                sys.path.insert(0, {str(REPO_ROOT / 'src')!r})
                from lib import workflow_lease_os as lease_os
                from lib import workflow_runner_lease as lease
                files = sorted(pathlib.Path(sys.argv[1]).glob('STATE-*.yaml'))
                assert len(files) == 1, files
                sf = files[0]
                probe = lease.probe_runner_lease(sf)
                live = lease.RunnerLeaseStatus.ACTIVE_LIVE_OWNER
                assert probe.status == live, probe
                assert probe.runner_pid == os.getppid(), (probe, os.getppid())
                lock_path = lease_os.companion_path(
                    sf, lease_os.RUN_LOCK_SUFFIX
                )
                lock_resolved = str(lock_path.resolve())
                proc_fd = pathlib.Path('/proc/self/fd')
                if proc_fd.is_dir():
                    for entry in proc_fd.iterdir():
                        try:
                            target = str(entry.resolve())
                        except OSError:
                            continue
                        assert target != lock_resolved, f'leaked fd: {{entry}}'
                pathlib.Path(sys.argv[2]).write_text(
                    'verified', encoding='utf-8'
                )
                """),
            encoding="utf-8",
        )
        wf_yaml = self.tmp_dir / "active_probe_wf.yaml"
        wf_yaml.write_text(
            "name: active-probe-wf\n"
            "steps:\n"
            "  - step: 0\n"
            "    prompt: Step 0\n"
            f"    verifier_cmd: [{sys.executable!r}, {str(probe_script)!r}, "
            f"{str(wf_state_dir)!r}, {str(marker_file)!r}]\n",
            encoding="utf-8",
        )
        sid = init_workflow_session(wf_yaml, state_base_dir=self.tmp_dir)
        state_file = wf_state_dir / f"STATE-{sid}.yaml"

        self.assertEqual(
            execute_workflow_step(
                wf_yaml,
                sid,
                state_base_dir=self.tmp_dir,
                output_stream=io.StringIO(),
            ),
            0,
        )
        err_buf = io.StringIO()
        rc = execute_workflow_step(
            wf_yaml,
            sid,
            state_base_dir=self.tmp_dir,
            output_stream=io.StringIO(),
            error_stream=err_buf,
        )
        self.assertEqual(rc, 0, msg=err_buf.getvalue())
        self.assertTrue(marker_file.is_file())
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )

    def test_execute_workflow_step_releases_lease_when_step_handler_raises(
        self,) -> None:
        wf_yaml = self.tmp_dir / "err_wf.yaml"
        wf_yaml.write_text(
            "name: err-wf\nsteps:\n  - step: 0\n    prompt: Step 0\n",
            encoding="utf-8",
        )
        sid = init_workflow_session(wf_yaml, state_base_dir=self.tmp_dir)
        state_file = self.tmp_dir / "err-wf" / f"STATE-{sid}.yaml"

        class _ExplodingStep:

            def execute(self, _ctx: Any) -> int:
                raise RuntimeError("boom inside step")

        with mock.patch.object(
                WorkflowStepFactory,
                "create_step",
                return_value=_ExplodingStep(),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom inside step"):
                execute_workflow_step(wf_yaml, sid, state_base_dir=self.tmp_dir)
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )


if __name__ == "__main__":
    unittest.main()
