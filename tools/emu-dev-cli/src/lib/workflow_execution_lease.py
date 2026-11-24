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
"""Layer-2 `SessionExecutionLease` writer for Lock-Then-Publish leases.

Co-locates lease acquisition, stale-lease cleanup, and release ordering inside
Layer 2 (`src/lib/`) as a sibling peer of `workflow_runner_lease` sharing the
typed `LeaseMetadata` contract in `workflow_lease_os`, with zero dependency on
PyYAML or `WorkflowStateStore`.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import threading
import time
from typing import Any

from core.process import ProcessRunner
from lib.workflow_lease_os import (
    LEASE_SUFFIX,
    PRIVATE_DIR_MODE,
    RUN_LOCK_SUFFIX,
    LeaseMetadata,
    atomic_write_json_0600,
    chmod_private,
    companion_path,
    flock_fd,
    get_process_start_identity,
    open_lock_fd,
)

_LOCK_ACQUIRE_MAX_RETRIES = 3
_LOCK_ACQUIRE_RETRY_BACKOFF_SEC = 0.002


@dataclass
class _ActiveLeaseEntry:
    """In-process handle and re-entrant depth for an acquired session lock."""

    fd: int
    depth: int


_ACTIVE_LEASES_GUARD = threading.Lock()
_ACTIVE_LEASES: dict[tuple[str, int], _ActiveLeaseEntry] = {}


class SessionExecutionLease:
    """Linearizable Lock-Then-Publish kernel-released execution lease.

    Separates a dedicated 1-byte `0o600` non-inheritable kernel lock sentinel
    (`STATE-<id>.run.lock`) from an atomically replaced owner-metadata sidecar
    (`STATE-<id>.lease.json`). Supports per-thread re-entrant acquisition for
    recursive workflow execution within a single process.
    """

    def __init__(
        self,
        state_file: str | Path,
        *,
        session_id: str | None = None,
        process_runner: ProcessRunner | None = None,
    ) -> None:
        """Initializes an unacquired execution lease for `state_file`.

        Args:
            state_file: Path to `STATE-<id>.yaml` (or `.yml`).
            session_id: Optional explicit session ID override; defaults to
                `state_file.stem` with any leading `STATE-` stripped.
            process_runner: Optional `ProcessRunner` used for macOS `ps`
                process start-identity probes.
        """
        self.state_file = Path(state_file)
        self.session_id = session_id or self.state_file.stem.removeprefix(
            "STATE-")
        self.lock_path = companion_path(self.state_file, RUN_LOCK_SUFFIX)
        self.lease_path = companion_path(self.state_file, LEASE_SUFFIX)
        self._process_runner = process_runner
        self._lease_key: tuple[str, int] | None = None
        self._acquired: bool = False

    @property
    def acquired(self) -> bool:
        """Whether this lease handle currently holds the session lock."""
        return self._acquired

    def _open_and_lock_run_file(self) -> int | None:
        """Opens `.run.lock` non-inheritably and acquires `LOCK_EX`."""
        fd = open_lock_fd(self.lock_path, create=True)
        try:
            got_lock = flock_fd(fd, acquire=True)
            # Always perform the bounded retry even if an orphaned .lease.json
            # exists on disk so transient LOCK_SH probes cannot abort recovery.
            for _ in range(_LOCK_ACQUIRE_MAX_RETRIES):
                if got_lock:
                    break
                time.sleep(_LOCK_ACQUIRE_RETRY_BACKOFF_SEC)
                got_lock = flock_fd(fd, acquire=True)
            if not got_lock:
                os.close(fd)
                return None
            return fd
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise

    def acquire(self) -> bool:
        """Acquires `.run.lock` and publishes `.lease.json` strictly afterward.

        Idempotent on an already-acquired handle. Re-entrant acquisitions on
        the same thread share the open descriptor and increment the depth
        counter without re-acquiring the kernel lock.

        Returns:
            `True` if this handle now owns the session lease, or `False` if
            another thread or process currently holds `.run.lock`.
        """
        if self._acquired:
            return True
        self.lock_path.parent.mkdir(parents=True,
                                    exist_ok=True,
                                    mode=PRIVATE_DIR_MODE)
        key = (str(self.lock_path.resolve()), threading.get_ident())
        with _ACTIVE_LEASES_GUARD:
            existing = _ACTIVE_LEASES.get(key)
            if existing is not None:
                existing.depth += 1
                self._lease_key = key
                self._acquired = True
                return True

        fd = self._open_and_lock_run_file()
        if fd is None:
            return False

        try:
            chmod_private(self.lock_path)
            # Clear any stale crashed-owner .lease.json while holding LOCK_EX
            # so concurrent probes enter the publish-window backoff instead of
            # misclassifying this live runner as ORPHANED_DEAD_OWNER.
            with suppress(OSError):
                self.lease_path.unlink(missing_ok=True)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\x00")
            pid = os.getpid()
            payload = LeaseMetadata(
                session_id=self.session_id,
                runner_pid=pid,
                proc_start_identity=get_process_start_identity(
                    pid, process_runner=self._process_runner),
                acquired_at_ns=time.time_ns(),
            )
            atomic_write_json_0600(self.lease_path, payload.to_dict())
        except BaseException:
            flock_fd(fd, acquire=False)
            with suppress(OSError):
                os.close(fd)
            raise

        with _ACTIVE_LEASES_GUARD:
            _ACTIVE_LEASES[key] = _ActiveLeaseEntry(fd=fd, depth=1)
        self._lease_key = key
        self._acquired = True
        return True

    def release(self) -> None:
        """Releases this handle, unlinking `.lease.json` before unlocking.

        Idempotent on unacquired or already-released handles. Nested
        re-entrant handles decrement the shared depth counter and leave
        `.lease.json` and `.run.lock` intact until the outermost handle exits.
        """
        if not self._acquired or self._lease_key is None:
            return
        self._acquired = False
        key = self._lease_key
        self._lease_key = None

        fd_to_close: int | None = None
        with _ACTIVE_LEASES_GUARD:
            entry = _ACTIVE_LEASES.get(key)
            if entry is not None:
                entry.depth -= 1
                if entry.depth > 0:
                    return
                fd_to_close = _ACTIVE_LEASES.pop(key).fd
        if fd_to_close is not None:
            with suppress(OSError):
                self.lease_path.unlink(missing_ok=True)
            flock_fd(fd_to_close, acquire=False)
            with suppress(OSError):
                os.close(fd_to_close)

    def __enter__(self) -> SessionExecutionLease:
        """Attempts non-blocking acquisition on `with` entry.

        Does not raise on lock contention: callers MUST inspect `self.acquired`
        inside the `with` block before executing workflow steps.

        Returns:
            This `SessionExecutionLease` handle (`self.acquired` indicates
            whether lock ownership was obtained).
        """
        self.acquire()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        """Releases the lease upon exiting a `with` block."""
        self.release()


__all__ = [
    "SessionExecutionLease",
]
