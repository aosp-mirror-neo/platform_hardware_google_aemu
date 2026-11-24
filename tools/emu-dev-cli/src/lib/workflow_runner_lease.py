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
"""Cross-platform kernel-released runner lease probing and orphan reclamation.

Inspects the Lock-Then-Publish companion files (`STATE-<id>.run.lock` and
`STATE-<id>.lease.json`) without blocking active workflow runners, and verifies
owner PID liveness and start identity against PID recycling.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import time
from typing import Any

from core.process import ProcessRunner
from lib.path_utils import read_json_dict
from lib.workflow_lease_os import (
    LEASE_SUFFIX,
    RUN_LOCK_SUFFIX,
    LeaseMetadata,
    companion_path,
    flock_fd,
    get_process_start_identity,
    is_pid_alive,
    open_lock_fd,
)

_LEASE_PUBLISH_RETRY_BACKOFF_SEC = 0.005


class RunnerLeaseStatus(str, Enum):
    """Liveness classification for a workflow session's execution lease."""

    UNLOCKED = "UNLOCKED"
    ACTIVE_LIVE_OWNER = "ACTIVE_LIVE_OWNER"
    ORPHANED_DEAD_OWNER = "ORPHANED_DEAD_OWNER"


class _LockProbeState(Enum):
    """Internal result of a non-blocking shared lock probe on `.run.lock`."""

    ABSENT = "absent"
    RESTRICTED = "restricted"
    UNLOCKED = "unlocked"
    LOCKED = "locked"


_UNLOCKED_REASONS: dict[_LockProbeState, str] = {
    _LockProbeState.ABSENT: "lock_file_absent",
    _LockProbeState.UNLOCKED: "unlocked",
}

_REPROBE_OUTCOMES: dict[_LockProbeState, tuple[RunnerLeaseStatus, str]] = {
    _LockProbeState.ABSENT: (
        RunnerLeaseStatus.UNLOCKED,
        "lock_file_absent",
    ),
    _LockProbeState.RESTRICTED: (
        RunnerLeaseStatus.ACTIVE_LIVE_OWNER,
        "lock_open_restricted",
    ),
    _LockProbeState.UNLOCKED: (
        RunnerLeaseStatus.UNLOCKED,
        "unlocked_after_release_window",
    ),
    _LockProbeState.LOCKED: (
        RunnerLeaseStatus.ACTIVE_LIVE_OWNER,
        "locked_publish_window",
    ),
}


@dataclass(frozen=True)
class LeaseProbeResult:
    """Result of probing a session's `.run.lock` and `.lease.json` files."""

    status: RunnerLeaseStatus
    runner_pid: int | None = None
    proc_start_identity: str = ""
    acquired_at_ns: int = 0
    reason: str = ""

    @property
    def is_runner_active(self) -> bool:
        """Returns True iff a live runner currently holds the session lease."""
        return self.status == RunnerLeaseStatus.ACTIVE_LIVE_OWNER


def _make_probe_result(
    status: RunnerLeaseStatus,
    reason: str,
    metadata: Mapping[str, Any] | None = None,
) -> LeaseProbeResult:
    """Constructs a `LeaseProbeResult` from optional `.lease.json` metadata."""
    parsed = LeaseMetadata.from_dict(metadata)
    return LeaseProbeResult(
        status=status,
        runner_pid=parsed.runner_pid,
        proc_start_identity=parsed.proc_start_identity,
        acquired_at_ns=parsed.acquired_at_ns,
        reason=reason,
    )


def _try_shared_lock_status(lock_path: Path) -> _LockProbeState:
    """Probes `lock_path` with `LOCK_SH | LOCK_NB` and immediately releases it.

    Fails safe to `_LockProbeState.RESTRICTED` on any non-contention `OSError`
    so unreadable or lock-unsupported filesystems never abort summary scans.

    Returns:
        A `_LockProbeState` enum value (`ABSENT`, `RESTRICTED`, `UNLOCKED`,
        or `LOCKED`).
    """
    try:
        fd = open_lock_fd(lock_path, create=False)
    except FileNotFoundError:
        return _LockProbeState.ABSENT
    except OSError:
        return _LockProbeState.RESTRICTED

    probe_acquired_lock = False
    try:
        probe_acquired_lock = flock_fd(fd, acquire=True, shared=True)
        return (_LockProbeState.UNLOCKED
                if probe_acquired_lock else _LockProbeState.LOCKED)
    except OSError:
        return _LockProbeState.RESTRICTED
    finally:
        if probe_acquired_lock:
            flock_fd(fd, acquire=False)
        os.close(fd)


@dataclass(frozen=True)
class _ProbeOps:
    """Internal lock-probe and backoff hooks for deterministic race testing."""

    probe_lock: Callable[[Path], _LockProbeState] = _try_shared_lock_status
    read_lease: Callable[[Path], dict[str, Any] | None] = read_json_dict
    sleep: Callable[[float], None] = time.sleep


_DEFAULT_PROBE_OPS = _ProbeOps()


def _evaluate_owner_liveness(
    owner_meta: Mapping[str, Any],
    *,
    process_runner: ProcessRunner | None = None,
) -> tuple[RunnerLeaseStatus, str]:
    """Evaluates PID liveness and start identity for a `.lease.json` payload."""
    parsed = LeaseMetadata.from_dict(owner_meta)
    pid = parsed.runner_pid
    if pid is not None and is_pid_alive(pid) is False:
        return RunnerLeaseStatus.ORPHANED_DEAD_OWNER, "owner_pid_dead"
    if pid is not None and parsed.proc_start_identity:
        current_identity = get_process_start_identity(
            pid, process_runner=process_runner)
        if current_identity and current_identity != parsed.proc_start_identity:
            return RunnerLeaseStatus.ORPHANED_DEAD_OWNER, "owner_pid_recycled"
    return RunnerLeaseStatus.ACTIVE_LIVE_OWNER, "live_owner"


def _resolve_non_locked_state(
    lock_state: _LockProbeState,
    lock_path: Path,
    lease_path: Path,
    *,
    fallback_metadata: Mapping[str, Any] | None = None,
    ops: _ProbeOps = _DEFAULT_PROBE_OPS,
) -> LeaseProbeResult | None:
    """Resolves non-`LOCKED` states; returns `None` iff confirmed `LOCKED`."""
    if lock_state is _LockProbeState.RESTRICTED:
        return _make_probe_result(RunnerLeaseStatus.ACTIVE_LIVE_OWNER,
                                  "lock_open_restricted")
    reason = _UNLOCKED_REASONS.get(lock_state)
    if reason is None:
        return None
    if not lease_path.is_file():
        return _make_probe_result(RunnerLeaseStatus.UNLOCKED, reason)

    metadata = ops.read_lease(lease_path) or fallback_metadata
    # Re-verify .run.lock after reading .lease.json in case a live runner
    # acquired LOCK_EX (or cleanly exited) after the initial probe closed.
    recheck_state = ops.probe_lock(lock_path)
    if recheck_state is _LockProbeState.LOCKED:
        return None
    if recheck_state is _LockProbeState.RESTRICTED:
        return _make_probe_result(RunnerLeaseStatus.ACTIVE_LIVE_OWNER,
                                  "lock_open_restricted")
    recheck_reason = _UNLOCKED_REASONS[recheck_state]
    if not lease_path.is_file():
        return _make_probe_result(RunnerLeaseStatus.UNLOCKED, recheck_reason)
    return _make_probe_result(
        RunnerLeaseStatus.ORPHANED_DEAD_OWNER,
        f"{recheck_reason}_with_orphaned_lease",
        metadata,
    )


def _classify_locked_metadata(
    lock_path: Path,
    refreshed: Mapping[str, Any] | None,
    *,
    process_runner: ProcessRunner | None = None,
    ops: _ProbeOps = _DEFAULT_PROBE_OPS,
) -> LeaseProbeResult:
    """Classifies a locked session from refreshed `.lease.json` metadata."""
    if refreshed is None:
        status, reason = _REPROBE_OUTCOMES[ops.probe_lock(lock_path)]
        return _make_probe_result(status, reason)
    status, reason = _evaluate_owner_liveness(refreshed,
                                              process_runner=process_runner)
    return _make_probe_result(status, reason, refreshed)


def _classify_locked_owner(
    lock_path: Path,
    lease_path: Path,
    *,
    process_runner: ProcessRunner | None = None,
    ops: _ProbeOps = _DEFAULT_PROBE_OPS,
) -> LeaseProbeResult:
    """Classifies a session whose `.run.lock` was observed exclusively held."""
    metadata = ops.read_lease(lease_path)
    if metadata is None:
        ops.sleep(_LEASE_PUBLISH_RETRY_BACKOFF_SEC)
        metadata = ops.read_lease(lease_path)
        if metadata is None:
            # SessionExecutionLease.release() unlinks .lease.json before
            # releasing .run.lock; re-probe so a releasing runner resolves to
            # UNLOCKED instead of stalling auto-resume as ACTIVE_LIVE_OWNER.
            return _classify_locked_metadata(lock_path,
                                             None,
                                             process_runner=process_runner,
                                             ops=ops)

    status, reason = _evaluate_owner_liveness(metadata,
                                              process_runner=process_runner)
    if status is RunnerLeaseStatus.ACTIVE_LIVE_OWNER:
        return _make_probe_result(status, reason, metadata)

    # Re-verify after a brief backoff so a recovering runner between flock()
    # and stale-lease unlink(), or a clean exit right after reading .lease.json,
    # is never misclassified as ORPHANED_DEAD_OWNER.
    ops.sleep(_LEASE_PUBLISH_RETRY_BACKOFF_SEC)
    reprobe_state = ops.probe_lock(lock_path)
    resolved = _resolve_non_locked_state(
        reprobe_state,
        lock_path,
        lease_path,
        fallback_metadata=metadata,
        ops=ops,
    )
    if resolved is not None:
        return resolved

    # Always read .lease.json AFTER confirming LOCKED so a concurrent runner
    # takeover between an unlocked reprobe and its lock confirmation never
    # reuses a stale pre-lock snapshot.
    refreshed = ops.read_lease(lease_path)
    if reprobe_state is not _LockProbeState.LOCKED and refreshed is not None:
        status, reason = _evaluate_owner_liveness(refreshed,
                                                  process_runner=process_runner)
        if status is RunnerLeaseStatus.ACTIVE_LIVE_OWNER:
            return _make_probe_result(status, reason, refreshed)
        # Takeover runner may still be between LOCK_EX and stale-lease unlink.
        ops.sleep(_LEASE_PUBLISH_RETRY_BACKOFF_SEC)
        refreshed = ops.read_lease(lease_path)

    return _classify_locked_metadata(lock_path,
                                     refreshed,
                                     process_runner=process_runner,
                                     ops=ops)


def _probe_lease_readonly(
    lock_path: Path,
    lease_path: Path,
    *,
    process_runner: ProcessRunner | None = None,
    ops: _ProbeOps = _DEFAULT_PROBE_OPS,
) -> LeaseProbeResult:
    """Performs a non-reclaiming `LOCK_SH | LOCK_NB` probe on `.run.lock`."""
    resolved = _resolve_non_locked_state(ops.probe_lock(lock_path),
                                         lock_path,
                                         lease_path,
                                         ops=ops)
    if resolved is not None:
        return resolved
    return _classify_locked_owner(lock_path,
                                  lease_path,
                                  process_runner=process_runner,
                                  ops=ops)


def _probe_and_reclaim_orphaned_lease(
    lock_path: Path,
    lease_path: Path,
    *,
    process_runner: ProcessRunner | None = None,
) -> LeaseProbeResult:
    """Holds `LOCK_EX | LOCK_NB` on `.run.lock` while reclaiming an orphan."""
    lock_existed_before = lock_path.is_file()
    try:
        fd = open_lock_fd(lock_path, create=lease_path.is_file())
    except FileNotFoundError:
        return _make_probe_result(RunnerLeaseStatus.UNLOCKED,
                                  "lock_file_absent")
    except OSError:
        return _make_probe_result(RunnerLeaseStatus.ACTIVE_LIVE_OWNER,
                                  "lock_open_restricted")

    probe_acquired_lock = False
    try:
        try:
            probe_acquired_lock = flock_fd(fd, acquire=True, shared=False)
        except OSError:
            return _make_probe_result(RunnerLeaseStatus.ACTIVE_LIVE_OWNER,
                                      "lock_open_restricted")
        if probe_acquired_lock:
            unlocked_reason = ("unlocked"
                               if lock_existed_before else "lock_file_absent")
            if not lease_path.is_file():
                return _make_probe_result(RunnerLeaseStatus.UNLOCKED,
                                          unlocked_reason)
            metadata = read_json_dict(lease_path)
            with suppress(OSError):
                lease_path.unlink(missing_ok=True)
            return _make_probe_result(
                RunnerLeaseStatus.ORPHANED_DEAD_OWNER,
                f"{unlocked_reason}_with_orphaned_lease",
                metadata,
            )
    finally:
        if probe_acquired_lock:
            flock_fd(fd, acquire=False)
        os.close(fd)

    return _classify_locked_owner(lock_path,
                                  lease_path,
                                  process_runner=process_runner)


def probe_runner_lease(
    state_file: str | Path,
    *,
    process_runner: ProcessRunner | None = None,
    reclaim_orphaned: bool = False,
) -> LeaseProbeResult:
    """Non-blockingly probes `.run.lock` and `.lease.json` for runner liveness.

    Read-only probes (`reclaim_orphaned=False`) use `LOCK_SH | LOCK_NB` on
    POSIX and release the lock before reading `.lease.json` so UI polling never
    aborts concurrent `SessionExecutionLease.acquire()` calls. Reclaiming
    probes (`reclaim_orphaned=True`) hold `LOCK_EX | LOCK_NB` across unlinking
    an orphaned `.lease.json`.

    Args:
        state_file: Path to `STATE-<id>.yaml` (or `.yml`).
        process_runner: Optional `ProcessRunner` used for macOS `ps` probes.
        reclaim_orphaned: When `True`, unlinks any orphaned `.lease.json` while
            holding an exclusive lock on `.run.lock`.

    Returns:
        `LeaseProbeResult` classifying the session as `UNLOCKED`,
        `ACTIVE_LIVE_OWNER`, or `ORPHANED_DEAD_OWNER`.
    """
    state_path = Path(state_file)
    lock_path = companion_path(state_path, RUN_LOCK_SUFFIX)
    lease_path = companion_path(state_path, LEASE_SUFFIX)
    if reclaim_orphaned:
        return _probe_and_reclaim_orphaned_lease(lock_path,
                                                 lease_path,
                                                 process_runner=process_runner)
    return _probe_lease_readonly(lock_path,
                                 lease_path,
                                 process_runner=process_runner)


def is_runner_actively_executing(
    state_file: str | Path,
    *,
    process_runner: ProcessRunner | None = None,
) -> bool:
    """Returns True if a live runner currently holds the execution lease.

    Args:
        state_file: Path to `STATE-<id>.yaml` (or `.yml`).
        process_runner: Optional `ProcessRunner` used for macOS `ps` probes.

    Returns:
        `True` iff `probe_runner_lease` classifies the session as
        `ACTIVE_LIVE_OWNER`.
    """
    return probe_runner_lease(state_file,
                              process_runner=process_runner).is_runner_active


__all__ = [
    "LeaseProbeResult",
    "RunnerLeaseStatus",
    "is_runner_actively_executing",
    "probe_runner_lease",
]
