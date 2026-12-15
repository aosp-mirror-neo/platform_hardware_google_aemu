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
"""Verified home root validation and directory-descriptor traversal helpers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import errno
import os
from pathlib import Path
import stat
import threading
from typing import Any

from core.errors import EmuCliError
from install.user_home_creds import CredentialSwitcher, DroppedEuidState
from install.user_home_posix_ops import (
    DefaultPosixDirFdOps,
    GROUP_OR_WORLD_WRITE_MASK,
    O_DIRECTORY,
    O_NOFOLLOW,
    O_RDONLY,
    PosixDirFdOps,
    STOW_REMEDIATION,
    close_quietly,
    fchmod_with_owner_fallback,
    map_eloop_error,
    normalize_dir_mode,
    open_dir_nofollow_checked,
    run_with_dropped_creds,
    validate_entry_name,
)


def _validate_ancestor_chain(
    resolved_parent: Path,
    target_uid: int,
    *,
    ops: PosixDirFdOps,
    allow_sticky_tmp_parent: bool,
) -> None:
    """Verifies every ancestor up to and including `resolved_parent`."""
    chain = [*reversed(resolved_parent.parents), resolved_parent]
    stats: list[Any] = []
    for anc in chain:
        try:
            st = ops.lstat(str(anc))
        except OSError as exc:
            raise EmuCliError(
                f"Cannot stat home ancestor {str(anc)!r}: {exc}",
                error_code="HOME_ANCESTOR_UNREACHABLE",
                cause=exc,
            ) from exc
        if not stat.S_ISDIR(st.st_mode):
            raise EmuCliError(
                f"Home ancestor {str(anc)!r} is not a directory.",
                remediation=(
                    "Ensure every ancestor of the home directory is an actual "
                    "directory."),
                error_code="HOME_ANCESTOR_NOT_DIR",
            )
        if st.st_uid not in (0, target_uid):
            raise EmuCliError(
                f"Untrusted owner uid={st.st_uid} on home ancestor "
                f"{str(anc)!r} (expected 0 or {target_uid}).",
                remediation=(
                    "Ensure every ancestor of the home directory is owned by "
                    "root or the target user."),
                error_code="HOME_ANCESTOR_UNTRUSTED_OWNER",
            )
        stats.append(st)

    fs_root_uid = stats[0].st_uid
    for idx, (anc, st) in enumerate(zip(chain, stats)):
        if (st.st_mode & GROUP_OR_WORLD_WRITE_MASK) == 0:
            continue
        if (allow_sticky_tmp_parent and target_uid != 0 and
                st.st_uid == target_uid and (st.st_mode & 0o002) == 0):
            continue
        is_sticky_flag = bool(st.st_mode & stat.S_ISVTX)
        # In unprivileged user namespaces (e.g. Bazel --sandbox_fake_username),
        # unmapped host root (uid 0) projects to `/`'s overflowuid (`fs_root_uid`).
        is_userns_root = (allow_sticky_tmp_parent and fs_root_uid != 0 and
                          st.st_uid == fs_root_uid)
        is_sticky_root = (st.st_uid == 0 or is_userns_root) and is_sticky_flag
        if is_sticky_root and allow_sticky_tmp_parent:
            continue
        # Root-owned sticky parent (e.g. gLinux `/usr/local/google` 0o1777)
        # cannot have a root-owned non-writable child (`home` 0o755) swapped.
        has_locked_root_child = (is_sticky_root and idx + 1 < len(chain) and
                                 stats[idx + 1].st_uid == 0 and
                                 (stats[idx + 1].st_mode &
                                  GROUP_OR_WORLD_WRITE_MASK) == 0)
        if has_locked_root_child:
            continue
        raise EmuCliError(
            f"Home ancestor {str(anc)!r} is writable "
            f"(mode={oct(stat.S_IMODE(st.st_mode))}).",
            remediation=(
                "Remove group/world write permissions (e.g. chmod go-w) on "
                "the ancestor directory."),
            error_code="HOME_ANCESTOR_WRITABLE",
        )


def _open_fs_root(path: Path, ops: PosixDirFdOps) -> int:
    """Opens and validates the filesystem root `/`."""
    root_fd = ops.open_dir(str(path), O_RDONLY | O_DIRECTORY)
    try:
        st = ops.fstat(root_fd)
        if st.st_uid != 0 or (st.st_mode & GROUP_OR_WORLD_WRITE_MASK) != 0:
            raise EmuCliError(
                f"Filesystem root {str(path)!r} failed safety checks.",
                remediation=("Ensure '/' is owned by root and not group- or "
                             "world-writable."),
                error_code="HOME_ANCESTOR_UNTRUSTED_OWNER",
            )
        return root_fd
    except BaseException:
        close_quietly(ops, root_fd)
        raise


def open_verified_home_root(
    home_dir: Path | str,
    target_uid: int,
    *,
    ops: PosixDirFdOps | None = None,
    max_root_symlink_hops: int = 4,
    allow_sticky_tmp_parent: bool = False,
    resolve_strict_fn: Callable[[Path], Path] | None = None,
) -> int:
    """Validates and opens `home_dir` as a read-only `dir_fd`.

    Follows up to `max_root_symlink_hops` root-managed leaf symlinks strictly
    when BOTH parent (`st_uid == 0`, no `0o022` bits) and leaf (`st_uid == 0`)
    are root-owned.
    """
    fd_ops: PosixDirFdOps = DefaultPosixDirFdOps() if ops is None else ops
    resolver = ((lambda p: p.resolve(strict=True))
                if resolve_strict_fn is None else resolve_strict_fn)
    current = Path(os.fspath(home_dir))
    if not current.is_absolute():
        raise EmuCliError(
            f"Home directory path must be absolute: {str(current)!r}.",
            error_code="HOME_ROOT_NOT_ABSOLUTE",
        )
    if max_root_symlink_hops < 0:
        raise EmuCliError(
            "max_root_symlink_hops must be non-negative.",
            error_code="INVALID_SYMLINK_HOP_LIMIT",
        )

    for hop in range(max_root_symlink_hops + 1):
        if current.parent == current:
            return _open_fs_root(current, fd_ops)
        try:
            resolved_parent = resolver(current.parent)
        except OSError as exc:
            raise EmuCliError(
                f"Cannot resolve home parent {str(current.parent)!r}: {exc}",
                remediation=(
                    "Ensure the parent of the home directory exists and is "
                    "accessible."),
                error_code="HOME_PARENT_UNRESOLVABLE",
                cause=exc,
            ) from exc

        _validate_ancestor_chain(
            resolved_parent,
            target_uid,
            ops=fd_ops,
            allow_sticky_tmp_parent=allow_sticky_tmp_parent,
        )
        leaf_name = validate_entry_name(current.name)
        parent_fd: int | None = None
        try:
            parent_fd = fd_ops.open_dir(str(resolved_parent),
                                        O_RDONLY | O_DIRECTORY)
            p_st = fd_ops.fstat(parent_fd)
            if not stat.S_ISDIR(
                    p_st.st_mode) or p_st.st_uid not in (0, target_uid):
                raise EmuCliError(
                    f"Home parent {str(resolved_parent)!r} owner/type changed.",
                    remediation=(
                        "Ensure the home parent is a directory owned by root "
                        "or the target user."),
                    error_code="HOME_ANCESTOR_UNTRUSTED_OWNER",
                )
            try:
                leaf_st = fd_ops.lstat(leaf_name, dir_fd=parent_fd)
            except OSError as exc:
                raise EmuCliError(
                    f"Home directory {str(current)!r} unreachable: {exc}",
                    error_code="HOME_ROOT_MISSING",
                    cause=exc,
                ) from exc

            if stat.S_ISLNK(leaf_st.st_mode):
                root_managed = (p_st.st_uid == 0 and
                                (p_st.st_mode & GROUP_OR_WORLD_WRITE_MASK) == 0
                                and leaf_st.st_uid == 0)
                if not root_managed:
                    raise EmuCliError(
                        f"Refused non-root symlink at home {str(current)!r} "
                        f"(errno={errno.ELOOP}).",
                        remediation=STOW_REMEDIATION,
                        error_code="HOME_ROOT_SYMLINK_REJECTED",
                    )
                if hop >= max_root_symlink_hops:
                    raise EmuCliError(
                        f"Exceeded {max_root_symlink_hops} home symlink hops "
                        f"at {str(current)!r} (errno={errno.ELOOP}).",
                        remediation=STOW_REMEDIATION,
                        error_code="HOME_ROOT_SYMLINK_LOOP",
                    )
                link_target = fd_ops.readlink(leaf_name, dir_fd=parent_fd)
                next_raw = (link_target if Path(link_target).is_absolute() else
                            os.path.join(str(resolved_parent), link_target))
                current = Path(os.path.normpath(next_raw))
                continue

            if not stat.S_ISDIR(leaf_st.st_mode):
                raise EmuCliError(
                    f"Home path {str(current)!r} is not a directory.",
                    remediation="Ensure the home directory path is a directory.",
                    error_code="HOME_ROOT_NOT_DIR",
                )
            if leaf_st.st_uid not in (0, target_uid):
                raise EmuCliError(
                    f"Home {str(current)!r} owned by uid={leaf_st.st_uid}.",
                    remediation=(
                        "Ensure the home directory is owned by root or the "
                        "target user."),
                    error_code="HOME_ROOT_UNTRUSTED_OWNER",
                )
            return _open_leaf_dir_checked(fd_ops, parent_fd, leaf_name,
                                          str(current), leaf_st, target_uid)
        finally:
            close_quietly(fd_ops, parent_fd)

    raise EmuCliError(
        f"Exceeded max home symlink hops for {str(home_dir)!r}.",
        remediation=STOW_REMEDIATION,
        error_code="HOME_ROOT_SYMLINK_LOOP",
    )


def _open_leaf_dir_checked(
    ops: PosixDirFdOps,
    parent_fd: int,
    leaf_name: str,
    label: str,
    leaf_st: Any,
    target_uid: int,
) -> int:
    """Opens final home leaf dir via `O_NOFOLLOW` and checks dev/ino match."""
    try:
        leaf_fd = ops.open_dir(leaf_name,
                               O_RDONLY | O_DIRECTORY | O_NOFOLLOW,
                               dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise map_eloop_error(label, exc) from exc
        raise EmuCliError(
            f"Failed to open home root {label!r}: {exc}",
            error_code="HOME_ROOT_OPEN_FAILED",
            cause=exc,
        ) from exc
    try:
        final_st = ops.fstat(leaf_fd)
        if not stat.S_ISDIR(final_st.st_mode):
            raise EmuCliError(
                f"Home root {label!r} is no longer a dir.",
                remediation="Ensure the home directory path is a directory.",
                error_code="HOME_ROOT_NOT_DIR",
            )
        if final_st.st_uid not in (0, target_uid):
            raise EmuCliError(
                f"Home root {label!r} owner changed to uid={final_st.st_uid}.",
                remediation=(
                    "Ensure the home directory is owned by root or the "
                    "target user."),
                error_code="HOME_ROOT_UNTRUSTED_OWNER",
            )
        if (final_st.st_dev, final_st.st_ino) != (leaf_st.st_dev,
                                                  leaf_st.st_ino):
            raise EmuCliError(
                f"Home root {label!r} inode changed during open (TOCTOU).",
                error_code="HOME_ROOT_RACE_DETECTED",
            )
        return leaf_fd
    except BaseException:
        close_quietly(ops, leaf_fd)
        raise


def ensure_subdir_fd(
    parent_fd: int,
    name: str,
    mode: int,
    target_uid: int,
    target_gid: int,
    *,
    ops: PosixDirFdOps,
    switcher: CredentialSwitcher,
    cred_state: DroppedEuidState | None = None,
    active_count_fn: Callable[[], int] = threading.active_count,
    target_groups: Sequence[int] | None = None,
    context_path: str = "",
) -> int:
    """Creates or opens `name` inside `parent_fd` with ownership/mode repair."""
    validate_entry_name(name)
    label = f"{context_path}/{name}" if context_path else name
    created = False
    is_priv_user = switcher.geteuid() == 0 and target_uid != 0
    drop_mkdir = False
    if is_priv_user and cred_state is not None:
        drop_mkdir = ops.fstat(parent_fd).st_uid == target_uid
    try:
        if drop_mkdir:
            run_with_dropped_creds(
                target_uid,
                target_gid,
                switcher=switcher,
                cred_state=cred_state,
                active_count_fn=active_count_fn,
                fn=lambda: ops.mkdir(name, 0o700, dir_fd=parent_fd),
                fallback_fn=lambda: ops.mkdir(name, 0o700, dir_fd=parent_fd),
                target_groups=target_groups,
            )
        else:
            ops.mkdir(name, 0o700, dir_fd=parent_fd)
        created = True
    except FileExistsError:
        created = False
    except OSError as exc:
        if exc.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
            raise
        try:
            ops.lstat(name, dir_fd=parent_fd)
        except OSError:
            raise exc
        created = False

    child_fd = open_dir_nofollow_checked(
        ops,
        name,
        parent_fd,
        label,
        map_non_symlink_enotdir=True,
    )

    try:
        st = ops.fstat(child_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise EmuCliError(
                f"Expected directory at {label!r}.",
                remediation=(
                    "Ensure the target path is a directory rather than a "
                    "file or special node."),
                error_code="SUBDIR_NOT_DIR",
            )
        if st.st_uid not in (0, target_uid):
            raise EmuCliError(
                f"Refused dir {label!r} owned by uid={st.st_uid}.",
                remediation=(
                    "Ensure the directory is owned by root or the target "
                    "user."),
                error_code="SUBDIR_UNTRUSTED_OWNER",
            )
        did_fchown = False
        if is_priv_user and st.st_uid == 0:
            ops.fchown(child_fd, target_uid, target_gid)
            did_fchown = True
        cur_mode = st.st_mode & 0o777
        target_mode: int | None = None
        if created:
            desired = normalize_dir_mode(mode)
            if cur_mode != desired:
                target_mode = desired
        elif (st.st_mode & 0o700) != 0o700:
            target_mode = cur_mode | 0o700
        if target_mode is not None:
            if (is_priv_user and cred_state is not None and
                (st.st_uid == target_uid or did_fchown)):
                run_with_dropped_creds(
                    target_uid,
                    target_gid,
                    switcher=switcher,
                    cred_state=cred_state,
                    active_count_fn=active_count_fn,
                    fn=lambda: fchmod_with_owner_fallback(
                        ops, child_fd, target_mode),
                    fallback_fn=lambda: fchmod_with_owner_fallback(
                        ops, child_fd, target_mode),
                    target_groups=target_groups,
                )
            else:
                fchmod_with_owner_fallback(ops, child_fd, target_mode)
        return child_fd
    except BaseException:
        close_quietly(ops, child_fd)
        raise


def open_existing_subdir_fd(
    parent_fd: int,
    name: str,
    target_uid: int,
    *,
    ops: PosixDirFdOps,
    context_path: str = "",
) -> int:
    """Opens an existing subdirectory inside `parent_fd` with `O_NOFOLLOW`."""
    validate_entry_name(name)
    label = f"{context_path}/{name}" if context_path else name
    child_fd = open_dir_nofollow_checked(ops, name, parent_fd, label)
    try:
        st = ops.fstat(child_fd)
        if st.st_uid not in (0, target_uid):
            raise EmuCliError(
                f"Refused dir {label!r} owned by uid={st.st_uid}.",
                remediation=(
                    "Ensure the directory is owned by root or the target "
                    "user."),
                error_code="SUBDIR_UNTRUSTED_OWNER",
            )
        return child_fd
    except BaseException:
        close_quietly(ops, child_fd)
        raise
