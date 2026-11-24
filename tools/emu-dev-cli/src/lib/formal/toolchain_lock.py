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
"""Advisory locks, path/cache utilities, staging swaps, and markers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import contextlib
import errno
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import sys
import threading
import time
from typing import Any, Final
import weakref

from lib.formal.toolchain_models import HostPlatform
from lib.formal.toolchain_types import (
    CACHE_SUBDIR_PARTS, COMPLETE_MARKER_PREFIX, DEFAULT_LOCK_TIMEOUT_SEC,
    ENV_CACHE_DIR_OVERRIDE, ResolutionSource, STAGING_PREFIX, STALE_PREFIX,
    ToolchainError, ToolchainIntegrityError, validate_non_negative_float,
    validate_sha256_hex)

_LOCK_INITIAL_BACKOFF_SEC: Final[float] = 0.01
_LOCK_MAX_BACKOFF_SEC: Final[float] = 0.2
_LOCK_DIR_MODE: Final[int] = 0o755
_PRIVATE_FILE_MODE: Final[int] = 0o600
_STALE_PREFIXES: Final[tuple[str, ...]] = (STAGING_PREFIX, STALE_PREFIX)


class _LockSlot:
    """Weak-referenceable mutex holder so idle path lock entries are GC'd."""

    def __init__(self) -> None:
        self.mutex: threading.Lock = threading.Lock()


_PATH_LOCKS_GUARD: Final[threading.Lock] = threading.Lock()
_PATH_LOCKS: weakref.WeakValueDictionary[
    str, _LockSlot] = weakref.WeakValueDictionary()


def _get_lock_slot(lock_path: Path) -> _LockSlot:
    key = str(lock_path.parent.resolve() / lock_path.name)
    with _PATH_LOCKS_GUARD:
        slot = _PATH_LOCKS.get(key)
        if slot is None:
            slot = _LockSlot()
            _PATH_LOCKS[key] = slot
        return slot


def validate_path_arg(raw: str | os.PathLike[str], label: str) -> Path:
    """Normalizes a path argument and rejects empty values or NUL bytes."""
    text = os.fspath(raw)
    if "\x00" in text or not text.strip():
        raise ToolchainError(
            f"Invalid {label} path: {text!r}.",
            remediation=f"Provide non-empty path without NUL bytes for {label}."
        )
    return Path(text.strip())


def resolve_override_path(
    explicit: str | os.PathLike[str] | None,
    env: Mapping[str, str],
    env_var: str,
    label: str,
) -> tuple[Path, ResolutionSource, str] | None:
    """Resolves explicit argument ahead of non-empty `env_var` override."""
    if explicit is not None:
        return (validate_path_arg(explicit,
                                  label), ResolutionSource.EXPLICIT, label)
    raw = str(env.get(env_var) or "").strip()
    if raw:
        return (validate_path_arg(raw, env_var), ResolutionSource.ENV_OVERRIDE,
                env_var)
    return None


def resolve_cache_dir(
    cache_dir: str | os.PathLike[str] | None,
    env: Mapping[str, str],
    platform_info: HostPlatform,
) -> Path:
    """Resolves the local cache root (`~/.cache/emu-dev-cli/toolchains`)."""
    if cache_dir is not None:
        return validate_path_arg(cache_dir, "cache_dir").expanduser()
    override = str(env.get(ENV_CACHE_DIR_OVERRIDE) or "").strip()
    if override:
        return validate_path_arg(override, ENV_CACHE_DIR_OVERRIDE).expanduser()
    if platform_info.is_windows:
        local_app = str(env.get("LOCALAPPDATA") or "").strip()
        if local_app:
            return Path(local_app).joinpath(*CACHE_SUBDIR_PARTS)
        user_home = (str(env.get("USERPROFILE") or "").strip() or
                     str(env.get("HOME") or "").strip())
        if user_home:
            return Path(user_home, "AppData", "Local", *CACHE_SUBDIR_PARTS)
        try:
            home_dir = Path.home()
        except RuntimeError as exc:
            raise ToolchainError(
                f"Cannot resolve home directory for toolchain cache: {exc}",
                remediation=f"Set {ENV_CACHE_DIR_OVERRIDE} or LOCALAPPDATA.",
                cause=exc) from exc
        return home_dir.joinpath("AppData", "Local", *CACHE_SUBDIR_PARTS)
    xdg = str(env.get("XDG_CACHE_HOME") or "").strip()
    if xdg:
        return Path(xdg).joinpath(*CACHE_SUBDIR_PARTS)
    raw_home = str(env.get("HOME") or "").strip()
    if raw_home:
        return Path(raw_home, ".cache", *CACHE_SUBDIR_PARTS)
    try:
        home_dir = Path.home()
    except RuntimeError as exc:
        raise ToolchainError(
            f"Cannot resolve home directory for toolchain cache: {exc}",
            remediation=f"Set {ENV_CACHE_DIR_OVERRIDE} or XDG_CACHE_HOME.",
            cause=exc) from exc
    return home_dir.joinpath(".cache", *CACHE_SUBDIR_PARTS)


def make_staging_path(parent_dir: Path, tag: str) -> Path:
    """Builds a unique staging path rooted inside `parent_dir`."""
    return (parent_dir /
            f"{STAGING_PREFIX}{tag}-{os.getpid()}-{secrets.token_hex(6)}")


def ensure_not_symlink(path: Path, label: str) -> None:
    """Fails closed when `path` is a symbolic link."""
    if path.is_symlink():
        raise ToolchainIntegrityError(
            f"Refusing symlink {label}: '{path}'.",
            remediation=f"Remove the symlink at '{path}' and retry.")


def _try_lock_win(fd: int, msvcrt_mod: Any, *, acquire: bool) -> bool:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        mode = msvcrt_mod.LK_NBLCK if acquire else msvcrt_mod.LK_UNLCK
        msvcrt_mod.locking(fd, mode, 1)
        return True
    except OSError as exc:
        busy = (errno.EACCES, errno.EAGAIN,
                getattr(errno, "EDEADLOCK", errno.EAGAIN))
        if (not acquire or isinstance(exc,
                                      (BlockingIOError, PermissionError)) or
                exc.errno in busy):
            return False
        raise


def _try_lock_posix(fd: int, fcntl_mod: Any, *, acquire: bool) -> bool:
    try:
        op = (fcntl_mod.LOCK_EX |
              fcntl_mod.LOCK_NB if acquire else fcntl_mod.LOCK_UN)
        fcntl_mod.flock(fd, op)
        return True
    except OSError as exc:
        busy = (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
        if (not acquire or isinstance(exc, BlockingIOError) or
                exc.errno in busy):
            return False
        raise


def _raise_lock_timeout(lock_path: Path, timeout: float) -> None:
    raise ToolchainError(
        f"Timed out after {timeout:g}s waiting for toolchain lock "
        f"'{lock_path}'.",
        error_code="TOOLCHAIN_LOCK_TIMEOUT",
        remediation="Wait for concurrent downloads to finish.")


def _init_lock_file_byte(fd: int, lock_path: Path, *, is_win: bool) -> None:
    """Ensures byte 0 exists so Windows `msvcrt.locking` can lock it."""
    try:
        os.write(fd, b"\x00")
    except OSError as exc:
        # On Windows, a racing process may write and mandatory-lock byte 0
        # between our `fstat` and `write`, producing ERROR_LOCK_VIOLATION (33)
        # / PermissionError / EACCES. Fall through to the retry loop.
        is_busy = (isinstance(exc, PermissionError) or
                   exc.errno in (errno.EACCES, errno.EAGAIN) or
                   getattr(exc, "winerror", None) == 33)
        if is_win and is_busy:
            return
        raise ToolchainError(
            f"Failed to initialize lock file '{lock_path}': {exc}",
            error_code="TOOLCHAIN_STORAGE_ERROR",
            remediation=(
                "Check cache directory permissions and free disk space."),
            cause=exc) from exc


def _acquire_os_lock_with_retry(
    fd: int,
    lock_path: Path,
    *,
    is_win: bool,
    os_mod: Any,
    timeout: float,
    deadline: float,
    sleep_fn: Callable[[float], None],
    monotonic_fn: Callable[[], float],
) -> None:
    """Polls the non-blocking advisory OS lock with exponential backoff."""
    backoff = _LOCK_INITIAL_BACKOFF_SEC
    while True:
        try:
            acquired = (_try_lock_win(fd, os_mod, acquire=True) if is_win else
                        _try_lock_posix(fd, os_mod, acquire=True))
        except OSError as exc:
            raise ToolchainError(f"OS error locking '{lock_path}': {exc}",
                                 cause=exc) from exc
        if acquired:
            return
        remaining = deadline - monotonic_fn()
        if remaining <= 0.0:
            _raise_lock_timeout(lock_path, timeout)
        sleep_fn(min(backoff, remaining))
        backoff = min(backoff * 2.0, _LOCK_MAX_BACKOFF_SEC)


@contextlib.contextmanager
def advisory_file_lock(
    lock_path: Path,
    *,
    timeout_sec: float = DEFAULT_LOCK_TIMEOUT_SEC,
    platform_name: str | None = None,
    fcntl_mod: Any | None = None,
    msvcrt_mod: Any | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> Iterator[None]:
    """Acquires a cross-platform exclusive thread + advisory OS file lock.

    Uses `fcntl.flock` on POSIX and `msvcrt.locking` on `win32`. Never unlinks
    `lock_path` on release so concurrent waiters lock the identical inode.
    """
    timeout = validate_non_negative_float(timeout_sec, "lock_timeout_sec")
    eff_plat = sys.platform if platform_name is None else platform_name
    is_win = eff_plat == "win32"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=_LOCK_DIR_MODE)
    except OSError as exc:
        raise ToolchainError(
            f"Failed to create lock directory '{lock_path.parent}': {exc}",
            cause=exc) from exc
    ensure_not_symlink(lock_path.parent, "lock parent directory")
    ensure_not_symlink(lock_path, "lock file")

    open_flags = os.O_RDWR | os.O_CREAT
    open_flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    os_mod = msvcrt_mod if is_win else fcntl_mod
    if os_mod is None:
        if is_win:
            import msvcrt as _msvcrt

            os_mod = _msvcrt
        else:
            import fcntl as _fcntl

            os_mod = _fcntl

    deadline = monotonic_fn() + timeout
    slot = _get_lock_slot(lock_path)
    if not slot.mutex.acquire(timeout=timeout):
        _raise_lock_timeout(lock_path, timeout)
    try:
        try:
            fd = os.open(os.fspath(lock_path), open_flags, _PRIVATE_FILE_MODE)
        except OSError as exc:
            raise ToolchainError(
                f"Failed to open toolchain lock file '{lock_path}': {exc}",
                remediation="Verify cache directory permissions and retry.",
                cause=exc) from exc
        acquired = False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ToolchainIntegrityError(
                    f"Lock target '{lock_path}' is not a regular file.")
            if st.st_size == 0:
                _init_lock_file_byte(fd, lock_path, is_win=is_win)
            _acquire_os_lock_with_retry(fd,
                                        lock_path,
                                        is_win=is_win,
                                        os_mod=os_mod,
                                        timeout=timeout,
                                        deadline=deadline,
                                        sleep_fn=sleep_fn,
                                        monotonic_fn=monotonic_fn)
            acquired = True
            yield
        finally:
            if acquired:
                with contextlib.suppress(OSError):
                    if is_win:
                        _try_lock_win(fd, os_mod, acquire=False)
                    else:
                        _try_lock_posix(fd, os_mod, acquire=False)
            with contextlib.suppress(OSError):
                os.close(fd)
    finally:
        slot.mutex.release()


def complete_marker_path(container_dir: Path, sha256: str) -> Path:
    """Returns `<container_dir>/.complete_<sha256>`."""
    digest = validate_sha256_hex(sha256)
    return container_dir / f"{COMPLETE_MARKER_PREFIX}{digest}"


def read_complete_marker(marker_path: Path,
                         expected_sha256: str) -> dict[str, Any] | None:
    """Reads and validates a `.complete_<sha256>` JSON marker file."""
    expected = validate_sha256_hex(expected_sha256)
    ensure_not_symlink(marker_path, "completion marker")
    if not marker_path.is_file():
        return None
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("sha256") != expected:
        return None
    return data


def write_complete_marker(marker_path: Path, payload: Mapping[str,
                                                              Any]) -> None:
    """Atomically writes and fsyncs a `.complete_<sha256>` marker file."""
    ensure_not_symlink(marker_path.parent, "marker parent directory")
    ensure_not_symlink(marker_path, "completion marker")
    try:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolchainError(
            f"Failed to prepare marker directory '{marker_path.parent}': {exc}",
            cause=exc) from exc
    tmp_path = make_staging_path(marker_path.parent, "marker")
    content = json.dumps(dict(payload), sort_keys=True, ensure_ascii=False)
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(content + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, marker_path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise ToolchainError(
            f"Failed to write completion marker '{marker_path}': {exc}",
            cause=exc) from exc


def atomic_replace_file(staging_file: Path, dest_file: Path) -> None:
    """Atomically replaces `dest_file` with `staging_file`."""
    ensure_not_symlink(dest_file.parent, "destination parent directory")
    ensure_not_symlink(dest_file, "cached artifact file")
    try:
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging_file, dest_file)
    except OSError as exc:
        raise ToolchainError(
            f"Failed to install toolchain file '{dest_file}': {exc}",
            cause=exc) from exc


def atomic_replace_dir(staging_dir: Path, dest_dir: Path) -> None:
    """Swaps `staging_dir` into `dest_dir` with rollback backup.

    When `dest_dir` already exists, two sequential `os.replace()` calls move it
    to a `.stale-*` backup before promoting `staging_dir`; `dest_dir` is briefly
    absent between those calls, so callers must hold an exclusive file lock.
    """
    ensure_not_symlink(dest_dir.parent, "destination parent directory")
    ensure_not_symlink(dest_dir, "cached toolchain directory")
    try:
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolchainError(
            f"Failed to create directory '{dest_dir.parent}': {exc}",
            cause=exc) from exc
    backup_dir: Path | None = None
    if dest_dir.exists():
        backup_dir = (dest_dir.parent /
                      f"{STALE_PREFIX}{dest_dir.name}-{os.getpid()}-"
                      f"{secrets.token_hex(6)}")
        try:
            os.replace(dest_dir, backup_dir)
        except OSError as exc:
            raise ToolchainError(
                f"Failed to back up existing directory '{dest_dir}': {exc}",
                cause=exc) from exc
    try:
        os.replace(staging_dir, dest_dir)
    except OSError as exc:
        if backup_dir is not None and backup_dir.exists():
            with contextlib.suppress(OSError):
                os.replace(backup_dir, dest_dir)
        raise ToolchainError(
            f"Failed to install toolchain directory '{dest_dir}': {exc}",
            cause=exc) from exc
    if backup_dir is not None:
        if backup_dir.is_dir():
            shutil.rmtree(backup_dir, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                backup_dir.unlink()


def cleanup_stale_staging(
    parent_dir: Path,
    *,
    prefixes: tuple[str, ...] = _STALE_PREFIXES,
) -> int:
    """Removes leftover staging/stale entries without following symlinks."""
    if not parent_dir.is_dir() or parent_dir.is_symlink():
        return 0
    removed = 0
    for entry in parent_dir.iterdir():
        if not entry.name.startswith(prefixes):
            continue
        if entry.is_symlink() or not entry.is_dir():
            with contextlib.suppress(OSError):
                entry.unlink()
                removed += 1
        else:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed
