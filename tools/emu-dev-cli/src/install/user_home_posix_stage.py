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
"""Crash-atomic file staging and TOCTOU-safe symlink creation (`dir_fd`)."""

from __future__ import annotations

from collections.abc import Callable
import errno
import itertools
import os
import stat
import threading
from types import TracebackType
from typing import Any

from core.errors import EmuCliError
from install.user_home_posix_ops import (
    GROUP_OR_WORLD_WRITE_MASK,
    O_CREAT,
    O_EXCL,
    O_NOFOLLOW,
    O_WRONLY,
    PosixFsCtx,
    close_quietly,
    fchmod_with_owner_fallback,
    is_userns_eperm,
    normalize_file_mode,
    validate_entry_name,
)

_TMP_SEQ = itertools.count()
_USERNS_UID_REMEDIATION: str = (
    "Re-run emu-dev-cli without sudo or map the target UID into the user "
    "namespace.")


def make_tmp_name(name: str, *, suffix: str = "tmp") -> str:
    """Builds a unique sibling staging entry name inside `dir_fd`."""
    return f".{name}.{os.getpid()}.{threading.get_ident()}.{next(_TMP_SEQ)}.{suffix}"


def assert_safe_root_container(parent_st: Any, label: str) -> None:
    """Refuses root-owned directories that allow group or world writes."""
    if (parent_st.st_mode & GROUP_OR_WORLD_WRITE_MASK) != 0:
        raise EmuCliError(
            f"Refusing write in writable root dir {label!r} "
            f"(mode={oct(stat.S_IMODE(parent_st.st_mode))}).",
            error_code="PARENT_DIR_WRITABLE",
        )


def verify_existing_non_dir_target(parent_fd: int, name: str,
                                   ctx: PosixFsCtx) -> None:
    """Verifies any pre-existing target entry is non-dir and owned by 0/uid."""
    try:
        st = ctx.ops.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        raise EmuCliError(
            f"Refusing to replace existing directory {name!r}.",
            error_code="TARGET_IS_DIRECTORY",
        )
    if st.st_uid not in (0, ctx.uid):
        raise EmuCliError(
            f"Refusing to replace {name!r} owned by uid={st.st_uid}.",
            error_code="TARGET_UNTRUSTED_OWNER",
        )


def cleanup_tmp_entry(parent_fd: int, tmp_name: str, ctx: PosixFsCtx, *,
                      drop_creds: bool) -> None:
    """Best-effort cleanup of an orphaned temporary entry inside `parent_fd`."""
    if drop_creds and ctx.switcher.geteuid() == 0 and ctx.uid != 0:
        try:
            with ctx.cred_state.drop_to(
                    ctx.uid,
                    ctx.gid,
                    switcher=ctx.switcher,
                    target_groups=ctx.supplementary_groups,
                    active_count_fn=ctx.active_count_fn,
            ):
                ctx.ops.unlink(tmp_name, dir_fd=parent_fd)
                return
        except EmuCliError as exc:
            if exc.error_code == "CREDENTIAL_RESTORE_FAILED":
                raise
        except OSError:
            pass
    try:
        ctx.ops.unlink(tmp_name, dir_fd=parent_fd)
    except OSError:
        pass


def _commit_staged_entry(
    parent_fd: int,
    name: str,
    tmp: str,
    p_st: Any,
    ctx: PosixFsCtx,
    *,
    op_label: str,
    stage_fn: Callable[[bool, bool], None],
    created_fn: Callable[[], bool],
    verify_tmp_fn: Callable[[Any], bool],
    verify_err_code: str,
    verify_err_msg: str,
) -> None:
    """Executes 3-branch privilege-dropped staging + atomic replace."""
    committed = False
    drop_cleanup = False
    try:
        if ctx.switcher.geteuid() != 0:
            stage_fn(False, False)
            ctx.ops.replace(tmp, name, parent_fd, parent_fd)
            committed = True
            return
        if p_st.st_uid == ctx.uid and ctx.uid != 0:
            drop_cleanup = True
            needs_root_replace = False
            userns_fb = False
            entered = False
            try:
                with ctx.cred_state.drop_to(
                        ctx.uid,
                        ctx.gid,
                        switcher=ctx.switcher,
                        target_groups=ctx.supplementary_groups,
                        active_count_fn=ctx.active_count_fn,
                ):
                    entered = True
                    stage_fn(False, False)
                    try:
                        ctx.ops.replace(tmp, name, parent_fd, parent_fd)
                        committed = True
                        return
                    except PermissionError:
                        needs_root_replace = True
            except OSError as exc:
                if not entered and is_userns_eperm(exc):
                    userns_fb = True
                else:
                    raise
            if needs_root_replace:
                verify_existing_non_dir_target(parent_fd, name, ctx)
                tst = ctx.ops.lstat(tmp, dir_fd=parent_fd)
                if not verify_tmp_fn(tst):
                    raise EmuCliError(verify_err_msg,
                                      error_code=verify_err_code)
                ctx.ops.replace(tmp, name, parent_fd, parent_fd)
                committed = True
                return
            if userns_fb:
                drop_cleanup = False
                stage_fn(True, True)
                verify_existing_non_dir_target(parent_fd, name, ctx)
                ctx.ops.replace(tmp, name, parent_fd, parent_fd)
                committed = True
                return
        if p_st.st_uid == 0:
            assert_safe_root_container(p_st, name)
            stage_fn(ctx.uid != 0, False)
            ctx.ops.replace(tmp, name, parent_fd, parent_fd)
            committed = True
            return
        raise EmuCliError(
            f"Refusing {op_label} {name!r}: parent owned by uid={p_st.st_uid}.",
            error_code="PARENT_UNTRUSTED_OWNER",
        )
    finally:
        if created_fn() and not committed:
            cleanup_tmp_entry(parent_fd, tmp, ctx, drop_creds=drop_cleanup)


def atomic_write_bytes_at(
    parent_fd: int,
    name: str,
    data: bytes,
    ctx: PosixFsCtx,
    *,
    mode: int = 0o644,
) -> None:
    """Crash-atomically stages, fsyncs, verifies, and replaces `name`."""
    validate_entry_name(name)
    desired = normalize_file_mode(mode)
    verify_existing_non_dir_target(parent_fd, name, ctx)
    p_st = ctx.ops.fstat(parent_fd)
    if not stat.S_ISDIR(p_st.st_mode):
        raise EmuCliError(
            f"Parent descriptor for {name!r} is not a directory.",
            error_code="PARENT_NOT_DIRECTORY",
        )
    tmp = make_tmp_name(name)
    created = False

    def _stage(do_fchown: bool, _check_swap: bool) -> None:
        nonlocal created
        fd: int | None = None
        try:
            fd = ctx.ops.open_file(tmp,
                                   O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW,
                                   0o600, parent_fd)
            created = True
            if data:
                ctx.ops.write_all(fd, data)
            tst = ctx.ops.fstat(fd)
            if tst.st_nlink != 1:
                raise EmuCliError(
                    f"Unexpected st_nlink={tst.st_nlink} on staged {tmp!r}.",
                    error_code="STAGING_HARDLINK_DETECTED",
                )
            if do_fchown and ctx.uid != 0:
                try:
                    ctx.ops.fchown(fd, ctx.uid, ctx.gid)
                except OSError as exc:
                    if exc.errno in (errno.EPERM, errno.EINVAL):
                        raise EmuCliError(
                            f"Unmapped uid={ctx.uid} for fchown on {name!r}.",
                            remediation=_USERNS_UID_REMEDIATION,
                            error_code="UNMAPPED_USER_NAMESPACE_UID",
                            cause=exc,
                        ) from exc
                    raise
            fchmod_with_owner_fallback(ctx.ops, fd, desired)
            ctx.ops.fsync(fd)
            to_close = fd
            fd = None
            ctx.ops.close(to_close)
        finally:
            close_quietly(ctx.ops, fd)

    _commit_staged_entry(
        parent_fd,
        name,
        tmp,
        p_st,
        ctx,
        op_label="write to",
        stage_fn=_stage,
        created_fn=lambda: created,
        verify_tmp_fn=lambda tst: stat.S_ISREG(tst.st_mode) and tst.st_nlink ==
        1 and tst.st_uid == ctx.uid,
        verify_err_code="STAGING_VERIFICATION_FAILED",
        verify_err_msg=f"Staged file {tmp!r} failed post-drop check.",
    )


def symlink_at(parent_fd: int, name: str, target: str, ctx: PosixFsCtx) -> None:
    """Hardlink-TOCTOU-safe Stage-Then-AtomicReplace symlink creation."""
    validate_entry_name(name)
    if not target or "\x00" in target:
        raise EmuCliError(
            f"Invalid symlink target for {name!r}: {target!r}.",
            error_code="INVALID_SYMLINK_TARGET",
        )
    verify_existing_non_dir_target(parent_fd, name, ctx)
    p_st = ctx.ops.fstat(parent_fd)
    if not stat.S_ISDIR(p_st.st_mode):
        raise EmuCliError(
            f"Parent descriptor for symlink {name!r} is not a directory.",
            error_code="PARENT_NOT_DIRECTORY",
        )
    tmp = make_tmp_name(name, suffix="lnk")
    created = False

    def _lchown_checked() -> None:
        try:
            ctx.ops.lchown(tmp, ctx.uid, ctx.gid, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EINVAL):
                raise EmuCliError(
                    f"Unmapped uid={ctx.uid} for lchown on {name!r}.",
                    remediation=_USERNS_UID_REMEDIATION,
                    error_code="UNMAPPED_USER_NAMESPACE_UID",
                    cause=exc,
                ) from exc
            raise

    def _stage_symlink(do_chown: bool, check_swap: bool) -> None:
        nonlocal created
        ctx.ops.symlink(target, tmp, dir_fd=parent_fd)
        created = True
        if check_swap:
            tst = ctx.ops.lstat(tmp, dir_fd=parent_fd)
            if not stat.S_ISLNK(tst.st_mode) or tst.st_nlink != 1:
                raise EmuCliError(
                    f"Refused symlink hardlink swap on {tmp!r}.",
                    error_code="SYMLINK_SWAP_DETECTED",
                )
        if do_chown:
            _lchown_checked()

    _commit_staged_entry(
        parent_fd,
        name,
        tmp,
        p_st,
        ctx,
        op_label="symlink",
        stage_fn=_stage_symlink,
        created_fn=lambda: created,
        verify_tmp_fn=lambda tst: stat.S_ISLNK(tst.st_mode) and tst.st_nlink ==
        1 and tst.st_uid == ctx.uid,
        verify_err_code="SYMLINK_VERIFICATION_FAILED",
        verify_err_msg=f"Staged symlink {tmp!r} failed verification.",
    )


class StagingFile:
    """Buffered crash-atomic Stage-Fsync-Then-AtomicReplace context manager."""

    def __init__(self,
                 parent_fd: int,
                 name: str,
                 ctx: PosixFsCtx,
                 *,
                 mode: int = 0o644) -> None:
        self._parent_fd = parent_fd
        self._name = validate_entry_name(name)
        self._ctx = ctx
        self._mode = mode
        self._chunks: list[bytes] = []
        self._committed = False
        self._aborted = False

    def write(self, chunk: bytes | bytearray | memoryview) -> int:
        if self._committed or self._aborted:
            raise EmuCliError(
                f"StagingFile for {self._name!r} is already closed.",
                error_code="STAGING_CLOSED",
            )
        raw = bytes(chunk)
        self._chunks.append(raw)
        return len(raw)

    def write_text(self, text: str, encoding: str = "utf-8") -> int:
        return self.write(text.encode(encoding))

    def commit(self) -> None:
        if self._committed:
            return
        if self._aborted:
            raise EmuCliError(
                f"Cannot commit aborted StagingFile for {self._name!r}.",
                error_code="STAGING_ABORTED",
            )
        atomic_write_bytes_at(
            self._parent_fd,
            self._name,
            b"".join(self._chunks),
            self._ctx,
            mode=self._mode,
        )
        self._committed = True

    def abort(self) -> None:
        self._chunks.clear()
        self._aborted = True

    def __enter__(self) -> StagingFile:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        del exc_val, exc_tb
        if exc_type is not None:
            self.abort()
        elif not self._committed and not self._aborted:
            self.commit()
