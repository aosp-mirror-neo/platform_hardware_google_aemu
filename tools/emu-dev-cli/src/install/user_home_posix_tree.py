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
"""Descriptor-anchored POSIX recursive removal (`rmtree_at`) and copy (`copytree_at`)."""

from __future__ import annotations

from collections.abc import Callable
import errno
import os
from pathlib import Path
import stat
from typing import TypeVar

from core.errors import EmuCliError
from install.user_home_posix_ops import (
    O_DIRECTORY,
    O_NOFOLLOW,
    O_NONBLOCK,
    O_RDONLY,
    PosixFsCtx,
    close_quietly,
    fchmod_with_owner_fallback,
    is_gemini_config_parts,
    map_eloop_error,
    normalize_dir_mode,
    normalize_file_mode,
    open_dir_nofollow_checked,
    open_trusted_dir_symlink,
    run_with_dropped_creds,
    validate_entry_name,
)
from install.user_home_posix_root import (
    ensure_subdir_fd,
    open_existing_subdir_fd,
)
from install.user_home_posix_stage import (
    assert_safe_root_container,
    atomic_write_bytes_at,
    symlink_at,
)

_T = TypeVar("_T")


def _run_for_user_owned(owner_uid: int, ctx: PosixFsCtx, fn) -> None:
    """Runs `fn` with dropped credentials when `owner_uid == ctx.uid`."""
    if owner_uid == ctx.uid:
        run_with_dropped_creds(
            ctx.uid,
            ctx.gid,
            switcher=ctx.switcher,
            cred_state=ctx.cred_state,
            active_count_fn=ctx.active_count_fn,
            fn=fn,
            fallback_fn=fn,
            target_groups=ctx.supplementary_groups,
        )
        return
    fn()


def remove_entry_with_healing(dir_fd: int, entry_name: str, ctx: PosixFsCtx, *,
                              is_dir: bool) -> None:
    """Unlinks a file/symlink or rmdirs an empty directory inside `dir_fd`."""
    p_st = ctx.ops.fstat(dir_fd)
    if p_st.st_uid not in (0, ctx.uid):
        raise EmuCliError(
            f"Refusing removal in directory owned by uid={p_st.st_uid}.",
            error_code="PARENT_UNTRUSTED_OWNER",
        )

    def _exec_with_heal() -> None:
        try:
            if is_dir:
                ctx.ops.rmdir(entry_name, dir_fd=dir_fd)
            else:
                ctx.ops.unlink(entry_name, dir_fd=dir_fd)
        except PermissionError:
            fchmod_with_owner_fallback(ctx.ops, dir_fd,
                                       (p_st.st_mode & 0o777) | 0o700)
            if is_dir:
                ctx.ops.rmdir(entry_name, dir_fd=dir_fd)
            else:
                ctx.ops.unlink(entry_name, dir_fd=dir_fd)

    if ctx.switcher.geteuid() == 0 and p_st.st_uid == 0:
        assert_safe_root_container(p_st, entry_name)
    _run_for_user_owned(p_st.st_uid, ctx, _exec_with_heal)


def rmtree_at(parent_fd: int, name: str, ctx: PosixFsCtx) -> None:
    """Post-order descriptor-anchored recursive delete without following links."""
    validate_entry_name(name)
    try:
        st = ctx.ops.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if st.st_uid not in (0, ctx.uid):
        raise EmuCliError(
            f"Refusing to remove entry {name!r} owned by uid={st.st_uid}.",
            error_code="RMTREE_UNTRUSTED_OWNER",
        )
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        remove_entry_with_healing(parent_fd, name, ctx, is_dir=False)
        return

    child_fd: int | None = None
    try:
        child_fd = open_dir_nofollow_checked(ctx.ops, name, parent_fd, name)
        c_st = ctx.ops.fstat(child_fd)
        if c_st.st_uid not in (0, ctx.uid):
            raise EmuCliError(
                f"Refusing traversal of {name!r} owned by uid={c_st.st_uid}.",
                error_code="RMTREE_UNTRUSTED_OWNER",
            )
        if ctx.switcher.geteuid() == 0 and c_st.st_uid == 0 and ctx.uid != 0:
            ctx.ops.fchown(child_fd, ctx.uid, ctx.gid)
            c_st = ctx.ops.fstat(child_fd)
        if (c_st.st_mode & 0o700) != 0o700:
            _run_for_user_owned(
                c_st.st_uid,
                ctx,
                lambda: fchmod_with_owner_fallback(
                    ctx.ops, child_fd, (c_st.st_mode & 0o777) | 0o700),
            )
        for entry in sorted(ctx.ops.listdir_fd(child_fd)):
            if entry not in (".", ".."):
                rmtree_at(child_fd, entry, ctx)
    finally:
        close_quietly(ctx.ops, child_fd)

    remove_entry_with_healing(parent_fd, name, ctx, is_dir=True)


def read_src_as_target(ctx: PosixFsCtx, fn: Callable[[], _T]) -> _T:
    """Runs external source read `fn` under target creds when `euid == 0`."""
    if ctx.switcher.geteuid() == 0 and ctx.uid != 0:
        with ctx.cred_state.drop_to(
                ctx.uid,
                ctx.gid,
                switcher=ctx.switcher,
                target_groups=ctx.supplementary_groups,
                active_count_fn=ctx.active_count_fn,
        ):
            return fn()
    return fn()


def _inspect_src_entry(
    src_child: Path,
    *,
    symlinks: bool,
) -> tuple[str, int, bytes | str | None]:
    """Reads a single source child's type, mode, and payload/link target."""
    lst = os.lstat(src_child)
    if stat.S_ISLNK(lst.st_mode):
        if symlinks:
            return ("symlink", 0, os.readlink(src_child))
        target_st = os.stat(src_child)
        if stat.S_ISDIR(target_st.st_mode):
            return ("dir", target_st.st_mode, None)
        if stat.S_ISREG(target_st.st_mode):
            return ("file", target_st.st_mode, src_child.read_bytes())
        return ("skip", 0, None)
    if stat.S_ISDIR(lst.st_mode):
        return ("dir", lst.st_mode, None)
    if stat.S_ISREG(lst.st_mode):
        return ("file", lst.st_mode, src_child.read_bytes())
    return ("skip", 0, None)


def copytree_at(
    src_dir: Path | str,
    parent_fd: int,
    name: str,
    ctx: PosixFsCtx,
    *,
    symlinks: bool = True,
    dirs_exist_ok: bool = False,
) -> None:
    """Copies directory `src_dir` into `(parent_fd, name)` safely."""
    validate_entry_name(name)
    src_path = Path(os.fspath(src_dir))
    src_stat = read_src_as_target(ctx, lambda: os.stat(src_path))
    if not dirs_exist_ok:
        try:
            ctx.ops.lstat(name, dir_fd=parent_fd)
            raise FileExistsError(errno.EEXIST, "Directory already exists",
                                  name)
        except FileNotFoundError:
            pass

    dst_fd = ensure_subdir_fd(
        parent_fd,
        name,
        normalize_dir_mode(src_stat.st_mode),
        ctx.uid,
        ctx.gid,
        ops=ctx.ops,
        switcher=ctx.switcher,
        cred_state=ctx.cred_state,
        active_count_fn=ctx.active_count_fn,
        target_groups=ctx.supplementary_groups,
    )
    try:
        entries = read_src_as_target(ctx, lambda: sorted(os.listdir(src_path)))
        for entry in entries:
            src_child = src_path / entry
            kind, mode_val, payload = read_src_as_target(
                ctx,
                lambda p=src_child: _inspect_src_entry(p, symlinks=symlinks))
            if kind == "symlink":
                assert isinstance(payload, str)
                symlink_at(dst_fd, entry, payload, ctx)
            elif kind == "dir":
                copytree_at(
                    src_child,
                    dst_fd,
                    entry,
                    ctx,
                    symlinks=symlinks,
                    dirs_exist_ok=dirs_exist_ok,
                )
            elif kind == "file":
                assert isinstance(payload, bytes)
                atomic_write_bytes_at(
                    dst_fd,
                    entry,
                    payload,
                    ctx,
                    mode=normalize_file_mode(mode_val),
                )
    finally:
        close_quietly(ctx.ops, dst_fd)


def chmod_entry_at(parent_fd: int, name: str, mode: int, ctx: PosixFsCtx, *,
                   label: str) -> None:
    """Applies descriptor-anchored `fchmod` to `name` inside `parent_fd`."""
    validate_entry_name(name)
    efd: int | None = None
    try:
        st = ctx.ops.lstat(name, dir_fd=parent_fd)
        if stat.S_ISLNK(st.st_mode):
            raise map_eloop_error(
                label, OSError(errno.ELOOP, "Refusing chmod on symlink"))
        if st.st_uid not in (0, ctx.uid):
            raise EmuCliError(
                f"Refusing chmod on {name!r} owned by uid={st.st_uid}.",
                error_code="TARGET_UNTRUSTED_OWNER",
            )
        try:
            if stat.S_ISDIR(st.st_mode):
                efd = ctx.ops.open_dir(name,
                                       O_RDONLY | O_DIRECTORY | O_NOFOLLOW,
                                       dir_fd=parent_fd)
            else:
                efd = ctx.ops.open_file(name,
                                        O_RDONLY | O_NOFOLLOW | O_NONBLOCK, 0,
                                        parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise map_eloop_error(label, exc) from exc
            raise
        fst = ctx.ops.fstat(efd)
        if fst.st_uid not in (0, ctx.uid):
            raise EmuCliError(
                f"Refusing chmod on {name!r} owned by uid={fst.st_uid}.",
                error_code="TARGET_UNTRUSTED_OWNER",
            )
        if stat.S_ISDIR(fst.st_mode):
            desired = normalize_dir_mode(mode)
        elif stat.S_ISREG(fst.st_mode):
            desired = normalize_file_mode(mode)
        else:
            raise EmuCliError(
                f"Refusing chmod on non-regular entry {name!r}.",
                error_code="TARGET_NOT_REGULAR_FILE",
            )
        _run_for_user_owned(
            fst.st_uid, ctx,
            lambda: fchmod_with_owner_fallback(ctx.ops, efd, desired))
    finally:
        close_quietly(ctx.ops, efd)


def read_file_at(
    parent_fd: int,
    name: str,
    ctx: PosixFsCtx,
    *,
    label: str,
    escalated: bool = False,
) -> bytes:
    """Safely reads a regular file inside `parent_fd` without symlink/FIFO traps."""
    validate_entry_name(name)
    st = ctx.ops.lstat(name, dir_fd=parent_fd)
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(errno.EISDIR, "Is a dir", label)
    if stat.S_ISLNK(st.st_mode):
        raise map_eloop_error(label,
                              OSError(errno.ELOOP, "Refusing symlink read"))
    if st.st_uid not in (0, ctx.uid):
        raise EmuCliError(
            f"Refusing read of {name!r} owned by uid={st.st_uid}.",
            error_code="TARGET_UNTRUSTED_OWNER",
        )
    if not stat.S_ISREG(st.st_mode):
        raise EmuCliError(
            f"Refusing non-regular read at {name!r}.",
            error_code="TARGET_NOT_REGULAR_FILE",
        )

    ffd: int | None = None
    try:

        def _open_and_read() -> bytes:
            nonlocal ffd
            try:
                ffd = ctx.ops.open_file(name,
                                        O_RDONLY | O_NOFOLLOW | O_NONBLOCK, 0,
                                        parent_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise map_eloop_error(label, exc) from exc
                raise
            fst = ctx.ops.fstat(ffd)
            if stat.S_ISDIR(fst.st_mode):
                raise IsADirectoryError(errno.EISDIR, "Is a dir", label)
            if not stat.S_ISREG(fst.st_mode):
                raise EmuCliError(
                    f"Refusing non-regular read at {name!r}.",
                    error_code="TARGET_NOT_REGULAR_FILE",
                )
            if fst.st_uid not in (0, ctx.uid):
                raise EmuCliError(
                    f"Refusing read of {name!r} owned by uid={fst.st_uid}.",
                    error_code="TARGET_UNTRUSTED_OWNER",
                )
            return ctx.ops.read_all(ffd)

        if escalated and ctx.switcher.geteuid() == 0 and ctx.uid != 0:
            with ctx.cred_state.drop_to(
                    ctx.uid,
                    ctx.gid,
                    switcher=ctx.switcher,
                    target_groups=ctx.supplementary_groups,
                    active_count_fn=ctx.active_count_fn,
            ):
                return _open_and_read()
        return _open_and_read()
    finally:
        close_quietly(ctx.ops, ffd)


def open_dir_chain(
    root_fd: int,
    root_label: str,
    rel_parts: tuple[str, ...],
    ctx: PosixFsCtx,
    *,
    create: bool,
    mode: int = 0o755,
    allow_gemini_config_symlink: bool = False,
) -> int:
    """Walks `rel_parts` from `root_fd` step-by-step using `O_NOFOLLOW`.

    When `allow_gemini_config_symlink=True` and `euid != 0`, relaxes
    `O_NOFOLLOW` strictly for the verified `('.gemini', 'config')` directory
    symlink. Takes ownership of `root_fd` and closes every intermediate
    descriptor on both normal completion and exception exit.
    """
    cur_fd = root_fd
    trail = root_label
    for idx, seg in enumerate(rel_parts):
        can_follow_cfg = (allow_gemini_config_symlink and
                          ctx.switcher.geteuid() != 0 and
                          is_gemini_config_parts(rel_parts[:idx + 1]))
        try:
            validate_entry_name(seg)
            try:
                if create:
                    next_fd = ensure_subdir_fd(
                        cur_fd,
                        seg,
                        mode,
                        ctx.uid,
                        ctx.gid,
                        ops=ctx.ops,
                        switcher=ctx.switcher,
                        cred_state=ctx.cred_state,
                        active_count_fn=ctx.active_count_fn,
                        target_groups=ctx.supplementary_groups,
                        context_path=trail,
                    )
                else:
                    next_fd = open_existing_subdir_fd(
                        cur_fd,
                        seg,
                        ctx.uid,
                        ops=ctx.ops,
                        context_path=trail,
                    )
            except EmuCliError as exc:
                if (not can_follow_cfg or
                        exc.error_code != "SYMLINK_TRAVERSAL_REFUSED"):
                    raise
                next_fd = open_trusted_dir_symlink(
                    cur_fd,
                    seg,
                    ctx,
                    label=f"{trail}/{seg}",
                    create=create,
                )
        except BaseException:
            close_quietly(ctx.ops, cur_fd)
            raise
        close_quietly(ctx.ops, cur_fd)
        cur_fd = next_fd
        trail = f"{trail}/{seg}"
    return cur_fd


def unlink_entry_checked(parent_fd: int, name: str, ctx: PosixFsCtx) -> None:
    """Verifies ownership and unlinks a non-directory entry inside `parent_fd`."""
    st = ctx.ops.lstat(name, dir_fd=parent_fd)
    if st.st_uid not in (0, ctx.uid):
        raise EmuCliError(
            f"Refusing unlink of {name!r} owned by uid={st.st_uid}.",
            error_code="TARGET_UNTRUSTED_OWNER",
        )
    remove_entry_with_healing(parent_fd, name, ctx, is_dir=False)


def rmdir_entry_checked(
    parent_fd: int,
    name: str,
    ctx: PosixFsCtx,
    *,
    label: str,
) -> None:
    """Verifies directory type/ownership and removes empty `name` inside `parent_fd`."""
    st = ctx.ops.lstat(name, dir_fd=parent_fd)
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, "Not a dir", label)
    if st.st_uid not in (0, ctx.uid):
        raise EmuCliError(
            f"Refusing rmdir of {name!r} owned by uid={st.st_uid}.",
            error_code="TARGET_UNTRUSTED_OWNER",
        )
    remove_entry_with_healing(parent_fd, name, ctx, is_dir=True)
