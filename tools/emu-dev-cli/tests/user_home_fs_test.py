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
"""Comprehensive tests for `user_home_fs` privilege separation and helpers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import errno
import io
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from core.errors import EmuCliError
from install import installer_fs_ops
from install import installer_runfiles
from install import plugin_bundle
from install import user_home_fs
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
    O_DIRECTORY,
    O_NOFOLLOW,
    O_NONBLOCK,
    O_RDONLY,
    PosixDirFdOps,
    PosixFsCtx,
    close_quietly,
    fchmod_with_owner_fallback,
    is_protected_pstack_parts,
    map_eloop_error,
    normalize_dir_mode,
    normalize_file_mode,
    open_trusted_dir_symlink,
    split_relative_parts_lexical,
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
    cleanup_tmp_entry,
    symlink_at,
)
from install.user_home_posix_tree import (
    chmod_entry_at,
    copytree_at,
    read_file_at,
    remove_entry_with_healing,
    rmtree_at,
)
from install.user_home_win import (
    WindowsStandardUserFs,
    _is_link_or_reparse,
    _win_remove_readonly_and_retry,
)


@dataclass
class _FakePasswd:
    pw_name: str
    pw_uid: int
    pw_gid: int
    pw_dir: str


@dataclass
class _FakeStat:
    st_mode: int
    st_uid: int = 0
    st_gid: int = 0
    st_ino: int = 1
    st_dev: int = 1
    st_nlink: int = 1
    st_file_attributes: int = 0
    st_reparse_tag: int = 0


class _RecordingCredentialSwitcher:
    """Fault-injecting `CredentialSwitcher` recording every transition."""

    def __init__(
        self,
        euid: int = 0,
        egid: int = 0,
        groups: Sequence[int] | None = None,
    ) -> None:
        self.euid = euid
        self.egid = egid
        self.groups: list[int] = ([egid] if groups is None else
                                  [int(g) for g in groups])
        self.calls: list[tuple[str, object]] = []
        self.call_euids: list[tuple[str, int]] = []
        self.fail_seteuid: Callable[[int], BaseException | None] | None = None
        self.fail_setegid: Callable[[int], BaseException | None] | None = None
        self.fail_getgroups: Callable[[], BaseException | None] | None = None
        self.fail_setgroups: Callable[[list[int]],
                                      BaseException | None] | None = None

    def geteuid(self) -> int:
        return self.euid

    def getegid(self) -> int:
        return self.egid

    def getgroups(self) -> list[int]:
        self.calls.append(("getgroups", list(self.groups)))
        self.call_euids.append(("getgroups", self.euid))
        if self.fail_getgroups is not None:
            exc = self.fail_getgroups()
            if exc is not None:
                raise exc
        return list(self.groups)

    def setgroups(self, groups: Sequence[int]) -> None:
        glist = [int(g) for g in groups]
        self.calls.append(("setgroups", list(glist)))
        self.call_euids.append(("setgroups", self.euid))
        if self.fail_setgroups is not None:
            exc = self.fail_setgroups(glist)
            if exc is not None:
                raise exc
        self.groups = glist

    def seteuid(self, uid: int) -> None:
        self.calls.append(("seteuid", uid))
        self.call_euids.append(("seteuid", self.euid))
        if self.fail_seteuid is not None:
            exc = self.fail_seteuid(uid)
            if exc is not None:
                raise exc
        self.euid = uid

    def setegid(self, gid: int) -> None:
        self.calls.append(("setegid", gid))
        self.call_euids.append(("setegid", self.euid))
        if self.fail_setegid is not None:
            exc = self.fail_setegid(gid)
            if exc is not None:
                raise exc
        self.egid = gid


@dataclass
class _Node:
    kind: str  # "dir", "file", "symlink", "fifo"
    uid: int
    gid: int
    mode: int
    ino: int
    dev: int = 7
    nlink: int = 1
    data: bytes = b""
    target: str = ""
    children: dict[str, _Node] = field(default_factory=dict)

    def to_stat(self) -> _FakeStat:
        if self.kind == "dir":
            base = stat.S_IFDIR
        elif self.kind == "symlink":
            base = stat.S_IFLNK
        elif self.kind == "file":
            base = stat.S_IFREG
        else:
            base = stat.S_IFIFO
        return _FakeStat(
            st_mode=base | self.mode,
            st_uid=self.uid,
            st_gid=self.gid,
            st_ino=self.ino,
            st_dev=self.dev,
            st_nlink=self.nlink,
        )


class _InMemoryPosixOps:
    """In-memory `PosixDirFdOps` supporting virtual UIDs, FDs, and faults."""

    def __init__(self, switcher: _RecordingCredentialSwitcher) -> None:
        self._switcher = switcher
        self._next_ino = 100
        self._next_fd = 10
        self.root = _Node(kind="dir", uid=0, gid=0, mode=0o755, ino=1)
        self.open_fds: dict[int, tuple[_Node, str]] = {}
        self.events: list[tuple[str, object]] = []
        self.hooks: dict[str, Callable[..., None]] = {}

    def _alloc_ino(self) -> int:
        val = self._next_ino
        self._next_ino += 1
        return val

    def _alloc_fd(self, node: _Node, label: str) -> int:
        fd = self._next_fd
        self._next_fd += 1
        self.open_fds[fd] = (node, label)
        return fd

    def make_dir_path(
        self,
        path: str,
        *,
        uid: int = 0,
        gid: int = 0,
        mode: int = 0o755,
    ) -> _Node:
        parts = [p for p in path.split("/") if p]
        cur = self.root
        for seg in parts:
            if seg not in cur.children:
                cur.children[seg] = _Node(
                    kind="dir",
                    uid=uid,
                    gid=gid,
                    mode=mode,
                    ino=self._alloc_ino(),
                )
            cur = cur.children[seg]
        cur.uid = uid
        cur.gid = gid
        cur.mode = mode
        return cur

    def add_entry(self, parent: _Node, name: str, node: _Node) -> _Node:
        parent.children[name] = node
        return node

    def _lookup_abs(self, path: str) -> _Node:
        parts = [p for p in path.split("/") if p]
        cur = self.root
        for i, seg in enumerate(parts):
            if cur.kind != "dir":
                raise NotADirectoryError(errno.ENOTDIR, "Not a dir", path)
            if seg not in cur.children:
                raise FileNotFoundError(errno.ENOENT, "Missing", path)
            cur = cur.children[seg]
            if i < len(parts) - 1 and cur.kind == "symlink":
                raise OSError(errno.ELOOP, "Symlink component", path)
        return cur

    def _node_for_fd(self, fd: int) -> _Node:
        if fd not in self.open_fds:
            raise OSError(errno.EBADF, "Bad fd")
        return self.open_fds[fd][0]

    def _run_hook(self, name: str, *args: object) -> None:
        hook = self.hooks.get(name)
        if hook is not None:
            hook(*args)

    def open_dir(
        self,
        path_or_name: str,
        flags: int,
        dir_fd: int | None = None,
    ) -> int:
        self._run_hook("open_dir", path_or_name, flags, dir_fd)
        if dir_fd is None:
            node = self._lookup_abs(path_or_name)
        else:
            parent = self._node_for_fd(dir_fd)
            if path_or_name not in parent.children:
                raise FileNotFoundError(errno.ENOENT, "Missing", path_or_name)
            node = parent.children[path_or_name]
        if node.kind == "symlink":
            if flags & O_NOFOLLOW:
                raise OSError(errno.ELOOP, "Too many levels of symbolic links")
            node = self._lookup_abs(node.target)
        if node.kind != "dir" and (flags & O_DIRECTORY):
            raise NotADirectoryError(errno.ENOTDIR, "Not a directory")
        return self._alloc_fd(node, path_or_name)

    def open_file(self, name: str, flags: int, mode: int, dir_fd: int) -> int:
        self._run_hook("open_file", name, flags, mode, dir_fd)
        parent = self._node_for_fd(dir_fd)
        if flags & os.O_CREAT:
            if (flags & os.O_EXCL) and name in parent.children:
                raise FileExistsError(errno.EEXIST, "Exists", name)
            node = _Node(
                kind="file",
                uid=self._switcher.euid,
                gid=self._switcher.egid,
                mode=mode & 0o777,
                ino=self._alloc_ino(),
            )
            parent.children[name] = node
            self.events.append(
                ("open_file_create", (name, self._switcher.euid)))
            return self._alloc_fd(node, name)
        if name not in parent.children:
            raise FileNotFoundError(errno.ENOENT, "Missing", name)
        node = parent.children[name]
        if node.kind == "symlink" and (flags & O_NOFOLLOW):
            raise OSError(errno.ELOOP, "Symlink", name)
        return self._alloc_fd(node, name)

    def close(self, fd: int) -> None:
        self._run_hook("close", fd)
        if fd not in self.open_fds:
            raise OSError(errno.EBADF, "Already closed")
        self.open_fds.pop(fd)

    def fstat(self, fd: int) -> _FakeStat:
        self._run_hook("fstat", fd)
        return self._node_for_fd(fd).to_stat()

    def lstat(self, path_or_name: str, dir_fd: int | None = None) -> _FakeStat:
        self._run_hook("lstat", path_or_name, dir_fd)
        if dir_fd is None:
            return self._lookup_abs(path_or_name).to_stat()
        parent = self._node_for_fd(dir_fd)
        if path_or_name not in parent.children:
            raise FileNotFoundError(errno.ENOENT, "Missing", path_or_name)
        return parent.children[path_or_name].to_stat()

    def readlink(self, path_or_name: str, dir_fd: int | None = None) -> str:
        node = (self._lookup_abs(path_or_name) if dir_fd is None else
                self._node_for_fd(dir_fd).children[path_or_name])
        if node.kind != "symlink":
            raise OSError(errno.EINVAL, "Not a symlink")
        return node.target

    def mkdir(self, name: str, mode: int, dir_fd: int) -> None:
        self._run_hook("mkdir", name, mode, dir_fd)
        parent = self._node_for_fd(dir_fd)
        if name in parent.children:
            raise FileExistsError(errno.EEXIST, "Exists", name)
        parent.children[name] = _Node(
            kind="dir",
            uid=self._switcher.euid,
            gid=self._switcher.egid,
            mode=mode & 0o777,
            ino=self._alloc_ino(),
        )
        self.events.append(("mkdir", (name, self._switcher.euid)))

    def fchown(self, fd: int, uid: int, gid: int) -> None:
        self._run_hook("fchown", fd, uid, gid)
        node = self._node_for_fd(fd)
        node.uid = uid
        node.gid = gid
        self.events.append(("fchown", (node.ino, uid, gid)))

    def lchown(self, name: str, uid: int, gid: int, dir_fd: int) -> None:
        self._run_hook("lchown", name, uid, gid, dir_fd)
        parent = self._node_for_fd(dir_fd)
        node = parent.children[name]
        node.uid = uid
        node.gid = gid
        self.events.append(("lchown", (name, uid, gid)))

    def fchmod(self, fd: int, mode: int) -> None:
        self._run_hook("fchmod", fd, mode)
        node = self._node_for_fd(fd)
        node.mode = mode & 0o7777
        self.events.append(("fchmod", (node.ino, mode & 0o7777)))

    def fsync(self, fd: int) -> None:
        self._run_hook("fsync", fd)
        self.events.append(("fsync", self._node_for_fd(fd).ino))

    def write_all(self, fd: int, data: bytes) -> None:
        self._run_hook("write_all", fd, data)
        node = self._node_for_fd(fd)
        node.data += data

    def read_all(self, fd: int) -> bytes:
        return self._node_for_fd(fd).data

    def symlink(self, target: str, name: str, dir_fd: int) -> None:
        self._run_hook("symlink", target, name, dir_fd)
        parent = self._node_for_fd(dir_fd)
        parent.children[name] = _Node(
            kind="symlink",
            uid=self._switcher.euid,
            gid=self._switcher.egid,
            mode=0o777,
            ino=self._alloc_ino(),
            target=target,
        )
        self.events.append(("symlink", (name, target, self._switcher.euid)))

    def replace(
        self,
        src_name: str,
        dst_name: str,
        src_dir_fd: int,
        dst_dir_fd: int,
    ) -> None:
        self._run_hook("replace", src_name, dst_name, src_dir_fd, dst_dir_fd)
        sp = self._node_for_fd(src_dir_fd)
        dp = self._node_for_fd(dst_dir_fd)
        dp.children[dst_name] = sp.children.pop(src_name)
        self.events.append(
            ("replace", (src_name, dst_name, self._switcher.euid)))

    def unlink(self, name: str, dir_fd: int) -> None:
        self._run_hook("unlink", name, dir_fd)
        parent = self._node_for_fd(dir_fd)
        if name not in parent.children:
            raise FileNotFoundError(errno.ENOENT, "Missing", name)
        parent.children.pop(name)
        self.events.append(("unlink", (name, self._switcher.euid)))

    def rmdir(self, name: str, dir_fd: int) -> None:
        self._run_hook("rmdir", name, dir_fd)
        parent = self._node_for_fd(dir_fd)
        if name not in parent.children:
            raise FileNotFoundError(errno.ENOENT, "Missing", name)
        child = parent.children[name]
        if child.kind != "dir":
            raise NotADirectoryError(errno.ENOTDIR, "Not a dir", name)
        if child.children:
            raise OSError(errno.ENOTEMPTY, "Not empty", name)
        parent.children.pop(name)
        self.events.append(("rmdir", (name, self._switcher.euid)))

    def listdir_fd(self, dir_fd: int) -> list[str]:
        return list(self._node_for_fd(dir_fd).children.keys())


class IdentityAndCredentialTests(unittest.TestCase):
    """Covers `user_home_identity.py` and `user_home_creds.py`."""

    def test_resolve_identity_win32_unprivileged_root_and_sudo(self) -> None:
        win_id = resolve_target_user_identity(
            env={"USERNAME": "alice"},
            platform_name="win32",
            home_fallback_fn=lambda: Path("C:/Users/alice"),
        )
        self.assertEqual(win_id.username, "alice")
        self.assertFalse(win_id.is_sudo_escalated)
        self.assertEqual(win_id.build_subprocess_kwargs(), {})

        # Unprivileged POSIX uses `home_fallback_fn` and optional pwd fallback.
        uid_self = resolve_target_user_identity(
            env={
                "USER": "bob",
                "SUDO_UID": "9999"
            },
            platform_name="linux",
            geteuid_fn=lambda: 1000,
            getegid_fn=lambda: 100,
            getpwuid_fn=lambda _: _FakePasswd("bob_pw", 1000, 100, "/home/bob"),
            home_fallback_fn=lambda: Path("/tmp/test-bob"),
        )
        self.assertEqual(uid_self.uid, 1000)
        self.assertEqual(uid_self.username, "bob")
        self.assertEqual(uid_self.home_dir, Path("/tmp/test-bob"))
        self.assertFalse(uid_self.is_sudo_escalated)
        self.assertEqual(uid_self.build_subprocess_kwargs(), {})

        # Unprivileged with empty env falls back to passwd username.
        uid_pw = resolve_target_user_identity(
            env={},
            platform_name="linux",
            geteuid_fn=lambda: 1000,
            getegid_fn=lambda: 100,
            getpwuid_fn=lambda _: _FakePasswd("bob_pw", 1000, 100, "/home/bob"),
            home_fallback_fn=lambda: Path("/tmp/test-bob"),
        )
        self.assertEqual(uid_pw.username, "bob_pw")

        # Unprivileged with empty env AND unresolvable pwd falls back to str(uid).
        uid_num = resolve_target_user_identity(
            env={},
            platform_name="linux",
            geteuid_fn=lambda: 1234,
            getegid_fn=lambda: 567,
            getpwuid_fn=lambda _: (_ for _ in ()).throw(KeyError("missing")),
            home_fallback_fn=lambda: Path("/tmp/nopw"),
        )
        self.assertEqual(uid_num.username, "1234")

        # Root with no HOME uses passwd pw_dir.
        root_nohome = resolve_target_user_identity(
            env={},
            platform_name="linux",
            geteuid_fn=lambda: 0,
            getegid_fn=lambda: 0,
            getpwuid_fn=lambda _: _FakePasswd("root", 0, 0, "/root"),
        )
        self.assertEqual(root_nohome.home_dir, Path("/root"))
        root_tilde = resolve_target_user_identity(
            env={},
            platform_name="linux",
            geteuid_fn=lambda: 0,
            getegid_fn=lambda: 0,
            getpwuid_fn=lambda _: (_ for _ in ()).throw(KeyError("missing")),
            home_fallback_fn=lambda: Path("~"),
        )
        self.assertEqual(root_tilde.username, "root")
        self.assertEqual(root_tilde.home_dir, Path("/root"))

        # Unprivileged with unresolvable pwd falls back cleanly.
        uid_nopw = resolve_target_user_identity(
            env={"USER": "fallback"},
            platform_name="linux",
            geteuid_fn=lambda: 1234,
            getegid_fn=lambda: 567,
            getpwuid_fn=lambda _: (_ for _ in ()).throw(KeyError("missing")),
            home_fallback_fn=lambda: Path("/tmp/nopw"),
        )
        self.assertEqual(uid_nopw.username, "fallback")

        # Container genuine root (no SUDO_UID, or SUDO_UID="0").
        root_id = resolve_target_user_identity(
            env={
                "HOME": "/root",
                "USER": "root"
            },
            platform_name="linux",
            geteuid_fn=lambda: 0,
            getegid_fn=lambda: 0,
            getpwuid_fn=lambda _: _FakePasswd("root", 0, 0, "/root"),
            home_fallback_fn=lambda: Path("/root"),
        )
        self.assertEqual(root_id.uid, 0)
        self.assertFalse(root_id.is_sudo_escalated)
        self.assertEqual(root_id.build_subprocess_kwargs(), {})

        root_zero = resolve_target_user_identity(
            env={
                "SUDO_UID": "0",
                "SUDO_USER": "root"
            },
            platform_name="linux",
            geteuid_fn=lambda: 0,
            getegid_fn=lambda: 0,
            getpwuid_fn=lambda _: _FakePasswd("root", 0, 0, "/root"),
            home_fallback_fn=lambda: Path("/root"),
        )
        self.assertFalse(root_zero.is_sudo_escalated)

        # Escalated sudo user.
        sudo_id = resolve_target_user_identity(
            env={
                "SUDO_UID": "1001",
                "SUDO_USER": "carol",
                "HOME": "/root"
            },
            platform_name="linux",
            geteuid_fn=lambda: 0,
            getegid_fn=lambda: 0,
            getpwuid_fn=lambda u: _FakePasswd("carol", u, 200, "/home/carol"),
        )
        self.assertEqual(sudo_id.uid, 1001)
        self.assertEqual(sudo_id.gid, 200)
        self.assertEqual(sudo_id.username, "carol")
        self.assertEqual(sudo_id.home_dir, Path("/home/carol"))
        self.assertTrue(sudo_id.is_sudo_escalated)

        # Real default `_lookup_passwd_entry` executes cleanly for current user.
        live = resolve_target_user_identity()
        self.assertIsInstance(live.home_dir, Path)

    def test_resolve_identity_fail_closed_sudo_errors(self) -> None:
        for bad in ("", "abc", "-1", "1000 ", " 1000", "1.5"):
            with self.assertRaises(EmuCliError) as ctx:
                resolve_target_user_identity(
                    env={"SUDO_UID": bad},
                    platform_name="linux",
                    geteuid_fn=lambda: 0,
                    getegid_fn=lambda: 0,
                )
            self.assertEqual(ctx.exception.error_code, "INVALID_SUDO_UID")

        with self.assertRaises(EmuCliError) as ctx:
            resolve_target_user_identity(
                env={"SUDO_UID": "999999"},
                platform_name="linux",
                geteuid_fn=lambda: 0,
                getegid_fn=lambda: 0,
                getpwuid_fn=lambda _: (_ for _ in ()).throw(KeyError("nope")),
            )
        self.assertEqual(ctx.exception.error_code, "UNRESOLVABLE_SUDO_UID")

        with self.assertRaises(EmuCliError) as ctx:
            resolve_target_user_identity(
                env={"SUDO_UID": "1001"},
                platform_name="linux",
                geteuid_fn=lambda: 0,
                getegid_fn=lambda: 0,
                getpwuid_fn=lambda u: _FakePasswd("carol", u, 200, "relative"),
            )
        self.assertEqual(ctx.exception.error_code, "INVALID_SUDO_HOME_DIR")

        with self.assertRaises(EmuCliError) as ctx:
            resolve_target_user_identity(
                env={"SUDO_UID": "1001"},
                platform_name="linux",
                geteuid_fn=lambda: 0,
                getegid_fn=lambda: 0,
                getpwuid_fn=lambda u: _FakePasswd("", u, 200, "/home/carol"),
            )
        self.assertEqual(ctx.exception.error_code, "UNRESOLVABLE_SUDO_UID")

        with self.assertRaises(EmuCliError) as ctx:
            resolve_target_user_identity(
                env={"SUDO_USER": "carol"},
                platform_name="linux",
                geteuid_fn=lambda: 0,
                getegid_fn=lambda: 0,
            )
        self.assertEqual(ctx.exception.error_code, "MISSING_SUDO_UID")

    def test_supplementary_groups_clamping_and_darwin_cap(self) -> None:
        self.assertEqual(
            resolve_bounded_supplementary_groups("u", 10,
                                                 platform_name="win32"),
            (),
        )
        # Deduplicates, ignores negatives, puts primary gid first.
        many = [20, 30, 10, -1, 20] + list(range(100, 130))
        mac_groups = resolve_bounded_supplementary_groups(
            "corp_user",
            10,
            getgrouplist_fn=lambda _u, _g: many,
            sysconf_fn=lambda _n: 64,
            platform_name="darwin",
        )
        self.assertEqual(len(mac_groups), 16)
        self.assertEqual(mac_groups[0], 10)

        # Darwin enforces 16 even if sysconf fails.
        mac_err = resolve_bounded_supplementary_groups(
            "corp_user",
            10,
            getgrouplist_fn=lambda _u, _g: many,
            sysconf_fn=lambda _n: (_ for _ in ()).throw(OSError("unsupported")),
            platform_name="darwin",
        )
        self.assertEqual(len(mac_err), 16)

        # Linux clamps to SC_NGROUPS_MAX when small.
        lin_groups = resolve_bounded_supplementary_groups(
            "lin_user",
            50,
            getgrouplist_fn=lambda _u, _g: [51, 52, 53, 54],
            sysconf_fn=lambda _n: 3,
            platform_name="linux",
        )
        self.assertEqual(lin_groups, (50, 51, 52))

        # getgrouplist failure falls back safely to (primary_gid,).
        err_groups = resolve_bounded_supplementary_groups(
            "nobody",
            99,
            getgrouplist_fn=lambda _u, _g: (_ for _ in ()).throw(OSError("e")),
            sysconf_fn=lambda _n: 16,
            platform_name="linux",
        )
        self.assertEqual(err_groups, (99,))

        # Live os.getgrouplist / sysconf path.
        if sys.platform != "win32":
            ident = resolve_target_user_identity()
            g = resolve_bounded_supplementary_groups(ident.username, ident.gid)
            self.assertIn(ident.gid, g)

    def test_sanitized_env_and_subprocess_kwargs(self) -> None:
        ident = TargetUserIdentity(
            uid=1001,
            gid=200,
            username="alice",
            home_dir=Path("/home/alice"),
            is_sudo_escalated=True,
            platform_name="linux",
        )
        base = {
            "PATH": "/usr/bin",
            "SUDO_UID": "1001",
            "SUDO_USER": "alice",
            "SUDO_COMMAND": "/bin/sh",
            "HOME": "/root",
            "USER": "root",
            "LOGNAME": "root",
            "XDG_CONFIG_HOME": "/root/.config",
            "XDG_CACHE_HOME": "/home/alice/.my_cache",
            "XDG_DATA_HOME": "relative/path",
            "XDG_STATE_HOME": "",
            "XDG_RUNTIME_DIR": "/run/user/0",
        }
        sanitized = ident.build_sanitized_env(base_env=base)
        self.assertFalse(any(k.startswith("SUDO_") for k in sanitized))
        self.assertEqual(sanitized["PATH"], "/usr/bin")
        self.assertEqual(sanitized["HOME"], "/home/alice")
        self.assertEqual(sanitized["USER"], "alice")
        self.assertEqual(sanitized["LOGNAME"], "alice")
        self.assertEqual(sanitized["XDG_CONFIG_HOME"], "/home/alice/.config")
        self.assertEqual(sanitized["XDG_CACHE_HOME"], "/home/alice/.my_cache")
        self.assertEqual(sanitized["XDG_DATA_HOME"], "/home/alice/.local/share")
        self.assertEqual(sanitized["XDG_STATE_HOME"],
                         "/home/alice/.local/state")
        self.assertNotIn("XDG_RUNTIME_DIR", sanitized)

        # Foreign user XDG_RUNTIME_DIR popped; own retained.
        foreign = build_sanitized_child_env(
            ident, {"XDG_RUNTIME_DIR": "/run/user/2000"})
        self.assertNotIn("XDG_RUNTIME_DIR", foreign)
        own = build_sanitized_child_env(ident,
                                        {"XDG_RUNTIME_DIR": "/run/user/1001"})
        self.assertEqual(own["XDG_RUNTIME_DIR"], "/run/user/1001")

        kwargs = ident.build_subprocess_kwargs(
            base_env=base,
            getgrouplist_fn=lambda _u, _g: [200, 201],
            sysconf_fn=lambda _n: 64,
        )
        self.assertEqual(kwargs["user"], 1001)
        self.assertEqual(kwargs["group"], 200)
        self.assertEqual(kwargs["extra_groups"], [200, 201])
        self.assertEqual(kwargs["env"]["HOME"], "/home/alice")

    def test_dropped_euid_state_transitions_and_errors(self) -> None:
        self.assertIsInstance(PosixCredentialSwitcher(), CredentialSwitcher)
        real_sw = PosixCredentialSwitcher()
        self.assertEqual(real_sw.geteuid(), os.geteuid())
        self.assertEqual(real_sw.getegid(), os.getegid())
        self.assertEqual(real_sw.getgroups(), list(os.getgroups()))

        sw = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        self.assertIsInstance(sw, CredentialSwitcher)
        state = make_dropped_euid_state()
        with state.drop_to(
                1000,
                200,
                switcher=sw,
                active_count_fn=lambda: 1,
        ) as active:
            self.assertTrue(active)
            self.assertEqual((sw.euid, sw.egid, sw.groups), (1000, 200, [200]))
            self.assertNotIn(0, sw.groups)
            # Re-entrant drop for same target & default groups.
            with state.drop_to(
                    1000,
                    200,
                    switcher=sw,
                    active_count_fn=lambda: 1,
            ) as inner:
                self.assertTrue(inner)
            # Re-entrant drop for DIFFERENT uid fails closed.
            with self.assertRaises(EmuCliError) as ctx:
                with state.drop_to(
                        1001,
                        200,
                        switcher=sw,
                        active_count_fn=lambda: 1,
                ):
                    pass
            self.assertEqual(ctx.exception.error_code,
                             "CREDENTIAL_SWITCH_CONFLICT")
            # Re-entrant drop for DIFFERENT target_groups fails closed.
            with self.assertRaises(EmuCliError) as ctx:
                with state.drop_to(
                        1000,
                        200,
                        switcher=sw,
                        target_groups=(200, 300),
                        active_count_fn=lambda: 1,
                ):
                    pass
            self.assertEqual(ctx.exception.error_code,
                             "CREDENTIAL_SWITCH_CONFLICT")
        # Order verified: getgroups -> setgroups -> setegid -> seteuid ->
        # seteuid(0) -> setegid(0) -> setgroups(orig).
        self.assertEqual(
            sw.calls,
            [
                ("getgroups", [0]),
                ("setgroups", [200]),
                ("setegid", 200),
                ("seteuid", 1000),
                ("seteuid", 0),
                ("setegid", 0),
                ("setgroups", [0]),
            ],
        )
        # setgroups and setegid MUST execute while euid == 0 (CAP_SETGID).
        self.assertEqual(
            [e for op, e in sw.call_euids if op in ("setgroups", "setegid")],
            [0, 0, 0, 0],
        )
        self.assertEqual((sw.euid, sw.egid, sw.groups), (0, 0, [0]))

        # Explicit bounded supplementary group vector with non-trivial orig_groups.
        bounded_sw = _RecordingCredentialSwitcher(euid=0,
                                                  egid=0,
                                                  groups=[0, 42])
        with state.drop_to(
                1000,
                200,
                switcher=bounded_sw,
                target_groups=(200, 201, 202),
                active_count_fn=lambda: 1,
        ) as active:
            self.assertTrue(active)
            self.assertEqual(bounded_sw.groups, [200, 201, 202])
            self.assertNotIn(0, bounded_sw.groups)
            with state.drop_to(
                    1000,
                    200,
                    switcher=bounded_sw,
                    target_groups=(200, 201, 202),
                    active_count_fn=lambda: 1,
            ) as inner:
                self.assertTrue(inner)
        self.assertEqual(
            bounded_sw.calls,
            [
                ("getgroups", [0, 42]),
                ("setgroups", [200, 201, 202]),
                ("setegid", 200),
                ("seteuid", 1000),
                ("seteuid", 0),
                ("setegid", 0),
                ("setgroups", [0, 42]),
            ],
        )
        self.assertEqual(bounded_sw.groups, [0, 42])

        # Unprivileged / root-target are no-ops.
        unpriv = _RecordingCredentialSwitcher(euid=1000, egid=200)
        with state.drop_to(1000,
                           200,
                           switcher=unpriv,
                           active_count_fn=lambda: 4) as a:
            self.assertFalse(a)
        self.assertEqual(unpriv.calls, [])
        root_sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        with state.drop_to(0, 0, switcher=root_sw,
                           active_count_fn=lambda: 1) as a:
            self.assertFalse(a)
        self.assertEqual(root_sw.calls, [])

        # Multi-threaded drop refused before any getgroups/setgroups syscall.
        with self.assertRaises(EmuCliError) as ctx:
            with state.drop_to(1000,
                               200,
                               switcher=root_sw,
                               active_count_fn=lambda: 2):
                pass
        self.assertEqual(ctx.exception.error_code,
                         "MULTITHREADED_CREDENTIAL_DROP")
        self.assertEqual(root_sw.calls, [])

        # setgroups drop failure aborts cleanly without touching egid/euid.
        sg_fail = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        sg_fail.fail_setgroups = lambda g: PermissionError(errno.EPERM, "deny")
        with self.assertRaises(PermissionError):
            with DroppedEuidState().drop_to(
                    1000,
                    200,
                    switcher=sg_fail,
                    target_groups=(200, 201),
                    active_count_fn=lambda: 1,
            ):
                pass
        self.assertEqual(sg_fail.calls, [("getgroups", [0]),
                                         ("setgroups", [200, 201])])
        self.assertEqual((sg_fail.euid, sg_fail.egid, sg_fail.groups),
                         (0, 0, [0]))

        # setegid drop failure rolls back setgroups cleanly.
        gid_rb = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0, 9])
        gid_rb.fail_setegid = lambda g: PermissionError(errno.EPERM, "gid")
        with self.assertRaises(PermissionError):
            with DroppedEuidState().drop_to(
                    1000,
                    200,
                    switcher=gid_rb,
                    target_groups=(200, 201),
                    active_count_fn=lambda: 1,
            ):
                pass
        self.assertEqual(
            gid_rb.calls,
            [
                ("getgroups", [0, 9]),
                ("setgroups", [200, 201]),
                ("setegid", 200),
                ("setgroups", [0, 9]),
            ],
        )
        self.assertEqual(gid_rb.groups, [0, 9])

        # Rollback setgroups failure after setegid error -> CREDENTIAL_RESTORE_FAILED.
        gid_bad_sg = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        gid_bad_sg.fail_setegid = lambda g: PermissionError(errno.EPERM, "gid")
        gid_bad_sg.fail_setgroups = lambda g: (OSError(errno.EPERM, "rb_g")
                                               if g == [0] else None)
        with self.assertRaises(EmuCliError) as ctx:
            with DroppedEuidState().drop_to(1000,
                                            200,
                                            switcher=gid_bad_sg,
                                            active_count_fn=lambda: 1):
                pass
        self.assertEqual(ctx.exception.error_code, "CREDENTIAL_RESTORE_FAILED")

        # seteuid drop failure rolls back setegid AND setgroups cleanly.
        rb_sw = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0, 5])
        rb_sw.fail_seteuid = lambda uid: PermissionError(
            errno.EPERM, "nope") if uid == 1000 else None
        with self.assertRaises(PermissionError):
            with DroppedEuidState().drop_to(
                    1000,
                    200,
                    switcher=rb_sw,
                    target_groups=(200, 201),
                    active_count_fn=lambda: 1,
            ):
                pass
        self.assertEqual((rb_sw.euid, rb_sw.egid, rb_sw.groups), (0, 0, [0, 5]))
        self.assertEqual(
            rb_sw.calls,
            [
                ("getgroups", [0, 5]),
                ("setgroups", [200, 201]),
                ("setegid", 200),
                ("seteuid", 1000),
                ("setegid", 0),
                ("setgroups", [0, 5]),
            ],
        )

        # Rollback setegid failure surfaces CREDENTIAL_RESTORE_FAILED and still restores groups.
        bad_rb = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        bad_rb.fail_seteuid = lambda uid: PermissionError(errno.EPERM, "euid")
        bad_rb.fail_setegid = lambda gid: OSError(errno.EPERM, "rb"
                                                 ) if gid == 0 else None
        with self.assertRaises(EmuCliError) as ctx:
            with DroppedEuidState().drop_to(1000,
                                            200,
                                            switcher=bad_rb,
                                            active_count_fn=lambda: 1):
                pass
        self.assertEqual(ctx.exception.error_code, "CREDENTIAL_RESTORE_FAILED")
        self.assertEqual(bad_rb.groups, [0])

        # Rollback setgroups failure after seteuid failure -> CREDENTIAL_RESTORE_FAILED.
        bad_sg_rb = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        bad_sg_rb.fail_seteuid = lambda uid: PermissionError(errno.EPERM, "u")
        bad_sg_rb.fail_setgroups = lambda g: (OSError(errno.EPERM, "rb_sg")
                                              if g == [0] else None)
        with self.assertRaises(EmuCliError) as ctx:
            with DroppedEuidState().drop_to(1000,
                                            200,
                                            switcher=bad_sg_rb,
                                            active_count_fn=lambda: 1):
                pass
        self.assertEqual(ctx.exception.error_code, "CREDENTIAL_RESTORE_FAILED")

        # Restore seteuid(0) failure surfaces CREDENTIAL_RESTORE_FAILED.
        res_uid = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        res_uid.fail_seteuid = lambda uid: OSError(errno.EPERM, "restore"
                                                  ) if uid == 0 else None
        with self.assertRaises(EmuCliError) as ctx:
            with DroppedEuidState().drop_to(1000,
                                            200,
                                            switcher=res_uid,
                                            active_count_fn=lambda: 1):
                pass
        self.assertEqual(ctx.exception.error_code, "CREDENTIAL_RESTORE_FAILED")

        # Restore setegid(0) failure surfaces CREDENTIAL_RESTORE_FAILED and still tries groups.
        res_gid = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        res_gid.fail_setegid = lambda gid: OSError(errno.EPERM, "restore"
                                                  ) if gid == 0 else None
        with self.assertRaises(EmuCliError) as ctx:
            with DroppedEuidState().drop_to(1000,
                                            200,
                                            switcher=res_gid,
                                            active_count_fn=lambda: 1):
                pass
        self.assertEqual(ctx.exception.error_code, "CREDENTIAL_RESTORE_FAILED")
        self.assertEqual(res_gid.groups, [0])

        # Restore setgroups(orig) failure on exit surfaces CREDENTIAL_RESTORE_FAILED.
        res_grp = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        res_grp.fail_setgroups = lambda g: (OSError(errno.EPERM, "restore_g")
                                            if g == [0] else None)
        with self.assertRaises(EmuCliError) as ctx:
            with DroppedEuidState().drop_to(1000,
                                            200,
                                            switcher=res_grp,
                                            active_count_fn=lambda: 1):
                pass
        self.assertEqual(ctx.exception.error_code, "CREDENTIAL_RESTORE_FAILED")

        # Body exception still restores seteuid(0), setegid(0), setgroups(orig).
        body_sw = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        with self.assertRaises(RuntimeError):
            with DroppedEuidState().drop_to(
                    1000,
                    200,
                    switcher=body_sw,
                    target_groups=(200, 205),
                    active_count_fn=lambda: 1,
            ):
                raise RuntimeError("boom")
        self.assertEqual((body_sw.euid, body_sw.egid, body_sw.groups),
                         (0, 0, [0]))


class PosixOpsAndRootTests(unittest.TestCase):
    """Covers `user_home_posix_ops.py` and `user_home_posix_root.py`."""

    def test_posix_ops_helpers_and_validations(self) -> None:
        self.assertEqual(normalize_dir_mode(0o555), 0o755)
        self.assertEqual(normalize_file_mode(0o444), 0o644)
        self.assertEqual(validate_entry_name("ok.json"), "ok.json")
        for bad in ("", ".", "..", "a/b", "a\\b", "a\x00b"):
            with self.assertRaises(EmuCliError) as ctx:
                validate_entry_name(bad)
            self.assertEqual(ctx.exception.error_code, "INVALID_ENTRY_NAME")
        self.assertTrue(
            is_protected_pstack_parts(
                (".gemini", "config", "plugins", "pstack")))
        self.assertTrue(
            is_protected_pstack_parts(
                (".gemini", "config", "plugins", "pstack", "skills", "x")))
        self.assertFalse(
            is_protected_pstack_parts((".gemini", "config", "plugins")))
        self.assertIsNone(
            split_relative_parts_lexical(Path("/home/a"), "relative/path"))
        self.assertEqual(
            split_relative_parts_lexical(Path("/home/a"), Path("/home/a/./x")),
            ("x",),
        )
        self.assertEqual(
            split_relative_parts_lexical(
                Path("/var/home/a"),
                Path("/private/var/home/a/z"),
                resolved_home=Path("/private/var/home/a"),
            ),
            ("z",),
        )
        with self.assertRaises(EmuCliError) as ctx:
            split_relative_parts_lexical(Path("/home/a"),
                                         Path("/home/a/x/../y"))
        self.assertEqual(ctx.exception.error_code, "HOME_PATH_TRAVERSAL")
        err = map_eloop_error("/home/a/.gemini", OSError(errno.ELOOP, "loop"))
        self.assertEqual(err.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        self.assertIn("without sudo", err.remediation or "")

        sw = _RecordingCredentialSwitcher()
        ops = _InMemoryPosixOps(sw)
        close_quietly(ops, None)
        close_quietly(ops, 99999)  # Already closed ignored.
        self.assertIsInstance(DefaultPosixDirFdOps(), PosixDirFdOps)

    def test_open_verified_home_root_valid_and_sticky_ancestors(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        ops.make_dir_path("/home", uid=0, mode=0o755)
        ops.make_dir_path("/home/alice", uid=1000, gid=100, mode=0o755)

        fd = open_verified_home_root(
            "/home/alice",
            1000,
            ops=ops,
            resolve_strict_fn=lambda p: p,
        )
        ops.close(fd)
        self.assertEqual(ops.open_fds, {})

        # Non-absolute & negative max hops rejected.
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("rel/home", 1000, ops=ops)
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_NOT_ABSOLUTE")
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/alice",
                                    1000,
                                    ops=ops,
                                    max_root_symlink_hops=-1)
        self.assertEqual(ctx.exception.error_code, "INVALID_SYMLINK_HOP_LIMIT")

        # Filesystem root `/` allowed when uid=0 non-writable; rejected when writable.
        rfd = open_verified_home_root("/", 0, ops=ops)
        ops.close(rfd)
        ops.root.mode = 0o777
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/", 0, ops=ops)
        self.assertEqual(ctx.exception.error_code,
                         "HOME_ANCESTOR_UNTRUSTED_OWNER")
        self.assertTrue(ctx.exception.remediation)
        ops.root.mode = 0o755
        self.assertEqual(ops.open_fds, {})

        # Root-owned sticky ancestor with locked root child (gLinux layout).
        ops.make_dir_path("/usr", uid=0, mode=0o755)
        ops.make_dir_path("/usr/local", uid=0, mode=0o755)
        ops.make_dir_path("/usr/local/google", uid=0, mode=0o1777)
        ops.make_dir_path("/usr/local/google/home", uid=0, mode=0o755)
        ops.make_dir_path("/usr/local/google/home/alice", uid=1000, mode=0o755)
        fd = open_verified_home_root(
            "/usr/local/google/home/alice",
            1000,
            ops=ops,
            resolve_strict_fn=lambda p: p,
        )
        ops.close(fd)

        # Direct sticky parent `/tmp` rejected unless allow_sticky_tmp_parent=True.
        ops.make_dir_path("/tmp", uid=0, mode=0o1777)
        ops.make_dir_path("/tmp/home_a", uid=1000, mode=0o755)
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root(
                "/tmp/home_a",
                1000,
                ops=ops,
                allow_sticky_tmp_parent=False,
                resolve_strict_fn=lambda p: p,
            )
        self.assertEqual(ctx.exception.error_code, "HOME_ANCESTOR_WRITABLE")
        tfd = open_verified_home_root(
            "/tmp/home_a",
            1000,
            ops=ops,
            allow_sticky_tmp_parent=True,
            resolve_strict_fn=lambda p: p,
        )
        ops.close(tfd)

        # Non-sticky world-writable dir rejected even with allow_sticky_tmp_parent=True.
        ops.make_dir_path("/bad", uid=0, mode=0o777)
        ops.make_dir_path("/bad/alice", uid=1000, mode=0o755)
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root(
                "/bad/alice",
                1000,
                ops=ops,
                allow_sticky_tmp_parent=True,
                resolve_strict_fn=lambda p: p,
            )
        self.assertEqual(ctx.exception.error_code, "HOME_ANCESTOR_WRITABLE")
        self.assertEqual(ops.open_fds, {})

    def test_open_verified_home_root_symlink_hops_and_loops(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        ops.make_dir_path("/home", uid=0, mode=0o755)
        real_dir = ops.make_dir_path("/var/home", uid=0, mode=0o755)
        ops.make_dir_path("/var/home/alice", uid=1000, mode=0o755)
        home_parent = ops._lookup_abs("/home")
        ops.add_entry(
            home_parent,
            "link1",
            _Node(kind="symlink",
                  uid=0,
                  gid=0,
                  mode=0o777,
                  ino=900,
                  target="link2"),
        )
        ops.add_entry(
            home_parent,
            "link2",
            _Node(kind="symlink",
                  uid=0,
                  gid=0,
                  mode=0o777,
                  ino=901,
                  target="/var/home/alice"),
        )
        lfd = open_verified_home_root(
            "/home/link1",
            1000,
            ops=ops,
            max_root_symlink_hops=4,
            resolve_strict_fn=lambda p: p,
        )
        ops.close(lfd)
        self.assertIsNotNone(real_dir)

        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root(
                "/home/link1",
                1000,
                ops=ops,
                max_root_symlink_hops=1,
                resolve_strict_fn=lambda p: p,
            )
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_SYMLINK_LOOP")

        ops.add_entry(
            home_parent,
            "user_link",
            _Node(kind="symlink",
                  uid=1000,
                  gid=100,
                  mode=0o777,
                  ino=902,
                  target="/var/home/alice"),
        )
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root(
                "/home/user_link",
                1000,
                ops=ops,
                resolve_strict_fn=lambda p: p,
            )
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_SYMLINK_REJECTED")
        self.assertEqual(ops.open_fds, {})

    def test_open_verified_home_root_rejects_bad_paths_and_owners(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        home_parent = ops.make_dir_path("/home", uid=0, mode=0o755)
        ops.add_entry(
            home_parent,
            "afile",
            _Node(kind="file", uid=1000, gid=100, mode=0o644, ino=903),
        )
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/afile",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_NOT_DIR")
        self.assertTrue(ctx.exception.remediation)

        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/missing",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_MISSING")

        ops.make_dir_path("/home/other", uid=2000, mode=0o755)
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/other",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_UNTRUSTED_OWNER")
        self.assertTrue(ctx.exception.remediation)

        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root(
                "/missing/alice",
                1000,
                ops=ops,
                resolve_strict_fn=lambda _p:
                (_ for _ in ()).throw(FileNotFoundError("no")),
            )
        self.assertEqual(ctx.exception.error_code, "HOME_PARENT_UNRESOLVABLE")

        ops.make_dir_path("/evil", uid=2000, mode=0o755)
        ops.make_dir_path("/evil/alice", uid=1000, mode=0o755)
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/evil/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code,
                         "HOME_ANCESTOR_UNTRUSTED_OWNER")

        ops.add_entry(ops.root, "notdir",
                      _Node(kind="file", uid=0, gid=0, mode=0o644, ino=904))
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/notdir/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ANCESTOR_NOT_DIR")

        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/missing_anc/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ANCESTOR_UNREACHABLE")
        self.assertEqual(ops.open_fds, {})

    def test_open_verified_home_root_detects_races_and_userns(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        ops.make_dir_path("/home", uid=0, mode=0o755)
        alice_node = ops.make_dir_path("/home/alice",
                                       uid=1000,
                                       gid=100,
                                       mode=0o755)

        def _swap_ino(name: str, _flags: int, dir_fd: int | None) -> None:
            if dir_fd is not None and name == "alice":
                alice_node.ino += 1

        ops.hooks["open_dir"] = _swap_ino
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_RACE_DETECTED")
        ops.hooks.clear()

        def _raise_eloop(name: str, _flags: int, dir_fd: int | None) -> None:
            if dir_fd is not None and name == "alice":
                raise OSError(errno.ELOOP, "raced symlink")

        ops.hooks["open_dir"] = _raise_eloop
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        ops.hooks.clear()

        def _swap_owner(name: str, _flags: int, dir_fd: int | None) -> None:
            if dir_fd is not None and name == "alice":
                alice_node.uid = 2000

        ops.hooks["open_dir"] = _swap_owner
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_UNTRUSTED_OWNER")
        self.assertTrue(ctx.exception.remediation)
        ops.hooks.clear()
        alice_node.uid = 1000

        def _raise_eio(name: str, _flags: int, dir_fd: int | None) -> None:
            if dir_fd is not None and name == "alice":
                raise OSError(errno.EIO, "io")

        ops.hooks["open_dir"] = _raise_eio
        with self.assertRaises(EmuCliError) as ctx:
            open_verified_home_root("/home/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ctx.exception.error_code, "HOME_ROOT_OPEN_FAILED")
        ops.hooks.clear()

        # Userns fake-username root uid mapping with sticky `/usr/local/google`.
        ops.root.uid = 65534
        ops.make_dir_path("/ns_root", uid=65534, mode=0o1777)
        ops.make_dir_path("/ns_root/child", uid=65534, mode=0o755)
        nfd = open_verified_home_root(
            "/ns_root/child",
            65534,
            ops=ops,
            allow_sticky_tmp_parent=True,
            resolve_strict_fn=lambda p: p,
        )
        ops.close(nfd)
        ops.root.uid = 0
        self.assertEqual(ops.open_fds, {})

    def test_ensure_and_open_existing_subdir_fd(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        home = ops.make_dir_path("/home/alice", uid=1000, gid=100, mode=0o755)
        pfd = ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)

        # Fresh dir owned by root gets fchown + fchmod to desired mode.
        cfd = ensure_subdir_fd(pfd,
                               ".android",
                               0o755,
                               1000,
                               100,
                               ops=ops,
                               switcher=sw)
        self.assertEqual(home.children[".android"].uid, 1000)
        self.assertEqual(home.children[".android"].gid, 100)
        self.assertEqual(home.children[".android"].mode, 0o755)
        ops.close(cfd)

        # Pre-existing read-only 0o555 user dir heals to 0o755 without fchown.
        ro = _Node(kind="dir", uid=1000, gid=999, mode=0o555, ino=501)
        ops.add_entry(home, "ro_dir", ro)
        ops.events.clear()
        sw_unpriv = _RecordingCredentialSwitcher(euid=1000, egid=100)
        rfd = ensure_subdir_fd(pfd,
                               "ro_dir",
                               0o755,
                               1000,
                               100,
                               ops=ops,
                               switcher=sw_unpriv)
        self.assertEqual(ro.mode, 0o755)
        self.assertEqual(ro.gid,
                         999)  # Unprivileged skips fchown (setgid safe!).
        self.assertFalse(any(e[0] == "fchown" for e in ops.events))
        ops.close(rfd)

        # Pre-existing root dir on read-only mount (mkdir raises EROFS, lstat succeeds).
        def _erofs(_name: str, _mode: int, _dfd: int) -> None:
            raise OSError(errno.EROFS, "Read-only file system")

        ops.hooks["mkdir"] = _erofs
        ro2 = ensure_subdir_fd(pfd,
                               "ro_dir",
                               0o755,
                               1000,
                               100,
                               ops=ops,
                               switcher=sw_unpriv)
        ops.close(ro2)
        with self.assertRaises(OSError):
            ensure_subdir_fd(pfd,
                             "absent_dir",
                             0o755,
                             1000,
                             100,
                             ops=ops,
                             switcher=sw_unpriv)
        ops.hooks.clear()

        # Dotfile symlink raises ELOOP -> SYMLINK_TRAVERSAL_REFUSED.
        ops.add_entry(
            home,
            ".gemini",
            _Node(kind="symlink",
                  uid=1000,
                  gid=100,
                  mode=0o777,
                  ino=502,
                  target="/stow/g"),
        )
        with self.assertRaises(EmuCliError) as ctx:
            ensure_subdir_fd(pfd,
                             ".gemini",
                             0o755,
                             1000,
                             100,
                             ops=ops,
                             switcher=sw)
        self.assertEqual(ctx.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        # macOS parity: ENOTDIR when entry is symlink also maps to SYMLINK_TRAVERSAL_REFUSED.
        def _enotdir_symlink(_n: str, _f: int, _dfd: int | None) -> None:
            raise NotADirectoryError(errno.ENOTDIR, "Not a dir")

        ops.hooks["open_dir"] = _enotdir_symlink
        with self.assertRaises(EmuCliError) as ctx:
            ensure_subdir_fd(pfd,
                             ".gemini",
                             0o755,
                             1000,
                             100,
                             ops=ops,
                             switcher=sw)
        self.assertEqual(ctx.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        ops.hooks.clear()

        # Regular file mapped to SUBDIR_NOT_DIR.
        ops.add_entry(
            home, "reg",
            _Node(kind="file", uid=1000, gid=100, mode=0o644, ino=503))
        with self.assertRaises(EmuCliError) as ctx:
            ensure_subdir_fd(pfd, "reg", 0o755, 1000, 100, ops=ops, switcher=sw)
        self.assertEqual(ctx.exception.error_code, "SUBDIR_NOT_DIR")

        # Untrusted owner dir refused in both ensure_subdir_fd and open_existing_subdir_fd.
        ops.add_entry(
            home, "other",
            _Node(kind="dir", uid=2000, gid=2000, mode=0o755, ino=504))
        with self.assertRaises(EmuCliError) as ctx:
            ensure_subdir_fd(pfd,
                             "other",
                             0o755,
                             1000,
                             100,
                             ops=ops,
                             switcher=sw)
        self.assertEqual(ctx.exception.error_code, "SUBDIR_UNTRUSTED_OWNER")
        with self.assertRaises(EmuCliError) as ctx:
            open_existing_subdir_fd(pfd, "other", 1000, ops=ops)
        self.assertEqual(ctx.exception.error_code, "SUBDIR_UNTRUSTED_OWNER")
        with self.assertRaises(EmuCliError) as ctx:
            open_existing_subdir_fd(pfd, ".gemini", 1000, ops=ops)
        self.assertEqual(ctx.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        # macOS parity: open_existing_subdir_fd maps ENOTDIR on symlink too.
        ops.hooks["open_dir"] = _enotdir_symlink
        with self.assertRaises(EmuCliError) as ctx:
            open_existing_subdir_fd(pfd, ".gemini", 1000, ops=ops)
        self.assertEqual(ctx.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        ops.hooks.clear()
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})

    def test_ensure_subdir_fd_drops_creds_on_root_squash_nfs(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        home = ops.make_dir_path("/home/alice", uid=1000, gid=100, mode=0o755)
        pfd = ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)
        cred_state = make_dropped_euid_state()

        def _root_squash_mkdir(_name: str, _mode: int, _dfd: int) -> None:
            if sw.euid == 0:
                raise PermissionError(errno.EACCES, "root_squash")

        ops.hooks["mkdir"] = _root_squash_mkdir
        cfd = ensure_subdir_fd(
            pfd,
            ".android",
            0o755,
            1000,
            100,
            ops=ops,
            switcher=sw,
            cred_state=cred_state,
            active_count_fn=lambda: 1,
        )
        ops.hooks.clear()
        self.assertEqual(home.children[".android"].uid, 1000)
        self.assertEqual(sw.euid, 0)
        ops.close(cfd)

        # Existing 0o555 user-owned dir drops creds around fchmod too.
        ops.add_entry(
            home,
            "nfs_ro",
            _Node(kind="dir", uid=1000, gid=100, mode=0o555, ino=599),
        )
        fchmod_euids: list[int] = []
        ops.hooks["fchmod"] = lambda _fd, _m: fchmod_euids.append(sw.euid)
        rfd = ensure_subdir_fd(
            pfd,
            "nfs_ro",
            0o755,
            1000,
            100,
            ops=ops,
            switcher=sw,
            cred_state=cred_state,
            active_count_fn=lambda: 1,
        )
        ops.hooks.clear()
        self.assertEqual(fchmod_euids, [1000])
        self.assertEqual(home.children["nfs_ro"].mode, 0o755)
        ops.close(rfd)
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})

    def test_fchmod_with_owner_fallback_x20_einval_and_propagation(
            self) -> None:
        sw = _RecordingCredentialSwitcher(euid=1000, egid=100)
        ops = _InMemoryPosixOps(sw)
        ops.make_dir_path("/home/alice", uid=1000, gid=100, mode=0o700)
        pfd = ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)
        attempts: list[int] = []

        def _x20_fchmod(_fd: int, mode: int) -> None:
            attempts.append(mode)
            if (mode & 0o077) != 0:
                raise OSError(errno.EINVAL, "Invalid argument")

        ops.hooks["fchmod"] = _x20_fchmod
        # 0o644 -> EINVAL -> 0o600; 0o755 -> EINVAL -> 0o700.
        fchmod_with_owner_fallback(ops, pfd, 0o644)
        self.assertEqual(attempts, [0o644, 0o600])
        attempts.clear()
        fchmod_with_owner_fallback(ops, pfd, 0o755)
        self.assertEqual(attempts, [0o755, 0o700])
        attempts.clear()

        # Already owner-only EINVAL re-raises without retry.
        def _always_einval(_fd: int, mode: int) -> None:
            attempts.append(mode)
            raise OSError(errno.EINVAL, "Invalid argument")

        ops.hooks["fchmod"] = _always_einval
        with self.assertRaises(OSError) as ec:
            fchmod_with_owner_fallback(ops, pfd, 0o600)
        self.assertEqual(ec.exception.errno, errno.EINVAL)
        self.assertEqual(attempts, [0o600])
        attempts.clear()

        # Double EINVAL (0o644 then 0o600) propagates EINVAL after retry.
        with self.assertRaises(OSError) as ec:
            fchmod_with_owner_fallback(ops, pfd, 0o644)
        self.assertEqual(ec.exception.errno, errno.EINVAL)
        self.assertEqual(attempts, [0o644, 0o600])
        attempts.clear()

        # Non-EINVAL error re-raises without retry.
        def _eperm(_fd: int, mode: int) -> None:
            attempts.append(mode)
            raise OSError(errno.EPERM, "Operation not permitted")

        ops.hooks["fchmod"] = _eperm
        with self.assertRaises(OSError) as ec:
            fchmod_with_owner_fallback(ops, pfd, 0o644)
        self.assertEqual(ec.exception.errno, errno.EPERM)
        self.assertEqual(attempts, [0o644])

        # Wire-up across all 5 fchmod call sites under x20 EINVAL.
        ops.hooks["fchmod"] = _x20_fchmod
        ctx = PosixFsCtx(
            uid=1000,
            gid=100,
            ops=ops,
            switcher=sw,
            cred_state=make_dropped_euid_state(),
            active_count_fn=lambda: 1,
        )
        # 1) ensure_subdir_fd (unprivileged)
        sub_fd = ensure_subdir_fd(pfd, "sub", 0o755, 1000, 100, ops=ops,
                                  switcher=sw)
        self.assertEqual(ops.fstat(sub_fd).st_mode & 0o777, 0o700)
        # 2) atomic_write_bytes_at
        atomic_write_bytes_at(sub_fd, "file.txt", b"ok", ctx, mode=0o644)
        self.assertEqual(ops.lstat("file.txt", dir_fd=sub_fd).st_mode & 0o777,
                         0o600)
        # 3) chmod_entry_at
        chmod_entry_at(sub_fd, "file.txt", 0o755, ctx, label="file.txt")
        self.assertEqual(ops.lstat("file.txt", dir_fd=sub_fd).st_mode & 0o777,
                         0o700)
        # 4) remove_entry_with_healing (PermissionError triggers 0o555 -> 0o755 -> 0o700)
        sub_node = ops.root.children["home"].children["alice"].children["sub"]
        sub_node.mode = 0o555
        unlink_calls = [0]

        def _unlink_once_eperm(_name: str, _dfd: int) -> None:
            unlink_calls[0] += 1
            if unlink_calls[0] == 1:
                raise PermissionError(errno.EACCES, "read-only dir")

        ops.hooks["unlink"] = _unlink_once_eperm
        remove_entry_with_healing(sub_fd, "file.txt", ctx, is_dir=False)
        ops.hooks.pop("unlink", None)
        self.assertEqual(sub_node.mode, 0o700)
        # 5) rmtree_at (0o555 child dir heals via 0o755 -> 0o700)
        ro_child = _Node(kind="dir", uid=1000, gid=100, mode=0o555, ino=610)
        ops.add_entry(sub_node, "ro_tree", ro_child)
        rmtree_at(sub_fd, "ro_tree", ctx)
        self.assertNotIn("ro_tree", sub_node.children)
        ops.close(sub_fd)

        # Also verify ensure_subdir_fd dropped-creds fchmod path (sudo euid=0).
        sw_priv = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        ops_priv = _InMemoryPosixOps(sw_priv)
        ops_priv.make_dir_path("/home/alice", uid=1000, gid=100, mode=0o700)
        ops_priv.hooks["fchmod"] = _x20_fchmod
        pfd_priv = ops_priv.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)
        sub_priv = ensure_subdir_fd(
            pfd_priv,
            "sudo_sub",
            0o755,
            1000,
            100,
            ops=ops_priv,
            switcher=sw_priv,
            cred_state=make_dropped_euid_state(),
            active_count_fn=lambda: 1,
        )
        self.assertEqual(ops_priv.fstat(sub_priv).st_mode & 0o777, 0o700)
        ops_priv.close(sub_priv)
        ops_priv.close(pfd_priv)
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})
        self.assertEqual(ops_priv.open_fds, {})

    def test_gemini_config_symlink_virtual_uids_and_sudo_rejection(
            self) -> None:
        sw = _RecordingCredentialSwitcher(euid=1000, egid=100, groups=[100])
        ops = _InMemoryPosixOps(sw)
        home_node = ops.make_dir_path("/home/agent", uid=1000, gid=100, mode=0o700)
        gem_node = ops.make_dir_path("/home/agent/.gemini", uid=1000, gid=100,
                                     mode=0o700)
        # Ancestor /google/data/rw/team-agents has non-target uid (like x20).
        ops.make_dir_path("/google/data/rw/team-agents/an", uid=198327,
                          gid=198327, mode=0o2755)
        target_cfg = ops.make_dir_path(
            "/google/data/rw/team-agents/an/agent/otto/.gemini/config",
            uid=1000,
            gid=100,
            mode=0o700,
        )
        cfg_link = ops.add_entry(
            gem_node,
            "config",
            _Node(
                kind="symlink",
                uid=1000,
                gid=100,
                mode=0o777,
                ino=701,
                target="/google/data/rw/team-agents/an/agent/otto/.gemini/config",
            ),
        )
        ident = TargetUserIdentity(1000, 100, "agent", Path("/home/agent"),
                                   False, "linux")
        resolve_id = lambda p: p
        # Non-sudo installer factory allows ('.gemini', 'config') symlink.
        inst_fs = user_home_fs.create_installer_user_home_fs(
            ident, platform_name="linux", ops=ops, switcher=sw)
        self.assertIsInstance(inst_fs, PosixDirFdUserFs)
        self.assertTrue(inst_fs.allow_gemini_config_symlink)
        inst_fs._resolve_strict_fn = resolve_id

        inst_fs.atomic_write_text(
            "/home/agent/.gemini/config/plugins/aemu-harness/plugin.json",
            '{"name":"aemu-harness"}\n',
        )
        self.assertIn("plugins", target_cfg.children)
        self.assertEqual(
            inst_fs.read_bytes(
                "/home/agent/.gemini/config/plugins/aemu-harness/plugin.json"),
            b'{"name":"aemu-harness"}\n',
        )
        self.assertIn("plugins", inst_fs.listdir("/home/agent/.gemini/config"))

        # create=True heals target_cfg missing owner rwx (0o555 -> 0o700 on x20).
        target_cfg.mode = 0o555
        heal_modes: list[tuple[int, int]] = []

        def _x20_heal_fchmod(fd: int, mode: int) -> None:
            heal_modes.append((ops.fstat(fd).st_ino, mode))
            if (mode & 0o077) != 0:
                raise OSError(errno.EINVAL, "Invalid argument")

        ops.hooks["fchmod"] = _x20_heal_fchmod
        try:
            inst_fs.mkdir("/home/agent/.gemini/config/healed_sub")
        finally:
            ops.hooks.pop("fchmod", None)
        self.assertEqual(target_cfg.mode, 0o700)
        self.assertEqual(
            [m for ino, m in heal_modes if ino == target_cfg.ino],
            [0o755, 0o700],
        )

        # Strict default factory (allow_gemini_config_symlink=False) rejects it.
        strict_fs = user_home_fs.create_user_home_fs(
            ident,
            platform_name="linux",
            ops=ops,
            switcher=sw,
            resolve_strict_fn=resolve_id,
        )
        self.assertFalse(strict_fs.allow_gemini_config_symlink)
        with self.assertRaises(EmuCliError) as ec:
            strict_fs.listdir("/home/agent/.gemini/config")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        # Symlinks inside .gemini/config/... are rejected (strict O_NOFOLLOW).
        plugins_node = target_cfg.children["plugins"]
        ops.add_entry(
            plugins_node,
            "evil_link",
            _Node(kind="symlink", uid=1000, gid=100, mode=0o777, ino=702,
                  target="/tmp"),
        )
        with self.assertRaises(EmuCliError) as ec:
            inst_fs.mkdir("/home/agent/.gemini/config/plugins/evil_link/sub")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        # Symlink at another path under home or nested .gemini/config is rejected.
        ops.add_entry(
            gem_node,
            "skills",
            _Node(kind="symlink", uid=1000, gid=100, mode=0o777, ino=703,
                  target="/google/data/rw/team-agents/an/agent/otto/.gemini/config"),
        )
        with self.assertRaises(EmuCliError) as ec:
            inst_fs.mkdir("/home/agent/.gemini/skills/emu_dev_cli")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        other_gem = ops.make_dir_path("/home/agent/other/.gemini", uid=1000,
                                      gid=100, mode=0o700)
        ops.add_entry(
            other_gem,
            "config",
            _Node(kind="symlink", uid=1000, gid=100, mode=0o777, ino=704,
                  target="/google/data/rw/team-agents/an/agent/otto/.gemini/config"),
        )
        with self.assertRaises(EmuCliError) as ec:
            inst_fs.listdir("/home/agent/other/.gemini/config")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        # Protected pstack stays read-only through symlinked .gemini/config.
        with self.assertRaises(EmuCliError) as ec:
            inst_fs.atomic_write_text(
                "/home/agent/.gemini/config/plugins/pstack/x.txt", "no")
        self.assertEqual(ec.exception.error_code, "PROTECTED_PSTACK_READONLY")

        # Untrusted symlink owner rejected.
        cfg_link.uid = 2000
        with self.assertRaises(EmuCliError) as ec:
            inst_fs.listdir("/home/agent/.gemini/config")
        self.assertEqual(ec.exception.error_code, "SUBDIR_UNTRUSTED_OWNER")
        cfg_link.uid = 1000

        # Untrusted target directory owner rejected.
        target_cfg.uid = 2000
        with self.assertRaises(EmuCliError) as ec:
            inst_fs.listdir("/home/agent/.gemini/config")
        self.assertEqual(ec.exception.error_code, "SUBDIR_UNTRUSTED_OWNER")
        target_cfg.uid = 1000

        # Symlink to regular file rejected (NotADirectoryError / SUBDIR_NOT_DIR).
        ops.add_entry(
            home_node,
            "plain.txt",
            _Node(kind="file", uid=1000, gid=100, mode=0o600, ino=705),
        )
        orig_target = cfg_link.target
        cfg_link.target = "/home/agent/plain.txt"
        with self.assertRaises(NotADirectoryError):
            inst_fs.listdir("/home/agent/.gemini/config")
        with self.assertRaises(EmuCliError) as ec:
            inst_fs.mkdir("/home/agent/.gemini/config/sub")
        self.assertEqual(ec.exception.error_code, "SUBDIR_NOT_DIR")
        cfg_link.target = orig_target

        # Sudo / euid == 0 ALWAYS rejects .gemini/config symlink (even if flag set).
        sw_root = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
        sudo_ident = TargetUserIdentity(1000, 100, "agent", Path("/home/agent"),
                                        True, "linux")
        sudo_inst = user_home_fs.create_installer_user_home_fs(
            sudo_ident, platform_name="linux", ops=ops, switcher=sw_root)
        self.assertFalse(sudo_inst.allow_gemini_config_symlink)
        sudo_inst._resolve_strict_fn = resolve_id
        with self.assertRaises(EmuCliError) as ec:
            sudo_inst.listdir("/home/agent/.gemini/config")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        forced_euid0 = PosixDirFdUserFs(
            ident,
            ops=ops,
            switcher=sw_root,
            allow_gemini_config_symlink=True,
            resolve_strict_fn=resolve_id,
        )
        with self.assertRaises(EmuCliError) as ec:
            forced_euid0.listdir("/home/agent/.gemini/config")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        forced_sudo_flag = PosixDirFdUserFs(
            sudo_ident,
            ops=ops,
            switcher=sw,
            allow_gemini_config_symlink=True,
            resolve_strict_fn=resolve_id,
        )
        with self.assertRaises(EmuCliError) as ec:
            forced_sudo_flag.listdir("/home/agent/.gemini/config")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        # Direct open_trusted_dir_symlink guard rejects euid == 0.
        gfd = ops.open_dir("/home/agent/.gemini", O_RDONLY | O_DIRECTORY)
        root_ctx = PosixFsCtx(
            uid=1000,
            gid=100,
            ops=ops,
            switcher=sw_root,
            cred_state=make_dropped_euid_state(),
            active_count_fn=lambda: 1,
        )
        with self.assertRaises(EmuCliError) as ec:
            open_trusted_dir_symlink(gfd, "config", root_ctx,
                                     label="/home/agent/.gemini/config",
                                     create=False)
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        ops.close(gfd)
        self.assertEqual(ops.open_fds, {})


class PosixStageAndTreeTests(unittest.TestCase):
    """Covers `user_home_posix_stage.py` and `user_home_posix_tree.py`."""

    def _make_ctx(
        self,
        *,
        euid: int = 0,
        egid: int = 0,
        target_uid: int = 1000,
        target_gid: int = 100,
    ) -> tuple[_RecordingCredentialSwitcher, _InMemoryPosixOps, PosixFsCtx, int,
               _Node]:
        sw = _RecordingCredentialSwitcher(euid=euid, egid=egid)
        ops = _InMemoryPosixOps(sw)
        parent = ops.make_dir_path("/home/alice",
                                   uid=target_uid,
                                   gid=target_gid,
                                   mode=0o755)
        pfd = ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)
        ctx = PosixFsCtx(
            uid=target_uid,
            gid=target_gid,
            ops=ops,
            switcher=sw,
            cred_state=make_dropped_euid_state(),
            active_count_fn=lambda: 1,
        )
        return sw, ops, ctx, pfd, parent

    def test_atomic_write_privileged_drop_and_failure_cleanup(self) -> None:
        sw, ops, ctx, pfd, parent = self._make_ctx(euid=0, target_uid=1000)
        atomic_write_bytes_at(pfd,
                              "cfg.json",
                              b'{"ok":true}\n',
                              ctx,
                              mode=0o444)
        self.assertEqual(parent.children["cfg.json"].data, b'{"ok":true}\n')
        self.assertEqual(parent.children["cfg.json"].uid, 1000)
        self.assertEqual(parent.children["cfg.json"].mode, 0o644)  # | 0o600
        self.assertEqual(sw.euid, 0)
        self.assertEqual(sw.egid, 0)
        self.assertFalse(any(e[0] == "fchown" for e in ops.events))
        self.assertIn(("replace", ("cfg.json", 1000)), [
            (e[0], (e[1][1], e[1][2])) for e in ops.events if e[0] == "replace"
        ])

        def _enospc(_fd: int, _data: bytes) -> None:
            raise OSError(errno.ENOSPC, "No space left")

        ops.hooks["write_all"] = _enospc
        with self.assertRaises(OSError):
            atomic_write_bytes_at(pfd, "cfg.json", b"new", ctx)
        ops.hooks.clear()
        self.assertEqual(list(parent.children.keys()), ["cfg.json"])
        self.assertEqual(parent.children["cfg.json"].data, b'{"ok":true}\n')

        def _bump_nlink(fd: int) -> None:
            node = ops._node_for_fd(fd)
            if node.kind == "file":
                node.nlink = 2

        ops.hooks["fstat"] = _bump_nlink
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(pfd, "hl.txt", b"x", ctx)
        self.assertEqual(ec.exception.error_code, "STAGING_HARDLINK_DETECTED")
        ops.hooks.clear()
        self.assertEqual(list(parent.children.keys()), ["cfg.json"])
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})

    def test_atomic_write_post_drop_replace_and_userns_fallback(self) -> None:
        sw, ops, ctx, pfd, parent = self._make_ctx(euid=0, target_uid=1000)
        atomic_write_bytes_at(pfd, "cfg.json", b"init", ctx)

        def _perm_when_dropped(_s: str, _d: str, _sfd: int, _dfd: int) -> None:
            if sw.euid != 0:
                raise PermissionError(errno.EACCES, "sticky root owner")

        ops.hooks["replace"] = _perm_when_dropped
        atomic_write_bytes_at(pfd, "cfg.json", b"updated", ctx)
        self.assertEqual(parent.children["cfg.json"].data, b"updated")
        ops.hooks.clear()

        def _tamper_on_drop(s: str, _d: str, _sfd: int, _dfd: int) -> None:
            if sw.euid != 0:
                parent.children[s].nlink = 2
                raise PermissionError(errno.EACCES, "deny")

        ops.hooks["replace"] = _tamper_on_drop
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(pfd, "cfg.json", b"bad", ctx)
        self.assertEqual(ec.exception.error_code, "STAGING_VERIFICATION_FAILED")
        ops.hooks.clear()
        self.assertEqual(parent.children["cfg.json"].data, b"updated")

        sw.fail_seteuid = lambda uid: PermissionError(errno.EPERM, "userns"
                                                     ) if uid == 1000 else None
        atomic_write_bytes_at(pfd, "userns.txt", b"ns", ctx)
        self.assertEqual(parent.children["userns.txt"].uid, 1000)

        def _einval_fchown(_fd: int, _u: int, _g: int) -> None:
            raise OSError(errno.EINVAL, "unmapped")

        ops.hooks["fchown"] = _einval_fchown
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(pfd, "baduid.txt", b"x", ctx)
        self.assertEqual(ec.exception.error_code, "UNMAPPED_USER_NAMESPACE_UID")
        self.assertTrue(ec.exception.remediation)
        ops.hooks.clear()
        sw.fail_seteuid = None

        def _open_eacces(_n: str, _fl: int, _m: int, _dfd: int) -> None:
            raise PermissionError(errno.EACCES, "dir eacces")

        ops.hooks["open_file"] = _open_eacces
        with self.assertRaises(PermissionError):
            atomic_write_bytes_at(pfd, "eacces.txt", b"x", ctx)
        ops.hooks.clear()
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})

    def test_atomic_write_root_container_and_staging_file(self) -> None:
        _sw, ops, ctx, pfd, parent = self._make_ctx(euid=0, target_uid=1000)
        ops.add_entry(parent, "adir",
                      _Node(kind="dir", uid=1000, gid=100, mode=0o755, ino=700))
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(pfd, "adir", b"x", ctx)
        self.assertEqual(ec.exception.error_code, "TARGET_IS_DIRECTORY")
        ops.add_entry(
            parent, "foreign",
            _Node(kind="file", uid=9999, gid=9999, mode=0o644, ino=701))
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(pfd, "foreign", b"x", ctx)
        self.assertEqual(ec.exception.error_code, "TARGET_UNTRUSTED_OWNER")

        parent.uid = 0
        parent.mode = 0o755
        atomic_write_bytes_at(pfd, "rootdir.txt", b"ok", ctx)
        self.assertEqual(parent.children["rootdir.txt"].uid, 1000)
        parent.mode = 0o775
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(pfd, "badroot.txt", b"x", ctx)
        self.assertEqual(ec.exception.error_code, "PARENT_DIR_WRITABLE")
        parent.uid = 2000
        parent.mode = 0o755
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(pfd, "badowner.txt", b"x", ctx)
        self.assertEqual(ec.exception.error_code, "PARENT_UNTRUSTED_OWNER")

        ops.add_entry(
            parent, "regp",
            _Node(kind="file", uid=1000, gid=100, mode=0o644, ino=702))
        parent.uid = 1000
        ffd = ops.open_file("regp", O_RDONLY, 0, pfd)
        with self.assertRaises(EmuCliError) as ec:
            atomic_write_bytes_at(ffd, "child", b"x", ctx)
        self.assertEqual(ec.exception.error_code, "PARENT_NOT_DIRECTORY")
        ops.close(ffd)

        with StagingFile(pfd, "sf.txt", ctx, mode=0o600) as sf:
            self.assertEqual(sf.write_text("hi"), 2)
            sf.commit()
            sf.commit()
            with self.assertRaises(EmuCliError):
                sf.write(b"more")
        self.assertEqual(parent.children["sf.txt"].data, b"hi")

        with StagingFile(pfd, "auto.txt", ctx) as sf:
            sf.write(b"ok")
        self.assertEqual(parent.children["auto.txt"].data, b"ok")

        with self.assertRaises(RuntimeError):
            with StagingFile(pfd, "aborted.txt", ctx) as sf:
                sf.write(b"never")
                raise RuntimeError("boom")
        self.assertNotIn("aborted.txt", parent.children)

        sf_manual = StagingFile(pfd, "m.txt", ctx)
        sf_manual.abort()
        with self.assertRaises(EmuCliError) as ec:
            sf_manual.commit()
        self.assertEqual(ec.exception.error_code, "STAGING_ABORTED")

        cleanup_tmp_entry(pfd, "does-not-exist", ctx, drop_creds=True)
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})

    def test_symlink_at_privileged_userns_hardlink_swap_and_root_container(
            self) -> None:
        sw, ops, ctx, pfd, parent = self._make_ctx(euid=0, target_uid=1000)

        # Invalid targets rejected.
        for bad in ("", "bad\x00link"):
            with self.assertRaises(EmuCliError) as ec:
                symlink_at(pfd, "l", bad, ctx)
            self.assertEqual(ec.exception.error_code, "INVALID_SYMLINK_TARGET")

        # Dropped symlink create + replace inside same critical section.
        symlink_at(pfd, "py", "/opt/python3", ctx)
        self.assertEqual(parent.children["py"].kind, "symlink")
        self.assertEqual(parent.children["py"].uid, 1000)
        self.assertEqual(parent.children["py"].target, "/opt/python3")

        # Post-drop PermissionError replace fallback.
        def _perm(_s: str, _d: str, _sf: int, _df: int) -> None:
            if sw.euid != 0:
                raise PermissionError(errno.EACCES, "deny")

        ops.hooks["replace"] = _perm
        symlink_at(pfd, "py", "/opt/python3_v2", ctx)
        self.assertEqual(parent.children["py"].target, "/opt/python3_v2")
        ops.hooks.clear()

        # Tampered symlink caught before post-drop root replace.
        def _tamper(s: str, _d: str, _sf: int, _df: int) -> None:
            if sw.euid != 0:
                parent.children[s].kind = "file"
                raise PermissionError(errno.EACCES, "deny")

        ops.hooks["replace"] = _tamper
        with self.assertRaises(EmuCliError) as ec:
            symlink_at(pfd, "py", "/opt/evil", ctx)
        self.assertEqual(ec.exception.error_code, "SYMLINK_VERIFICATION_FAILED")
        ops.hooks.clear()
        self.assertEqual(parent.children["py"].target, "/opt/python3_v2")

        # User-namespace EPERM fallback with lchown + swap detection.
        sw.fail_seteuid = lambda uid: PermissionError(errno.EPERM, "userns"
                                                     ) if uid == 1000 else None
        symlink_at(pfd, "py_ns", "/opt/py_ns", ctx)
        self.assertEqual(parent.children["py_ns"].uid, 1000)

        def _swap_to_hardlink(name: str, _dfd: int | None) -> None:
            if name.endswith(".lnk") and name in parent.children:
                parent.children[name].nlink = 2

        ops.hooks["lstat"] = _swap_to_hardlink
        with self.assertRaises(EmuCliError) as ec:
            symlink_at(pfd, "swap", "/opt/swap", ctx)
        self.assertEqual(ec.exception.error_code, "SYMLINK_SWAP_DETECTED")
        ops.hooks.clear()

        def _lchown_eperm(_n: str, _u: int, _g: int, _dfd: int) -> None:
            raise OSError(errno.EPERM, "unmapped")

        ops.hooks["lchown"] = _lchown_eperm
        with self.assertRaises(EmuCliError) as ec:
            symlink_at(pfd, "unmapped", "/opt/x", ctx)
        self.assertEqual(ec.exception.error_code, "UNMAPPED_USER_NAMESPACE_UID")
        self.assertTrue(ec.exception.remediation)
        ops.hooks.clear()
        sw.fail_seteuid = None

        # Root container safe vs writable vs foreign parent.
        parent.uid = 0
        parent.mode = 0o755
        symlink_at(pfd, "root_lnk", "/opt/r", ctx)
        self.assertEqual(parent.children["root_lnk"].uid, 1000)
        parent.mode = 0o777
        with self.assertRaises(EmuCliError) as ec:
            symlink_at(pfd, "w_lnk", "/opt/r", ctx)
        self.assertEqual(ec.exception.error_code, "PARENT_DIR_WRITABLE")
        parent.uid = 2000
        with self.assertRaises(EmuCliError) as ec:
            symlink_at(pfd, "o_lnk", "/opt/r", ctx)
        self.assertEqual(ec.exception.error_code, "PARENT_UNTRUSTED_OWNER")

        # Unprivileged fast path.
        sw2, ops2, ctx2, pfd2, parent2 = self._make_ctx(euid=1000,
                                                        target_uid=1000)
        del sw2
        symlink_at(pfd2, "u", "/bin/x", ctx2)
        self.assertEqual(parent2.children["u"].target, "/bin/x")
        ops.close(pfd)
        ops2.close(pfd2)

    def test_rmtree_at_and_chmod_entry_at_privileged(self) -> None:
        sw, ops, ctx, pfd, parent = self._make_ctx(euid=0, target_uid=1000)
        # Missing is no-op.
        rmtree_at(pfd, "nope", ctx)

        # Nested dir with root-owned subdir (mode 0o555), file, and symlink.
        sub = _Node(kind="dir", uid=0, gid=0, mode=0o555, ino=800)
        inner_f = _Node(kind="file", uid=1000, gid=100, mode=0o444, ino=801)
        inner_l = _Node(kind="symlink",
                        uid=1000,
                        gid=100,
                        mode=0o777,
                        ino=802,
                        target="/etc")
        sub.children["f"] = inner_f
        sub.children["l"] = inner_l
        parent.children["tree"] = sub

        # Simulate EACCES once on unlink to verify 0o700 self-healing retry.
        hit = {"once": False}

        def _heal_unlink(_n: str, _dfd: int) -> None:
            if not hit["once"]:
                hit["once"] = True
                raise PermissionError(errno.EACCES, "ro dir")

        ops.hooks["unlink"] = _heal_unlink
        rmtree_at(pfd, "tree", ctx)
        ops.hooks.clear()
        self.assertNotIn("tree", parent.children)
        self.assertTrue(any(e[0] == "fchown" for e in ops.events))

        # Foreign owner refused.
        parent.children["foreign"] = _Node(kind="file",
                                           uid=2000,
                                           gid=0,
                                           mode=0o644,
                                           ino=803)
        with self.assertRaises(EmuCliError) as ec:
            rmtree_at(pfd, "foreign", ctx)
        self.assertEqual(ec.exception.error_code, "RMTREE_UNTRUSTED_OWNER")

        # Symlink root unlinked directly.
        parent.children["sl"] = _Node(kind="symlink",
                                      uid=1000,
                                      gid=100,
                                      mode=0o777,
                                      ino=804,
                                      target="/target")
        rmtree_at(pfd, "sl", ctx)
        self.assertNotIn("sl", parent.children)

        # chmod_entry_at on file, dir, symlink (rejected), foreign owner (rejected), userns fallback.
        parent.children["f_ok"] = _Node(kind="file",
                                        uid=1000,
                                        gid=100,
                                        mode=0o600,
                                        ino=805)
        chmod_entry_at(pfd, "f_ok", 0o755, ctx, label="/home/alice/f_ok")
        self.assertEqual(parent.children["f_ok"].mode, 0o755)

        parent.children["d_ok"] = _Node(kind="dir",
                                        uid=1000,
                                        gid=100,
                                        mode=0o500,
                                        ino=806)
        sw.fail_seteuid = lambda uid: PermissionError(errno.EPERM, "ns"
                                                     ) if uid == 1000 else None
        chmod_entry_at(pfd, "d_ok", 0o555, ctx, label="/home/alice/d_ok")
        self.assertEqual(parent.children["d_ok"].mode, 0o755)
        sw.fail_seteuid = None

        parent.children["lnk"] = _Node(kind="symlink",
                                       uid=1000,
                                       gid=100,
                                       mode=0o777,
                                       ino=807,
                                       target="/x")
        with self.assertRaises(EmuCliError) as ec:
            chmod_entry_at(pfd, "lnk", 0o644, ctx, label="/home/alice/lnk")
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")

        with self.assertRaises(EmuCliError) as ec:
            chmod_entry_at(pfd,
                           "foreign",
                           0o644,
                           ctx,
                           label="/home/alice/foreign")
        self.assertEqual(ec.exception.error_code, "TARGET_UNTRUSTED_OWNER")

        # Foreign parent in remove_entry_with_healing.
        parent.uid = 2000
        with self.assertRaises(EmuCliError) as ec:
            remove_entry_with_healing(pfd, "f_ok", ctx, is_dir=False)
        self.assertEqual(ec.exception.error_code, "PARENT_UNTRUSTED_OWNER")
        parent.uid = 0
        parent.mode = 0o755
        remove_entry_with_healing(pfd, "f_ok", ctx, is_dir=False)
        self.assertNotIn("f_ok", parent.children)

        # rmtree_at drops credentials when healing 0o555 user-owned dir.
        ro_user = _Node(kind="dir", uid=1000, gid=100, mode=0o555, ino=888)
        parent.uid = 1000
        parent.children["ro_user"] = ro_user
        fchmod_euids: list[int] = []
        ops.hooks["fchmod"] = lambda _fd, _m: fchmod_euids.append(sw.euid)
        rmtree_at(pfd, "ro_user", ctx)
        ops.hooks.clear()
        self.assertEqual(fchmod_euids, [1000])
        self.assertNotIn("ro_user", parent.children)
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})


class RealPosixAndWindowsIntegrationTests(unittest.TestCase):
    """Real `dir_fd` syscall tests using `TemporaryDirectory` (no blanket mocks)."""

    def test_posix_dir_fd_containment_write_and_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home_user"
            home.mkdir(mode=0o755)
            ident = TargetUserIdentity(
                uid=os.geteuid(),
                gid=os.getegid(),
                username="tester",
                home_dir=home,
                is_sudo_escalated=False,
                platform_name="linux",
            )
            strict_fs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=False)
            if "/tmp" in str(home) or any(
                    bool(os.lstat(a).st_mode & stat.S_ISVTX)
                    for a in [home.parent, *home.parent.parents]
                    if a != Path("/")):
                try:
                    st_parent = os.lstat(home.parent.parent)
                except OSError:
                    st_parent = None
                if st_parent is not None and (st_parent.st_mode & 0o022):
                    with self.assertRaises(EmuCliError):
                        strict_fs.open_verified_home_root()

            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)
            self.assertEqual(ufs.home_dir, home)
            self.assertTrue(ufs.contains_path(home / "a" / "b"))
            self.assertFalse(ufs.contains_path(Path(tmp) / "outside"))
            self.assertFalse(ufs.contains_path(home / ".." / "escape"))
            with self.assertRaises(EmuCliError) as ec:
                ufs.relative_parts(Path(tmp) / "outside")
            self.assertEqual(ec.exception.error_code, "PATH_OUTSIDE_HOME")

            ufs.mkdir(home / ".android" / "bin", mode=0o755)
            ufs.atomic_write_text(home / ".android" / "uni.txt", "测试_🚀_é\n")
            self.assertEqual(
                ufs.read_bytes(home / ".android" / "uni.txt").decode("utf-8"),
                "测试_🚀_é\n",
            )
            ufs.atomic_write_bytes(home / ".android" / "empty.bin", b"")
            self.assertEqual(ufs.read_bytes(home / ".android" / "empty.bin"),
                             b"")

            self.assertTrue(stat.S_ISDIR(ufs.lstat(home).st_mode))
            self.assertIn("uni.txt", ufs.listdir(home / ".android"))
            with self.assertRaises(OSError):
                ufs.readlink(home)
            with self.assertRaises(IsADirectoryError):
                ufs.read_bytes(home)
            with self.assertRaises(IsADirectoryError):
                ufs.read_bytes(home / ".android")

            pfd, leaf = ufs.open_parent_fd(home / ".android" / "staged.txt",
                                           create=True)
            try:
                with ufs.stage_file_at(pfd, leaf, mode=0o600) as sf:
                    sf.write_text("hello")
                ufs.symlink_at(pfd, "broken_lnk", "/nonexistent/srcfs/pstack")
            finally:
                os.close(pfd)
            self.assertEqual(
                ufs.readlink(home / ".android" / "broken_lnk"),
                "/nonexistent/srcfs/pstack",
            )
            probed = ufs.probe_dir_entry_nofollow(home / ".android",
                                                  "broken_lnk")
            self.assertIsNotNone(probed)
            self.assertTrue(stat.S_ISLNK(probed.st_mode))
            self.assertIsNone(ufs.probe_dir_entry_nofollow(
                home / "no_dir", "x"))
            self.assertIsNone(
                ufs.probe_dir_entry_nofollow(home / ".android", "missing"))
            with self.assertRaises(EmuCliError) as ec:
                ufs.probe_dir_entry_nofollow(home / ".android" / "broken_lnk",
                                             "child")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            with self.assertRaises(EmuCliError):
                ufs.read_bytes(home / ".android" / "broken_lnk")

            with self.assertRaises(EmuCliError) as ec:
                ufs.open_parent_fd(home)
            self.assertEqual(ec.exception.error_code, "HOME_ROOT_AS_LEAF")

    def test_posix_dir_fd_symlinks_copy_chmod_and_pstack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home_user"
            home.mkdir(mode=0o755)
            ident = TargetUserIdentity(
                uid=os.geteuid(),
                gid=os.getegid(),
                username="tester",
                home_dir=home,
                is_sudo_escalated=False,
                platform_name="linux",
            )
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)

            ufs.create_symlink(home / "link", "v1")
            ufs.create_symlink(home / "link", "v2")
            self.assertEqual(ufs.readlink(home / "link"), "v2")
            ext_src = Path(tmp) / "ext.txt"
            ext_src.write_bytes(b"ext-payload")
            ext_src.chmod(0o444)
            ufs.copy_file(ext_src, home / "copied.txt")
            self.assertEqual(ufs.read_bytes(home / "copied.txt"),
                             b"ext-payload")
            ufs.copy_file(home / "copied.txt", home / "copied2.txt", mode=0o755)
            ufs.chmod(home / "copied.txt", 0o750)
            self.assertEqual(
                stat.S_IMODE(ufs.lstat(home / "copied.txt").st_mode), 0o750)
            with self.assertRaises(NotADirectoryError):
                ufs.rmdir(home / "copied.txt")
            ufs.unlink(home / "copied2.txt")
            ufs.mkdir(home / "empty_sub")
            ufs.rmdir(home / "empty_sub")
            self.assertNotIn("empty_sub", ufs.listdir(home))

            # copy_file refuses symlinks inside home_dir instead of dereferencing.
            ufs.create_symlink(home / "inside_lnk", str(ext_src))
            with self.assertRaises(EmuCliError) as ec:
                ufs.copy_file(home / "inside_lnk", home / "leak.txt")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")

            # copy_file drops credentials when reading outside-home src under sudo.
            sw = _RecordingCredentialSwitcher(euid=0, egid=0)
            sudo_ident = TargetUserIdentity(
                uid=1000,
                gid=100,
                username="tester",
                home_dir=Path("/home/alice"),
                is_sudo_escalated=True,
                platform_name="linux",
            )
            ops = _InMemoryPosixOps(sw)
            ops.make_dir_path("/home", uid=0, mode=0o755)
            alice_node = ops.make_dir_path("/home/alice",
                                           uid=1000,
                                           gid=100,
                                           mode=0o755)
            sudo_ufs = PosixDirFdUserFs(
                sudo_ident,
                ops=ops,
                switcher=sw,
                active_count_fn=lambda: 1,
                resolve_strict_fn=lambda p: p,
            )
            read_euids: list[int] = []
            orig_read_bytes = Path.read_bytes

            def _record_read(p: Path) -> bytes:
                if p == ext_src:
                    read_euids.append(sw.euid)
                return orig_read_bytes(p)

            with patch.object(Path, "read_bytes", _record_read):
                sudo_ufs.copy_file(ext_src, Path("/home/alice/out.txt"))
            self.assertEqual(read_euids, [1000])
            self.assertEqual(alice_node.children["out.txt"].data,
                             b"ext-payload")

            # copytree (symlinks=True and symlinks=False) + mode normalization.
            src_tree = Path(tmp) / "src_tree"
            (src_tree / "sub").mkdir(parents=True)
            ro_file = src_tree / "sub" / "ro.txt"
            ro_file.write_text("data", encoding="utf-8")
            ro_file.chmod(0o444)
            tgt_dir = Path(tmp) / "target_dir"
            tgt_dir.mkdir()
            (tgt_dir / "t.txt").write_text("tgt", encoding="utf-8")
            os.symlink(str(ro_file), src_tree / "flnk")
            os.symlink(str(tgt_dir), src_tree / "dlnk")
            ufs.copytree(src_tree, home / "tree_links", symlinks=True)
            self.assertTrue(
                stat.S_ISLNK(ufs.lstat(home / "tree_links" / "flnk").st_mode))
            self.assertEqual(
                stat.S_IMODE(
                    ufs.lstat(home / "tree_links" / "sub" / "ro.txt").st_mode) &
                0o600,
                0o600,
            )
            with self.assertRaises(FileExistsError):
                ufs.copytree(src_tree, home / "tree_links", dirs_exist_ok=False)
            ufs.copytree(src_tree, home / "tree_deref", symlinks=False)
            self.assertTrue(
                stat.S_ISREG(ufs.lstat(home / "tree_deref" / "flnk").st_mode))
            self.assertTrue(
                stat.S_ISDIR(ufs.lstat(home / "tree_deref" / "dlnk").st_mode))

            ufs.create_symlink(home / "tree_ptr", str(tgt_dir))
            ufs.rmtree(home / "tree_ptr")
            self.assertTrue((tgt_dir / "t.txt").is_file())
            ufs.rmtree(home / "nonexistent" / "x")
            ufs.rmtree(home / "tree_links")
            self.assertFalse((home / "tree_links").exists())

            rfd = ufs.open_verified_home_root()
            try:
                sfd = ufs.ensure_subdir_fd(rfd, "via_fd", 0o755)
                os.close(sfd)
                ufs.copytree_at(tgt_dir, rfd, "copied_at")
                ufs.rmtree_at(rfd, "copied_at")
            finally:
                os.close(rfd)

            pstack = home / ".gemini" / "config" / "plugins" / "pstack"
            pstack.mkdir(parents=True)
            (pstack / "plugin.json").write_text('{"name":"pstack"}\n',
                                                encoding="utf-8")
            with self.assertRaises(EmuCliError) as ec:
                ufs.mkdir(pstack / "sub")
            self.assertEqual(ec.exception.error_code,
                             "PROTECTED_PSTACK_READONLY")
            self.assertIn("pstack", ec.exception.remediation or "")
            with self.assertRaises(EmuCliError) as ec:
                ufs.atomic_write_text(pstack / "x.txt", "no")
            self.assertEqual(ec.exception.error_code,
                             "PROTECTED_PSTACK_READONLY")
            with self.assertRaises(EmuCliError):
                ufs.rmtree(pstack)
            ro_file.chmod(0o644)
            ext_src.chmod(0o644)

    @unittest.skipUnless(os.name == "posix", "requires POSIX symlinks/fchmod")
    def test_posix_real_gemini_config_symlink_and_owner_only_fchmod(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home_agent"
            x20_cfg = base / "x20_store_测试_🚀_é" / "otto" / ".gemini" / "config"
            x20_cfg.mkdir(parents=True, mode=0o700)
            (home / ".gemini").mkdir(parents=True, mode=0o700)
            os.symlink(str(x20_cfg), str(home / ".gemini" / "config"))

            ident = TargetUserIdentity(
                uid=os.geteuid(),
                gid=os.getegid(),
                username="agent",
                home_dir=home,
                is_sudo_escalated=False,
                platform_name="linux",
            )
            ufs = user_home_fs.create_installer_user_home_fs(ident)
            self.assertIsInstance(ufs, PosixDirFdUserFs)
            self.assertTrue(ufs.allow_gemini_config_symlink)

            real_fchmod = os.fchmod

            def _x20_fchmod(fd: int, mode: int) -> None:
                if (mode & 0o077) != 0:
                    raise OSError(errno.EINVAL, "Invalid argument")
                real_fchmod(fd, mode)

            with patch("os.fchmod", side_effect=_x20_fchmod):
                skill_path = (home / ".gemini" / "config" / "skills" /
                              "emu_dev_cli" / "SKILL.md")
                ufs.atomic_write_text(skill_path, "# skill\n", mode=0o644)
                script_path = (home / ".gemini" / "config" / "plugins" /
                               "aemu-harness" / "server.py")
                ufs.atomic_write_text(script_path, "#!/usr/bin/env python3\n",
                                      mode=0o644)
                ufs.chmod(script_path, 0o755)

            self.assertEqual(
                (x20_cfg / "skills" / "emu_dev_cli" / "SKILL.md").read_text(
                    encoding="utf-8"),
                "# skill\n",
            )
            self.assertEqual(
                stat.S_IMODE(os.lstat(x20_cfg / "skills" / "emu_dev_cli" /
                                      "SKILL.md").st_mode),
                0o600,
            )
            self.assertEqual(
                stat.S_IMODE(os.lstat(x20_cfg / "plugins" / "aemu-harness" /
                                      "server.py").st_mode),
                0o700,
            )
            # Symlink inside .gemini/config/... is still rejected.
            os.symlink(str(base), str(x20_cfg / "plugins" / "escape"))
            with self.assertRaises(EmuCliError) as ec:
                ufs.mkdir(home / ".gemini" / "config" / "plugins" / "escape" /
                          "sub")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            # Removing plugin tree removes contents while preserving .gemini/config symlink.
            with patch("os.fchmod", side_effect=_x20_fchmod):
                ufs.rmtree(home / ".gemini" / "config" / "plugins" /
                           "aemu-harness")
            self.assertFalse((x20_cfg / "plugins" / "aemu-harness").exists())
            self.assertTrue((home / ".gemini" / "config").is_symlink())

    def test_plugin_bundle_fs_adapter_protects_pstack_and_delegates(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "src.txt").write_text("hello", encoding="utf-8")
            ident = TargetUserIdentity(
                uid=os.geteuid(),
                gid=os.getegid(),
                username="tester",
                home_dir=home,
                platform_name="linux",
            )
            ufs = user_home_fs.create_user_home_fs(ident,
                                                   allow_sticky_tmp_parent=True)
            adapter = ufs.to_plugin_bundle_fs(
                bundle_fs_cls=plugin_bundle.PluginBundleFs,
                fallback_fs=plugin_bundle.DEFAULT_FS,
            )
            self.assertIsInstance(adapter, plugin_bundle.PluginBundleFs)

            # Default adapter works inside & outside home.
            pstack = home / ".gemini" / "config" / "plugins" / "pstack"
            pstack.mkdir(parents=True)
            (pstack / "keep.txt").write_text("keep", encoding="utf-8")
            self.assertTrue(is_protected_pstack_path(home, pstack))
            self.assertFalse(is_protected_pstack_path(home, Path("rel/pstack")))
            self.assertTrue(
                is_protected_pstack_path(
                    home, home / ".gemini" / "config" / "plugins" /
                    "aemu-harness" / ".." / "pstack"))
            self.assertFalse(is_protected_pstack_path(home, outside / "x"))

            # Read-only probes inside pstack succeed.
            self.assertEqual(adapter.read_bytes(pstack / "keep.txt"), b"keep")
            self.assertIn("keep.txt", adapter.listdir(pstack))
            self.assertTrue(stat.S_ISDIR(adapter.lstat(pstack).st_mode))

            # Every mutation inside pstack raises PROTECTED_PSTACK_READONLY.
            for fn in (
                    lambda: adapter.write_text(pstack / "bad.txt", "x"),
                    lambda: adapter.copy2(outside / "src.txt", pstack /
                                          "bad.txt"),
                    lambda: adapter.mkdir(pstack / "sub"),
                    lambda: adapter.chmod(pstack / "keep.txt", 0o755),
                    lambda: adapter.unlink(pstack / "keep.txt"),
                    lambda: adapter.rmdir(pstack),
                    lambda: adapter.rmtree(pstack),
            ):
                with self.assertRaises(EmuCliError) as ec:
                    fn()
                self.assertEqual(ec.exception.error_code,
                                 "PROTECTED_PSTACK_READONLY")
            self.assertEqual((pstack / "keep.txt").read_text(encoding="utf-8"),
                             "keep")

            # Normal plugin writes inside home succeed.
            dest = home / ".gemini" / "config" / "plugins" / "aemu-harness"
            adapter.mkdir(dest)
            adapter.write_text(dest / "a.txt", "ok\n")
            adapter.copy2(outside / "src.txt", dest / "b.txt")
            adapter.chmod(dest / "b.txt", 0o755)
            adapter.unlink(dest / "a.txt")
            adapter.mkdir(dest / "empty")
            adapter.rmdir(dest / "empty")
            adapter.rmtree(dest)
            self.assertFalse(dest.exists())

            # Outside-home operations fallback vs refusal when allow_outside_home_writes=False.
            duck = build_plugin_bundle_fs_adapter(
                ufs, allow_outside_home_writes=False)
            self.assertIsInstance(duck, DuckPluginBundleFs)
            self.assertEqual(duck.read_bytes(outside / "src.txt"), b"hello")
            self.assertIn("src.txt", duck.listdir(outside))
            for fn in (
                    lambda: duck.write_text(outside / "w.txt", "no"),
                    lambda: duck.copy2(outside / "src.txt", outside / "c.txt"),
                    lambda: duck.mkdir(outside / "d"),
                    lambda: duck.chmod(outside / "src.txt", 0o644),
                    lambda: duck.unlink(outside / "src.txt"),
                    lambda: duck.rmdir(outside),
                    lambda: duck.rmtree(outside),
            ):
                with self.assertRaises(EmuCliError) as ec:
                    fn()
                self.assertEqual(ec.exception.error_code,
                                 "OUTSIDE_HOME_WRITE_REFUSED")

            # Fallback defaults (fallback_fs=None, allow_outside_home_writes=True).
            with patch("install.user_home_bundle_adapter.shutil.copy2",
                       side_effect=AssertionError("must not call copy2")):
                open_duck = build_plugin_bundle_fs_adapter(ufs)
                open_duck.mkdir(outside / "sub")
                open_duck.write_text(outside / "sub" / "f.txt", "hi\n")
                open_duck.copy2(outside / "src.txt", outside / "sub" / "g.txt")
            self.assertEqual((outside / "sub" / "g.txt").read_bytes(), b"hello")
            open_duck.chmod(outside / "sub" / "g.txt", 0o644)
            os.symlink("f.txt", outside / "sub" / "lnk")
            self.assertEqual(open_duck.readlink(outside / "sub" / "lnk"),
                             "f.txt")
            self.assertTrue(open_duck.resolve(outside / "sub").is_dir())
            open_duck.unlink(outside / "sub" / "lnk")
            open_duck.unlink(outside / "sub" / "f.txt")
            open_duck.unlink(outside / "sub" / "g.txt")
            open_duck.rmdir(outside / "sub")
            (outside / "rm").mkdir()
            open_duck.rmtree(outside / "rm")

            # Factory `create_installer_user_home_fs` and `default_plugin_bundle_fs`.
            wfs = user_home_fs.create_user_home_fs(ident, platform_name="win32")
            self.assertIsInstance(wfs, WindowsStandardUserFs)
            wfs2 = user_home_fs.create_installer_user_home_fs(
                ident, platform_name="win32")
            self.assertIsInstance(wfs2, WindowsStandardUserFs)
            p_priv = user_home_fs.create_installer_user_home_fs(
                ident,
                platform_name="linux",
                switcher=_RecordingCredentialSwitcher(euid=0, egid=0),
            )
            self.assertFalse(p_priv.allow_sticky_tmp_parent)
            self.assertFalse(p_priv.allow_gemini_config_symlink)
            self.assertIsInstance(
                user_home_fs.default_plugin_bundle_fs(plugin_bundle),
                plugin_bundle.PluginBundleFs,
            )

    def test_windows_standard_user_fs_full_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "winhome"
            home.mkdir()
            ident = TargetUserIdentity(0, 0, "winuser", home, False, "win32")
            wfs = WindowsStandardUserFs(ident)
            self.assertEqual(wfs.home_dir, home)
            self.assertTrue(wfs.contains_path(home / "x"))
            self.assertFalse(wfs.contains_path(Path(tmp) / "elsewhere"))
            self.assertFalse(wfs.contains_path(home / ".." / "escape"))
            with self.assertRaises(EmuCliError) as ec:
                wfs.relative_parts(Path(tmp) / "elsewhere")
            self.assertEqual(ec.exception.error_code, "PATH_OUTSIDE_HOME")
            with self.assertRaises(EmuCliError) as ec:
                wfs.unlink(home)
            self.assertEqual(ec.exception.error_code, "HOME_ROOT_AS_LEAF")

            wfs.mkdir(home / "sub" / "nested")
            wfs.atomic_write_text(home / "sub" / "f.txt", "hello")
            self.assertEqual(wfs.read_bytes(home / "sub" / "f.txt"), b"hello")
            self.assertIn("f.txt", wfs.listdir(home / "sub"))
            with self.assertRaises(EmuCliError) as ec:
                wfs.atomic_write_bytes(home / "sub" / "nested", b"no")
            self.assertEqual(ec.exception.error_code, "TARGET_IS_DIRECTORY")

            wfs.create_symlink(home / "sub" / "lnk", "f.txt")
            self.assertEqual(wfs.readlink(home / "sub" / "lnk"), "f.txt")
            self.assertTrue(
                stat.S_ISLNK(wfs.lstat(home / "sub" / "lnk").st_mode))
            self.assertIsNotNone(
                wfs.probe_dir_entry_nofollow(home / "sub", "lnk"))
            self.assertIsNone(
                wfs.probe_dir_entry_nofollow(home / "sub", "missing"))
            with self.assertRaises(EmuCliError):
                wfs.create_symlink(home / "sub" / "bad", "")

            src_dir = Path(tmp) / "src"
            src_dir.mkdir()
            (src_dir / "a.txt").write_bytes(b"abc")
            wfs.copy_file(src_dir / "a.txt", home / "a.txt")
            wfs.chmod(home / "a.txt", 0o644)
            wfs.copytree(src_dir, home / "copied_tree")
            self.assertEqual((home / "copied_tree" / "a.txt").read_bytes(),
                             b"abc")
            wfs.rmtree(home / "sub" / "lnk")
            wfs.rmtree(home / "copied_tree")
            wfs.rmtree(home / "missing_tree")
            wfs.unlink(home / "a.txt")
            wfs.rmdir(home / "sub" / "nested")

            # pstack protection on Windows too.
            pstack = home / ".gemini" / "config" / "plugins" / "pstack"
            with self.assertRaises(EmuCliError) as ec:
                wfs.mkdir(pstack)
            self.assertEqual(ec.exception.error_code,
                             "PROTECTED_PSTACK_READONLY")
            with self.assertRaises(EmuCliError) as ec:
                wfs.atomic_write_text(pstack / "x", "no")
            self.assertEqual(ec.exception.error_code,
                             "PROTECTED_PSTACK_READONLY")

            # Reparse-point stat detection and readonly retry helper.
            self.assertTrue(_is_link_or_reparse(_FakeStat(stat.S_IFLNK |
                                                          0o777)))
            self.assertTrue(
                _is_link_or_reparse(
                    _FakeStat(stat.S_IFDIR, st_file_attributes=0x0400)))
            self.assertTrue(
                _is_link_or_reparse(
                    _FakeStat(stat.S_IFDIR, st_reparse_tag=0xA0000003)))
            self.assertFalse(_is_link_or_reparse(_FakeStat(stat.S_IFDIR)))
            victim = Path(tmp) / "ro_victim.txt"
            victim.write_text("x", encoding="utf-8")
            victim.chmod(0o444)
            _win_remove_readonly_and_retry(os.unlink, str(victim), None)
            self.assertFalse(victim.exists())

    def test_windows_case_insensitivity_reparse_probe_and_readonly_replace(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "WinHome"
            home.mkdir()
            ident = TargetUserIdentity(0, 0, "winuser", home, False, "win32")
            wfs = WindowsStandardUserFs(ident)

            # Case-insensitive containment and pstack guard under win32.
            upper_home = root / "WINHOME"
            self.assertTrue(wfs.contains_path(upper_home / ".ANDROID" / "bin"))
            self.assertTrue(
                is_protected_pstack_parts(
                    (".GEMINI", "Config", "Plugins", "PSTACK"),
                    case_insensitive=True,
                ))
            self.assertTrue(
                is_protected_pstack_path(
                    home,
                    upper_home / ".GEMINI" / "config" / "plugins" / "pstack" /
                    "x.txt",
                    case_insensitive=True,
                ))
            with self.assertRaises(EmuCliError) as ec:
                wfs.atomic_write_text(
                    upper_home / ".GEMINI" / "config" / "plugins" / "pstack" /
                    "x.txt", "no")
            self.assertEqual(ec.exception.error_code,
                             "PROTECTED_PSTACK_READONLY")
            adapter = build_plugin_bundle_fs_adapter(wfs)
            with self.assertRaises(EmuCliError) as ec:
                adapter.write_text(
                    upper_home / ".GEMINI" / "config" / "plugins" / "pstack" /
                    "x.txt", "no")
            self.assertEqual(ec.exception.error_code,
                             "PROTECTED_PSTACK_READONLY")

            # probe_dir_entry_nofollow validates single entry name strictly.
            for bad_name in ("", ".", "..", "a/b", "a\\b"):
                with self.assertRaises(EmuCliError) as ec:
                    wfs.probe_dir_entry_nofollow(home, bad_name)
                self.assertEqual(ec.exception.error_code, "INVALID_ENTRY_NAME")

            # Reparse/symlink parent segment refused in _assert_writable_child, mkdir, probe.
            outside = root / "outside"
            outside.mkdir()
            os.symlink(str(outside), home / "junc")
            with self.assertRaises(EmuCliError) as ec:
                wfs.atomic_write_text(home / "junc" / "escape.txt", "no")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            with self.assertRaises(EmuCliError) as ec:
                wfs.mkdir(home / "junc" / "sub")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            with self.assertRaises(EmuCliError) as ec:
                wfs.probe_dir_entry_nofollow(home / "junc", "child")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")

            # atomic_write_bytes clears read-only attribute on PermissionError during replace.
            ro_target = home / "ro.txt"
            ro_target.write_text("old", encoding="utf-8")
            ro_target.chmod(0o444)
            orig_replace = os.replace
            replace_state = {"calls": 0}

            def _perm_then_ok(src_p: Path | str, dst_p: Path | str) -> None:
                if Path(dst_p) == ro_target and replace_state["calls"] == 0:
                    replace_state["calls"] += 1
                    raise PermissionError("readonly")
                orig_replace(src_p, dst_p)

            with patch("install.user_home_win.os.replace",
                       side_effect=_perm_then_ok):
                wfs.atomic_write_bytes(ro_target, b"updated", mode=0o644)
            self.assertEqual(replace_state["calls"], 1)
            self.assertEqual(ro_target.read_bytes(), b"updated")


class InstallerFsOpsAndRunfilesTests(unittest.TestCase):
    """Covers `installer_fs_ops.py` and `installer_runfiles.py`."""

    def test_installer_fs_ops_inside_and_outside_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            outside = root / "outside"
            home.mkdir()
            outside.mkdir()
            ident = TargetUserIdentity(os.geteuid(), os.getegid(), "t", home,
                                       False, "linux")
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)

            # resolve_session_user_fs returns passed user_fs directly.
            r_id, r_fs = installer_fs_ops.resolve_session_user_fs(None, ufs)
            self.assertIs(r_fs, ufs)
            self.assertEqual(r_id, ident)
            self.assertFalse(installer_fs_ops.is_managed_path(home / "a", None))

            # Inside home (routed through user_fs).
            installer_fs_ops.ensure_managed_dir(home / "d", ufs)
            installer_fs_ops.safe_write_text(home / "d" / "a.txt", "hi", ufs)
            installer_fs_ops.safe_copy_file(home / "d" / "a.txt",
                                            home / "d" / "b.txt", ufs)
            installer_fs_ops.safe_copy_file(home / "d" / "a.txt",
                                            home / "d" / "a.txt", ufs)
            installer_fs_ops.safe_symlink("a.txt", home / "d" / "lnk", ufs)
            installer_fs_ops.safe_unlink_managed(home / "d" / "lnk", ufs)
            installer_fs_ops.safe_unlink_managed(home / "d" / "absent", ufs)
            src_tree = outside / "src_tree"
            src_tree.mkdir()
            (src_tree / "f.txt").write_text("ok", encoding="utf-8")
            installer_fs_ops.safe_copytree(src_tree, home / "tree", ufs)
            installer_fs_ops.safe_rmtree(home / "tree", ufs)

            # Outside home (direct paths).
            installer_fs_ops.ensure_managed_dir(outside / "d2", ufs)
            installer_fs_ops.safe_write_text(outside / "d2" / "x.txt", "ext",
                                             ufs)
            installer_fs_ops.safe_copy_file(outside / "d2" / "x.txt",
                                            outside / "d2" / "y.txt",
                                            ufs,
                                            mode=0o755)
            installer_fs_ops.safe_symlink("x.txt", outside / "d2" / "l", ufs)
            installer_fs_ops.safe_symlink("y.txt", outside / "d2" / "l", ufs)
            installer_fs_ops.safe_rmtree(outside / "d2" / "l", ufs)
            installer_fs_ops.safe_copytree(src_tree, outside / "copied", ufs)
            installer_fs_ops.safe_rmtree(outside / "copied", ufs)
            installer_fs_ops.safe_unlink_managed(outside / "d2" / "y.txt", ufs)
            installer_fs_ops.safe_unlink_direct(str(outside / "missing"))

            # proc_pid_matches_uid.
            proc = root / "proc"
            (proc / "123").mkdir(parents=True)
            self.assertTrue(
                installer_fs_ops.proc_pid_matches_uid(proc, 123, os.geteuid()))
            self.assertFalse(
                installer_fs_ops.proc_pid_matches_uid(proc, 123,
                                                      os.geteuid() + 1))
            self.assertFalse(
                installer_fs_ops.proc_pid_matches_uid(proc, 999, os.geteuid()))

            # collect_skill_candidates / read_first_skill_content.
            fake_inst_file = root / "pkg" / "src" / "install" / "installer.py"
            cands = installer_fs_ops.collect_skill_candidates(
                str(root / "repo"),
                str(fake_inst_file),
                str(home),
                root / "ws" / "SKILL.md",
            )
            self.assertGreaterEqual(len(cands), 5)
            sk = root / "ws" / "SKILL.md"
            sk.parent.mkdir(parents=True)
            sk.write_text("# skill\n", encoding="utf-8")
            self.assertEqual(installer_fs_ops.read_first_skill_content(cands),
                             "# skill\n")
            self.assertIsNone(installer_fs_ops.read_first_skill_content([]))
            # Unreadable file in read_first_skill_content ignored safely.
            unreadable_dir = root / "not_a_file"
            unreadable_dir.mkdir()
            self.assertIsNone(
                installer_fs_ops.read_first_skill_content([str(unreadable_dir)
                                                          ]))

            # reconcile_plugin_asset success and exception fallback.
            restarted: list[Path] = []
            stub_mod = types.SimpleNamespace(
                get_default_plugin_dest_dir=lambda home_dir: home_dir / "p",
                install_harness_plugin=lambda **kw: {
                    "installed": True,
                    "plugin_dir": str(kw["target_dir"]),
                },
            )
            rep = installer_fs_ops.reconcile_plugin_asset(
                lambda _rd: stub_mod,
                "/bin/cli",
                str(home / "rel"),
                None,
                None,
                home,
                None,
                lambda p: restarted.append(p) or [42],
            )
            self.assertTrue(rep["installed"])
            self.assertEqual(rep["restarted_sidecar_pids"], [42])
            bad_rep = installer_fs_ops.reconcile_plugin_asset(
                lambda _rd: (_ for _ in ()).throw(RuntimeError("boom")),
                "/bin/cli",
                str(home / "rel"),
                None,
                None,
                home,
                None,
                lambda _p: [],
            )
            self.assertFalse(bad_rep["installed"])
            self.assertIn("RuntimeError", bad_rep["error"])

    def test_copy_src_extract_runfiles_and_companion_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            ident = TargetUserIdentity(os.geteuid(), os.getegid(), "t", home,
                                       False, "linux")
            ufs = PosixDirFdUserFs(ident, allow_sticky_tmp_parent=True)

            # Copy src tree -> release lib, pruning stale .pyc and tsconfig*.json.
            tool = root / "tool"
            src = tool / "src"
            src.mkdir(parents=True)
            (src / "mod.py").write_text("X = 1\n", encoding="utf-8")
            (src / "tsconfig.base.json").write_text("{}", encoding="utf-8")
            (tool / "workflows").mkdir()
            (tool / "workflows" / "w.yaml").write_text("name: w\n",
                                                       encoding="utf-8")
            (tool / "docs").mkdir()
            (tool / "docs" / "d.md").write_text("# d\n", encoding="utf-8")
            (tool / "harness" / "plugin").mkdir(parents=True)
            (tool / "harness" / "plugin" / "plugin.json").write_text(
                "{}", encoding="utf-8")

            rel_lib = home / ".android" / "emu-dev-cli" / "lib"
            stale_pyc = rel_lib / "stale.pyc"
            stale_pyc.parent.mkdir(parents=True)
            stale_pyc.write_bytes(b"pyc")
            installer_runfiles.copy_src_tree_to_release_lib(str(src),
                                                            str(rel_lib),
                                                            (".py", ".json"),
                                                            user_fs=ufs)
            self.assertFalse(stale_pyc.exists())
            self.assertTrue((rel_lib / "mod.py").is_file())
            self.assertFalse((rel_lib / "tsconfig.base.json").exists())
            self.assertTrue((rel_lib / "workflows" / "w.yaml").is_file())
            self.assertTrue((rel_lib / "docs" / "d.md").is_file())
            self.assertTrue(
                (rel_lib / "harness" / "plugin" / "plugin.json").is_file())
            # Same-dir early return covered.
            installer_runfiles.copy_src_tree_to_release_lib(str(rel_lib),
                                                            str(rel_lib),
                                                            (".py",),
                                                            user_fs=ufs)

            # extract_built_runfiles covering site-packages, protobuf, python3,
            # Windows python_runtime, aemu-grpc, _pb2.py, and perf_probe.apk.
            bin_path = root / "emu-dev-cli"
            rf = Path(str(bin_path) + ".runfiles")
            sp = rf / "site-packages"
            (sp / "pkg").mkdir(parents=True)
            (sp / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            (sp / "top.py").write_text("", encoding="utf-8")
            (sp / ".hidden").write_text("", encoding="utf-8")
            pb = rf / "repo" / "python" / "google" / "protobuf"
            pb.mkdir(parents=True)
            (pb / "msg.py").write_text("", encoding="utf-8")
            rp_bin = rf / "rules_python_x" / "bin"
            rp_bin.mkdir(parents=True)
            (rp_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
            rp_win = rf / "rules_python_win"
            rp_win.mkdir(parents=True)
            (rp_win / "python.exe").write_text("exe", encoding="utf-8")
            (rp_win / "python3.dll").write_text("dll", encoding="utf-8")
            grpc = rf / "protos" / "aemu-grpc" / "src" / "aemu"
            grpc.mkdir(parents=True)
            (grpc / "client.py").write_text("", encoding="utf-8")
            proto = rf / "protos" / "sub"
            proto.mkdir(parents=True)
            (proto / "foo_pb2.py").write_text("P = 1\n", encoding="utf-8")
            apk_dir = rf / "apk"
            apk_dir.mkdir(parents=True)
            (apk_dir / "perf_probe.apk").write_bytes(b"apk")

            installer_runfiles.extract_built_runfiles(str(bin_path),
                                                      str(rel_lib),
                                                      user_fs=ufs)
            self.assertTrue((rel_lib / "pkg" / "__init__.py").is_file())
            self.assertTrue((rel_lib / "top.py").is_file())
            self.assertFalse((rel_lib / ".hidden").exists())
            self.assertTrue(
                (rel_lib / "google" / "protobuf" / "msg.py").is_file())
            self.assertTrue((rel_lib / "python3").is_symlink())
            self.assertTrue((rel_lib / "python_runtime").is_symlink())
            self.assertTrue((rel_lib / "aemu" / "client.py").is_file())
            self.assertTrue(
                (rel_lib / "aemu" / "proto" / "foo_pb2.py").is_file())
            self.assertTrue((rel_lib / "apks" / "perf_probe.apk").is_file())

            # Re-link when existing python_runtime is a symlink, and again when a dir.
            installer_runfiles._link_windows_python_runtime(
                str(rp_win), str(rel_lib), ufs)
            (rel_lib / "python_runtime").unlink()
            (rel_lib / "python_runtime").mkdir()
            installer_runfiles._link_windows_python_runtime(
                str(rp_win), str(rel_lib), ufs)
            self.assertTrue((rel_lib / "python_runtime").is_symlink())
            # Copy fallback when symlink creation fails with OSError.
            with patch.object(installer_runfiles,
                              "safe_symlink",
                              side_effect=OSError("no")):
                installer_runfiles._link_windows_python_runtime(
                    str(rp_win), str(rel_lib), ufs)
            self.assertTrue(
                (rel_lib / "python_runtime" / "python.exe").is_file())

            # Companion binary + runfiles.
            adv = root / "advisor"
            adv.write_bytes(b"#!/bin/sh\n")
            adv_rf = Path(str(adv) + ".runfiles")
            adv_rf.mkdir()
            (adv_rf / "data.txt").write_text("d", encoding="utf-8")
            installer_runfiles.install_companion_binary(str(adv),
                                                        str(rel_lib),
                                                        "advisor",
                                                        user_fs=ufs,
                                                        include_runfiles=True)
            self.assertTrue((rel_lib / "bin" / "advisor").is_file())
            self.assertTrue(
                (rel_lib / "bin" / "advisor.runfiles" / "data.txt").is_file())
            # Re-install replaces previous runfiles tree.
            installer_runfiles.install_companion_binary(str(adv),
                                                        str(rel_lib),
                                                        "advisor",
                                                        user_fs=ufs,
                                                        include_runfiles=True)
            installer_runfiles.install_companion_binary(str(adv),
                                                        str(rel_lib),
                                                        "crashreport",
                                                        user_fs=ufs,
                                                        include_runfiles=False)
            self.assertTrue((rel_lib / "bin" / "crashreport").is_file())
            shutil.rmtree(rf)


class EdgeCaseCoverageTests(unittest.TestCase):
    """Targeted fault/error branches driving near-100% line coverage."""

    def test_creds_ops_identity_and_adapter_fallbacks(self) -> None:
        # PosixCredentialSwitcher delegates to os.{get,set}{euid,egid,groups}.
        sw = PosixCredentialSwitcher()
        with patch("install.user_home_creds.os.seteuid") as mock_uid, patch(
                "install.user_home_creds.os.setegid") as mock_gid, patch(
                    "install.user_home_creds.os.getgroups",
                    return_value=[0, 42]) as mock_gg, patch(
                        "install.user_home_creds.os.setgroups") as mock_sg:
            sw.seteuid(1000)
            sw.setegid(100)
            self.assertEqual(sw.getgroups(), [0, 42])
            sw.setgroups([100, 200])
            mock_uid.assert_called_once_with(1000)
            mock_gid.assert_called_once_with(100)
            mock_gg.assert_called_once_with()
            mock_sg.assert_called_once_with([100, 200])

        # identity `_is_path_inside_root` empty-string guard.
        from install.user_home_identity import _is_path_inside_root
        self.assertFalse(_is_path_inside_root("", Path("/home/a")))

        # DefaultPosixDirFdOps.readlink (no dir_fd), fchown, lchown, short write.
        dops = DefaultPosixDirFdOps()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "lnk"
            os.symlink("tgt", p)
            self.assertEqual(dops.readlink(str(p)), "tgt")
        with patch("install.user_home_posix_ops.os.fchown") as mf, patch(
                "install.user_home_posix_ops.os.chown") as mc:
            dops.fchown(3, 1, 2)
            dops.lchown("n", 1, 2, dir_fd=3)
            mf.assert_called_once_with(3, 1, 2)
            mc.assert_called_once_with("n",
                                       1,
                                       2,
                                       dir_fd=3,
                                       follow_symlinks=False)
        with patch("install.user_home_posix_ops.os.write", return_value=0):
            with self.assertRaises(OSError):
                dops.write_all(99, b"abc")

        # is_protected_pstack_path handles OSError during home.resolve().
        with patch.object(Path, "resolve", side_effect=OSError("bad")):
            self.assertTrue(
                is_protected_pstack_path(
                    Path("/h"), Path("/h/.gemini/config/plugins/pstack/x")))
            self.assertFalse(
                is_protected_pstack_path(Path("/h"), Path("/other/x")))
        # PosixDirFdUserFs.__init__ handles OSError during home.resolve().
        ident = TargetUserIdentity(1000, 100, "u", Path("/h"), False, "linux")
        with patch.object(Path, "resolve", side_effect=OSError("bad")):
            pfs = PosixDirFdUserFs(ident)
            self.assertIsNone(pfs._resolved_home)
            wfs = WindowsStandardUserFs(ident)
            self.assertIsNone(wfs._resolved_home_cache)

    def test_posix_root_and_subdir_rare_errors(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        ops.make_dir_path("/home", uid=0, mode=0o755)
        home_node = ops.make_dir_path("/home/alice",
                                      uid=1000,
                                      gid=100,
                                      mode=0o755)

        home_parent = ops._lookup_abs("/home")

        def _flip_parent(_fd: int) -> None:
            home_parent.uid = 2000

        ops.hooks["fstat"] = _flip_parent
        with self.assertRaises(EmuCliError) as ec:
            open_verified_home_root("/home/alice",
                                    1000,
                                    ops=ops,
                                    resolve_strict_fn=lambda p: p)
        self.assertEqual(ec.exception.error_code,
                         "HOME_ANCESTOR_UNTRUSTED_OWNER")
        ops.hooks.clear()
        home_parent.uid = 0

        orig_fstat = ops.fstat

        def _fake_leaf_file(fd: int) -> _FakeStat:
            st = orig_fstat(fd)
            if ops.open_fds[fd][1] == "alice":
                return _FakeStat(stat.S_IFREG | 0o644,
                                 st_uid=1000,
                                 st_ino=st.st_ino,
                                 st_dev=st.st_dev)
            return st

        with patch.object(ops, "fstat", side_effect=_fake_leaf_file):
            with self.assertRaises(EmuCliError) as ec:
                open_verified_home_root("/home/alice",
                                        1000,
                                        ops=ops,
                                        resolve_strict_fn=lambda p: p)
            self.assertEqual(ec.exception.error_code, "HOME_ROOT_NOT_DIR")

        pfd = ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)

        def _eio_mkdir(_n: str, _m: int, _dfd: int) -> None:
            raise OSError(errno.EIO, "io")

        ops.hooks["mkdir"] = _eio_mkdir
        with self.assertRaises(OSError):
            ensure_subdir_fd(pfd, "x", 0o755, 1000, 100, ops=ops, switcher=sw)
        ops.hooks.clear()

        def _eio_open(_n: str, _f: int, _dfd: int | None) -> None:
            raise OSError(errno.EIO, "open fail")

        ops.hooks["open_dir"] = _eio_open
        home_node.children["sub"] = _Node(kind="dir",
                                          uid=1000,
                                          gid=100,
                                          mode=0o755,
                                          ino=600)
        with self.assertRaises(OSError):
            ensure_subdir_fd(pfd, "sub", 0o755, 1000, 100, ops=ops, switcher=sw)
        ops.hooks.clear()

        home_node.children["vanish"] = _Node(kind="file",
                                             uid=1000,
                                             gid=100,
                                             mode=0o644,
                                             ino=601)

        def _enotdir_race(name: str, _dfd: int | None) -> None:
            if name == "vanish":
                raise FileNotFoundError(errno.ENOENT, "gone")

        ops.hooks["lstat"] = _enotdir_race
        with self.assertRaises(EmuCliError) as ec:
            ensure_subdir_fd(pfd,
                             "vanish",
                             0o755,
                             1000,
                             100,
                             ops=ops,
                             switcher=sw)
        self.assertEqual(ec.exception.error_code, "SUBDIR_NOT_DIR")
        ops.hooks.clear()

        with patch.object(
                ops,
                "fstat",
                side_effect=lambda _fd: _FakeStat(stat.S_IFREG | 0o644,
                                                  st_uid=1000),
        ):
            with self.assertRaises(EmuCliError) as ec:
                ensure_subdir_fd(pfd,
                                 "sub",
                                 0o755,
                                 1000,
                                 100,
                                 ops=ops,
                                 switcher=sw)
            self.assertEqual(ec.exception.error_code, "SUBDIR_NOT_DIR")
        ops.close(pfd)
        self.assertEqual(ops.open_fds, {})

    def test_posix_stage_tree_and_facade_rare_errors(self) -> None:
        sw = _RecordingCredentialSwitcher(euid=0, egid=0)
        ops = _InMemoryPosixOps(sw)
        ops.make_dir_path("/home", uid=0, mode=0o755)
        home_node = ops.make_dir_path("/home/alice",
                                      uid=1000,
                                      gid=100,
                                      mode=0o755)
        pfd = ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)

        # stage non-EPERM/EINVAL fchown & lchown re-raised; non-dir parent symlink_at;
        # symlink_at unexpected OSError inside drop_to re-raised.
        ctx = PosixFsCtx(
            uid=1000,
            gid=100,
            ops=ops,
            switcher=sw,
            cred_state=make_dropped_euid_state(),
            active_count_fn=lambda: 1,
        )
        home_node.uid = 0
        home_node.mode = 0o755
        ops.hooks["fchown"] = lambda *_a: (_ for _ in
                                           ()).throw(OSError(errno.EIO, "io"))
        with self.assertRaises(OSError):
            atomic_write_bytes_at(pfd, "eio.txt", b"a", ctx)
        ops.hooks.clear()
        ops.hooks["lchown"] = lambda *_a: (_ for _ in
                                           ()).throw(OSError(errno.EIO, "io"))
        with self.assertRaises(OSError):
            symlink_at(pfd, "eio_lnk", "/x", ctx)
        ops.hooks.clear()
        home_node.uid = 1000
        ops.hooks["symlink"] = lambda *_a: (_ for _ in ()).throw(
            OSError(errno.ENOSPC, "full"))
        with self.assertRaises(OSError):
            symlink_at(pfd, "ns_lnk", "/x", ctx)
        ops.hooks.clear()
        home_node.children["reg_p"] = _Node(kind="file",
                                            uid=1000,
                                            gid=100,
                                            mode=0o644,
                                            ino=602)
        rfd = ops.open_file("reg_p", O_RDONLY, 0, pfd)
        with self.assertRaises(EmuCliError) as ec:
            symlink_at(rfd, "bad", "/x", ctx)
        self.assertEqual(ec.exception.error_code, "PARENT_NOT_DIRECTORY")
        ops.close(rfd)

        # tree: rmdir PermissionError heal + rmtree_at ELOOP/non-ELOOP/owner swap +
        # remove_entry_with_healing userns fallback vs error + chmod_entry_at error.
        home_node.children["empty"] = _Node(kind="dir",
                                            uid=1000,
                                            gid=100,
                                            mode=0o755,
                                            ino=603)
        hit = {"r": False}

        def _heal_rmdir(_n: str, _d: int) -> None:
            if not hit["r"]:
                hit["r"] = True
                raise PermissionError(errno.EACCES, "ro")

        ops.hooks["rmdir"] = _heal_rmdir
        remove_entry_with_healing(pfd, "empty", ctx, is_dir=True)
        ops.hooks.clear()

        home_node.children["kill_me"] = _Node(kind="file",
                                              uid=1000,
                                              gid=100,
                                              mode=0o644,
                                              ino=604)
        ops.hooks["unlink"] = lambda *_a: (_ for _ in
                                           ()).throw(OSError(errno.EIO, "io"))
        with self.assertRaises(OSError):
            remove_entry_with_healing(pfd, "kill_me", ctx, is_dir=False)
        ops.hooks.clear()

        home_node.children["d_race"] = _Node(kind="dir",
                                             uid=1000,
                                             gid=100,
                                             mode=0o755,
                                             ino=605)
        ops.hooks["open_dir"] = lambda n, *_a: (_ for _ in ()).throw(
            OSError(errno.ELOOP, "raced")) if n == "d_race" else None
        with self.assertRaises(EmuCliError) as ec:
            rmtree_at(pfd, "d_race", ctx)
        self.assertEqual(ec.exception.error_code, "SYMLINK_TRAVERSAL_REFUSED")
        ops.hooks["open_dir"] = lambda n, *_a: (_ for _ in ()).throw(
            OSError(errno.EIO, "io")) if n == "d_race" else None
        with self.assertRaises(OSError):
            rmtree_at(pfd, "d_race", ctx)
        ops.hooks.clear()

        def _swap_dir_uid(name: str, _f: int, _dfd: int | None) -> None:
            if name == "d_race":
                home_node.children["d_race"].uid = 2000

        ops.hooks["open_dir"] = _swap_dir_uid
        with self.assertRaises(EmuCliError) as ec:
            rmtree_at(pfd, "d_race", ctx)
        self.assertEqual(ec.exception.error_code, "RMTREE_UNTRUSTED_OWNER")
        ops.hooks.clear()

        ops.hooks["fchmod"] = lambda *_a: (_ for _ in
                                           ()).throw(OSError(errno.EIO, "io"))
        with self.assertRaises(OSError):
            chmod_entry_at(pfd, "kill_me", 0o644, ctx, label="kill_me")
        ops.hooks.clear()

        # PosixDirFdUserFs facade: leaf on home root & unlink/rmdir foreign owner.
        ident = TargetUserIdentity(1000, 100, "alice", Path("/home/alice"),
                                   False, "linux")
        ufs = PosixDirFdUserFs(ident,
                               ops=ops,
                               switcher=sw,
                               resolve_strict_fn=lambda p: p)
        with self.assertRaises(EmuCliError) as ec:
            ufs.atomic_write_text(Path("/home/alice"), "no")
        self.assertEqual(ec.exception.error_code, "HOME_ROOT_AS_LEAF")
        home_node.children["foreign_f"] = _Node(kind="file",
                                                uid=9999,
                                                gid=0,
                                                mode=0o644,
                                                ino=606)
        home_node.children["foreign_d"] = _Node(kind="dir",
                                                uid=9999,
                                                gid=0,
                                                mode=0o755,
                                                ino=607)
        with self.assertRaises(EmuCliError) as ec:
            ufs.unlink(Path("/home/alice/foreign_f"))
        self.assertEqual(ec.exception.error_code, "TARGET_UNTRUSTED_OWNER")
        with self.assertRaises(EmuCliError) as ec:
            ufs.rmdir(Path("/home/alice/foreign_d"))
        self.assertEqual(ec.exception.error_code, "TARGET_UNTRUSTED_OWNER")
        ops.close(pfd)

    def test_windows_fs_error_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            wfs = WindowsStandardUserFs(
                TargetUserIdentity(0, 0, "w", home, False, "win32"))
            # _win_remove_readonly_and_retry ignoring os.chmod error.
            f = root / "v.txt"
            f.write_text("1", encoding="utf-8")
            with patch("install.user_home_win.os.chmod",
                       side_effect=OSError("no")):
                _win_remove_readonly_and_retry(os.unlink, str(f), None)
            self.assertFalse(f.exists())
            # atomic_write_bytes / create_symlink cleanup tolerates OSError from unlink.
            with patch("install.user_home_win.os.chmod",
                       side_effect=OSError("no")), patch(
                           "install.user_home_win.os.replace",
                           side_effect=OSError("disk")), patch.object(
                               Path, "unlink", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    wfs.atomic_write_bytes(home / "x.txt", b"data")
            self.assertFalse((home / "x.txt").exists())
            with patch("install.user_home_win.os.replace",
                       side_effect=OSError("disk")), patch.object(
                           Path, "unlink", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    wfs.create_symlink(home / "l", "x")
            self.assertFalse((home / "l").exists())
            # copytree tolerates chmod errors during post-copy normalization.
            src = root / "src"
            src.mkdir()
            (src / "a.txt").write_text("a", encoding="utf-8")
            with patch("install.user_home_win.os.chmod",
                       side_effect=OSError("no")), patch(
                           "install.user_home_win.shutil.copytree",
                           side_effect=lambda s, d, **_kw: (
                               Path(d).mkdir(parents=True, exist_ok=True),
                               (Path(d) / "a.txt").write_text("a",
                                                              encoding="utf-8"),
                           ),
                       ):
                wfs.copytree(src, home / "cp_tree")
            # Symlink alias of home exercises resolved-root comparison in is_protected_pstack_path.
            alias_home = root / "alias_home"
            os.symlink(str(home), alias_home)
            self.assertTrue(
                is_protected_pstack_path(
                    alias_home,
                    home.resolve() / ".gemini" / "config" / "plugins" /
                    "pstack",
                ))
            # unlink retries chmod after PermissionError.
            target_f = home / "u.txt"
            target_f.write_text("u", encoding="utf-8")
            calls = {"n": 0}
            orig_unlink = Path.unlink

            def _unlink_once(self_p: Path, *args, **kwargs):
                if self_p == target_f and calls["n"] == 0:
                    calls["n"] += 1
                    raise PermissionError("ro")
                return orig_unlink(self_p, *args, **kwargs)

            with patch.object(Path, "unlink", _unlink_once):
                wfs.unlink(target_f)
            self.assertFalse(target_f.exists())

    def test_installer_fs_ops_error_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            ro_f = root / "ro.txt"
            ro_f.write_text("a", encoding="utf-8")
            ident = TargetUserIdentity(os.geteuid(), os.getegid(), "t", home,
                                       False, "linux")
            r_id, _ = installer_fs_ops.resolve_session_user_fs(ident, None)
            self.assertEqual(r_id, ident)
            # safe_unlink_direct PermissionError -> chmod+unlink retry, Windows rename fallback, OSError.
            u_state = {"n": 0}
            orig_os_unlink = os.unlink

            def _fake_unlink(p: str) -> None:
                if p == str(ro_f) and u_state["n"] == 0:
                    u_state["n"] += 1
                    raise PermissionError("locked")
                orig_os_unlink(p)

            with patch("install.installer_fs_ops.os.unlink",
                       side_effect=_fake_unlink):
                installer_fs_ops.safe_unlink_direct(str(ro_f))
            self.assertFalse(ro_f.exists())

            win_f = root / "win_locked.exe"
            win_f.write_text("bin", encoding="utf-8")
            (root / "win_locked.exe.old").write_text("old", encoding="utf-8")
            with patch("install.installer_fs_ops.os.unlink",
                       side_effect=PermissionError("lock")), patch(
                           "install.installer_fs_ops.platform.system",
                           return_value="Windows"):
                installer_fs_ops.safe_unlink_direct(str(win_f))
            self.assertEqual(
                (root / "win_locked.exe.old").read_text(encoding="utf-8"),
                "bin",
            )
            self.assertFalse(win_f.exists())

            win_f2 = root / "win_locked2.exe"
            win_f2.write_text("x", encoding="utf-8")
            with patch("install.installer_fs_ops.os.unlink",
                       side_effect=OSError("other")):
                installer_fs_ops.safe_unlink_direct(str(win_f2))
            self.assertTrue(win_f2.is_file())
            with patch("install.installer_fs_ops.os.unlink",
                       side_effect=PermissionError("lock")), patch(
                           "install.installer_fs_ops.platform.system",
                           return_value="Windows"), patch(
                               "install.installer_fs_ops.os.replace",
                               side_effect=OSError("busy")):
                installer_fs_ops.safe_unlink_direct(str(win_f2))
            self.assertTrue(win_f2.is_file())

            dst_out = root / "dst_out.txt"
            dst_out.write_text("old", encoding="utf-8")
            src_out = root / "src_out.txt"
            src_out.write_text("new", encoding="utf-8")
            with patch("install.installer_fs_ops.shutil.copy2",
                       side_effect=PermissionError("perm")), patch(
                           "install.installer_fs_ops.os.chmod",
                           side_effect=OSError("chmod")):
                installer_fs_ops.safe_copy_file(str(src_out), str(dst_out),
                                                None)
            self.assertEqual(dst_out.read_text(encoding="utf-8"), "new")

    def test_installer_runfiles_and_plugin_config_error_paths(self) -> None:
        from install import plugin_installer_config as pic

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tool = root / "t_err"
            (tool / "src").mkdir(parents=True)
            (tool / "workflows").mkdir()
            (tool / "workflows" / "skip.txt").write_text("skip",
                                                         encoding="utf-8")
            rel_lib = root / "rel_err"
            rel_lib.mkdir()
            (rel_lib / "bad.pyc").write_bytes(b"p")
            with patch("install.installer_runfiles.safe_unlink_managed",
                       side_effect=OSError("e")):
                installer_runfiles.copy_src_tree_to_release_lib(
                    str(tool / "src"), str(rel_lib), (".py",), None)
            self.assertTrue((rel_lib / "bad.pyc").is_file())
            self.assertFalse((rel_lib / "workflows" / "skip.txt").exists())

            exe_bin = root / "emu-dev-cli.exe"
            rf_exe = root / "emu-dev-cli.runfiles"
            (rf_exe / "site-packages").mkdir(parents=True)
            (rf_exe / "site-packages" / "dup.py").write_text("",
                                                             encoding="utf-8")
            (rel_lib / "dup.py").write_text("keep", encoding="utf-8")
            (rf_exe / "site-packages" / "err.py").write_text("",
                                                             encoding="utf-8")
            (rf_exe / "rules_python_x" / "bin").mkdir(parents=True)
            (rf_exe / "rules_python_x" / "bin" / "python3").write_text(
                "", encoding="utf-8")
            (rf_exe / "rules_python_w").mkdir(parents=True)
            (rf_exe / "rules_python_w" / "python.exe").write_text(
                "", encoding="utf-8")
            (rf_exe / "rules_python_w" / "python3.dll").write_text(
                "", encoding="utf-8")
            (rf_exe / "repo" / "python" / "google" /
             "protobuf").mkdir(parents=True)
            (rf_exe / "protos" / "aemu-grpc" / "src" /
             "aemu").mkdir(parents=True)
            (rf_exe / "protos" / "sub").mkdir(parents=True)
            (rf_exe / "protos" / "sub" / "p_pb2.py").write_text(
                "", encoding="utf-8")
            (rf_exe / "apk").mkdir(parents=True)
            (rf_exe / "apk" / "perf_probe.apk").write_bytes(b"a")
            with patch("install.installer_runfiles.safe_copy_file",
                       side_effect=OSError("cp")), patch(
                           "install.installer_runfiles.safe_copytree",
                           side_effect=OSError("ct")), patch(
                               "install.installer_runfiles.safe_symlink",
                               side_effect=OSError("sl")):
                installer_runfiles.extract_built_runfiles(
                    str(exe_bin), str(rel_lib), None)
            self.assertEqual((rel_lib / "dup.py").read_text(encoding="utf-8"),
                             "keep")
            self.assertFalse((rel_lib / "err.py").exists())
            self.assertFalse((rel_lib / "python3").exists())
            self.assertFalse((rel_lib / "aemu" / "proto" / "p_pb2.py").exists())
            self.assertFalse((rel_lib / "apks" / "perf_probe.apk").exists())
            self.assertFalse((rel_lib / "google" / "protobuf").exists())

            adv_no_rf = root / "adv_only"
            adv_no_rf.write_text("x", encoding="utf-8")
            installer_runfiles.install_companion_binary(str(adv_no_rf),
                                                        str(rel_lib),
                                                        "adv_only",
                                                        None,
                                                        include_runfiles=True)
            self.assertTrue((rel_lib / "bin" / "adv_only").is_file())
            self.assertFalse((rel_lib / "bin" / "adv_only.runfiles").exists())

            (root / "adv_only.runfiles").mkdir()
            err_buf = io.StringIO()
            with patch("install.installer_runfiles.safe_copytree",
                       side_effect=OSError("rf")), patch("sys.stderr", err_buf):
                installer_runfiles.install_companion_binary(
                    str(adv_no_rf),
                    str(rel_lib),
                    "adv_only",
                    None,
                    include_runfiles=True)
            self.assertTrue((rel_lib / "bin" / "adv_only").is_file())
            self.assertIn("Failed to copy advisor runfiles", err_buf.getvalue())

            home_arg = root / "alice_home"
            ws = root / "ws_from_home"
            (ws / "harness" / "plugin").mkdir(parents=True)
            (ws / "harness" / "plugin" / "plugin.json").write_text(
                "{}", encoding="utf-8")
            seen_homes: list[Path | None] = []

            def _get_src(branch: str, *, home_dir: Path | None = None):
                seen_homes.append(home_dir)
                return str(ws) if branch == "emu-main-next" else None

            def _get_all(*, home_dir: Path | None = None):
                seen_homes.append(home_dir)
                return []

            found = pic.find_bundled_plugin_source_dir(
                None,
                module_file=root / "x" / "y" / "z" / "m.py",
                home_dir=home_arg,
                cwd_fn=lambda: root,
                get_source_dir_fn=_get_src,
                get_all_source_dirs_fn=_get_all,
            )
            self.assertEqual(found, ws / "harness" / "plugin")
            self.assertTrue(all(h == home_arg for h in seen_homes))

    def test_unicode_path_components_posix_and_windows(self) -> None:
        tag = "测试_🚀_é"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # POSIX dir_fd with non-ASCII home, subdir, file, and symlink names.
            p_home = root / f"posix_{tag}"
            p_home.mkdir()
            p_ident = TargetUserIdentity(
                os.geteuid(),
                os.getegid(),
                "u",
                p_home,
                False,
                "linux",
            )
            pfs = PosixDirFdUserFs(p_ident, allow_sticky_tmp_parent=True)
            sub_dir = p_home / f"dir_{tag}"
            pfs.mkdir(sub_dir)
            file_p = sub_dir / f"file_{tag}.txt"
            pfs.atomic_write_text(file_p, f"payload:{tag}")
            self.assertEqual(
                pfs.read_bytes(file_p).decode("utf-8"),
                f"payload:{tag}",
            )
            self.assertIn(f"file_{tag}.txt", pfs.listdir(sub_dir))
            pfs.chmod(file_p, 0o600)
            pfs.create_symlink(sub_dir / f"lnk_{tag}", f"file_{tag}.txt")
            self.assertEqual(
                pfs.readlink(sub_dir / f"lnk_{tag}"),
                f"file_{tag}.txt",
            )
            src_u = root / f"src_{tag}"
            (src_u / f"nested_{tag}").mkdir(parents=True)
            (src_u / f"nested_{tag}" / f"cp_{tag}.txt").write_text(
                tag, encoding="utf-8")
            pfs.copytree(src_u, p_home / f"tree_{tag}")
            self.assertEqual(
                pfs.read_bytes(p_home / f"tree_{tag}" / f"nested_{tag}" /
                               f"cp_{tag}.txt").decode("utf-8"),
                tag,
            )
            pfs.rmtree(p_home / f"tree_{tag}")
            pfs.unlink(sub_dir / f"lnk_{tag}")
            pfs.unlink(file_p)

            # WindowsStandardUserFs with non-ASCII home, subdir, and file names.
            w_home = root / f"win_{tag}"
            w_home.mkdir()
            wfs = WindowsStandardUserFs(
                TargetUserIdentity(0, 0, "w", w_home, False, "win32"))
            w_sub = w_home / f"wdir_{tag}"
            wfs.mkdir(w_sub)
            w_file = w_sub / f"wfile_{tag}.txt"
            wfs.atomic_write_text(w_file, tag)
            self.assertEqual(wfs.read_bytes(w_file).decode("utf-8"), tag)
            self.assertIn(f"wfile_{tag}.txt", wfs.listdir(w_sub))
            wfs.chmod(w_file, 0o644)
            wfs.copytree(src_u, w_home / f"wtree_{tag}")
            self.assertEqual(
                wfs.read_bytes(w_home / f"wtree_{tag}" / f"nested_{tag}" /
                               f"cp_{tag}.txt").decode("utf-8"),
                tag,
            )
            wfs.rmtree(w_home / f"wtree_{tag}")
            wfs.unlink(w_file)

    def test_review_fixes_security_umask_and_error_audits(self) -> None:
        from unittest.mock import MagicMock
        from install import plugin_installer_config as pic

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # #1: read_first_skill_content routes in-home via user_fs and drops creds externally.
            home = root / "home"
            home.mkdir()
            secret = root / "secret.txt"
            secret.write_text("SECRET", encoding="utf-8")
            (home / "in_lnk").symlink_to(secret)
            ident_unpriv = TargetUserIdentity(os.geteuid(), os.getegid(), "t",
                                              home, False, "linux")
            ufs = PosixDirFdUserFs(ident_unpriv, allow_sticky_tmp_parent=True)
            with self.assertRaises(EmuCliError) as ec:
                installer_fs_ops.read_first_skill_content(
                    [str(home / "in_lnk")], user_fs=ufs)
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")

            (home / "in_real.md").write_text("in-home", encoding="utf-8")
            self.assertEqual(
                installer_fs_ops.read_first_skill_content(
                    [str(home / "in_real.md")], user_fs=ufs),
                "in-home",
            )

            sw_ext = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
            ops_ext = _InMemoryPosixOps(sw_ext)
            ops_ext.make_dir_path("/home", uid=0, mode=0o755)
            ops_ext.make_dir_path("/home/alice", uid=1000, gid=100, mode=0o755)
            ext_skill = root / "ext_SKILL.md"
            ext_skill.write_text("ext-skill", encoding="utf-8")
            sudo_ufs = PosixDirFdUserFs(
                TargetUserIdentity(1000, 100, "alice", Path("/home/alice"),
                                   True, "linux"),
                ops=ops_ext,
                switcher=sw_ext,
                supplementary_groups=(100, 300),
                active_count_fn=lambda: 1,
                resolve_strict_fn=lambda p: p,
            )
            seen_creds: list[tuple[int, int, list[int]]] = []
            orig_rb = Path.read_bytes

            def _rec_rb(self_p: Path) -> bytes:
                if self_p == ext_skill:
                    seen_creds.append(
                        (sw_ext.euid, sw_ext.egid, list(sw_ext.groups)))
                return orig_rb(self_p)

            with patch.object(Path, "read_bytes", _rec_rb):
                got_ext = installer_fs_ops.read_first_skill_content(
                    [str(ext_skill)], user_fs=sudo_ufs)
            self.assertEqual(got_ext, "ext-skill")
            self.assertEqual(seen_creds, [(1000, 100, [100, 300])])
            self.assertEqual((sw_ext.euid, sw_ext.egid, sw_ext.groups),
                             (0, 0, [0]))

            # #2: MagicMock side_effect 1-arg lambda & TypeError fallback in plugin_installer_config.
            ws = root / "ws_mock"
            (ws / "harness" / "plugin").mkdir(parents=True)
            (ws / "harness" / "plugin" / "plugin.json").write_text(
                "{}", encoding="utf-8")
            mock_get = MagicMock(
                side_effect=lambda b: str(ws) if b == "emu-main-next" else None)
            self.assertEqual(
                pic.find_bundled_plugin_source_dir(
                    None,
                    module_file=root / "a" / "b" / "c" / "m.py",
                    home_dir=root / "no_home",
                    cwd_fn=lambda: root / "no_cwd",
                    get_source_dir_fn=mock_get,
                    get_all_source_dirs_fn=lambda: [],
                ),
                ws / "harness" / "plugin",
            )

            def _kwargs_wrapper(*args, **_kwargs):
                return (lambda b: str(ws)
                        if b == "emu-main-next" else None)(*args)

            self.assertEqual(
                pic.find_bundled_plugin_source_dir(
                    None,
                    module_file=root / "a" / "b" / "c" / "m.py",
                    home_dir=root / "no_home",
                    cwd_fn=lambda: root / "no_cwd",
                    get_source_dir_fn=_kwargs_wrapper,
                    get_all_source_dirs_fn=lambda **_kw: [][0:0],
                ),
                ws / "harness" / "plugin",
            )

            # #4: Command-neutral error messages & non-symlink remediations & cleanup_tmp_entry.
            sw_err = _RecordingCredentialSwitcher(euid=0, egid=0)
            ops_err = _InMemoryPosixOps(sw_err)
            ops_err.make_dir_path("/badw", uid=0, mode=0o777)
            ops_err.make_dir_path("/badw/alice", uid=1000, mode=0o755)
            with self.assertRaises(EmuCliError) as ec:
                open_verified_home_root(
                    "/badw/alice",
                    1000,
                    ops=ops_err,
                    allow_sticky_tmp_parent=True,
                    resolve_strict_fn=lambda p: p,
                )
            self.assertEqual(ec.exception.error_code, "HOME_ANCESTOR_WRITABLE")
            self.assertNotIn("stow", (ec.exception.remediation or "").lower())
            self.assertNotIn("install.py", ec.exception.remediation or "")

            bad_sw = _RecordingCredentialSwitcher(euid=0, egid=0)
            bad_sw.fail_seteuid = lambda uid: (OSError(
                errno.EPERM, "restore fail") if uid == 0 else None)
            bad_ops = _InMemoryPosixOps(bad_sw)
            bad_ops.make_dir_path("/home", uid=0, mode=0o755)
            bad_ops.make_dir_path("/home/alice", uid=1000, gid=100, mode=0o755)
            pfd_bad = bad_ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)
            bad_ctx = PosixFsCtx(
                uid=1000,
                gid=100,
                ops=bad_ops,
                switcher=bad_sw,
                cred_state=make_dropped_euid_state(),
                active_count_fn=lambda: 1,
            )
            with self.assertRaises(EmuCliError) as ec:
                cleanup_tmp_entry(pfd_bad, "x.tmp", bad_ctx, drop_creds=True)
            self.assertEqual(ec.exception.error_code,
                             "CREDENTIAL_RESTORE_FAILED")
            bad_ops.close(pfd_bad)

            # #5: _validate_ancestor_chain allows user-owned 0o775 when unprivileged, rejects when privileged.
            ops_u = _InMemoryPosixOps(
                _RecordingCredentialSwitcher(euid=1000, egid=100))
            ops_u.make_dir_path("/tmp", uid=0, mode=0o1777)
            ops_u.make_dir_path("/tmp/upg_dir", uid=1000, gid=100, mode=0o775)
            ops_u.make_dir_path("/tmp/upg_dir/home",
                                uid=1000,
                                gid=100,
                                mode=0o775)
            ufd = open_verified_home_root(
                "/tmp/upg_dir/home",
                1000,
                ops=ops_u,
                allow_sticky_tmp_parent=True,
                resolve_strict_fn=lambda p: p,
            )
            ops_u.close(ufd)
            with self.assertRaises(EmuCliError) as ec:
                open_verified_home_root(
                    "/tmp/upg_dir/home",
                    1000,
                    ops=ops_u,
                    allow_sticky_tmp_parent=False,
                    resolve_strict_fn=lambda p: p,
                )
            self.assertEqual(ec.exception.error_code, "HOME_ANCESTOR_WRITABLE")
            ops_u.make_dir_path("/tmp/upg_dir/ww",
                                uid=1000,
                                gid=100,
                                mode=0o777)
            ops_u.make_dir_path("/tmp/upg_dir/ww/home",
                                uid=1000,
                                gid=100,
                                mode=0o755)
            with self.assertRaises(EmuCliError) as ec:
                open_verified_home_root(
                    "/tmp/upg_dir/ww/home",
                    1000,
                    ops=ops_u,
                    allow_sticky_tmp_parent=True,
                    resolve_strict_fn=lambda p: p,
                )
            self.assertEqual(ec.exception.error_code, "HOME_ANCESTOR_WRITABLE")

    def test_posix_read_copytree_chmod_hardening_and_win_reparse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # #3 & #7: read_file_at + chmod_entry_at O_NONBLOCK, ELOOP, fstat, and dropped creds.
            sw = _RecordingCredentialSwitcher(euid=0, egid=0)
            ops = _InMemoryPosixOps(sw)
            ops.make_dir_path("/home", uid=0, mode=0o755)
            hnode = ops.make_dir_path("/home/alice",
                                      uid=1000,
                                      gid=100,
                                      mode=0o755)
            hnode.children["data.txt"] = _Node(kind="file",
                                               uid=1000,
                                               gid=100,
                                               mode=0o644,
                                               ino=701,
                                               data=b"ok")
            hnode.children["fifo"] = _Node(
                kind="fifo",
                uid=1000,
                gid=100,
                mode=0o600,
                ino=702,
            )
            hnode.children["foreign"] = _Node(kind="file",
                                              uid=9999,
                                              gid=0,
                                              mode=0o644,
                                              ino=703,
                                              data=b"no")
            pfd = ops.open_dir("/home/alice", O_RDONLY | O_DIRECTORY)
            ctx = PosixFsCtx(
                uid=1000,
                gid=100,
                ops=ops,
                switcher=sw,
                cred_state=make_dropped_euid_state(),
                active_count_fn=lambda: 1,
            )
            open_flags: list[tuple[int, int]] = []
            orig_open_file = ops.open_file

            def _rec_open_file(name: str, flags: int, mode: int,
                               dir_fd: int) -> int:
                open_flags.append((flags, sw.euid))
                return orig_open_file(name, flags, mode, dir_fd)

            with patch.object(ops, "open_file", side_effect=_rec_open_file):
                got = read_file_at(pfd,
                                   "data.txt",
                                   ctx,
                                   label="data.txt",
                                   escalated=True)
            self.assertEqual(got, b"ok")
            self.assertEqual(open_flags,
                             [(O_RDONLY | O_NOFOLLOW | O_NONBLOCK, 1000)])

            with self.assertRaises(EmuCliError) as ec:
                read_file_at(pfd, "fifo", ctx, label="fifo")
            self.assertEqual(ec.exception.error_code, "TARGET_NOT_REGULAR_FILE")

            with self.assertRaises(EmuCliError) as ec:
                read_file_at(pfd, "foreign", ctx, label="foreign")
            self.assertEqual(ec.exception.error_code, "TARGET_UNTRUSTED_OWNER")

            # Swap leaf to symlink during open_file -> SYMLINK_TRAVERSAL_REFUSED.
            ops.hooks["open_file"] = lambda *_a: (_ for _ in ()).throw(
                OSError(errno.ELOOP, "raced"))
            with self.assertRaises(EmuCliError) as ec:
                read_file_at(pfd, "data.txt", ctx, label="data.txt")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            with self.assertRaises(EmuCliError) as ec:
                chmod_entry_at(pfd, "data.txt", 0o600, ctx, label="data.txt")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            ops.hooks.clear()

            # fstat swap to untrusted uid before read_all / fchmod.
            orig_fstat = ops.fstat
            with patch.object(
                    ops,
                    "fstat",
                    side_effect=lambda fd: _FakeStat(stat.S_IFREG | 0o644,
                                                     st_uid=9999),
            ):
                with self.assertRaises(EmuCliError) as ec:
                    read_file_at(pfd, "data.txt", ctx, label="data.txt")
                self.assertEqual(ec.exception.error_code,
                                 "TARGET_UNTRUSTED_OWNER")
                with self.assertRaises(EmuCliError) as ec:
                    chmod_entry_at(pfd,
                                   "data.txt",
                                   0o600,
                                   ctx,
                                   label="data.txt")
                self.assertEqual(ec.exception.error_code,
                                 "TARGET_UNTRUSTED_OWNER")

            # fstat owner swap from uid=0 (lstat) to uid=1000 (fstat) drops creds for fchmod.
            hnode.children["owned0"] = _Node(kind="file",
                                             uid=0,
                                             gid=0,
                                             mode=0o644,
                                             ino=704)
            fchmod_euids: list[int] = []
            ops.hooks["fchmod"] = lambda *_a: fchmod_euids.append(sw.euid)

            def _swap_to_1000(fd: int) -> _FakeStat:
                st = orig_fstat(fd)
                return _FakeStat(stat.S_IFREG | 0o644,
                                 st_uid=1000,
                                 st_ino=st.st_ino,
                                 st_dev=st.st_dev)

            with patch.object(ops, "fstat", side_effect=_swap_to_1000):
                chmod_entry_at(pfd, "owned0", 0o600, ctx, label="owned0")
            self.assertEqual(fchmod_euids, [1000])
            ops.hooks.clear()

            # #6: copytree_at drops creds on source reads and fails closed.
            src_dir = root / "copy_src"
            src_dir.mkdir()
            (src_dir / "a.txt").write_text("hello", encoding="utf-8")
            read_euids: list[int] = []
            orig_rb = Path.read_bytes

            def _rec_rb(self_p: Path) -> bytes:
                if self_p == src_dir / "a.txt":
                    read_euids.append(sw.euid)
                return orig_rb(self_p)

            with patch.object(Path, "read_bytes", _rec_rb):
                copytree_at(src_dir, pfd, "copied", ctx)
            self.assertEqual(read_euids, [1000])
            mt_ctx = PosixFsCtx(
                uid=1000,
                gid=100,
                ops=ops,
                switcher=sw,
                cred_state=make_dropped_euid_state(),
                active_count_fn=lambda: 2,
            )
            with self.assertRaises(EmuCliError) as ec:
                copytree_at(src_dir, pfd, "copied_fail", mt_ctx)
            self.assertEqual(ec.exception.error_code,
                             "MULTITHREADED_CREDENTIAL_DROP")
            ops.close(pfd)

            # #8 & #9: WindowsStandardUserFs exclusive tmp ('xb') & reparse checks.
            whome = root / "whome"
            whome.mkdir()
            wfs = WindowsStandardUserFs(
                TargetUserIdentity(0, 0, "w", whome, False, "win32"))
            outside_w = root / "outside_w"
            outside_w.mkdir()
            (outside_w / "secret.txt").write_text("sec", encoding="utf-8")
            (whome / "leaf_lnk").symlink_to(outside_w)
            (whome / "file_lnk").symlink_to(outside_w / "secret.txt")
            with self.assertRaises(EmuCliError) as ec:
                wfs.copytree(src_dir, whome / "leaf_lnk", dirs_exist_ok=True)
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            with self.assertRaises(EmuCliError) as ec:
                wfs.chmod(whome / "file_lnk", 0o600)
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            with self.assertRaises(EmuCliError) as ec:
                wfs.read_bytes(whome / "file_lnk")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")
            with self.assertRaises(EmuCliError) as ec:
                wfs.listdir(whome / "leaf_lnk")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")

            # #8: atomic_write_bytes refuses pre-existing symlink at tmp_path via 'xb'.
            with patch("install.user_home_win.next", return_value=99999):
                pre_tmp = (whome / f".t.txt.{os.getpid()}."
                           f"{threading.get_ident()}.99999.tmp")
                pre_tmp.symlink_to(outside_w / "secret.txt")
                with self.assertRaises(FileExistsError):
                    wfs.atomic_write_bytes(whome / "t.txt", b"data")
                self.assertTrue(pre_tmp.is_symlink())
                self.assertEqual((outside_w / "secret.txt").read_text(), "sec")

            # #9: rmtree uses os.rmdir on directory junction (S_ISDIR + reparse),
            # and unlink PermissionError skips os.chmod on reparse/symlink.
            with patch("install.user_home_win.os.lstat",
                       return_value=_FakeStat(
                           stat.S_IFDIR | 0o755,
                           st_file_attributes=0x0400)), patch(
                               "install.user_home_win.os.rmdir") as mock_rmdir:
                wfs.rmtree(whome / "junc_dir")
                mock_rmdir.assert_called_once_with(whome / "junc_dir")

            with patch.object(Path, "unlink", side_effect=PermissionError(
                    "ro")), patch("install.user_home_win.os.chmod") as m_chmod:
                with self.assertRaises(PermissionError):
                    wfs.unlink(whome / "file_lnk")
                m_chmod.assert_not_called()

    def test_supplementary_groups_read_external_and_adapter_drop(self) -> None:
        """Covers group-vector switching, `read_external_bytes`, and docstrings."""
        import ast
        from dataclasses import replace as dc_replace
        from install.user_home_posix_ops import run_with_dropped_creds

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            plugin_src = outside / "plugin.json"
            plugin_src.write_bytes(b'{"name":"demo"}\n')
            src_tree = outside / "tree"
            src_tree.mkdir()
            (src_tree / "item.txt").write_text("payload", encoding="utf-8")

            # Auto-resolution via resolve_bounded_supplementary_groups under sudo.
            sw = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
            ops = _InMemoryPosixOps(sw)
            ops.make_dir_path("/home", uid=0, mode=0o755)
            hnode = ops.make_dir_path("/home/alice",
                                      uid=1000,
                                      gid=100,
                                      mode=0o755)
            hnode.children["inside.txt"] = _Node(kind="file",
                                                 uid=1000,
                                                 gid=100,
                                                 mode=0o644,
                                                 ino=801,
                                                 data=b"in-home")
            hnode.children["link_secret"] = _Node(kind="symlink",
                                                  uid=1000,
                                                  gid=100,
                                                  mode=0o777,
                                                  ino=802,
                                                  target=str(plugin_src))
            sudo_ident = TargetUserIdentity(
                uid=1000,
                gid=100,
                username="alice",
                home_dir=Path("/home/alice"),
                is_sudo_escalated=True,
                platform_name="linux",
            )
            with patch(
                    "install.user_home_identity._default_getgrouplist",
                    return_value=[100, 250, 500],
            ), patch(
                    "install.user_home_creds._default_sysconf",
                    return_value=64,
            ):
                sudo_ufs = PosixDirFdUserFs(
                    sudo_ident,
                    ops=ops,
                    switcher=sw,
                    active_count_fn=lambda: 1,
                    resolve_strict_fn=lambda p: p,
                )

            self.assertIsInstance(sudo_ufs, user_home_fs.UserHomeFs)
            self.assertEqual(sudo_ufs._ctx.supplementary_groups,
                             (100, 250, 500))

            # In-home read_external_bytes routes through read_bytes (no symlinks).
            self.assertEqual(
                sudo_ufs.read_external_bytes(Path("/home/alice/inside.txt")),
                b"in-home",
            )
            with self.assertRaises(EmuCliError) as ec:
                sudo_ufs.read_external_bytes(Path("/home/alice/link_secret"))
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")

            # Outside-home read_external_bytes drops groups/egid/euid cleanly.
            sw.calls.clear()
            sw.call_euids.clear()
            observed: list[tuple[int, int, list[int]]] = []
            orig_rb = Path.read_bytes

            def _rec_rb(self_p: Path) -> bytes:
                if self_p in (plugin_src, src_tree / "item.txt"):
                    observed.append((sw.euid, sw.egid, list(sw.groups)))
                return orig_rb(self_p)

            with patch.object(Path, "read_bytes", _rec_rb):
                self.assertEqual(
                    sudo_ufs.read_external_bytes(plugin_src),
                    b'{"name":"demo"}\n',
                )
            self.assertEqual(observed, [(1000, 100, [100, 250, 500])])
            self.assertEqual(
                sw.calls,
                [
                    ("getgroups", [0]),
                    ("setgroups", [100, 250, 500]),
                    ("setegid", 100),
                    ("seteuid", 1000),
                    ("seteuid", 0),
                    ("setegid", 0),
                    ("setgroups", [0]),
                ],
            )
            self.assertEqual(
                [
                    e for op, e in sw.call_euids
                    if op in ("setgroups", "setegid")
                ],
                [0, 0, 0, 0],
            )

            # build_plugin_bundle_fs_adapter drops creds on out-of-home read_bytes
            # BOTH with fallback_fs=None AND with fallback_fs=DEFAULT_FS.
            for fb in (None, plugin_bundle.DEFAULT_FS):
                observed.clear()
                sw.calls.clear()
                with patch.object(Path, "read_bytes", _rec_rb):
                    adapter = build_plugin_bundle_fs_adapter(sudo_ufs,
                                                             fallback_fs=fb)
                    data = adapter.read_bytes(plugin_src)
                self.assertEqual(data, b'{"name":"demo"}\n')
                self.assertEqual(observed, [(1000, 100, [100, 250, 500])])
                self.assertEqual(
                    sw.calls,
                    [
                        ("getgroups", [0]),
                        ("setgroups", [100, 250, 500]),
                        ("setegid", 100),
                        ("seteuid", 1000),
                        ("seteuid", 0),
                        ("setegid", 0),
                        ("setgroups", [0]),
                    ],
                )

            # Custom fallback_fs.read_bytes override is preserved (e.g. fault injection).
            custom_calls: list[Path] = []
            custom_fb = dc_replace(
                plugin_bundle.DEFAULT_FS,
                read_bytes=lambda p: (custom_calls.append(p) or b"custom"),
            )
            custom_adapter = build_plugin_bundle_fs_adapter(
                sudo_ufs, fallback_fs=custom_fb)
            self.assertEqual(custom_adapter.read_bytes(plugin_src), b"custom")
            self.assertEqual(custom_calls, [plugin_src])

            # copy_file and copytree drop supplementary groups to [100, 250, 500].
            observed.clear()
            with patch.object(Path, "read_bytes", _rec_rb):
                sudo_ufs.copy_file(plugin_src, Path("/home/alice/copied.json"))
                sudo_ufs.copytree(src_tree, Path("/home/alice/copied_tree"))
            self.assertEqual(
                observed,
                [(1000, 100, [100, 250, 500]), (1000, 100, [100, 250, 500])],
            )
            self.assertEqual(sw.groups, [0])

            # Out-of-home reads fail closed when setgroups raises PermissionError.
            sw.fail_setgroups = lambda _g: PermissionError(
                errno.EPERM, "setgroups denied")
            with self.assertRaises(PermissionError):
                sudo_ufs.read_external_bytes(plugin_src)
            with self.assertRaises(PermissionError):
                build_plugin_bundle_fs_adapter(sudo_ufs).read_bytes(plugin_src)
            with self.assertRaises(PermissionError):
                sudo_ufs.copy_file(plugin_src, Path("/home/alice/never.json"))
            with self.assertRaises(PermissionError):
                sudo_ufs.copytree(src_tree, Path("/home/alice/never_tree"))
            sw.fail_setgroups = None

            # run_with_dropped_creds falls back cleanly on userns setgroups EPERM.
            sw_fb = _RecordingCredentialSwitcher(euid=0, egid=0, groups=[0])
            sw_fb.fail_setgroups = lambda _g: PermissionError(
                errno.EPERM, "userns deny")
            ran = run_with_dropped_creds(
                1000,
                100,
                switcher=sw_fb,
                cred_state=make_dropped_euid_state(),
                active_count_fn=lambda: 1,
                fn=lambda: "dropped",
                fallback_fn=lambda: "fallback",
                target_groups=(100, 250),
            )
            self.assertEqual(ran, "fallback")

            # WindowsStandardUserFs also satisfies UserHomeFs + read_external_bytes.
            win_home = root / "winhome"
            win_home.mkdir()
            (win_home / "ok.txt").write_bytes(b"win-in")
            (win_home / "lnk").symlink_to(plugin_src)
            wfs = WindowsStandardUserFs(
                TargetUserIdentity(0, 0, "w", win_home, False, "win32"))
            self.assertIsInstance(wfs, user_home_fs.UserHomeFs)
            self.assertEqual(wfs.read_external_bytes(win_home / "ok.txt"),
                             b"win-in")
            self.assertEqual(wfs.read_external_bytes(plugin_src),
                             b'{"name":"demo"}\n')
            with self.assertRaises(EmuCliError) as ec:
                wfs.read_external_bytes(win_home / "lnk")
            self.assertEqual(ec.exception.error_code,
                             "SYMLINK_TRAVERSAL_REFUSED")

            # Public method docstrings on UserHomeFs, PosixDirFdUserFs,
            # WindowsStandardUserFs, CredentialSwitcher, PosixCredentialSwitcher.
            install_dir = Path(user_home_fs.__file__).resolve().parent
            for fname, cls_name in (
                ("user_home_fs.py", "UserHomeFs"),
                ("user_home_posix.py", "PosixDirFdUserFs"),
                ("user_home_win.py", "WindowsStandardUserFs"),
                ("user_home_creds.py", "CredentialSwitcher"),
                ("user_home_creds.py", "PosixCredentialSwitcher"),
            ):
                tree = ast.parse(
                    (install_dir / fname).read_text(encoding="utf-8"))
                cls_node = next(
                    n for n in tree.body
                    if isinstance(n, ast.ClassDef) and n.name == cls_name)
                missing = [
                    n.name
                    for n in cls_node.body
                    if isinstance(n, ast.FunctionDef) and not n.name.startswith(
                        "_") and not (ast.get_docstring(n) or "").strip()
                ]
                self.assertEqual(
                    missing, [],
                    f"{fname}:{cls_name} missing docstrings: {missing}")

            # installer_fs_ops must not reach into private user_fs._cred_state / _ctx.
            fs_ops_src = (install_dir /
                          "installer_fs_ops.py").read_text(encoding="utf-8")
            self.assertNotIn("_cred_state", fs_ops_src)
            self.assertNotIn("._ctx", fs_ops_src)
            self.assertNotIn('"_ctx"', fs_ops_src)

    def test_drop_to_restores_oversized_group_vector_like_macos(self) -> None:
        oversized = list(range(10, 30))  # 20 distinct GIDs (> macOS cap 16)
        expected_16 = [0, *range(10, 25)]

        # On darwin, pre-clamps directly to 16 entries with orig_egid (0) first.
        sw_mac = _RecordingCredentialSwitcher(euid=0, egid=0, groups=oversized)
        sw_mac.fail_setgroups = lambda g: (ValueError("too many groups")
                                           if len(g) > 16 else None)
        state_mac = make_dropped_euid_state()
        with state_mac.drop_to(
                1000,
                200,
                switcher=sw_mac,
                target_groups=(200,),
                active_count_fn=lambda: 1,
                platform_name="darwin",
                sysconf_fn=lambda _n: 16,
        ) as dropped:
            self.assertTrue(dropped)
        self.assertEqual(sw_mac.groups, expected_16)
        set_calls = [val for op, val in sw_mac.calls if op == "setgroups"]
        self.assertEqual(set_calls, [[200], expected_16])

        # Also verifies rollback on setegid error restores the clamped vector.
        sw_rb = _RecordingCredentialSwitcher(euid=0, egid=0, groups=oversized)
        sw_rb.fail_setegid = lambda _g: PermissionError(errno.EPERM, "gid")
        sw_rb.fail_setgroups = lambda g: (OSError(errno.EINVAL, "too many")
                                          if len(g) > 16 else None)
        with self.assertRaises(PermissionError):
            with make_dropped_euid_state().drop_to(
                    1000,
                    200,
                    switcher=sw_rb,
                    target_groups=(200,),
                    active_count_fn=lambda: 1,
                    platform_name="linux",
            ):
                pass
        self.assertEqual(sw_rb.groups, expected_16)

        # Even without platform_name="darwin", ValueError / EINVAL > 16 clamps.
        for label, mk_exc in (
            ("value_error", lambda: ValueError("too many groups")),
            ("einval", lambda: OSError(errno.EINVAL, "too many groups")),
        ):
            with self.subTest(err=label):
                sw = _RecordingCredentialSwitcher(euid=0,
                                                  egid=0,
                                                  groups=oversized)
                sw.fail_setgroups = lambda g, mk=mk_exc: (mk()
                                                          if len(g) > 16 else
                                                          None)
                with make_dropped_euid_state().drop_to(
                        1000,
                        200,
                        switcher=sw,
                        target_groups=(200,),
                        active_count_fn=lambda: 1,
                        platform_name="linux",
                ):
                    pass
                self.assertEqual(sw.groups, expected_16)

        # EPERM on a 20-group restore must NOT fall back to clamping; fail closed.
        sw_perm = _RecordingCredentialSwitcher(euid=0, egid=0, groups=oversized)
        sw_perm.fail_setgroups = lambda g: (PermissionError(
            errno.EPERM, "denied") if len(g) > 16 else None)
        with self.assertRaises(EmuCliError) as ec:
            with make_dropped_euid_state().drop_to(
                    1000,
                    200,
                    switcher=sw_perm,
                    target_groups=(200,),
                    active_count_fn=lambda: 1,
                    platform_name="linux",
            ):
                pass
        self.assertEqual(ec.exception.error_code, "CREDENTIAL_RESTORE_FAILED")
        self.assertEqual(
            [val for op, val in sw_perm.calls if op == "setgroups"],
            [[200], oversized],
        )


if __name__ == "__main__":
    unittest.main()
