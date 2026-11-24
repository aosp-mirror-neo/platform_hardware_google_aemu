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
"""Unit tests for `lib.workflow_runner_lease` probing and orphan reclamation."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
import errno
import os
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest import mock

from lib.path_utils import read_json_dict
from lib import workflow_execution_lease as exec_lease_mod
from lib import workflow_lease_os as lease_os_mod
from lib import workflow_runner_lease as lease_mod
from workflows.core.state_store import WorkflowState, WorkflowStateStore


@contextlib.contextmanager
def _locked_lease(
    state_file: Path,
    lease_payload: dict[str, Any] | None = None,
) -> Iterator[tuple[Path, Path, Callable[[], None]]]:
    """Creates `state_file`, locks `.run.lock`, and optionally writes lease."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("state: RUNNING\nstep: 0\n", encoding="utf-8")
    lock_path = lease_os_mod.companion_path(state_file,
                                            lease_os_mod.RUN_LOCK_SUFFIX)
    fd = lease_os_mod.open_lock_fd(lock_path, create=True)
    os.write(fd, b"\x00")
    if not lease_os_mod.flock_fd(fd, acquire=True):
        os.close(fd)
        raise AssertionError("Failed to lock test .run.lock")
    lease_path = lease_os_mod.companion_path(state_file,
                                             lease_os_mod.LEASE_SUFFIX)
    if lease_payload is not None:
        lease_os_mod.atomic_write_json_0600(lease_path, lease_payload)
    closed = False

    def _release() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        with contextlib.suppress(OSError):
            lease_os_mod.flock_fd(fd, acquire=False)
        with contextlib.suppress(OSError):
            os.close(fd)

    try:
        yield lock_path, lease_path, _release
    finally:
        _release()


class _ScriptedProbe:
    """Deterministic `_ProbeOps` fake driving scripted lock/read/sleep steps."""

    def __init__(
        self,
        *,
        lock_steps: list[lease_mod._LockProbeState | Callable[[Path], Any]] |
        None = None,
        read_steps: list[dict[str, Any] | None | Callable[[Path], Any]] |
        None = None,
        sleep_hooks: list[Callable[[], None]] | None = None,
    ) -> None:
        self._lock_iter = iter(lock_steps) if lock_steps is not None else None
        self._read_iter = iter(read_steps) if read_steps is not None else None
        self._sleep_iter = iter(sleep_hooks or [])
        self.sleep_count = 0

    def probe_lock(self, lock_path: Path) -> lease_mod._LockProbeState:
        if self._lock_iter is None:
            return lease_mod._try_shared_lock_status(lock_path)
        step = next(self._lock_iter)
        return step(lock_path) if callable(step) else step

    def read_lease(self, lease_path: Path) -> dict[str, Any] | None:
        if self._read_iter is None:
            return read_json_dict(lease_path)
        step = next(self._read_iter)
        return step(lease_path) if callable(step) else step

    def sleep(self, _seconds: float) -> None:
        self.sleep_count += 1
        hook = next(self._sleep_iter, None)
        if hook is not None:
            hook()

    def to_ops(self) -> lease_mod._ProbeOps:
        return lease_mod._ProbeOps(
            probe_lock=self.probe_lock,
            read_lease=self.read_lease,
            sleep=self.sleep,
        )


def _live_metadata(session_id: str = "live") -> dict[str, Any]:
    """Returns a valid `.lease.json` payload owned by the current process."""
    pid = os.getpid()
    return {
        "session_id": session_id,
        "runner_pid": pid,
        "proc_start_identity": lease_os_mod.get_process_start_identity(pid),
        "acquired_at_ns": 100,
    }


def _dead_metadata(session_id: str = "dead") -> dict[str, Any]:
    """Returns a `.lease.json` payload pointing at a non-existent PID."""
    return {
        "session_id": session_id,
        "runner_pid": 999_999_999,
        "proc_start_identity": "old",
        "acquired_at_ns": 50,
    }


class RunnerLeaseProbeTest(unittest.TestCase):
    """Covers read-only probes, `_ProbeOps` races, and orphan reclamation."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wss_probe_test_")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)
        self.store = WorkflowStateStore(self.tmp_dir)

    def test_read_only_probe_releases_shared_lock_before_reading_lease_json(
        self,) -> None:
        # Verifies read-only probing drops LOCK_SH before reading .lease.json
        # so a concurrent runner can immediately acquire LOCK_EX and publish.
        state_file = self.store.save_session_state(
            "nonblock1",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lock_path = lease_os_mod.companion_path(state_file,
                                                lease_os_mod.RUN_LOCK_SUFFIX)
        lock_path.write_bytes(b"\x00")
        lease_path = lease_os_mod.companion_path(state_file,
                                                 lease_os_mod.LEASE_SUFFIX)
        lease_os_mod.atomic_write_json_0600(lease_path, _dead_metadata())

        runner_lease = exec_lease_mod.SessionExecutionLease(state_file)
        self.addCleanup(runner_lease.release)
        acquired_during_probe: list[bool] = []

        def _start_runner_during_read(path: Path) -> dict[str, Any] | None:
            if not acquired_during_probe:
                acquired_during_probe.append(runner_lease.acquire())
            return read_json_dict(path)

        ops = _ScriptedProbe(read_steps=[
            _start_runner_during_read,
            read_json_dict,
        ]).to_ops()
        probe = lease_mod._probe_lease_readonly(lock_path, lease_path, ops=ops)
        self.assertEqual(acquired_during_probe, [True])
        self.assertEqual(probe.status,
                         lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
        self.assertEqual(probe.runner_pid, os.getpid())

    def test_readonly_recheck_handles_restricted_lock_and_clean_exit_races(
        self,) -> None:
        sf_restricted = self.store.save_session_state(
            "race_restricted",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lock_restricted = lease_os_mod.companion_path(
            sf_restricted, lease_os_mod.RUN_LOCK_SUFFIX)
        lease_restricted = lease_os_mod.companion_path(
            sf_restricted, lease_os_mod.LEASE_SUFFIX)
        lease_os_mod.atomic_write_json_0600(lease_restricted, _dead_metadata())

        ops_restricted = _ScriptedProbe(lock_steps=[
            lease_mod._LockProbeState.ABSENT,
            lease_mod._LockProbeState.RESTRICTED,
        ]).to_ops()
        probe_a = lease_mod._probe_lease_readonly(lock_restricted,
                                                  lease_restricted,
                                                  ops=ops_restricted)
        self.assertEqual(probe_a.status,
                         lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
        self.assertEqual(probe_a.reason, "lock_open_restricted")

        sf_exited = self.store.save_session_state(
            "race_exited",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lock_exited = lease_os_mod.companion_path(sf_exited,
                                                  lease_os_mod.RUN_LOCK_SUFFIX)
        lock_exited.write_bytes(b"\x00")
        lease_exited = lease_os_mod.companion_path(sf_exited,
                                                   lease_os_mod.LEASE_SUFFIX)
        lease_os_mod.atomic_write_json_0600(lease_exited, _live_metadata())

        def _unlink_after_read(path: Path) -> dict[str, Any] | None:
            data = read_json_dict(path)
            lease_exited.unlink(missing_ok=True)
            return data

        ops_exited = _ScriptedProbe(read_steps=[_unlink_after_read]).to_ops()
        probe_b = lease_mod._probe_lease_readonly(lock_exited,
                                                  lease_exited,
                                                  ops=ops_exited)
        self.assertEqual(probe_b.status, lease_mod.RunnerLeaseStatus.UNLOCKED)
        self.assertEqual(probe_b.reason, "unlocked")

    def test_dead_owner_backoff_post_read_takeover_rereads_after_lock_confirm(
        self,) -> None:
        # Regression test for Finding #1: Runner A unlocks during backoff so
        # reprobe sees UNLOCKED, _resolve_non_locked_state reads stale dead
        # metadata, and Runner B acquires LOCK_EX + publishes live metadata
        # AFTER that read returns and BEFORE the lock re-check.
        handoff_sf = self.tmp_dir / "wf" / "STATE-post-read-handoff.yaml"
        runner_b = exec_lease_mod.SessionExecutionLease(handoff_sf)
        self.addCleanup(runner_b.release)

        with _locked_lease(handoff_sf, _dead_metadata()) as (
                lock_path,
                lease_path,
                release_lock,
        ):

            def _read_then_runner_b_takes_over(
                    path: Path) -> dict[str, Any] | None:
                stale_snapshot = read_json_dict(path)
                self.assertTrue(runner_b.acquire())
                return stale_snapshot

            ops = _ScriptedProbe(
                read_steps=[
                    read_json_dict,
                    _read_then_runner_b_takes_over,
                    read_json_dict,
                ],
                sleep_hooks=[release_lock],
            ).to_ops()
            probe = lease_mod._probe_lease_readonly(lock_path,
                                                    lease_path,
                                                    ops=ops)

        self.assertEqual(probe.status,
                         lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
        self.assertEqual(probe.reason, "live_owner")
        self.assertEqual(probe.runner_pid, os.getpid())

    def test_dead_owner_backoff_post_read_takeover_pre_unlink_retries_once(
        self,) -> None:
        # Runner B acquires LOCK_EX after the unlocked-reprobe read but BEFORE
        # unlinking stale dead .lease.json; probe sleeps once and re-reads.
        with self.subTest(case="runner_b_publishes_live_during_retry_sleep"):
            sf = self.tmp_dir / "wf" / "STATE-takeover-pre-unlink-live.yaml"
            with _locked_lease(sf, _dead_metadata()) as (lock_path, lease_path,
                                                         _release):
                scripted = _ScriptedProbe(
                    lock_steps=[
                        lease_mod._LockProbeState.LOCKED,
                        lease_mod._LockProbeState.UNLOCKED,
                        lease_mod._LockProbeState.LOCKED,
                    ],
                    read_steps=[
                        _dead_metadata(),
                        _dead_metadata(),
                        _dead_metadata(),
                        _live_metadata("takeover"),
                    ],
                )
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=scripted.to_ops())
            self.assertEqual(scripted.sleep_count, 2)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe.reason, "live_owner")
            self.assertEqual(probe.runner_pid, os.getpid())

        with self.subTest(case="runner_b_unlinks_during_retry_sleep"):
            sf = self.tmp_dir / "wf" / "STATE-takeover-pre-unlink-pubwin.yaml"
            with _locked_lease(sf, _dead_metadata()) as (lock_path, lease_path,
                                                         _release):
                scripted = _ScriptedProbe(
                    lock_steps=[
                        lease_mod._LockProbeState.LOCKED,
                        lease_mod._LockProbeState.UNLOCKED,
                        lease_mod._LockProbeState.LOCKED,
                        lease_mod._LockProbeState.LOCKED,
                    ],
                    read_steps=[
                        _dead_metadata(),
                        _dead_metadata(),
                        _dead_metadata(),
                        None,
                    ],
                )
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=scripted.to_ops())
            self.assertEqual(scripted.sleep_count, 2)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe.reason, "locked_publish_window")

    def test_dead_owner_backoff_pre_read_handoff_to_live_runner(self) -> None:
        # Runner A unlocks during backoff, then Runner B acquires LOCK_EX and
        # publishes live .lease.json before the recheck read begins.
        handoff_sf = self.tmp_dir / "wf" / "STATE-pre-read-handoff.yaml"
        runner_b = exec_lease_mod.SessionExecutionLease(handoff_sf)
        self.addCleanup(runner_b.release)

        with _locked_lease(handoff_sf, _dead_metadata()) as (
                lock_path,
                lease_path,
                release_lock,
        ):

            def _runner_b_acquires_before_read(
                    path: Path) -> dict[str, Any] | None:
                self.assertTrue(runner_b.acquire())
                return read_json_dict(path)

            ops = _ScriptedProbe(
                read_steps=[
                    read_json_dict,
                    _runner_b_acquires_before_read,
                    read_json_dict,
                ],
                sleep_hooks=[release_lock],
            ).to_ops()
            probe = lease_mod._probe_lease_readonly(lock_path,
                                                    lease_path,
                                                    ops=ops)

        self.assertEqual(probe.status,
                         lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
        self.assertEqual(probe.reason, "live_owner")
        self.assertEqual(probe.runner_pid, os.getpid())

    def test_dead_owner_backoff_recovery_clean_exit_orphan_and_replacement(
        self,) -> None:
        with self.subTest(case="pre_unlink_recovery_window"):
            sf = self.tmp_dir / "wf" / "STATE-recovery-win.yaml"
            with _locked_lease(sf, _dead_metadata()) as (lock_path, lease_path,
                                                         _release):
                ops = _ScriptedProbe(
                    sleep_hooks=[lambda: lease_path.unlink(missing_ok=True)
                                ]).to_ops()
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=ops)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe.reason, "locked_publish_window")

        with self.subTest(case="clean_exit_resolves_unlocked"):
            sf = self.tmp_dir / "wf" / "STATE-clean-exit.yaml"
            with _locked_lease(sf, _dead_metadata()) as (
                    lock_path,
                    lease_path,
                    release_lock,
            ):

                def _clean_exit() -> None:
                    lease_path.unlink(missing_ok=True)
                    release_lock()

                ops = _ScriptedProbe(sleep_hooks=[_clean_exit]).to_ops()
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=ops)
            self.assertEqual(probe.status, lease_mod.RunnerLeaseStatus.UNLOCKED)
            self.assertEqual(probe.reason, "unlocked")

        with self.subTest(case="unlocked_leftover_is_orphaned"):
            sf = self.tmp_dir / "wf" / "STATE-leftover.yaml"
            with _locked_lease(sf, _dead_metadata()) as (
                    lock_path,
                    lease_path,
                    release_lock,
            ):
                ops = _ScriptedProbe(sleep_hooks=[release_lock]).to_ops()
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=ops)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ORPHANED_DEAD_OWNER)
            self.assertEqual(probe.reason, "unlocked_with_orphaned_lease")

        with self.subTest(case="release_during_locked_reread_is_unlocked"):
            sf = self.tmp_dir / "wf" / "STATE-locked-reread-release.yaml"
            with _locked_lease(sf, _dead_metadata()) as (
                    lock_path,
                    lease_path,
                    release_lock,
            ):

                def _release_on_reread(path: Path) -> dict[str, Any] | None:
                    lease_path.unlink(missing_ok=True)
                    release_lock()
                    return read_json_dict(path)

                ops = _ScriptedProbe(read_steps=[
                    read_json_dict,
                    _release_on_reread,
                ]).to_ops()
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=ops)
            self.assertEqual(probe.status, lease_mod.RunnerLeaseStatus.UNLOCKED)
            self.assertEqual(probe.reason, "unlocked_after_release_window")

        with self.subTest(case="replaced_by_live_owner"):
            sf = self.tmp_dir / "wf" / "STATE-replaced.yaml"
            with _locked_lease(sf, _dead_metadata()) as (lock_path, lease_path,
                                                         _release):
                ops = _ScriptedProbe(sleep_hooks=[
                    lambda: lease_os_mod.atomic_write_json_0600(
                        lease_path, _live_metadata("replaced"))
                ]).to_ops()
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=ops)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe.runner_pid, os.getpid())

        with self.subTest(case="restricted_on_reprobe"):
            sf = self.tmp_dir / "wf" / "STATE-dead-restr.yaml"
            with _locked_lease(sf, _dead_metadata()) as (lock_path, lease_path,
                                                         _release):
                ops = _ScriptedProbe(lock_steps=[
                    lease_mod._LockProbeState.LOCKED,
                    lease_mod._LockProbeState.RESTRICTED,
                ]).to_ops()
                probe = lease_mod._probe_lease_readonly(lock_path,
                                                        lease_path,
                                                        ops=ops)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe.reason, "lock_open_restricted")

    def test_empty_metadata_publish_and_release_window_outcomes(self) -> None:
        # Covers _classify_locked_owner empty-metadata retry + _REPROBE_OUTCOMES
        # dispatch for UNLOCKED, LOCKED, ABSENT, and RESTRICTED.
        state_file = self.store.save_session_state(
            "pubwin",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        with _locked_lease(state_file) as (lock_path, lease_path, release_lock):
            # Still locked after backoff -> publish window fail-safe active.
            probe_locked = lease_mod._probe_lease_readonly(
                lock_path, lease_path, ops=_ScriptedProbe().to_ops())
            self.assertEqual(probe_locked.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe_locked.reason, "locked_publish_window")

            # Restricted on reprobe -> fail-safe active.
            probe_restricted = lease_mod._probe_lease_readonly(
                lock_path,
                lease_path,
                ops=_ScriptedProbe(lock_steps=[
                    lease_mod._LockProbeState.LOCKED,
                    lease_mod._LockProbeState.RESTRICTED,
                ]).to_ops(),
            )
            self.assertEqual(probe_restricted.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertEqual(probe_restricted.reason, "lock_open_restricted")

            # Absent lock after backoff -> UNLOCKED / lock_file_absent.
            probe_absent = lease_mod._probe_lease_readonly(
                lock_path,
                lease_path,
                ops=_ScriptedProbe(lock_steps=[
                    lease_mod._LockProbeState.LOCKED,
                    lease_mod._LockProbeState.ABSENT,
                ]).to_ops(),
            )
            self.assertEqual(probe_absent.status,
                             lease_mod.RunnerLeaseStatus.UNLOCKED)
            self.assertEqual(probe_absent.reason, "lock_file_absent")

            # Released during backoff -> unlocked_after_release_window.
            probe_released = lease_mod._probe_lease_readonly(
                lock_path,
                lease_path,
                ops=_ScriptedProbe(sleep_hooks=[release_lock]).to_ops(),
            )
            self.assertEqual(probe_released.status,
                             lease_mod.RunnerLeaseStatus.UNLOCKED)
            self.assertEqual(probe_released.reason,
                             "unlocked_after_release_window")

    def test_probe_fails_safe_active_on_non_contention_flock_oserror(
        self,) -> None:
        state_file = self.store.save_session_state(
            "enolck",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lease_os_mod.companion_path(
            state_file, lease_os_mod.RUN_LOCK_SUFFIX).write_bytes(b"\x00")
        with mock.patch.object(
                lease_mod,
                "flock_fd",
                side_effect=OSError(errno.ENOLCK, "no locks available"),
        ):
            ro_probe = lease_mod.probe_runner_lease(state_file,
                                                    reclaim_orphaned=False)
            reclaim_probe = lease_mod.probe_runner_lease(state_file,
                                                         reclaim_orphaned=True)
        self.assertEqual(ro_probe.status,
                         lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
        self.assertEqual(ro_probe.reason, "lock_open_restricted")
        self.assertEqual(reclaim_probe.status,
                         lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
        self.assertEqual(reclaim_probe.reason, "lock_open_restricted")

    def test_probe_reclaim_orphaned_locks_and_unlinks_when_lock_absent(
        self,) -> None:
        state_file = self.store.save_session_state(
            "orphan_absent",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        lock_path = lease_os_mod.companion_path(state_file,
                                                lease_os_mod.RUN_LOCK_SUFFIX)
        lease_path = lease_os_mod.companion_path(state_file,
                                                 lease_os_mod.LEASE_SUFFIX)
        lease_os_mod.atomic_write_json_0600(lease_path, {
            "runner_pid": 12345,
            "acquired_at_ns": -50
        })

        read_only = lease_mod.probe_runner_lease(state_file,
                                                 reclaim_orphaned=False)
        self.assertEqual(read_only.status,
                         lease_mod.RunnerLeaseStatus.ORPHANED_DEAD_OWNER)
        self.assertEqual(read_only.reason,
                         "lock_file_absent_with_orphaned_lease")
        self.assertEqual(read_only.acquired_at_ns, 0)
        self.assertTrue(lease_path.is_file())

        reclaimed = lease_mod.probe_runner_lease(state_file,
                                                 reclaim_orphaned=True)
        self.assertEqual(reclaimed.status,
                         lease_mod.RunnerLeaseStatus.ORPHANED_DEAD_OWNER)
        self.assertFalse(lease_path.exists())
        self.assertTrue(lock_path.is_file())
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file,
                                         reclaim_orphaned=True).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )

    def test_probe_reclaim_orphaned_preserves_live_lease_and_handles_errors(
        self,) -> None:
        state_file = self.store.save_session_state(
            "reclaim_live",
            WorkflowState(state="RUNNING", step=0),
            workflow_name="demo-wf",
        )
        self.assertEqual(
            lease_mod.probe_runner_lease(state_file,
                                         reclaim_orphaned=True).status,
            lease_mod.RunnerLeaseStatus.UNLOCKED,
        )

        lease_path = lease_os_mod.companion_path(state_file,
                                                 lease_os_mod.LEASE_SUFFIX)
        with self.store.acquire_active_runner_lease("reclaim_live", "demo-wf"):
            probe = lease_mod.probe_runner_lease(state_file,
                                                 reclaim_orphaned=True)
            self.assertEqual(probe.status,
                             lease_mod.RunnerLeaseStatus.ACTIVE_LIVE_OWNER)
            self.assertTrue(lease_path.is_file())

        lock_path = lease_os_mod.companion_path(state_file,
                                                lease_os_mod.RUN_LOCK_SUFFIX)
        with mock.patch.object(
                lease_mod,
                "open_lock_fd",
                side_effect=PermissionError(f"EACCES: {lock_path}"),
        ):
            self.assertEqual(
                lease_mod.probe_runner_lease(state_file,
                                             reclaim_orphaned=False).reason,
                "lock_open_restricted",
            )
            self.assertEqual(
                lease_mod.probe_runner_lease(state_file,
                                             reclaim_orphaned=True).reason,
                "lock_open_restricted",
            )

    def test_probe_detects_dead_oversized_and_recycled_pids(self) -> None:
        cases = [
            (
                "dead_pid",
                {
                    "session_id": "dead",
                    "runner_pid": 999_999_999,
                    "proc_start_identity": "12345",
                    "acquired_at_ns": 100,
                },
                "owner_pid_dead",
            ),
            (
                "oversized_pid",
                {
                    "session_id": "oversized",
                    "runner_pid": 99_999_999_999_999_999_999,
                    "proc_start_identity": "",
                },
                "owner_pid_dead",
            ),
            (
                "recycled_pid",
                {
                    "session_id": "recycled",
                    "runner_pid": os.getpid(),
                    "proc_start_identity": "stale-start-time-token",
                    "acquired_at_ns": 200,
                },
                "owner_pid_recycled",
            ),
        ]
        for label, payload, expected_reason in cases:
            with self.subTest(case=label):
                sf = self.tmp_dir / "wf" / f"STATE-{label}.yaml"
                with _locked_lease(sf, payload) as (lock_path, lease_path, _):
                    probe = lease_mod._probe_lease_readonly(
                        lock_path, lease_path, ops=_ScriptedProbe().to_ops())
                self.assertEqual(
                    probe.status,
                    lease_mod.RunnerLeaseStatus.ORPHANED_DEAD_OWNER,
                )
                self.assertEqual(probe.reason, expected_reason)


if __name__ == "__main__":
    unittest.main()
