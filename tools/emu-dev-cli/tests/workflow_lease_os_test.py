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
"""Unit tests for `lib.workflow_lease_os` OS locking, writes, and PID probes."""

from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, NamedTuple
import unittest
from unittest import mock

from core.process import FakeProcessRunner
from lib import workflow_lease_os as lease_os_mod


class _WinPidCase(NamedTuple):
    """Named scenario for Windows `OpenProcess`/`GetExitCodeProcess` probing."""

    label: str
    handle: int
    last_error: int
    exit_code: int
    exit_ok: int
    expected_alive: bool | None


class _FakeMsvcrt:
    """Minimal explicit fake for Windows `msvcrt` file locking."""

    LK_NBLCK = 2
    LK_UNLCK = 0

    def __init__(self, *, fail_lock: bool = False) -> None:
        self.calls: list[tuple[int, int, int]] = []
        self._fail_lock = fail_lock

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        self.calls.append((fd, mode, nbytes))
        if self._fail_lock and mode == self.LK_NBLCK:
            raise OSError("locked")


class _FakeWinCallable:
    """Minimal callable stub supporting `restype`/`argtypes` attributes."""

    def __init__(self, fn: Any) -> None:
        self._fn = fn
        self.restype: Any = None
        self.argtypes: Any = None

    def __call__(self, *args: Any) -> Any:
        return self._fn(*args)


class _FakeKernel32:
    """Minimal explicit fake for Windows `kernel32` process liveness calls."""

    def __init__(
        self,
        *,
        handle: int,
        exit_code: int = 259,
        exit_ok: int = 1,
        open_raises: Exception | None = None,
    ) -> None:
        self.closed_handles: list[int] = []
        self.OpenProcess = _FakeWinCallable(
            lambda _access, _inherit, _pid: self._open(handle, open_raises))
        self.GetExitCodeProcess = _FakeWinCallable(
            lambda _h, code_ptr: self._write_exit_code(code_ptr, exit_code,
                                                       exit_ok))
        self.CloseHandle = _FakeWinCallable(self._close_handle)

    @staticmethod
    def _open(handle: int, open_raises: Exception | None) -> int:
        if open_raises is not None:
            raise open_raises
        return handle

    @staticmethod
    def _write_exit_code(code_ptr: Any, exit_code: int, exit_ok: int) -> int:
        if exit_ok:
            code_ptr._obj.value = exit_code
        return exit_ok

    def _close_handle(self, handle: int) -> int:
        self.closed_handles.append(handle)
        return 1


class _FakeCtypesModule:
    """Minimal explicit fake for `ctypes` Win32 process-query surface."""

    c_int = ctypes.c_int
    c_void_p = ctypes.c_void_p
    c_ulong = ctypes.c_ulong
    POINTER = staticmethod(ctypes.POINTER)
    byref = staticmethod(ctypes.byref)

    def __init__(self, kernel32: _FakeKernel32, *, last_error: int = 0) -> None:
        self._kernel32 = kernel32
        self._last_error = last_error

    def WinDLL(self,
               _name: str,
               *,
               use_last_error: bool = False) -> _FakeKernel32:
        if not use_last_error:
            raise ValueError("use_last_error must be True")
        return self._kernel32

    def get_last_error(self) -> int:
        return self._last_error


class WorkflowLeaseOsTest(unittest.TestCase):
    """Covers `workflow_lease_os` primitives, atomic writes, and PID probes."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="wss_os_test_")
        self.addCleanup(tmp.cleanup)
        self.tmp_dir = Path(tmp.name)

    def test_companion_path_generates_sibling_paths(self) -> None:
        state_file = self.tmp_dir / "wf" / "STATE-sess1.yaml"
        self.assertEqual(
            lease_os_mod.companion_path(state_file,
                                        lease_os_mod.RUN_LOCK_SUFFIX),
            self.tmp_dir / "wf" / "STATE-sess1.run.lock",
        )
        self.assertEqual(
            lease_os_mod.companion_path(state_file, lease_os_mod.LEASE_SUFFIX),
            self.tmp_dir / "wf" / "STATE-sess1.lease.json",
        )

    def test_chmod_private_sets_0600_on_posix_and_noops_on_win32(self) -> None:
        target = self.tmp_dir / "secret.txt"
        target.write_text("hi", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(target, 0o644)
            lease_os_mod.chmod_private(target)
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)

        with mock.patch.object(lease_os_mod.sys, "platform",
                               "win32"), mock.patch.object(
                                   lease_os_mod.os, "chmod") as chmod_mock:
            lease_os_mod.chmod_private(target)
        chmod_mock.assert_not_called()

    def test_open_lock_fd_create_non_inheritable_and_error_cleanup(
            self) -> None:
        missing = self.tmp_dir / "STATE-missing.run.lock"
        with self.assertRaises(FileNotFoundError):
            lease_os_mod.open_lock_fd(missing, create=False)

        fd = lease_os_mod.open_lock_fd(missing, create=True)
        try:
            self.assertFalse(os.get_inheritable(fd))
        finally:
            os.close(fd)
        self.assertTrue(missing.is_file())

        closed_fds: list[int] = []
        real_close = os.close

        def _record_close(target_fd: int) -> None:
            closed_fds.append(target_fd)
            real_close(target_fd)

        with mock.patch.object(
                lease_os_mod.os,
                "set_inheritable",
                side_effect=OSError("bad fd"),
        ), mock.patch.object(lease_os_mod.os,
                             "close",
                             side_effect=_record_close):
            with self.assertRaisesRegex(OSError, "bad fd"):
                lease_os_mod.open_lock_fd(missing, create=False)
        self.assertEqual(len(closed_fds), 1)

    def test_coerce_non_negative_int_clamping_strict_and_allow_none(
            self) -> None:
        for raw, expected in (
            (0, 0),
            (42, 42),
            ("0", 0),
            (" 123 ", 123),
        ):
            self.assertEqual(lease_os_mod.coerce_non_negative_int(raw),
                             expected)
            self.assertEqual(
                lease_os_mod.coerce_non_negative_int(raw, strict=True),
                expected,
            )

        self.assertEqual(
            lease_os_mod.coerce_non_negative_int(None,
                                                 strict=True,
                                                 allow_none=True),
            0,
        )
        with self.assertRaises(ValueError):
            lease_os_mod.coerce_non_negative_int(None,
                                                 strict=True,
                                                 allow_none=False)

        for invalid in (
                None,
                True,
                False,
                -1,
                "-5",
                "+5",
                1.5,
                float("inf"),
                float("nan"),
                "abc",
                "²",
            [],
        ):
            self.assertEqual(
                lease_os_mod.coerce_non_negative_int(invalid),
                0,
                msg=f"invalid={invalid!r}",
            )
            if invalid is not None:
                with self.assertRaises(ValueError, msg=f"invalid={invalid!r}"):
                    lease_os_mod.coerce_non_negative_int(invalid, strict=True)

    def test_atomic_write_file_0600_records_committed_stat_after_replace(
        self,) -> None:
        target = self.tmp_dir / "nested" / "STATE-stat.txt"
        with lease_os_mod.atomic_write_file_0600(target) as writer:
            self.assertIsNone(writer.committed_stat)
            writer.file.write("hello world\n")
        self.assertIsNotNone(writer.committed_stat)
        disk_stat = os.stat(target)
        assert writer.committed_stat is not None
        self.assertEqual(writer.committed_stat.st_mtime_ns,
                         disk_stat.st_mtime_ns)
        self.assertEqual(writer.committed_stat.st_size, disk_stat.st_size)
        if sys.platform != "win32":
            self.assertEqual(disk_stat.st_mode & 0o777, 0o600)

    def test_atomic_write_json_0600_persists_with_restricted_mode(self) -> None:
        target = self.tmp_dir / "nested" / "STATE-s1.summary.json"
        lease_os_mod.atomic_write_json_0600(target, {
            "state": "RUNNING",
            "step": 0
        })
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8")),
            {
                "state": "RUNNING",
                "step": 0
            },
        )
        if sys.platform != "win32":
            self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)

    def test_atomic_write_file_0600_cleans_up_temp_file_on_replace_failure(
        self,) -> None:
        target = self.tmp_dir / "nested" / "STATE-fail.json"
        captured_writer: list[lease_os_mod.AtomicFileWrite] = []
        with mock.patch.object(lease_os_mod.os,
                               "replace",
                               side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                with lease_os_mod.atomic_write_file_0600(target) as writer:
                    captured_writer.append(writer)
                    writer.file.write('{"ok": true}')
        self.assertEqual(len(captured_writer), 1)
        self.assertIsNone(captured_writer[0].committed_stat)
        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.iterdir()), [])

    def test_lease_metadata_round_trip_and_invalid_numeric_clamping(
        self,) -> None:
        meta = lease_os_mod.LeaseMetadata(
            session_id="s1",
            runner_pid=1234,
            proc_start_identity="tok-1",
            acquired_at_ns=500,
        )
        self.assertEqual(lease_os_mod.LeaseMetadata.from_dict(meta.to_dict()),
                         meta)
        self.assertEqual(
            lease_os_mod.LeaseMetadata.from_dict(None),
            lease_os_mod.LeaseMetadata(session_id="", runner_pid=None),
        )
        clamped = lease_os_mod.LeaseMetadata.from_dict({
            "session_id": "s2",
            "runner_pid": True,
            "proc_start_identity": None,
            "acquired_at_ns": float("inf"),
        })
        self.assertIsNone(clamped.runner_pid)
        self.assertEqual(clamped.acquired_at_ns, 0)
        self.assertEqual(
            lease_os_mod.LeaseMetadata.from_dict({
                "runner_pid": 5,
                "acquired_at_ns": -10
            }).acquired_at_ns,
            0,
        )

    def test_get_process_start_identity_for_darwin_windows_and_non_positive_pid(
        self,) -> None:
        self.assertEqual(lease_os_mod.get_process_start_identity(0), "")

        fake_runner = FakeProcessRunner()
        fake_runner.queue_response(stdout="  Mon Nov 18 10:20:30 2026\n")
        with mock.patch.object(lease_os_mod.sys, "platform", "darwin"):
            self.assertEqual(
                lease_os_mod.get_process_start_identity(
                    4242, process_runner=fake_runner),
                "Mon Nov 18 10:20:30 2026",
            )
        self.assertEqual(fake_runner.calls[0].args,
                         ("ps", "-p", "4242", "-o", "lstart="))

        with mock.patch.object(lease_os_mod.sys, "platform", "win32"):
            self.assertEqual(lease_os_mod.get_process_start_identity(4242), "")

    def test_linux_proc_stat_handles_non_utf8_zombie_and_malformed(
        self,) -> None:
        real_read_text = Path.read_text
        non_utf8_stat = (b"777 (bad\xff)name) S " +
                         b" ".join(str(i).encode() for i in range(4, 22)) +
                         b" 987654 0\n").decode("utf-8", errors="replace")
        zombie_stat = ("888 (zproc) Z " +
                       " ".join(str(i) for i in range(4, 22)) + " 555555 0\n")
        malformed_stat = "999 malformed_without_paren\n"

        def _fake_read_text(path_self: Path,
                            encoding: str = "utf-8",
                            errors: str = "strict") -> str:
            if str(path_self) == "/proc/777/stat":
                self.assertEqual(errors, "replace")
                return non_utf8_stat
            if str(path_self) == "/proc/888/stat":
                return zombie_stat
            if str(path_self) == "/proc/999/stat":
                return malformed_stat
            return real_read_text(path_self, encoding=encoding, errors=errors)

        with mock.patch.object(lease_os_mod.sys, "platform",
                               "linux"), mock.patch.object(
                                   Path, "read_text", _fake_read_text):
            self.assertEqual(lease_os_mod.get_process_start_identity(777),
                             "987654")
            self.assertEqual(lease_os_mod.get_process_start_identity(888), "")
            self.assertEqual(lease_os_mod.get_process_start_identity(999), "")
            self.assertFalse(lease_os_mod.is_pid_alive(888))

    def test_is_pid_alive_windows_openprocess_matrix(self) -> None:
        cases = [
            _WinPidCase("access_denied_is_live", 0, 5, 0, 0, True),
            _WinPidCase("invalid_param_is_dead", 0, 87, 0, 0, False),
            _WinPidCase("unknown_err_fails_safe", 0, 6, 0, 0, None),
            _WinPidCase("still_active_is_live", 101, 0, 259, 1, True),
            _WinPidCase("exited_code_is_dead", 102, 0, 0, 1, False),
            _WinPidCase("exit_query_failed_fails_safe", 103, 0, 0, 0, None),
        ]
        for case in cases:
            with self.subTest(case=case.label):
                k32 = _FakeKernel32(
                    handle=case.handle,
                    exit_code=case.exit_code,
                    exit_ok=case.exit_ok,
                )
                fake_ctypes = _FakeCtypesModule(k32, last_error=case.last_error)
                with mock.patch.object(lease_os_mod.sys, "platform",
                                       "win32"), mock.patch.dict(
                                           sys.modules,
                                           {"ctypes": fake_ctypes}):
                    self.assertIs(lease_os_mod.is_pid_alive(4242),
                                  case.expected_alive)
                if case.handle:
                    self.assertEqual(k32.closed_handles, [case.handle])

    def test_is_pid_alive_windows_overflow_and_missing_ctypes(self) -> None:
        k32_overflow = _FakeKernel32(handle=0,
                                     open_raises=OverflowError("overflow"))
        with mock.patch.object(lease_os_mod.sys, "platform",
                               "win32"), mock.patch.dict(
                                   sys.modules,
                                   {"ctypes": _FakeCtypesModule(k32_overflow)}):
            self.assertFalse(lease_os_mod.is_pid_alive(4242))

        with mock.patch.object(lease_os_mod.sys, "platform",
                               "win32"), mock.patch.dict(
                                   sys.modules, {"ctypes": None}):
            self.assertIsNone(lease_os_mod.is_pid_alive(4242))

        with mock.patch.object(lease_os_mod.sys, "platform", "win32"):
            self.assertFalse(lease_os_mod.is_pid_alive(0x1_0000_0000))

    def test_is_pid_alive_posix_kill_and_non_positive_pid(self) -> None:
        self.assertFalse(lease_os_mod.is_pid_alive(0))
        self.assertFalse(lease_os_mod.is_pid_alive(-10))
        with mock.patch.object(lease_os_mod.sys, "platform", "darwin"):
            with mock.patch.object(lease_os_mod.os, "kill", return_value=None):
                self.assertTrue(lease_os_mod.is_pid_alive(55))
            with mock.patch.object(lease_os_mod.os,
                                   "kill",
                                   side_effect=PermissionError()):
                self.assertTrue(lease_os_mod.is_pid_alive(55))
            with mock.patch.object(lease_os_mod.os,
                                   "kill",
                                   side_effect=OSError(errno.EIO, "io")):
                self.assertIsNone(lease_os_mod.is_pid_alive(55))
            with mock.patch.object(lease_os_mod.os,
                                   "kill",
                                   side_effect=ProcessLookupError()):
                self.assertFalse(lease_os_mod.is_pid_alive(55))
            with mock.patch.object(lease_os_mod.os,
                                   "kill",
                                   side_effect=OverflowError()):
                self.assertFalse(lease_os_mod.is_pid_alive(55))

    def test_flock_fd_raises_ebadf_on_invalid_posix_descriptor(self) -> None:
        if sys.platform == "win32":
            self.skipTest("POSIX flock semantics only")
        with self.assertRaises(OSError) as err_ctx:
            lease_os_mod.flock_fd(999_999, acquire=True)
        self.assertEqual(err_ctx.exception.errno, errno.EBADF)
        self.assertFalse(lease_os_mod.flock_fd(999_999, acquire=False))

    def test_flock_fd_windows_msvcrt_acquire_release_and_contention(
        self,) -> None:
        fake_msvcrt_ok = _FakeMsvcrt(fail_lock=False)
        fake_msvcrt_busy = _FakeMsvcrt(fail_lock=True)
        lock_file = self.tmp_dir / "win.lock"
        lock_file.write_bytes(b"\x00")
        fd = os.open(str(lock_file), os.O_RDWR)
        self.addCleanup(os.close, fd)

        with mock.patch.object(lease_os_mod.sys, "platform",
                               "win32"), mock.patch.dict(
                                   sys.modules, {"msvcrt": fake_msvcrt_ok}):
            self.assertTrue(lease_os_mod.flock_fd(fd, acquire=True))
            self.assertTrue(lease_os_mod.flock_fd(fd, acquire=False))
        self.assertEqual(
            fake_msvcrt_ok.calls,
            [
                (fd, fake_msvcrt_ok.LK_NBLCK, 1),
                (fd, fake_msvcrt_ok.LK_UNLCK, 1),
            ],
        )

        with mock.patch.object(lease_os_mod.sys, "platform",
                               "win32"), mock.patch.dict(
                                   sys.modules, {"msvcrt": fake_msvcrt_busy}):
            self.assertFalse(lease_os_mod.flock_fd(fd, acquire=True))


if __name__ == "__main__":
    unittest.main()
