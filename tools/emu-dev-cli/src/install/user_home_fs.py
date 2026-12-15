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
"""Public facade for privilege-separated user-home filesystem operations.

NOTE: Never import `install.plugin_bundle` here so CLI startup keeps `P1`'s
bundle modules lazy (`StartupImportIsolationTest`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import os
from pathlib import Path
import sys
import threading
from typing import Any, Protocol, runtime_checkable

from install.user_home_bundle_adapter import (
    DuckPluginBundleFs,
    build_plugin_bundle_fs_adapter,
    is_protected_pstack_path,
)
from install.user_home_creds import (
    CredentialSwitcher,
    DroppedEuidState,
    PosixCredentialSwitcher,
    make_dropped_euid_state,
)
from install.user_home_identity import (
    TargetUserIdentity,
    build_sanitized_child_env,
    resolve_bounded_supplementary_groups,
    resolve_target_user_identity,
)
from install.user_home_posix import PosixDirFdUserFs
from install.user_home_posix_ops import (
    DefaultPosixDirFdOps,
    PosixDirFdOps,
    PosixFsCtx,
    fchmod_with_owner_fallback,
    map_eloop_error,
    normalize_dir_mode,
    normalize_file_mode,
    validate_entry_name,
)
from install.user_home_posix_root import (
    ensure_subdir_fd,
    open_existing_subdir_fd,
    open_verified_home_root,
)
from install.user_home_posix_stage import (
    StagingFile,
    atomic_write_bytes_at,
    symlink_at,
)
from install.user_home_posix_tree import (
    copytree_at,
    rmtree_at,
)
from install.user_home_win import WindowsStandardUserFs

__all__: tuple[str, ...] = (
    "CredentialSwitcher",
    "DefaultPosixDirFdOps",
    "DroppedEuidState",
    "DuckPluginBundleFs",
    "PosixCredentialSwitcher",
    "PosixDirFdOps",
    "PosixDirFdUserFs",
    "PosixFsCtx",
    "StagingFile",
    "TargetUserIdentity",
    "UserHomeFs",
    "WindowsStandardUserFs",
    "atomic_write_bytes_at",
    "build_plugin_bundle_fs_adapter",
    "build_sanitized_child_env",
    "copytree_at",
    "create_installer_user_home_fs",
    "create_user_home_fs",
    "default_plugin_bundle_fs",
    "ensure_subdir_fd",
    "fchmod_with_owner_fallback",
    "is_protected_pstack_path",
    "make_dropped_euid_state",
    "map_eloop_error",
    "normalize_dir_mode",
    "normalize_file_mode",
    "open_existing_subdir_fd",
    "open_verified_home_root",
    "resolve_bounded_supplementary_groups",
    "resolve_target_user_identity",
    "rmtree_at",
    "symlink_at",
    "to_plugin_bundle_fs",
    "validate_entry_name",
)


@runtime_checkable
class UserHomeFs(Protocol):
    """Cross-platform filesystem abstraction rooted at `identity.home_dir`.

    Implementations keep all mutations and reads inside `identity.home_dir`
    strictly contained without following symlinks or Windows NTFS junctions
    (`O_NOFOLLOW`/`dir_fd` on POSIX; ancestor/leaf reparse checks on Windows).
    Mutating operations targeting `~/.gemini/config/plugins/pstack` always fail
    with `EmuCliError(error_code="PROTECTED_PSTACK_READONLY")`.

    Paths passed to all in-home methods must be absolute (and free of `..`
    traversal segments below `home_dir`). When running escalated under `sudo`
    (`euid == 0`, `identity.uid != 0`), POSIX operations that touch user-owned
    entries or read out-of-home sources drop `euid`, `egid`, and supplementary
    groups to `identity` so root's group vector cannot bypass permissions.
    """

    identity: TargetUserIdentity

    @property
    def home_dir(self) -> Path:
        """Configured target user home directory root (`identity.home_dir`)."""
        ...

    def contains_path(self, path: Path | str) -> bool:
        """Lexically checks whether `path` is inside `home_dir` (no I/O).

        Compares `path` against `identity.home_dir` (and its cached resolved
        path) without dereferencing symlinks or normalizing `..` segments.
        Returns `False` for relative paths, paths outside `home_dir`, or paths
        containing `..` under `home_dir`. Callers such as
        `build_plugin_bundle_fs_adapter` rely on this result to choose between
        descriptor-anchored home operations and out-of-home fallback handlers.
        """
        ...

    def mkdir(self, path: Path | str, *, mode: int = 0o755) -> None:
        """Creates directory `path` and any missing intermediate parent dirs.

        Normalizes directory modes on POSIX to keep owner `rwx` (`0o700`) and
        preserves target user ownership under `sudo`. Raises `EmuCliError` with
        `PATH_OUTSIDE_HOME`, `HOME_PATH_TRAVERSAL`, `PROTECTED_PSTACK_READONLY`,
        `SYMLINK_TRAVERSAL_REFUSED`, `SUBDIR_NOT_DIR`, `SUBDIR_UNTRUSTED_OWNER`,
        or `HOME_*`/`CREDENTIAL_*` codes on policy failures; propagates
        `OSError` for underlying filesystem I/O errors.
        """
        ...

    def atomic_write_bytes(self,
                           path: Path | str,
                           data: bytes,
                           *,
                           mode: int = 0o644) -> None:
        """Atomically writes `data` to `path`, creating missing parent dirs.

        Stages into an exclusive sibling temp file, fsyncs, sets normalized
        mode (at least `0o600`), and atomically replaces `path`. Raises
        `EmuCliError` (`PATH_OUTSIDE_HOME`, `HOME_PATH_TRAVERSAL`,
        `HOME_ROOT_AS_LEAF`, `PROTECTED_PSTACK_READONLY`,
        `SYMLINK_TRAVERSAL_REFUSED`, `TARGET_IS_DIRECTORY`,
        `TARGET_UNTRUSTED_OWNER`, `PARENT_*`, `STAGING_*`, `CREDENTIAL_*`);
        propagates `OSError` on I/O errors.
        """
        ...

    def atomic_write_text(
        self,
        path: Path | str,
        text: str,
        *,
        mode: int = 0o644,
        encoding: str = "utf-8",
    ) -> None:
        """Encodes `text` with `encoding` and calls `atomic_write_bytes`.

        Creates missing parent directories. Raises the same `EmuCliError` /
        `OSError` exceptions as `atomic_write_bytes` (plus `UnicodeEncodeError`).
        """
        ...

    def create_symlink(
        self,
        path: Path | str,
        target: str | os.PathLike[str],
        *,
        target_is_directory: bool = False,
    ) -> None:
        """Atomically creates or replaces symlink `path -> target`.

        Creates missing parent directories inside `home_dir`. Never follows a
        pre-existing symlink or directory at `path`. Raises `EmuCliError`
        (`INVALID_SYMLINK_TARGET`, `PATH_OUTSIDE_HOME`, `HOME_ROOT_AS_LEAF`,
        `PROTECTED_PSTACK_READONLY`, `SYMLINK_TRAVERSAL_REFUSED`,
        `TARGET_IS_DIRECTORY`, `TARGET_UNTRUSTED_OWNER`, `SYMLINK_*`,
        `CREDENTIAL_*`); propagates `OSError` on low-level syscall failure.
        """
        ...

    def rmtree(self, path: Path | str) -> None:
        """Removes `path` recursively without following symlinks or junctions.

        Does NOT create missing parent directories; returns silently if `path`
        or an ancestor is missing (`FileNotFoundError`). Refuses home root and
        protected `pstack` paths. Raises `EmuCliError` (`PATH_OUTSIDE_HOME`,
        `HOME_ROOT_AS_LEAF`, `PROTECTED_PSTACK_READONLY`,
        `SYMLINK_TRAVERSAL_REFUSED`, `RMTREE_UNTRUSTED_OWNER`, `PARENT_*`,
        `CREDENTIAL_*`); propagates `OSError` for remaining I/O errors.
        """
        ...

    def copytree(
        self,
        src_dir: Path | str,
        dst_dir: Path | str,
        *,
        symlinks: bool = True,
        dirs_exist_ok: bool = False,
    ) -> None:
        """Copies `src_dir` into `dst_dir`, creating missing parents of `dst_dir`.

        On POSIX under `sudo` (`euid == 0`, `identity.uid != 0`), source reads
        run with dropped `euid`/`egid`/supplementary groups (fail-closed) so
        symlinks inside `src_dir` cannot read root-only or root-group files.
        Raises `FileExistsError` when `dst_dir` exists and `dirs_exist_ok` is
        `False`; raises `EmuCliError` (`PATH_OUTSIDE_HOME`, `HOME_ROOT_AS_LEAF`,
        `PROTECTED_PSTACK_READONLY`, `SYMLINK_TRAVERSAL_REFUSED`, `SUBDIR_*`,
        `CREDENTIAL_*`, `MULTITHREADED_CREDENTIAL_DROP`) or `OSError`.
        """
        ...

    def copy_file(self,
                  src_path: Path | str,
                  dst_path: Path | str,
                  *,
                  mode: int | None = None) -> None:
        """Copies `src_path` atomically to `dst_path`, creating missing parents.

        If `src_path` is inside `home_dir`, refuses symlinks and reads via
        `read_bytes`. If `src_path` is outside `home_dir`, POSIX runs the stat
        and read under dropped `euid`/`egid`/supplementary groups when
        `euid == 0` and `identity.uid != 0` (fail-closed). Raises `EmuCliError`
        or `OSError` on source/destination failures.
        """
        ...

    def unlink(self, path: Path | str) -> None:
        """Removes a non-directory entry or symlink at `path` inside `home_dir`.

        Does NOT create missing parent directories. Raises `FileNotFoundError`
        (or `OSError`) if `path` or an ancestor is missing; raises `EmuCliError`
        (`PATH_OUTSIDE_HOME`, `HOME_ROOT_AS_LEAF`, `PROTECTED_PSTACK_READONLY`,
        `SYMLINK_TRAVERSAL_REFUSED`, `TARGET_UNTRUSTED_OWNER`, `PARENT_*`,
        `CREDENTIAL_*`).
        """
        ...

    def rmdir(self, path: Path | str) -> None:
        """Removes an empty directory at `path` inside `home_dir`.

        Does NOT create missing parent directories. Raises `NotADirectoryError`,
        `FileNotFoundError`, or `OSError` for filesystem errors (e.g. non-empty
        dir); raises `EmuCliError` (`PATH_OUTSIDE_HOME`, `HOME_ROOT_AS_LEAF`,
        `PROTECTED_PSTACK_READONLY`, `SYMLINK_TRAVERSAL_REFUSED`,
        `TARGET_UNTRUSTED_OWNER`, `PARENT_*`, `CREDENTIAL_*`).
        """
        ...

    def chmod(self, path: Path | str, mode: int) -> None:
        """Updates permission bits of a regular file or directory at `path`.

        Does NOT follow symlinks (`SYMLINK_TRAVERSAL_REFUSED`) and does NOT
        create missing parents. On POSIX keeps minimum owner `rw-`/`rwx` bits.
        Raises `EmuCliError` (`PATH_OUTSIDE_HOME`, `HOME_ROOT_AS_LEAF`,
        `PROTECTED_PSTACK_READONLY`, `SYMLINK_TRAVERSAL_REFUSED`,
        `TARGET_UNTRUSTED_OWNER`, `TARGET_NOT_REGULAR_FILE`, `CREDENTIAL_*`)
        or `OSError` (e.g. `FileNotFoundError`).
        """
        ...

    def lstat(self, path: Path | str) -> Any:
        """Non-link-following `lstat` anchored inside `home_dir` (`dir_fd`).

        Does NOT create missing parents. Returns stat metadata for `path`
        (including a symlink itself). Raises `EmuCliError` (`PATH_OUTSIDE_HOME`,
        `HOME_PATH_TRAVERSAL`, `SYMLINK_TRAVERSAL_REFUSED` for symlinked
        ancestors, `SUBDIR_UNTRUSTED_OWNER`, `HOME_*`) or `OSError`.
        """
        ...

    def readlink(self, path: Path | str) -> str:
        """Returns the raw target string of symlink `path` inside `home_dir`.

        Does NOT create missing parents. Raises `EmuCliError`
        (`PATH_OUTSIDE_HOME`, `HOME_PATH_TRAVERSAL`, `SYMLINK_TRAVERSAL_REFUSED`
        on ancestor symlinks, `HOME_*`) or `OSError` (`EINVAL` if not a symlink,
        `FileNotFoundError`).
        """
        ...

    def read_bytes(self, path: Path | str) -> bytes:
        """Reads raw bytes from regular file `path` strictly inside `home_dir`.

        Does NOT follow symlinks (`SYMLINK_TRAVERSAL_REFUSED`) and rejects
        non-regular entries such as FIFOs (`TARGET_NOT_REGULAR_FILE`). On POSIX
        when escalated under `sudo`, opens and reads under dropped
        `euid`/`egid`/supplementary groups. Raises `EmuCliError` or `OSError`
        (`FileNotFoundError`, `IsADirectoryError`, `PermissionError`).
        """
        ...

    def read_external_bytes(self, path: Path | str) -> bytes:
        """Reads raw bytes from `path` inside or outside `home_dir`.

        If `contains_path(path)` is `True`, delegates to `read_bytes(path)` to
        enforce descriptor-anchored `O_NOFOLLOW`/owner checks. Otherwise reads
        `path` as the target user: on POSIX under `euid == 0` with
        `identity.uid != 0`, drops `euid`, `egid`, and bounded supplementary
        groups (fail-closed) before reading so symlinks outside `home_dir`
        cannot access root-only or root-group files. Raises `EmuCliError`
        (`SYMLINK_TRAVERSAL_REFUSED`, `MULTITHREADED_CREDENTIAL_DROP`,
        `CREDENTIAL_SWITCH_CONFLICT`, `CREDENTIAL_RESTORE_FAILED`, etc.) or
        `OSError` (`FileNotFoundError`, `PermissionError`, `IsADirectoryError`).
        """
        ...

    def listdir(self, path: Path | str) -> list[str]:
        """Lists entry names of directory `path` inside `home_dir` (no `.`/`..`).

        Does NOT follow symlinks or create missing parents. Raises `EmuCliError`
        (`PATH_OUTSIDE_HOME`, `HOME_PATH_TRAVERSAL`, `SYMLINK_TRAVERSAL_REFUSED`,
        `SUBDIR_UNTRUSTED_OWNER`, `HOME_*`) or `OSError` (`FileNotFoundError`,
        `NotADirectoryError`).
        """
        ...

    def probe_dir_entry_nofollow(self, parent_dir: Path | str,
                                 name: str) -> Any | None:
        """Probes single child `name` under `parent_dir` with `lstat` (no follow).

        Returns `None` when `parent_dir` or `name` is missing or not a
        directory (`FileNotFoundError`/`NotADirectoryError`). Raises
        `EmuCliError` (`INVALID_ENTRY_NAME`, `PATH_OUTSIDE_HOME`,
        `HOME_PATH_TRAVERSAL`, `SYMLINK_TRAVERSAL_REFUSED`, `HOME_*`,
        `SUBDIR_UNTRUSTED_OWNER`) or non-missing `OSError`.
        """
        ...


def to_plugin_bundle_fs(
    user_fs: UserHomeFs,
    bundle_fs_cls: Any = None,
    *,
    fallback_fs: Any = None,
    allow_outside_home_writes: bool = True,
) -> Any:
    """Adapts `user_fs` to the `PluginBundleFs` seam."""
    return build_plugin_bundle_fs_adapter(
        user_fs,
        bundle_fs_cls=bundle_fs_cls,
        fallback_fs=fallback_fs,
        allow_outside_home_writes=allow_outside_home_writes,
    )


def create_user_home_fs(
    identity: TargetUserIdentity | None = None,
    *,
    platform_name: str | None = None,
    ops: PosixDirFdOps | None = None,
    switcher: CredentialSwitcher | None = None,
    supplementary_groups: Sequence[int] | None = None,
    max_root_symlink_hops: int = 4,
    allow_sticky_tmp_parent: bool = False,
    allow_gemini_config_symlink: bool = False,
    active_count_fn: Callable[[], int] = threading.active_count,
    resolve_strict_fn: Callable[[Path], Path] | None = None,
) -> PosixDirFdUserFs | WindowsStandardUserFs:
    """Factory creating `PosixDirFdUserFs` (POSIX) or `WindowsStandardUserFs`."""
    ident = (resolve_target_user_identity(
        platform_name=platform_name) if identity is None else identity)
    plat = (platform_name if platform_name is not None else
            (ident.platform_name or sys.platform))
    if plat == "win32":
        return WindowsStandardUserFs(ident)
    return PosixDirFdUserFs(
        ident,
        ops=ops,
        switcher=switcher,
        supplementary_groups=supplementary_groups,
        max_root_symlink_hops=max_root_symlink_hops,
        allow_sticky_tmp_parent=allow_sticky_tmp_parent,
        allow_gemini_config_symlink=allow_gemini_config_symlink,
        active_count_fn=active_count_fn,
        resolve_strict_fn=resolve_strict_fn,
    )


def create_installer_user_home_fs(
    identity: TargetUserIdentity | None = None,
    *,
    platform_name: str | None = None,
    ops: PosixDirFdOps | None = None,
    switcher: CredentialSwitcher | None = None,
    supplementary_groups: Sequence[int] | None = None,
) -> PosixDirFdUserFs | WindowsStandardUserFs:
    """Creates `UserHomeFs` for installer runs (strict under root/sudo)."""
    ident = (resolve_target_user_identity(
        platform_name=platform_name) if identity is None else identity)
    plat = (platform_name if platform_name is not None else
            (ident.platform_name or sys.platform))
    if plat == "win32":
        return WindowsStandardUserFs(ident)
    active = PosixCredentialSwitcher() if switcher is None else switcher
    is_priv = ident.is_sudo_escalated or active.geteuid() == 0
    return create_user_home_fs(
        ident,
        platform_name=plat,
        ops=ops,
        switcher=active,
        supplementary_groups=supplementary_groups,
        allow_sticky_tmp_parent=not is_priv,
        allow_gemini_config_symlink=not is_priv,
    )


def default_plugin_bundle_fs(bundle: Any = None) -> Any:
    """Returns a `UserHomeFs`-backed `PluginBundleFs` adapter for `bundle`."""
    return build_plugin_bundle_fs_adapter(
        create_installer_user_home_fs(),
        bundle_fs_cls=getattr(bundle, "PluginBundleFs", None),
        fallback_fs=getattr(bundle, "DEFAULT_FS", None),
    )


PosixDirFdUserFs.to_plugin_bundle_fs = to_plugin_bundle_fs  # type: ignore[attr-defined]
WindowsStandardUserFs.to_plugin_bundle_fs = to_plugin_bundle_fs  # type: ignore[attr-defined]
