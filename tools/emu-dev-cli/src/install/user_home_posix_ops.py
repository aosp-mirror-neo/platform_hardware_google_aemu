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
"""Low-level POSIX `dir_fd` syscall interface and descriptor context."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import stat
import threading
from typing import Any, Protocol, TypeVar, runtime_checkable

from core.errors import EmuCliError
from install.user_home_creds import CredentialSwitcher, DroppedEuidState

_T = TypeVar("_T")

O_DIRECTORY: int = getattr(os, "O_DIRECTORY", 0)
O_NOFOLLOW: int = getattr(os, "O_NOFOLLOW", 0)
O_NONBLOCK: int = getattr(os, "O_NONBLOCK", 0)
O_RDONLY: int = os.O_RDONLY
O_WRONLY: int = os.O_WRONLY
O_CREAT: int = os.O_CREAT
O_EXCL: int = os.O_EXCL
O_CLOEXEC: int = getattr(os, "O_CLOEXEC", 0)
GROUP_OR_WORLD_WRITE_MASK: int = 0o022
STOW_REMEDIATION: str = (
    "Managed home paths cannot traverse symlinks. Replace GNU Stow or "
    "dotfile symlinks in managed paths with real directories or files, "
    "and run emu-dev-cli without sudo.")
_GEMINI_CONFIG_PARTS: tuple[str, ...] = (".gemini", "config")
_PROTECTED_PSTACK_PARTS: tuple[str, ...] = (
    ".gemini",
    "config",
    "plugins",
    "pstack",
)


@runtime_checkable
class PosixDirFdOps(Protocol):
    """Injectable low-level POSIX descriptor-anchored filesystem seam."""

    def open_dir(self,
                 path_or_name: str,
                 flags: int,
                 dir_fd: int | None = None) -> int:
        ...

    def open_file(self, name: str, flags: int, mode: int, dir_fd: int) -> int:
        ...

    def close(self, fd: int) -> None:
        ...

    def fstat(self, fd: int) -> Any:
        ...

    def lstat(self, path_or_name: str, dir_fd: int | None = None) -> Any:
        ...

    def readlink(self, path_or_name: str, dir_fd: int | None = None) -> str:
        ...

    def mkdir(self, name: str, mode: int, dir_fd: int) -> None:
        ...

    def fchown(self, fd: int, uid: int, gid: int) -> None:
        ...

    def lchown(self, name: str, uid: int, gid: int, dir_fd: int) -> None:
        ...

    def fchmod(self, fd: int, mode: int) -> None:
        ...

    def fsync(self, fd: int) -> None:
        ...

    def write_all(self, fd: int, data: bytes) -> None:
        ...

    def read_all(self, fd: int) -> bytes:
        ...

    def symlink(self, target: str, name: str, dir_fd: int) -> None:
        ...

    def replace(self, src_name: str, dst_name: str, src_dir_fd: int,
                dst_dir_fd: int) -> None:
        ...

    def unlink(self, name: str, dir_fd: int) -> None:
        ...

    def rmdir(self, name: str, dir_fd: int) -> None:
        ...

    def listdir_fd(self, dir_fd: int) -> list[str]:
        ...


class DefaultPosixDirFdOps:
    """Default `PosixDirFdOps` backed by Python stdlib POSIX `os.*` calls."""

    def open_dir(self,
                 path_or_name: str,
                 flags: int,
                 dir_fd: int | None = None) -> int:
        if dir_fd is None:
            return os.open(path_or_name, flags | O_CLOEXEC)
        return os.open(path_or_name, flags | O_CLOEXEC, dir_fd=dir_fd)

    def open_file(self, name: str, flags: int, mode: int, dir_fd: int) -> int:
        return os.open(name, flags | O_CLOEXEC, mode, dir_fd=dir_fd)

    def close(self, fd: int) -> None:
        os.close(fd)

    def fstat(self, fd: int) -> os.stat_result:
        return os.fstat(fd)

    def lstat(self,
              path_or_name: str,
              dir_fd: int | None = None) -> os.stat_result:
        if dir_fd is None:
            return os.lstat(path_or_name)
        return os.lstat(path_or_name, dir_fd=dir_fd)

    def readlink(self, path_or_name: str, dir_fd: int | None = None) -> str:
        if dir_fd is None:
            return os.readlink(path_or_name)
        return os.readlink(path_or_name, dir_fd=dir_fd)

    def mkdir(self, name: str, mode: int, dir_fd: int) -> None:
        os.mkdir(name, mode, dir_fd=dir_fd)

    def fchown(self, fd: int, uid: int, gid: int) -> None:
        os.fchown(fd, uid, gid)

    def lchown(self, name: str, uid: int, gid: int, dir_fd: int) -> None:
        os.chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=False)

    def fchmod(self, fd: int, mode: int) -> None:
        os.fchmod(fd, mode)

    def fsync(self, fd: int) -> None:
        os.fsync(fd)

    def write_all(self, fd: int, data: bytes) -> None:
        view = memoryview(data)
        total = 0
        while total < len(view):
            written = os.write(fd, view[total:])
            if written <= 0:
                raise OSError(errno.EIO, "Short zero-byte write to descriptor")
            total += written

    def read_all(self, fd: int) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def symlink(self, target: str, name: str, dir_fd: int) -> None:
        os.symlink(target, name, dir_fd=dir_fd)

    def replace(self, src_name: str, dst_name: str, src_dir_fd: int,
                dst_dir_fd: int) -> None:
        os.replace(src_name,
                   dst_name,
                   src_dir_fd=src_dir_fd,
                   dst_dir_fd=dst_dir_fd)

    def unlink(self, name: str, dir_fd: int) -> None:
        os.unlink(name, dir_fd=dir_fd)

    def rmdir(self, name: str, dir_fd: int) -> None:
        os.rmdir(name, dir_fd=dir_fd)

    def listdir_fd(self, dir_fd: int) -> list[str]:
        dup_fd = os.dup(dir_fd)
        try:
            return os.listdir(dup_fd)
        finally:
            os.close(dup_fd)


@dataclass(frozen=True)
class PosixFsCtx:
    """Bundled owner identity, `dir_fd` ops, and credential transition guard."""

    uid: int
    gid: int
    ops: PosixDirFdOps
    switcher: CredentialSwitcher
    cred_state: DroppedEuidState
    active_count_fn: Callable[[], int] = threading.active_count
    supplementary_groups: tuple[int, ...] | None = None


def normalize_dir_mode(mode: int) -> int:
    """Enforces minimum owner `rwx` (`0o700`) bits over permission mode bits."""
    return (mode & 0o777) | 0o700


def normalize_file_mode(mode: int) -> int:
    """Enforces minimum owner `rw-` (`0o600`) bits over permission mode bits."""
    return (mode & 0o777) | 0o600


def fchmod_with_owner_fallback(ops: PosixDirFdOps, fd: int, mode: int) -> None:
    """Applies `fchmod`, retrying owner-only bits on `EINVAL` (e.g. x20)."""
    try:
        ops.fchmod(fd, mode)
    except OSError as exc:
        if exc.errno != errno.EINVAL or (mode & 0o077) == 0:
            raise
        ops.fchmod(fd, mode & 0o700)


def validate_entry_name(name: str) -> str:
    """Rejects path separators, traversal segments, and NUL bytes."""
    if not name or name in (
            ".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise EmuCliError(
            f"Invalid single directory entry name: {name!r}.",
            error_code="INVALID_ENTRY_NAME",
        )
    return name


def close_quietly(ops: PosixDirFdOps, fd: int | None) -> None:
    """Closes `fd` when open, ignoring already-closed `OSError`."""
    if fd is None:
        return
    try:
        ops.close(fd)
    except OSError:
        pass


def map_eloop_error(path_desc: str, exc: OSError) -> EmuCliError:
    """Maps a symlink/ELOOP refusal to an actionable `EmuCliError`."""
    return EmuCliError(
        f"Refused to follow symlink at managed path {path_desc!r}: {exc}",
        remediation=STOW_REMEDIATION,
        error_code="SYMLINK_TRAVERSAL_REFUSED",
        cause=exc,
    )


def make_protected_pstack_error() -> EmuCliError:
    """Returns the canonical error for `~/.gemini/config/plugins/pstack`."""
    return EmuCliError(
        "Refusing mutating operation inside read-only personal "
        "pstack plugin directory (~/.gemini/config/plugins/pstack).",
        remediation=(
            "Personal pstack plugin files are managed separately and left "
            "untouched by emu-dev-cli."),
        error_code="PROTECTED_PSTACK_READONLY",
    )


def is_userns_eperm(exc: OSError) -> bool:
    """Returns True when `exc` represents an `EPERM` credential-drop error."""
    return isinstance(exc, PermissionError) or exc.errno == errno.EPERM


def run_with_dropped_creds(
    uid: int,
    gid: int,
    *,
    switcher: CredentialSwitcher,
    cred_state: DroppedEuidState | None,
    active_count_fn: Callable[[], int],
    fn: Callable[[], _T],
    fallback_fn: Callable[[], _T] | None = None,
    target_groups: Sequence[int] | None = None,
) -> _T:
    """Runs `fn()` under `drop_to(uid, gid)` when `euid == 0`, with userns fallback."""
    if switcher.geteuid() == 0 and uid != 0 and cred_state is not None:
        entered = False
        try:
            with cred_state.drop_to(
                    uid,
                    gid,
                    switcher=switcher,
                    target_groups=target_groups,
                    active_count_fn=active_count_fn,
            ):
                entered = True
                return fn()
        except OSError as exc:
            if entered or not is_userns_eperm(exc):
                raise
            if fallback_fn is not None:
                return fallback_fn()
    return fn()


def open_dir_nofollow_checked(
    ops: PosixDirFdOps,
    name: str,
    parent_fd: int,
    label: str,
    *,
    map_non_symlink_enotdir: bool = False,
) -> int:
    """Opens `name` inside `parent_fd` with `O_NOFOLLOW`, mapping symlinks."""
    try:
        return ops.open_dir(name,
                            O_RDONLY | O_DIRECTORY | O_NOFOLLOW,
                            dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise map_eloop_error(label, exc) from exc
        if exc.errno == errno.ENOTDIR:
            try:
                existing = ops.lstat(name, dir_fd=parent_fd)
            except OSError:
                existing = None
            if existing is not None and stat.S_ISLNK(existing.st_mode):
                raise map_eloop_error(label, exc) from exc
            if map_non_symlink_enotdir:
                raise EmuCliError(
                    f"Expected directory at {label!r}: {exc}",
                    remediation=(
                        "Ensure the path is a regular directory rather than "
                        "a file or special node."),
                    error_code="SUBDIR_NOT_DIR",
                    cause=exc,
                ) from exc
        raise


def open_trusted_dir_symlink(
    parent_fd: int,
    name: str,
    ctx: PosixFsCtx,
    *,
    label: str,
    create: bool,
) -> int:
    """Opens a non-root trusted directory symlink (`O_RDONLY | O_DIRECTORY`)."""
    if ctx.switcher.geteuid() == 0:
        raise map_eloop_error(
            label, OSError(errno.ELOOP, "Refusing symlink traversal as root"))
    lst = ctx.ops.lstat(name, dir_fd=parent_fd)
    if not stat.S_ISLNK(lst.st_mode):
        raise map_eloop_error(label,
                              OSError(errno.ELOOP, "Expected symlink entry"))
    if lst.st_uid not in (0, ctx.uid):
        raise EmuCliError(
            f"Refused symlink {label!r} owned by uid={lst.st_uid}.",
            remediation=(
                "Ensure the symlink is owned by root or the target user."),
            error_code="SUBDIR_UNTRUSTED_OWNER",
        )
    try:
        child_fd = ctx.ops.open_dir(name,
                                    O_RDONLY | O_DIRECTORY,
                                    dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise map_eloop_error(label, exc) from exc
        if create and exc.errno == errno.ENOTDIR:
            raise EmuCliError(
                f"Expected directory at {label!r}: {exc}",
                remediation=(
                    "Ensure the path is a regular directory rather than "
                    "a file or special node."),
                error_code="SUBDIR_NOT_DIR",
                cause=exc,
            ) from exc
        raise
    try:
        st = ctx.ops.fstat(child_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise EmuCliError(
                f"Expected directory at {label!r}.",
                remediation=(
                    "Ensure the target path is a directory rather than a "
                    "file or special node."),
                error_code="SUBDIR_NOT_DIR",
            )
        if st.st_uid not in (0, ctx.uid):
            raise EmuCliError(
                f"Refused dir {label!r} owned by uid={st.st_uid}.",
                remediation=(
                    "Ensure the directory is owned by root or the target "
                    "user."),
                error_code="SUBDIR_UNTRUSTED_OWNER",
            )
        if create and (st.st_mode & 0o700) != 0o700:
            fchmod_with_owner_fallback(ctx.ops, child_fd,
                                       (st.st_mode & 0o777) | 0o700)
        return child_fd
    except BaseException:
        close_quietly(ctx.ops, child_fd)
        raise


def is_gemini_config_parts(rel_parts: tuple[str, ...]) -> bool:
    """Returns True iff `rel_parts` is exactly `('.gemini', 'config')`."""
    return rel_parts == _GEMINI_CONFIG_PARTS


def is_protected_pstack_parts(
        rel_parts: tuple[str, ...],
        *,
        case_insensitive: bool = (os.name == "nt"),
) -> bool:
    """Returns True iff `rel_parts` targets `~/.gemini/config/plugins/pstack`."""
    n = len(_PROTECTED_PSTACK_PARTS)
    if len(rel_parts) < n:
        return False
    head = (tuple(p.casefold() for p in rel_parts[:n])
            if case_insensitive else rel_parts[:n])
    return head == _PROTECTED_PSTACK_PARTS


def split_relative_parts_lexical(
        home_dir: Path,
        candidate: Path | str,
        *,
        resolved_home: Path | None = None,
        case_insensitive: bool = (os.name == "nt"),
) -> tuple[str, ...] | None:
    """Computes `candidate`'s relative segments inside `home_dir` without I/O."""
    raw = Path(os.fspath(candidate))
    if not raw.is_absolute():
        return None
    raw_parts = raw.parts
    norm = (lambda parts: tuple(p.casefold() for p in parts)
           ) if case_insensitive else (lambda parts: parts)
    raw_cmp = norm(raw_parts)
    roots: list[tuple[str, ...]] = [home_dir.parts]
    if resolved_home is not None and resolved_home.parts != home_dir.parts:
        roots.append(resolved_home.parts)
    for root_parts in roots:
        if len(raw_parts) >= len(
                root_parts) and raw_cmp[:len(root_parts)] == norm(root_parts):
            tail = raw_parts[len(root_parts):]
            if ".." in tail:
                raise EmuCliError(
                    f"Refusing path with '..' traversal under home: {str(raw)!r}.",
                    error_code="HOME_PATH_TRAVERSAL",
                )
            return tuple(p for p in tail if p and p != ".")
    return None
