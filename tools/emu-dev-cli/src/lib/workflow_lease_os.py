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
"""OS-level file locking, atomic `0o600` writers, lease schema, and PID probes.

Provides cross-platform primitives and the shared `.lease.json` wire contract
used by `workflow_execution_lease`, `workflow_runner_lease`, and
`workflow_state_summary` without raw `subprocess` calls or upward imports.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import contextlib
from dataclasses import asdict, dataclass
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, TextIO

from core.process import ProcessRunner, SubprocessRunner

PRIVATE_DIR_MODE = 0o777 if sys.platform == "win32" else 0o700
PRIVATE_FILE_MODE = 0o600
RUN_LOCK_SUFFIX = ".run.lock"
LEASE_SUFFIX = ".lease.json"
_DEFAULT_LOCK_TIMEOUT_SEC = 10.0
_LOCK_INITIAL_BACKOFF_SEC = 0.001
_LOCK_MAX_BACKOFF_SEC = 0.02
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}

# Windows process query constants (Win32 API).
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_STILL_ACTIVE = 259
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_INVALID_PARAMETER = 87
_WIN_MAX_PID = 0xFFFFFFFF

# In Linux /proc/<pid>/stat, fields after the last ')' start at field 3 (state)
# at index 0; field 22 (starttime in clock ticks since boot) is index 19.
_PROC_STAT_STARTTIME_INDEX = 19
_LINUX_DEAD_PROC_STATES = frozenset({"Z", "X"})


def companion_path(state_file: Path, suffix: str) -> Path:
    """Returns the sibling sidecar path for `state_file` with `suffix`.

    Args:
        state_file: Path to `STATE-<id>.yaml` (or `.yml`).
        suffix: Companion filename suffix (e.g., `RUN_LOCK_SUFFIX` or
            `LEASE_SUFFIX`).

    Returns:
        Sibling `Path` sharing `state_file.stem` with `suffix` appended.
    """
    return state_file.with_name(f"{state_file.stem}{suffix}")


def chmod_private(path: str | Path) -> None:
    """Enforces `PRIVATE_FILE_MODE` (`0o600`) on POSIX hosts; no-op on win32."""
    if sys.platform != "win32":
        os.chmod(path, PRIVATE_FILE_MODE)


def open_lock_fd(lock_path: Path, *, create: bool = False) -> int:
    """Opens `lock_path` non-inheritably for `flock_fd`.

    Uses `os.O_RDWR` even for read-only probes because Windows `msvcrt.locking`
    requires a writable descriptor.

    Args:
        lock_path: Path to `STATE-<id>.run.lock`.
        create: When `True`, creates the file with `PRIVATE_FILE_MODE` if
            missing.

    Returns:
        Non-inheritable OS file descriptor ready for `flock_fd`.
    """
    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    if create:
        flags |= os.O_CREAT
    fd = os.open(lock_path, flags, PRIVATE_FILE_MODE)
    try:
        os.set_inheritable(fd, False)
        return fd
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def coerce_non_negative_int(
    value: Any,
    *,
    strict: bool = False,
    allow_none: bool = False,
) -> int:
    """Parses a non-negative integer, rejecting booleans, floats, and negatives.

    Args:
        value: Candidate integer or non-negative ASCII decimal digit string.
        strict: When `True`, raises `ValueError` on invalid inputs instead of
            clamping to `0`.
        allow_none: When `True` alongside `strict=True`, treats `None` as `0`.

    Returns:
        Non-negative `int` value, or `0` when non-strict and invalid.

    Raises:
        ValueError: When `strict=True` and `value` is not a valid non-negative
            integer.
    """
    if value is None and allow_none:
        return 0
    if isinstance(value, int) and not isinstance(value, bool):
        if value >= 0:
            return value
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped.isascii() and stripped.isdigit():
            return int(stripped)
    if strict:
        raise ValueError(f"Expected non-negative integer, got {value!r}")
    return 0


@dataclass(frozen=True)
class LeaseMetadata:
    """Serialized `.lease.json` payload shared by lease writer and prober."""

    session_id: str
    runner_pid: int | None
    proc_start_identity: str = ""
    acquired_at_ns: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serializes this lease payload to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> LeaseMetadata:
        """Parses an optional `.lease.json` mapping into `LeaseMetadata`.

        Args:
            raw: Deserialized JSON mapping loaded from `.lease.json`, or `None`.

        Returns:
            Normalized `LeaseMetadata` with non-negative `acquired_at_ns`.
        """
        data = raw or {}
        raw_pid = data.get("runner_pid")
        runner_pid = (raw_pid if isinstance(raw_pid, int) and
                      not isinstance(raw_pid, bool) else None)
        return cls(
            session_id=str(data.get("session_id") or ""),
            runner_pid=runner_pid,
            proc_start_identity=str(data.get("proc_start_identity") or ""),
            acquired_at_ns=coerce_non_negative_int(data.get("acquired_at_ns")),
        )


@dataclass
class AtomicFileWrite:
    """Handle yielded by `atomic_write_file_0600`; records `committed_stat`."""

    file: TextIO
    committed_stat: os.stat_result | None = None


@contextlib.contextmanager
def atomic_write_file_0600(target: Path) -> Iterator[AtomicFileWrite]:
    """Opens a sibling temp file, fsyncs, sets `0o600`, and replaces `target`.

    Cleans up the temporary file on any `BaseException` (including
    `KeyboardInterrupt`) before re-raising. Captures `os.stat(tmp_path)`
    strictly before `os.replace` and exposes it on `writer.committed_stat`
    after replacement succeeds.

    Args:
        target: Destination file path.

    Yields:
        `AtomicFileWrite` providing `.file` for writing and `.committed_stat`
        populated after atomic commit.
    """
    target.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    fd, tmp_path = tempfile.mkstemp(dir=target.parent,
                                    prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            handle = AtomicFileWrite(file=tmp_file)
            yield handle
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        chmod_private(tmp_path)
        committed_stat = os.stat(tmp_path)
        os.replace(tmp_path, target)
        handle.committed_stat = committed_stat
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def atomic_write_json_0600(target: Path, payload: Mapping[str, Any]) -> Path:
    """Atomically writes `payload` as UTF-8 JSON to `target` with `0o600` mode.

    Args:
        target: Destination JSON path.
        payload: JSON-serializable mapping to persist.

    Returns:
        The destination `target` path.
    """
    with atomic_write_file_0600(target) as writer:
        json.dump(payload, writer.file, ensure_ascii=False, sort_keys=True)
    return target


def _read_proc_stat(pid: int) -> tuple[str, str] | None:
    """Reads `(state_char, starttime_ticks)` from Linux `/proc/<pid>/stat`.

    Uses `errors="replace"` because kernel `comm` names may contain arbitrary
    non-UTF-8 bytes, and locates fields relative to the last `')'` so spaces or
    parentheses inside `comm` cannot shift column offsets.
    """
    with contextlib.suppress(OSError):
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8",
                                                  errors="replace")
        if ")" not in raw:
            return None
        fields = raw[raw.rfind(")") + 1:].split()
        if len(fields) > _PROC_STAT_STARTTIME_INDEX:
            return fields[0], fields[_PROC_STAT_STARTTIME_INDEX]
    return None


def get_process_start_identity(
    pid: int,
    *,
    process_runner: ProcessRunner | None = None,
) -> str:
    """Returns an OS-specific process start-time token to detect PID recycling.

    Args:
        pid: Process ID to inspect.
        process_runner: Optional `ProcessRunner` override used on macOS to
            invoke `ps -p <pid> -o lstart=` without raw `subprocess`.

    Returns:
        Non-empty start identity token for a live non-zombie process on Linux
        or macOS, or `""` when `pid <= 0`, the process is dead/zombie, or the
        platform does not expose a start-time probe (e.g., Windows).
    """
    if pid <= 0:
        return ""
    if sys.platform.startswith("linux"):
        proc_stat = _read_proc_stat(pid)
        if proc_stat and proc_stat[0] not in _LINUX_DEAD_PROC_STATES:
            return proc_stat[1]
        return ""
    if sys.platform == "darwin":
        runner = process_runner or SubprocessRunner()
        result = runner.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            timeout_sec=5.0,
            check=False,
        )
        return result.stdout.strip() if result.ok else ""
    return ""


def _is_windows_pid_alive(pid: int) -> bool | None:
    """Checks Windows PID liveness via `OpenProcess` / `GetExitCodeProcess`."""
    if pid > _WIN_MAX_PID:
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (ImportError, AttributeError, OSError):
        return None
    kernel32.OpenProcess.argtypes = [
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_ulong,
    ]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    try:
        handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION,
                                      False, int(pid))
    except OverflowError:
        return False
    if not handle:
        last_error = ctypes.get_last_error()
        if last_error == _WIN_ERROR_ACCESS_DENIED:
            return True
        return False if last_error == _WIN_ERROR_INVALID_PARAMETER else None
    try:
        exit_code = ctypes.c_ulong(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        return int(exit_code.value) == _WIN_STILL_ACTIVE if ok else None
    finally:
        kernel32.CloseHandle(handle)


def is_pid_alive(pid: int) -> bool | None:
    """Checks whether `pid` refers to a live, non-zombie process.

    Args:
        pid: Process ID to probe.

    Returns:
        `True` if alive (or access-denied on a live elevated/other-user PID),
        `False` if confirmed dead, zombie, or out of range, or `None` if
        liveness cannot be determined reliably.
    """
    if pid <= 0:
        return False
    if sys.platform.startswith("linux"):
        proc_stat = _read_proc_stat(pid)
        if proc_stat is not None:
            return proc_stat[0] not in _LINUX_DEAD_PROC_STATES
    if sys.platform == "win32":
        return _is_windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def flock_fd(fd: int, *, acquire: bool = True, shared: bool = False) -> bool:
    """Acquires or releases a non-blocking advisory file lock on `fd`.

    Args:
        fd: Open file descriptor for `.run.lock`.
        acquire: If `True`, attempts a non-blocking lock acquisition; if
            `False`, releases any held lock.
        shared: When `True` on POSIX, uses `LOCK_SH | LOCK_NB` so concurrent
            read-only probes do not mutually exclude one another. Ignored on
            Windows where `msvcrt.locking` only supports exclusive locks.

    Returns:
        `True` if the lock operation succeeded, or `False` if lock acquisition
        was contended (or if unlocking failed on an invalid descriptor).

    Raises:
        OSError: Re-raises unexpected non-contention `OSError`s on POSIX during
            `acquire=True` (e.g., `EBADF`, `ENOLCK`).
    """
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            mode = msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK
            msvcrt.locking(fd, mode, 1)
            return True
        return False

    import fcntl

    try:
        if acquire:
            lock_mode = (fcntl.LOCK_SH
                         if shared else fcntl.LOCK_EX) | (fcntl.LOCK_NB)
        else:
            lock_mode = fcntl.LOCK_UN
        fcntl.flock(fd, lock_mode)
        return True
    except OSError as exc:
        if (not acquire or isinstance(exc, BlockingIOError) or
                exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)):
            return False
        raise


def _get_thread_lock(lock_path: Path) -> threading.Lock:
    """Returns a process-local lock serializing threads on `lock_path`."""
    key = str(lock_path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def exclusive_file_lock(
    lock_path: Path,
    *,
    timeout_sec: float = _DEFAULT_LOCK_TIMEOUT_SEC,
) -> Iterator[None]:
    """Acquires a cross-platform exclusive thread + OS file lock.

    Never unlinks `lock_path` on release so concurrent waiters always lock the
    same inode.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    with _get_thread_lock(lock_path):
        fd = open_lock_fd(lock_path, create=True)
        try:
            with contextlib.suppress(OSError):
                chmod_private(lock_path)
            deadline = time.monotonic() + max(0.0, timeout_sec)
            backoff = _LOCK_INITIAL_BACKOFF_SEC
            acquired = flock_fd(fd, acquire=True, shared=False)
            while not acquired and time.monotonic() < deadline:
                time.sleep(backoff)
                backoff = min(backoff * 2.0, _LOCK_MAX_BACKOFF_SEC)
                acquired = flock_fd(fd, acquire=True, shared=False)
            if not acquired:
                raise TimeoutError(
                    f"Timed out after {timeout_sec:g}s waiting for exclusive "
                    f"file lock '{lock_path}' (held by another process). Wait "
                    "for concurrent 'emu-dev-cli' operations to finish or "
                    f"check for a hung process holding '{lock_path}'.")
            try:
                with contextlib.suppress(OSError):
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"\x00")
                yield
            finally:
                flock_fd(fd, acquire=False)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


__all__ = [
    "LEASE_SUFFIX",
    "PRIVATE_DIR_MODE",
    "PRIVATE_FILE_MODE",
    "RUN_LOCK_SUFFIX",
    "AtomicFileWrite",
    "LeaseMetadata",
    "atomic_write_file_0600",
    "atomic_write_json_0600",
    "chmod_private",
    "coerce_non_negative_int",
    "companion_path",
    "exclusive_file_lock",
    "flock_fd",
    "get_process_start_identity",
    "is_pid_alive",
    "open_lock_fd",
]
