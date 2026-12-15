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
"""Windows `UserHomeFs` implementation (`WindowsStandardUserFs`)."""

from __future__ import annotations

import errno
import itertools
import os
from pathlib import Path
import shutil
import stat
import sys
import threading
from typing import Any

from core.errors import EmuCliError
from install.user_home_identity import TargetUserIdentity
from install.user_home_posix_ops import (
    is_protected_pstack_parts,
    make_protected_pstack_error,
    map_eloop_error,
    split_relative_parts_lexical,
    validate_entry_name,
)

_WIN_TMP_SEQ = itertools.count()


def _win_remove_readonly_and_retry(func: Any, path: str, _exc: Any) -> None:
    """Clears read-only attributes and retries removal during `rmtree`."""
    try:
        st = os.lstat(path)
        if not _is_link_or_reparse(st):
            os.chmod(path, 0o700)
    except OSError:
        pass
    func(path)


def _is_link_or_reparse(st: os.stat_result) -> bool:
    """Returns True for symlinks or Windows NTFS reparse points/junctions."""
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0) or 0
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool((file_attrs & reparse_flag) or getattr(st, "st_reparse_tag", 0))


class WindowsStandardUserFs:
    """Standard atomic `UserHomeFs` implementation for Windows (`win32`)."""

    def __init__(self, identity: TargetUserIdentity) -> None:
        self.identity = identity
        try:
            self._resolved_home_cache: Path | None = identity.home_dir.resolve(
                strict=False)
        except OSError:
            self._resolved_home_cache = None

    @property
    def home_dir(self) -> Path:
        """Configured home directory root."""
        return self.identity.home_dir

    def contains_path(self, path: Path | str) -> bool:
        """Returns True iff `path` sits lexically under `home_dir`."""
        try:
            return (split_relative_parts_lexical(
                self.identity.home_dir,
                path,
                resolved_home=self._resolved_home_cache,
                case_insensitive=True,
            ) is not None)
        except EmuCliError:
            return False

    def relative_parts(self, path: Path | str) -> tuple[str, ...]:
        """Returns relative path segments inside `home_dir`."""
        parts = split_relative_parts_lexical(
            self.identity.home_dir,
            path,
            resolved_home=self._resolved_home_cache,
            case_insensitive=True,
        )
        if parts is None:
            raise EmuCliError(
                f"Path {os.fspath(path)!r} is outside home directory "
                f"{str(self.identity.home_dir)!r}.",
                error_code="PATH_OUTSIDE_HOME",
            )
        return parts

    def _verify_no_reparse_ancestors(
        self,
        parts: tuple[str, ...],
        *,
        check_leaf: bool = False,
    ) -> None:
        """Refuses symlinks or Windows junctions/reparse points in path ancestors."""
        cur = self.identity.home_dir
        limit = len(parts) if check_leaf else max(len(parts) - 1, 0)
        for seg in parts[:limit]:
            cur = cur / seg
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                break
            if _is_link_or_reparse(st):
                raise map_eloop_error(
                    str(cur),
                    OSError(errno.ELOOP, "Refusing symlink/reparse traversal"),
                )

    def _assert_writable_child(self, path: Path | str) -> Path:
        """Validates `path` is inside `home_dir` and not inside `pstack`."""
        parts = self.relative_parts(path)
        if is_protected_pstack_parts(parts, case_insensitive=True):
            raise make_protected_pstack_error()
        if not parts:
            raise EmuCliError(
                "Refusing destructive operation on home root directory.",
                error_code="HOME_ROOT_AS_LEAF",
            )
        self._verify_no_reparse_ancestors(parts, check_leaf=False)
        return self.identity.home_dir.joinpath(*parts)

    def mkdir(self, path: Path | str, *, mode: int = 0o755) -> None:
        """Creates directory `path` and any missing parent directories."""
        del mode
        parts = self.relative_parts(path)
        if is_protected_pstack_parts(parts, case_insensitive=True):
            raise make_protected_pstack_error()
        self._verify_no_reparse_ancestors(parts, check_leaf=True)
        target = self.identity.home_dir.joinpath(*parts)
        target.mkdir(parents=True, exist_ok=True)

    def atomic_write_bytes(
        self,
        path: Path | str,
        data: bytes,
        *,
        mode: int = 0o644,
    ) -> None:
        """Atomically writes raw bytes via sibling temp file + `fsync`."""
        target = self._assert_writable_child(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            existing = os.lstat(target)
            if stat.S_ISDIR(existing.st_mode):
                raise EmuCliError(
                    f"Refusing to overwrite directory {str(target)!r}.",
                    error_code="TARGET_IS_DIRECTORY",
                )
        except FileNotFoundError:
            pass
        tmp_name = (f".{target.name}.{os.getpid()}.{threading.get_ident()}."
                    f"{next(_WIN_TMP_SEQ)}.tmp")
        tmp_path = target.parent / tmp_name
        created = False
        try:
            with open(tmp_path, "xb") as handle:
                created = True
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_path, (mode & 0o777) | 0o600)
            except OSError:
                pass
            try:
                os.replace(tmp_path, target)
            except PermissionError:
                try:
                    target_st = os.lstat(target)
                except OSError:
                    target_st = None
                if (target_st is not None and
                        not stat.S_ISDIR(target_st.st_mode) and
                        not _is_link_or_reparse(target_st)):
                    os.chmod(target, 0o600)
                    os.replace(tmp_path, target)
                else:
                    raise
        except BaseException:
            if created:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

    def atomic_write_text(
        self,
        path: Path | str,
        text: str,
        *,
        mode: int = 0o644,
        encoding: str = "utf-8",
    ) -> None:
        """Atomically writes UTF-8 text to `path`."""
        self.atomic_write_bytes(path, text.encode(encoding), mode=mode)

    def create_symlink(
        self,
        path: Path | str,
        target: str | os.PathLike[str],
        *,
        target_is_directory: bool = False,
    ) -> None:
        """Creates or atomically replaces symlink `path -> target`."""
        dst = self._assert_writable_child(path)
        target_str = os.fspath(target)
        if not target_str or "\x00" in target_str:
            raise EmuCliError(
                f"Invalid symlink target for {str(dst)!r}: {target_str!r}.",
                error_code="INVALID_SYMLINK_TARGET",
            )
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dst.parent / (
            f".{dst.name}.{os.getpid()}.{threading.get_ident()}."
            f"{next(_WIN_TMP_SEQ)}.lnk")
        try:
            os.symlink(
                target_str,
                tmp_path,
                target_is_directory=target_is_directory,
            )
            os.replace(tmp_path, dst)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def rmtree(self, path: Path | str) -> None:
        """Removes directory tree or symlink without dereferencing links."""
        target = self._assert_writable_child(path)
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return
        if _is_link_or_reparse(st):
            if stat.S_ISDIR(st.st_mode):
                os.rmdir(target)
            else:
                try:
                    target.unlink()
                except (PermissionError, IsADirectoryError):
                    if sys.platform == "win32":
                        os.rmdir(target)
                    else:
                        raise
            return
        if not stat.S_ISDIR(st.st_mode):
            target.unlink()
            return
        shutil.rmtree(target, onerror=_win_remove_readonly_and_retry)

    def copytree(
        self,
        src_dir: Path | str,
        dst_dir: Path | str,
        *,
        symlinks: bool = True,
        dirs_exist_ok: bool = False,
    ) -> None:
        """Copies `src_dir` to `dst_dir` normalizing owner-write mode bits."""
        dst = self._assert_writable_child(dst_dir)
        self._verify_no_reparse_ancestors(self.relative_parts(dst_dir),
                                          check_leaf=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        src_path = Path(os.fspath(src_dir))
        shutil.copytree(
            src_path,
            dst,
            symlinks=symlinks,
            dirs_exist_ok=dirs_exist_ok,
        )
        for root_str, _, files in os.walk(dst, followlinks=False):
            root_path = Path(root_str)
            try:
                dir_st = os.lstat(root_path)
                if (stat.S_ISDIR(dir_st.st_mode) and
                        not _is_link_or_reparse(dir_st)):
                    os.chmod(root_path, (dir_st.st_mode & 0o777) | 0o700)
            except OSError:
                pass
            for fname in files:
                fpath = root_path / fname
                try:
                    fst = os.lstat(fpath)
                    if stat.S_ISREG(
                            fst.st_mode) and not _is_link_or_reparse(fst):
                        os.chmod(fpath, (fst.st_mode & 0o777) | 0o600)
                except OSError:
                    pass

    def copy_file(
        self,
        src_path: Path | str,
        dst_path: Path | str,
        *,
        mode: int | None = None,
    ) -> None:
        """Atomically copies `src_path` to `dst_path`."""
        src = Path(os.fspath(src_path))
        st = os.stat(src)
        file_mode = (st.st_mode & 0o777) | 0o600 if mode is None else mode
        self.atomic_write_bytes(dst_path, src.read_bytes(), mode=file_mode)

    def unlink(self, path: Path | str) -> None:
        """Unlinks a file or symlink inside `home_dir`."""
        target = self._assert_writable_child(path)
        try:
            target.unlink()
        except PermissionError:
            try:
                st = os.lstat(target)
            except OSError:
                st = None
            if st is not None and not _is_link_or_reparse(st):
                os.chmod(target, 0o600)
                target.unlink()
                return
            raise

    def rmdir(self, path: Path | str) -> None:
        """Removes an empty directory inside `home_dir`."""
        target = self._assert_writable_child(path)
        os.rmdir(target)

    def chmod(self, path: Path | str, mode: int) -> None:
        """Updates permission bits of a regular file/dir inside `home_dir`."""
        target = self._assert_writable_child(path)
        self._verify_no_reparse_ancestors(self.relative_parts(path),
                                          check_leaf=True)
        os.chmod(target, mode)

    def lstat(self, path: Path | str) -> os.stat_result:
        """Non-link-following `lstat` inside `home_dir`."""
        parts = self.relative_parts(path)
        self._verify_no_reparse_ancestors(parts, check_leaf=False)
        return os.lstat(self.identity.home_dir.joinpath(*parts))

    def readlink(self, path: Path | str) -> str:
        """Reads symlink target inside `home_dir`."""
        parts = self.relative_parts(path)
        self._verify_no_reparse_ancestors(parts, check_leaf=False)
        return os.readlink(self.identity.home_dir.joinpath(*parts))

    def read_bytes(self, path: Path | str) -> bytes:
        """Reads raw bytes from a regular file inside `home_dir`."""
        parts = self.relative_parts(path)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, "Is a directory",
                                    os.fspath(path))
        self._verify_no_reparse_ancestors(parts, check_leaf=True)
        target = self.identity.home_dir.joinpath(*parts)
        st = os.lstat(target)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, "Is a dir", os.fspath(path))
        if _is_link_or_reparse(st):
            raise map_eloop_error(
                str(target),
                OSError(errno.ELOOP, "Refusing symlink/reparse read"))
        if not stat.S_ISREG(st.st_mode):
            raise EmuCliError(
                f"Refusing non-regular read at {str(target)!r}.",
                error_code="TARGET_NOT_REGULAR_FILE",
            )
        return target.read_bytes()

    def read_external_bytes(self, path: Path | str) -> bytes:
        """Reads raw bytes from `path` (via `read_bytes` when inside `home_dir`).

        For paths lexically inside `home_dir`, delegates to `read_bytes(path)`
        to enforce symlink/reparse checks. For paths outside `home_dir`, reads
        `path` directly (`win32` has no `sudo`/UID-drop credential model).
        """
        if self.contains_path(path):
            return self.read_bytes(path)
        return Path(os.fspath(path)).read_bytes()

    def listdir(self, path: Path | str) -> list[str]:
        """Lists entries of directory `path` inside `home_dir`."""
        parts = self.relative_parts(path)
        self._verify_no_reparse_ancestors(parts, check_leaf=True)
        return os.listdir(self.identity.home_dir.joinpath(*parts))

    def probe_dir_entry_nofollow(
        self,
        parent_dir: Path | str,
        name: str,
    ) -> os.stat_result | None:
        """Non-link-following `lstat` probe for a single child entry."""
        validate_entry_name(name)
        parent_parts = self.relative_parts(parent_dir)
        self._verify_no_reparse_ancestors(parent_parts, check_leaf=True)
        target = self.identity.home_dir.joinpath(*parent_parts, name)
        try:
            return os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            return None
