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
"""Unit tests for `lib.workflow_execution_lease` and store lease binding."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, TypeVar
import unittest
from unittest import mock

from lib import workflow_execution_lease as exec_lease_mod
from lib import workflow_lease_os as lease_os_mod
from lib import workflow_runner_lease as lease_mod
from lib import workflow_state_summary as wss
from workflows.core.state_store import WorkflowState, WorkflowStateStore

_T = TypeVar("_T")


def _require(test_case: unittest.TestCase, value: _T | None) -> _T:
    """Asserts `value` is not `None` and narrows its static type."""
    test_case.assertIsNotNone(value)
    if value is None:  # pragma: no cover - unreachable after assertIsNotNone
        raise AssertionError("Expected non-None value")
    return value


class SessionExecutionLeaseTest(unittest.TestCase):
    """Covers `SessionExecutionLease` acquisition, re-entrancy, and cleanup."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wss_exec_lease_")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.store = WorkflowStateStore(self.tmp_dir)

    def test_lock_then_publish_and_read_only_acquired_property(self) -> None:
        state_file = self.store.save_session_state(
            "lease1",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )
        self.assertFalse(lease_mod.is_runner_actively_executing(state_file))

        with self.store.acquire_active_runner_lease("lease1",
                                                    "demo-wf") as lease:
            self.assertTrue(lease.acquired)
            with self.assertRaises(AttributeError):
                lease.acquired = False  # type: ignore[misc]

            probe = lease_mod.probe_runner_lease(state_file)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe.runner_pid, os.getpid())
            self.assertTrue(lease_mod.is_runner_actively_executing(state_file))

            summary = _require(self, wss.extract_workflow_summary(state_file))
            self.assertTrue(summary["is_runner_active"])
            self.assertFalse(summary["is_auto_resumable"])

        self.assertFalse(lease.acquired)
        self.assertFalse(
            lease_os_mod.companion_path(state_file,
                                        lease_os_mod.LEASE_SUFFIX).is_file())
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )

    def test_store_acquire_lease_allows_omitting_workflow_name_with_state_file(
        self,) -> None:
        state_file = self.store.save_session_state(
            "explicit_sf",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        with self.store.acquire_active_runner_lease(
                "explicit_sf", state_file=state_file) as lease:
            self.assertTrue(lease.acquired)
            self.assertTrue(lease_mod.is_runner_actively_executing(state_file))

        with self.assertRaisesRegex(ValueError, "Invalid session_id"):
            with self.store.acquire_active_runner_lease("../bad"):
                pass

        with self.assertRaisesRegex(
                ValueError,
                r"Cannot acquire runner lease for session 'nonexistent'.*"
                r"workflow_name is required",
        ):
            with self.store.acquire_active_runner_lease("nonexistent"):
                pass

    def test_reentrant_same_thread_resets_nested_handle_without_unlocking(
        self,) -> None:
        state_file = self.store.save_session_state(
            "reent1",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        with self.store.acquire_active_runner_lease("reent1",
                                                    "demo-wf") as outer:
            self.assertTrue(outer.acquired)
            with self.store.acquire_active_runner_lease("reent1",
                                                        "demo-wf") as inner:
                self.assertTrue(inner.acquired)
                self.assertTrue(
                    lease_mod.is_runner_actively_executing(state_file))
            self.assertFalse(inner.acquired)
            self.assertTrue(outer.acquired)
            self.assertTrue(lease_mod.is_runner_actively_executing(state_file))

        self.assertFalse(outer.acquired)
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )

    def test_contending_thread_fails_without_modifying_owner_lease_json(
        self,) -> None:
        state_file = self.store.save_session_state(
            "contend1",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lease_path = lease_os_mod.companion_path(state_file,
                                                 lease_os_mod.LEASE_SUFFIX)
        with self.store.acquire_active_runner_lease("contend1", "demo-wf"):
            contender_acquired: list[bool] = []

            def _contend() -> None:
                with self.store.acquire_active_runner_lease(
                        "contend1", "demo-wf") as c:
                    contender_acquired.append(c.acquired)

            worker = threading.Thread(target=_contend)
            worker.start()
            worker.join(timeout=5.0)
            self.assertEqual(contender_acquired, [False])
            self.assertTrue(lease_path.is_file())

    def test_direct_context_manager_and_double_acquire_release_idempotence(
        self,) -> None:
        state_file = self.store.save_session_state(
            "idem1",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        with exec_lease_mod.SessionExecutionLease(state_file) as direct_lease:
            self.assertTrue(direct_lease.acquired)
        self.assertFalse(direct_lease.acquired)

        lease = exec_lease_mod.SessionExecutionLease(state_file)
        self.addCleanup(lease.release)
        self.assertTrue(lease.acquire())
        self.assertTrue(lease.acquire())
        lease.release()
        self.assertFalse(lease.acquired)
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )
        lease.release()

    def test_acquire_rolls_back_fd_and_lock_when_publish_or_flock_fails(
        self,) -> None:
        state_file = self.store.save_session_state(
            "rollback1",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        failing_publish = exec_lease_mod.SessionExecutionLease(state_file)
        self.addCleanup(failing_publish.release)
        with mock.patch.object(
                exec_lease_mod,
                "atomic_write_json_0600",
                side_effect=OSError("publish failed"),
        ):
            with self.assertRaisesRegex(OSError, "publish failed"):
                failing_publish.acquire()
        self.assertFalse(failing_publish.acquired)
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )

        # Unexpected non-contention flock OSError must close the opened fd.
        failing_flock = exec_lease_mod.SessionExecutionLease(state_file)
        self.addCleanup(failing_flock.release)
        with mock.patch.object(
                exec_lease_mod,
                "flock_fd",
                side_effect=OSError(errno.ENOLCK, "no locks"),
        ):
            with self.assertRaisesRegex(OSError, "no locks"):
                failing_flock.acquire()
        self.assertFalse(failing_flock.acquired)

    def test_acquire_clears_stale_orphaned_lease_before_publishing_new_owner(
        self,) -> None:
        state_file = self.store.save_session_state(
            "crash_reacq",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lock_path = lease_os_mod.companion_path(state_file,
                                                lease_os_mod.RUN_LOCK_SUFFIX)
        lease_path = lease_os_mod.companion_path(state_file,
                                                 lease_os_mod.LEASE_SUFFIX)
        lease_os_mod.atomic_write_json_0600(
            lease_path,
            {
                "runner_pid": 999_999_999,
                "proc_start_identity": "dead"
            },
        )

        observed_probe: list[lease_mod.LeaseProbeResult] = []
        real_identity = exec_lease_mod.get_process_start_identity
        no_sleep_ops = lease_mod._ProbeOps(sleep=lambda _sec: None)

        def _probe_mid_publish(pid: int, *, process_runner: Any = None) -> str:
            self.assertFalse(lease_path.exists())
            observed_probe.append(
                lease_mod._probe_lease_readonly(lock_path,
                                                lease_path,
                                                ops=no_sleep_ops))
            return real_identity(pid, process_runner=process_runner)

        with mock.patch.object(
                exec_lease_mod,
                "get_process_start_identity",
                side_effect=_probe_mid_publish,
        ):
            with self.store.acquire_active_runner_lease("crash_reacq",
                                                        "demo-wf"):
                pass

        self.assertEqual(len(observed_probe), 1)
        self.assertEqual(
            observed_probe[0].status,
            lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER,
        )
        self.assertEqual(observed_probe[0].reason, "locked_publish_window")

    def test_acquire_retries_transient_contention_even_with_orphaned_lease_json(
        self,) -> None:
        state_file = self.store.save_session_state(
            "retry_orphan",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lease_os_mod.atomic_write_json_0600(
            lease_os_mod.companion_path(state_file, lease_os_mod.LEASE_SUFFIX),
            {
                "runner_pid": 999_999_999,
                "proc_start_identity": "dead"
            },
        )
        real_flock = exec_lease_mod.flock_fd
        attempts = {"count": 0}

        def _transient_contention(fd: int,
                                  *,
                                  acquire: bool = True,
                                  shared: bool = False) -> bool:
            if acquire and attempts["count"] < 2:
                attempts["count"] += 1
                return False
            return real_flock(fd, acquire=acquire, shared=shared)

        with mock.patch.object(
                exec_lease_mod, "flock_fd",
                side_effect=_transient_contention), mock.patch.object(
                    exec_lease_mod.time, "sleep"):
            with self.store.acquire_active_runner_lease("retry_orphan",
                                                        "demo-wf") as lease:
                self.assertTrue(lease.acquired)
        self.assertEqual(attempts["count"], 2)


if __name__ == "__main__":
    unittest.main()
