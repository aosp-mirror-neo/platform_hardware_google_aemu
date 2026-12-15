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
"""POSIX descriptor-anchored `PosixDirFdUserFs` for verified home operations."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import contextlib
import errno
import os
from pathlib import Path
import stat
import threading
from typing import Any

from core.errors import EmuCliError
from install.user_home_creds import (
    CredentialSwitcher,
    DroppedEuidState,
    PosixCredentialSwitcher,
    make_dropped_euid_state,
)
from install.user_home_identity import (
    TargetUserIdentity,
    resolve_bounded_supplementary_groups,
)
from install.user_home_posix_ops import (
    DefaultPosixDirFdOps,
    PosixDirFdOps,
    PosixFsCtx,
    close_quietly,
    is_protected_pstack_parts,
    make_protected_pstack_error,
    map_eloop_error,
    normalize_file_mode,
    split_relative_parts_lexical,
    validate_entry_name,
)
from install.user_home_posix_root import (
    ensure_subdir_fd,
    open_verified_home_root,
)
from install.user_home_posix_stage import (
    StagingFile,
    atomic_write_bytes_at,
    symlink_at,
)
from install.user_home_posix_tree import (
    chmod_entry_at,
    copytree_at,
    open_dir_chain,
    read_file_at,
    read_src_as_target,
    rmdir_entry_checked,
    rmtree_at,
    unlink_entry_checked,
)


class PosixDirFdUserFs:
    """Descriptor-anchored `UserHomeFs` implementation for POSIX platforms.

    Every in-home path method requires an absolute path inside `home_dir`
    (else raises `EmuCliError`: `PATH_OUTSIDE_HOME` / `HOME_PATH_TRAVERSAL`),
    refuses symlink traversal via `dir_fd` + `O_NOFOLLOW`
    (`SYMLINK_TRAVERSAL_REFUSED`; when `allow_gemini_config_symlink=True` and
    non-root/non-`sudo`, relaxes `O_NOFOLLOW` strictly for the verified
    `('.gemini', 'config')` directory symlink), guards root ancestors (`HOME_*`,
    `SUBDIR_*`), and keeps `~/.gemini/config/plugins/pstack` read-only
    (`PROTECTED_PSTACK_READONLY`). Missing-parent creators: `mkdir`,
    `atomic_write_bytes`, `atomic_write_text`, `create_symlink`, `copytree`,
    `copy_file`, and `open_parent_fd(..., create=True)`. When `euid == 0` and
    `identity.uid != 0`, mutations on user-owned entries and reads of external
    sources drop `euid`, `egid`, and bounded supplementary groups via
    `DroppedEuidState.drop_to` (raising `CREDENTIAL_*` /
    `MULTITHREADED_CREDENTIAL_DROP` on failure). Underlying syscall I/O errors
    propagate as `OSError`.
    """

    def __init__(
        self,
        identity: TargetUserIdentity,
        *,
        ops: PosixDirFdOps | None = None,
        switcher: CredentialSwitcher | None = None,
        cred_state: DroppedEuidState | None = None,
        supplementary_groups: Sequence[int] | None = None,
        max_root_symlink_hops: int = 4,
        allow_sticky_tmp_parent: bool = False,
        allow_gemini_config_symlink: bool = False,
        active_count_fn: Callable[[], int] = threading.active_count,
        resolve_strict_fn: Callable[[Path], Path] | None = None,
    ) -> None:
        """Initializes descriptor-anchored home facade for `identity`."""
        self.identity = identity
        self.ops: PosixDirFdOps = DefaultPosixDirFdOps() if ops is None else ops
        self.switcher: CredentialSwitcher = (PosixCredentialSwitcher()
                                             if switcher is None else switcher)
        self._cred_state: DroppedEuidState = (
            make_dropped_euid_state() if cred_state is None else cred_state)
        resolved_groups: tuple[int, ...] | None = None
        if supplementary_groups is not None:
            resolved_groups = tuple(int(g) for g in supplementary_groups)
        elif (identity.is_sudo_escalated or
              (self.switcher.geteuid() == 0 and identity.uid != 0)):
            resolved_groups = resolve_bounded_supplementary_groups(
                identity.username,
                identity.gid,
                platform_name=identity.platform_name or None,
            )
        self._ctx = PosixFsCtx(
            uid=identity.uid,
            gid=identity.gid,
            ops=self.ops,
            switcher=self.switcher,
            cred_state=self._cred_state,
            active_count_fn=active_count_fn,
            supplementary_groups=resolved_groups,
        )
        self.max_root_symlink_hops = max_root_symlink_hops
        self.allow_sticky_tmp_parent = allow_sticky_tmp_parent
        self.allow_gemini_config_symlink = allow_gemini_config_symlink
        self._resolve_strict_fn = resolve_strict_fn
        try:
            self._resolved_home: Path | None = identity.home_dir.resolve(
                strict=False)
        except OSError:
            self._resolved_home = None

    @property
    def home_dir(self) -> Path:
        """Configured home directory root (`identity.home_dir`)."""
        return self.identity.home_dir

    def contains_path(self, path: Path | str) -> bool:
        """Lexically checks containment in `home_dir` (no I/O, no `..`)."""
        try:
            parts = split_relative_parts_lexical(
                self.identity.home_dir, path, resolved_home=self._resolved_home)
            return parts is not None
        except EmuCliError:
            return False

    def relative_parts(self, path: Path | str) -> tuple[str, ...]:
        """Returns relative segments in `home_dir` (`PATH_OUTSIDE_HOME`)."""
        parts = split_relative_parts_lexical(self.identity.home_dir,
                                             path,
                                             resolved_home=self._resolved_home)
        if parts is None:
            raise EmuCliError(
                f"Path {os.fspath(path)!r} is outside home "
                f"{str(self.identity.home_dir)!r}.",
                error_code="PATH_OUTSIDE_HOME",
            )
        return parts

    def _require_writable_parts(self, path: Path | str) -> tuple[str, ...]:
        parts = self.relative_parts(path)
        if is_protected_pstack_parts(parts):
            raise make_protected_pstack_error()
        if not parts:
            raise EmuCliError(
                f"Refusing leaf operation on home root {str(self.home_dir)!r}.",
                error_code="HOME_ROOT_AS_LEAF",
            )
        return parts

    def _open_dir_chain(
        self,
        rel_parts: tuple[str, ...],
        *,
        create: bool,
        mode: int = 0o755,
    ) -> int:
        root_fd = self.open_verified_home_root()
        allow_cfg_link = (self.allow_gemini_config_symlink and
                          not self.identity.is_sudo_escalated and
                          self.switcher.geteuid() != 0)
        return open_dir_chain(
            root_fd,
            str(self.identity.home_dir),
            rel_parts,
            self._ctx,
            create=create,
            mode=mode,
            allow_gemini_config_symlink=allow_cfg_link,
        )

    @contextlib.contextmanager
    def _dir_fd(self,
                rel_parts: tuple[str, ...],
                *,
                create: bool,
                mode: int = 0o755) -> Iterator[int]:
        dfd = self._open_dir_chain(rel_parts, create=create, mode=mode)
        try:
            yield dfd
        finally:
            close_quietly(self.ops, dfd)

    def open_verified_home_root(self) -> int:
        """Validates/opens `home_dir` read-only `dir_fd` (`HOME_*` errors)."""
        return open_verified_home_root(
            self.identity.home_dir,
            self.identity.uid,
            ops=self.ops,
            max_root_symlink_hops=self.max_root_symlink_hops,
            allow_sticky_tmp_parent=self.allow_sticky_tmp_parent,
            resolve_strict_fn=self._resolve_strict_fn,
        )

    def ensure_subdir_fd(self,
                         parent_fd: int,
                         name: str,
                         mode: int = 0o755) -> int:
        """Creates or opens `name` in `parent_fd` (`O_NOFOLLOW`, owner `rwx`)."""
        return ensure_subdir_fd(
            parent_fd,
            name,
            mode,
            self.identity.uid,
            self.identity.gid,
            ops=self.ops,
            switcher=self.switcher,
            cred_state=self._cred_state,
            active_count_fn=self._ctx.active_count_fn,
            target_groups=self._ctx.supplementary_groups,
        )

    def open_parent_fd(self,
                       path: Path | str,
                       *,
                       create: bool = False,
                       mode: int = 0o755) -> tuple[int, str]:
        """Opens parent `dir_fd` for `path`, creating parents if `create=True`."""
        parts = self.relative_parts(path)
        if not parts:
            raise EmuCliError(
                f"Expected child inside {str(self.identity.home_dir)!r}.",
                error_code="HOME_ROOT_AS_LEAF",
            )
        pfd = self._open_dir_chain(parts[:-1], create=create, mode=mode)
        return pfd, parts[-1]

    def stage_file_at(self,
                      parent_fd: int,
                      name: str,
                      *,
                      mode: int = 0o644) -> StagingFile:
        """Returns a crash-atomic `StagingFile` for `(parent_fd, name)`."""
        return StagingFile(parent_fd, name, self._ctx, mode=mode)

    def mkdir(self, path: Path | str, *, mode: int = 0o755) -> None:
        """Creates `path` and missing parents (`PROTECTED_PSTACK_READONLY`)."""
        parts = self.relative_parts(path)
        if is_protected_pstack_parts(parts):
            raise make_protected_pstack_error()
        close_quietly(self.ops,
                      self._open_dir_chain(parts, create=True, mode=mode))

    def atomic_write_bytes(self,
                           path: Path | str,
                           data: bytes,
                           *,
                           mode: int = 0o644) -> None:
        """Atomically writes `data` to `path` (creates missing parents)."""
        parts = self._require_writable_parts(path)
        with self._dir_fd(parts[:-1], create=True) as pfd:
            atomic_write_bytes_at(pfd, parts[-1], data, self._ctx, mode=mode)

    def atomic_write_text(self,
                          path: Path | str,
                          text: str,
                          *,
                          mode: int = 0o644,
                          encoding: str = "utf-8") -> None:
        """Encodes `text` and writes via `atomic_write_bytes` (creates parents)."""
        self.atomic_write_bytes(path, text.encode(encoding), mode=mode)

    def symlink_at(self, parent_fd: int, name: str,
                   target: str | os.PathLike[str]) -> None:
        """Atomically stages/replaces symlink `(parent_fd, name) -> target`."""
        symlink_at(parent_fd, name, os.fspath(target), self._ctx)

    def create_symlink(self,
                       path: Path | str,
                       target: str | os.PathLike[str],
                       *,
                       target_is_directory: bool = False) -> None:
        """Atomically creates/replaces symlink `path -> target` (creates parents)."""
        del target_is_directory
        parts = self._require_writable_parts(path)
        with self._dir_fd(parts[:-1], create=True) as pfd:
            symlink_at(pfd, parts[-1], os.fspath(target), self._ctx)

    def rmtree_at(self, parent_fd: int, name: str) -> None:
        """Post-order removes `(parent_fd, name)` without following symlinks."""
        rmtree_at(parent_fd, name, self._ctx)

    def rmtree(self, path: Path | str) -> None:
        """Removes `path` recursively (no parent creation; no-op if missing)."""
        parts = self._require_writable_parts(path)
        try:
            pfd = self._open_dir_chain(parts[:-1], create=False)
        except FileNotFoundError:
            return
        try:
            rmtree_at(pfd, parts[-1], self._ctx)
        finally:
            close_quietly(self.ops, pfd)

    def copytree_at(self,
                    src_dir: Path | str,
                    parent_fd: int,
                    name: str,
                    *,
                    symlinks: bool = True,
                    dirs_exist_ok: bool = False) -> None:
        """Copies `src_dir` into `(parent_fd, name)`, reading as target user."""
        copytree_at(src_dir,
                    parent_fd,
                    name,
                    self._ctx,
                    symlinks=symlinks,
                    dirs_exist_ok=dirs_exist_ok)

    def copytree(self,
                 src_dir: Path | str,
                 dst_dir: Path | str,
                 *,
                 symlinks: bool = True,
                 dirs_exist_ok: bool = False) -> None:
        """Copies `src_dir` into `dst_dir` (creates parents; reads as target)."""
        parts = self._require_writable_parts(dst_dir)
        with self._dir_fd(parts[:-1], create=True) as pfd:
            copytree_at(src_dir,
                        pfd,
                        parts[-1],
                        self._ctx,
                        symlinks=symlinks,
                        dirs_exist_ok=dirs_exist_ok)

    def copy_file(self,
                  src_path: Path | str,
                  dst_path: Path | str,
                  *,
                  mode: int | None = None) -> None:
        """Atomically copies `src_path` to `dst_path` (creates parents; drops creds)."""
        src = Path(os.fspath(src_path))
        if self.contains_path(src):
            st = self.lstat(src)
            if stat.S_ISLNK(st.st_mode):
                raise map_eloop_error(
                    os.fspath(src),
                    OSError(errno.ELOOP, "Refusing symlink source inside home"))
            data = self.read_bytes(src)
        else:
            st, data = read_src_as_target(
                self._ctx, lambda: (os.stat(src), src.read_bytes()))
        m = normalize_file_mode(st.st_mode if mode is None else mode)
        self.atomic_write_bytes(dst_path, data, mode=m)

    def unlink(self, path: Path | str) -> None:
        """Unlinks non-dir/symlink at `path` (no parent creation; `OSError`)."""
        parts = self._require_writable_parts(path)
        with self._dir_fd(parts[:-1], create=False) as pfd:
            unlink_entry_checked(pfd, parts[-1], self._ctx)

    def rmdir(self, path: Path | str) -> None:
        """Removes empty directory `path` (no parent creation; `OSError`)."""
        parts = self._require_writable_parts(path)
        with self._dir_fd(parts[:-1], create=False) as pfd:
            rmdir_entry_checked(pfd,
                                parts[-1],
                                self._ctx,
                                label=os.fspath(path))

    def chmod(self, path: Path | str, mode: int) -> None:
        """Applies `fchmod` with `O_NOFOLLOW` (no parent creation; `OSError`)."""
        parts = self._require_writable_parts(path)
        with self._dir_fd(parts[:-1], create=False) as pfd:
            chmod_entry_at(pfd,
                           parts[-1],
                           mode,
                           self._ctx,
                           label=os.fspath(path))

    def lstat(self, path: Path | str) -> Any:
        """Non-following `lstat` anchored in `home_dir` (no parent creation)."""
        parts = self.relative_parts(path)
        if not parts:
            rfd = self.open_verified_home_root()
            try:
                return self.ops.fstat(rfd)
            finally:
                close_quietly(self.ops, rfd)
        with self._dir_fd(parts[:-1], create=False) as pfd:
            return self.ops.lstat(parts[-1], dir_fd=pfd)

    def readlink(self, path: Path | str) -> str:
        """Reads symlink target string in `home_dir` (`OSError` on non-link)."""
        parts = self.relative_parts(path)
        if not parts:
            raise OSError(errno.EINVAL, "Home root is a directory", str(path))
        with self._dir_fd(parts[:-1], create=False) as pfd:
            return self.ops.readlink(parts[-1], dir_fd=pfd)

    def read_bytes(self, path: Path | str) -> bytes:
        """Reads regular file in `home_dir` (`O_NOFOLLOW`, target creds on sudo)."""
        parts = self.relative_parts(path)
        if not parts:
            raise IsADirectoryError(errno.EISDIR, "Is a directory", str(path))
        with self._dir_fd(parts[:-1], create=False) as pfd:
            return read_file_at(pfd,
                                parts[-1],
                                self._ctx,
                                label=os.fspath(path),
                                escalated=self.identity.is_sudo_escalated)

    def read_external_bytes(self, path: Path | str) -> bytes:
        """Reads `path` via `read_bytes` in home, else under dropped target creds."""
        if self.contains_path(path):
            return self.read_bytes(path)
        target = Path(os.fspath(path))
        return read_src_as_target(self._ctx, target.read_bytes)

    def listdir(self, path: Path | str) -> list[str]:
        """Lists entries in directory `path` (excludes `.`/`..`; `O_NOFOLLOW`)."""
        with self._dir_fd(self.relative_parts(path), create=False) as dfd:
            return [e for e in self.ops.listdir_fd(dfd) if e not in (".", "..")]

    def probe_dir_entry_nofollow(self, parent_dir: Path | str,
                                 name: str) -> Any | None:
        """Non-following `lstat` probe for `name`; returns `None` when absent."""
        validate_entry_name(name)
        try:
            pfd = self._open_dir_chain(self.relative_parts(parent_dir),
                                       create=False)
        except (FileNotFoundError, NotADirectoryError):
            return None
        try:
            return self.ops.lstat(name, dir_fd=pfd)
        except (FileNotFoundError, NotADirectoryError):
            return None
        finally:
            close_quietly(self.ops, pfd)
