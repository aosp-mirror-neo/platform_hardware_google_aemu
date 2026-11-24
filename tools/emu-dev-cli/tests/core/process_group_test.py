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
"""Unit and integration tests for `core.process_group` (100% cov)."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from core.errors import UsageError
from core.process import FakeProcessRunner, TIMEOUT_EXIT_CODE
from core.process_group import (
    POSIX_DRAIN_TIMEOUT_SEC,
    ProcessGroupOutcome,
    TASKKILL_TIMEOUT_SEC,
    WINDOWS_CREATE_NEW_PROCESS_GROUP,
    WINDOWS_DRAIN_TIMEOUT_SEC,
    _coerce_text,
    _kill_posix_group,
    _kill_windows_tree,
    _valid_pid,
    normalize_command_args,
    normalize_cwd,
    run_in_process_group,
)


def _is_pid_alive(pid: int) -> bool:
    """Returns True if POSIX process `pid` still exists."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_for_pid_file(pid_file: Path, deadline_sec: float = 3.0) -> int:
    """Polls until `pid_file` contains a positive integer PID line."""
    deadline = time.monotonic() + deadline_sec
    while time.monotonic() < deadline:
        if pid_file.is_file():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit() and int(raw) > 0:
                return int(raw)
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for grandchild PID in {pid_file}")


class _FakePipe:
    """Minimal stream stub recording `close()` invocations."""

    def __init__(self, *, closed: bool = False, exc: Exception | None = None):
        self.closed = closed
        self._exc = exc
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        if self._exc is not None:
            raise self._exc
        self.closed = True


class _FakePopen:
    """Minimal `subprocess.Popen` double for deterministic branch testing."""

    def __init__(
        self,
        *,
        pid: object = 4242,
        communicate_outcomes: list[object] | None = None,
        returncode: object = 0,
        poll_values: list[int | None] | None = None,
        kill_exc: Exception | None = None,
        wait_exc: Exception | None = None,
        stdin: _FakePipe | None = None,
        stdout: _FakePipe | None = None,
        stderr: _FakePipe | None = None,
    ) -> None:
        self.pid = pid
        self._outcomes = list(communicate_outcomes or [])
        self.returncode = returncode
        self._poll_values = list(poll_values or [])
        self._kill_exc = kill_exc
        self._wait_exc = wait_exc
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.communicate_calls: list[tuple[object, float | None]] = []
        self.kill_calls = 0
        self.wait_calls: list[float | None] = []

    def communicate(
        self,
        input: str | None = None,  # pylint: disable=redefined-builtin
        timeout: float | None = None,
    ) -> tuple[str | None, str | None]:
        self.communicate_calls.append((input, timeout))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome  # type: ignore[return-value]

    def poll(self) -> int | None:
        if self._poll_values:
            return self._poll_values.pop(0)
        return self.returncode if isinstance(self.returncode, int) else None

    def kill(self) -> None:
        self.kill_calls += 1
        if self._kill_exc is not None:
            raise self._kill_exc

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if self._wait_exc is not None:
            raise self._wait_exc
        return 0 if self.returncode is None else int(self.returncode)


class ProcessGroupHelpersTest(unittest.TestCase):
    """Tests pure coercion helpers and POSIX/Windows kill fallbacks."""

    def test_coerce_text_and_valid_pid(self) -> None:
        self.assertEqual(_coerce_text(None), "")
        self.assertEqual(_coerce_text("ok_测试_🚀"), "ok_测试_🚀")
        self.assertEqual(_coerce_text(b"hi_\xff_\xe4\xbd\xa0"), "hi_\ufffd_你")
        self.assertEqual(_coerce_text(123), "")  # type: ignore[arg-type]

        self.assertEqual(_valid_pid(123), 123)
        self.assertIsNone(_valid_pid(0))
        self.assertIsNone(_valid_pid(-1))
        self.assertIsNone(_valid_pid(True))
        self.assertIsNone(_valid_pid(None))
        self.assertIsNone(_valid_pid("123"))

    def test_kill_posix_group_guards_and_error_fallbacks(self) -> None:
        # Invalid PID never calls os.killpg (prevents signalling own group).
        bad_proc = _FakePopen(pid=0, returncode=None)
        with mock.patch("os.killpg", create=True) as killpg_mock:
            _kill_posix_group(bad_proc)  # type: ignore[arg-type]
        killpg_mock.assert_not_called()
        self.assertEqual(bad_proc.kill_calls, 1)

        # Already exited process skips fallback proc.kill.
        exited = _FakePopen(pid=-5, returncode=0)
        _kill_posix_group(exited)  # type: ignore[arg-type]
        self.assertEqual(exited.kill_calls, 0)

        # Missing os.killpg falls back to proc.kill if alive, ignores OSError.
        no_killpg = _FakePopen(pid=99,
                               returncode=None,
                               kill_exc=OSError("gone"))
        with mock.patch.object(os, "killpg", None, create=True):
            _kill_posix_group(no_killpg)  # type: ignore[arg-type]
        self.assertEqual(no_killpg.kill_calls, 1)

        # Dead group with already-exited proc ignores ProcessLookupError.
        dead_proc = _FakePopen(pid=101, returncode=0)
        with mock.patch("os.killpg", side_effect=ProcessLookupError, create=True):
            _kill_posix_group(dead_proc)  # type: ignore[arg-type]
        self.assertEqual(dead_proc.kill_calls, 0)

        # PermissionError/OSError on live proc falls back to proc.kill.
        for err_cls in (ProcessLookupError, PermissionError, OSError):
            live = _FakePopen(pid=202, returncode=None)
            with mock.patch("os.killpg", side_effect=err_cls("denied"), create=True):
                _kill_posix_group(live)  # type: ignore[arg-type]
            self.assertEqual(live.kill_calls, 1)

    def test_kill_windows_tree_branches(self) -> None:
        # Invalid PID skips taskkill and falls back to proc.kill when alive.
        runner = FakeProcessRunner()
        bad = _FakePopen(pid=0, returncode=None)
        _kill_windows_tree(bad, runner)  # type: ignore[arg-type]
        self.assertEqual(runner.calls, [])
        self.assertEqual(bad.kill_calls, 1)

        # taskkill success exits without fallback proc.kill.
        ok_runner = FakeProcessRunner()
        ok_runner.queue_response(returncode=0, stdout="SUCCESS\n")
        live = _FakePopen(pid=777, returncode=None)
        _kill_windows_tree(live, ok_runner)  # type: ignore[arg-type]
        self.assertEqual(len(ok_runner.calls), 1)
        call = ok_runner.calls[0]
        self.assertEqual(call.args, ("taskkill", "/F", "/T", "/PID", "777"))
        self.assertFalse(call.check)
        self.assertEqual(call.timeout_sec, TASKKILL_TIMEOUT_SEC)
        self.assertFalse(call.kill_process_group)
        self.assertEqual(live.kill_calls, 0)

        # Non-zero taskkill exit falls back to proc.kill when alive.
        fail_runner = FakeProcessRunner()
        fail_runner.queue_response(returncode=128, stderr="access denied")
        live2 = _FakePopen(pid=888, returncode=None)
        _kill_windows_tree(live2, fail_runner)  # type: ignore[arg-type]
        self.assertEqual(live2.kill_calls, 1)

        # No runner falls back directly to proc.kill (and suppresses OSError).
        live3 = _FakePopen(pid=999, returncode=None, kill_exc=OSError("gone"))
        _kill_windows_tree(live3, None)  # type: ignore[arg-type]
        self.assertEqual(live3.kill_calls, 1)

        # Runner raising OSError/ValueError/RuntimeError falls back safely.
        for err in (OSError("e"), ValueError("v"), RuntimeError("r")):
            err_runner = mock.Mock()
            err_runner.run.side_effect = err
            live4 = _FakePopen(pid=1001, returncode=None)
            _kill_windows_tree(live4, err_runner)  # type: ignore[arg-type]
            self.assertEqual(live4.kill_calls, 1)

        # Already exited process skips proc.kill.
        exited = _FakePopen(pid=1002, returncode=0)
        _kill_windows_tree(exited, None)  # type: ignore[arg-type]
        self.assertEqual(exited.kill_calls, 0)


class ProcessGroupPosixIntegrationTest(unittest.TestCase):
    """Real POSIX subprocess/PGID integration tests."""

    def test_utf8_non_ascii_stdout_stderr_and_stdin(self) -> None:
        script = ("import sys; "
                  "data = sys.stdin.read().strip(); "
                  "print(f'out_你好_🚀_{data}'); "
                  "print('err_café_δ', file=sys.stderr)")
        outcome = run_in_process_group(
            [sys.executable, "-c", script],
            input_text="世界_é\n",
            env=os.environ.copy(),
            timeout_sec=5.0,
        )
        self.assertIsInstance(outcome, ProcessGroupOutcome)
        self.assertEqual(outcome.returncode, 0)
        self.assertFalse(outcome.timed_out)
        self.assertEqual(outcome.stdout.strip(), "out_你好_🚀_世界_é")
        self.assertEqual(outcome.stderr.strip(), "err_café_δ")

        # Empty non-None stdin still routes cleanly through stdin PIPE.
        empty_in = run_in_process_group(
            [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"],
            input_text="",
            timeout_sec=5.0,
        )
        self.assertEqual(empty_in.returncode, 0)
        self.assertEqual(empty_in.stdout.strip(), "0")

    def test_invalid_utf8_bytes_are_replaced_not_crashed(self) -> None:
        script = ("import sys; "
                  "sys.stdout.buffer.write(b'pre_\\xff_post\\n'); "
                  "sys.stderr.buffer.write(b'e_\\xfe\\n')")
        outcome = run_in_process_group(
            [sys.executable, "-c", script],
            timeout_sec=5.0,
        )
        self.assertEqual(outcome.returncode, 0)
        self.assertEqual(outcome.stdout.strip(), "pre_\ufffd_post")
        self.assertEqual(outcome.stderr.strip(), "e_\ufffd")

    def test_stream_output_returns_empty_captured_strings(self) -> None:
        outcome = run_in_process_group(
            [sys.executable, "-c", "import sys; sys.exit(5)"],
            stream_output=True,
            timeout_sec=5.0,
        )
        self.assertEqual(outcome.returncode, 5)
        self.assertFalse(outcome.timed_out)
        self.assertEqual(outcome.stdout, "")
        self.assertEqual(outcome.stderr, "")

    @unittest.skipIf(os.name == "nt", "POSIX PGID test")
    def test_timeout_reaps_grandchild_holding_stdout_and_stderr_pipes(
        self,) -> None:
        # Child prints UTF-8 output, launches a sleeping grandchild holding the
        # inherited stdout/stderr pipes open, writes grandchild PID, and exits
        # quickly so only the grandchild keeps the pipes open past timeout.
        with tempfile.TemporaryDirectory(prefix="pgid_reap_测试_") as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            launcher = (
                "import pathlib, subprocess, sys, time; "
                "print('before_timeout_你好_🚀', flush=True); "
                "print('err_before_café', file=sys.stderr, flush=True); "
                "gc = subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(60)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(gc.pid), "
                "encoding='utf-8'); "
                "sys.stdout.flush(); sys.stderr.flush()")
            start = time.monotonic()
            outcome = run_in_process_group(
                [sys.executable, "-c", launcher],
                cwd=tmp,
                timeout_sec=0.4,
            )
            elapsed = time.monotonic() - start
            self.assertTrue(outcome.timed_out)
            self.assertEqual(outcome.returncode, TIMEOUT_EXIT_CODE)
            # Bounded well below the grandchild's 60s sleep.
            self.assertLess(elapsed, 4.0)
            self.assertIn("before_timeout_你好_🚀", outcome.stdout)
            self.assertIn("err_before_café", outcome.stderr)

            gc_pid = _wait_for_pid_file(pid_file, deadline_sec=1.0)
            deadline = time.monotonic() + 2.0
            while _is_pid_alive(gc_pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(
                _is_pid_alive(gc_pid),
                f"Grandchild PID {gc_pid} survived PGID SIGKILL reap!",
            )

    @unittest.skipIf(os.name == "nt", "POSIX PGID test")
    def test_finally_reaps_detached_grandchild_after_normal_exit(self) -> None:
        # Child spawns a grandchild with pipes redirected to /dev/null and exits
        # rc=0 immediately. `finally:` os.killpg still reaps the grandchild.
        with tempfile.TemporaryDirectory(prefix="pgid_detach_") as tmp:
            pid_file = Path(tmp) / "detached.pid"
            launcher = (
                "import pathlib, subprocess, sys; "
                "gc = subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(60)'], "
                "stdin=subprocess.DEVNULL, "
                "stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(gc.pid), "
                "encoding='utf-8')")
            outcome = run_in_process_group(
                [sys.executable, "-c", launcher],
                cwd=tmp,
                timeout_sec=5.0,
            )
            self.assertEqual(outcome.returncode, 0)
            self.assertFalse(outcome.timed_out)
            gc_pid = _wait_for_pid_file(pid_file, deadline_sec=1.0)
            deadline = time.monotonic() + 2.0
            while _is_pid_alive(gc_pid) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(
                _is_pid_alive(gc_pid),
                f"Detached grandchild PID {gc_pid} survived finally killpg!",
            )


class ProcessGroupMockedBranchesTest(unittest.TestCase):
    """Tests timeout drain fallbacks, interrupts, pipe closing, and Windows."""

    def test_non_int_returncode_defaults_to_zero(self) -> None:
        for raw_rc in (None, True, "0"):
            fake = _FakePopen(
                pid=1111,
                communicate_outcomes=[("ok", "")],
                returncode=raw_rc,
                poll_values=[0],
            )
            with (
                    mock.patch("os.name", "posix"),
                    mock.patch("subprocess.Popen", return_value=fake),
                    mock.patch("os.killpg", create=True),
            ):
                res = run_in_process_group(["cmd"])
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, "ok")

    def test_posix_post_kill_drain_timeout_and_oserror_fallbacks(self) -> None:
        first_exc = subprocess.TimeoutExpired(["cmd"],
                                              0.1,
                                              output=b"first_out_\xc3\xa9",
                                              stderr=b"first_err")
        drain_exc = subprocess.TimeoutExpired(
            ["cmd"],
            POSIX_DRAIN_TIMEOUT_SEC,
            output=b"drained_\xe4\xbd\xa0",
            stderr=None,
        )
        closed_in = _FakePipe(closed=True)
        bad_out = _FakePipe(exc=ValueError("bad fd"))
        open_err = _FakePipe()
        fake = _FakePopen(
            pid=5555,
            communicate_outcomes=[first_exc, drain_exc],
            poll_values=[None],
            wait_exc=subprocess.TimeoutExpired(["cmd"],
                                               POSIX_DRAIN_TIMEOUT_SEC),
            stdin=closed_in,
            stdout=bad_out,
            stderr=open_err,
        )
        with (
                mock.patch("os.name", "posix"),
                mock.patch("subprocess.Popen", return_value=fake) as popen_mock,
                mock.patch("os.killpg", create=True) as killpg_mock,
        ):
            outcome = run_in_process_group(["cmd"], timeout_sec=0.1)

        popen_kwargs = popen_mock.call_args.kwargs
        self.assertTrue(popen_kwargs["start_new_session"])
        self.assertEqual(popen_kwargs["encoding"], "utf-8")
        self.assertEqual(popen_kwargs["errors"], "replace")
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.returncode, TIMEOUT_EXIT_CODE)
        self.assertEqual(outcome.stdout, "drained_你")
        self.assertEqual(outcome.stderr, "first_err")
        self.assertEqual(
            fake.communicate_calls,
            [(None, 0.1), (None, POSIX_DRAIN_TIMEOUT_SEC)],
        )
        self.assertEqual(killpg_mock.call_count, 2)
        self.assertEqual(closed_in.close_calls, 0)
        self.assertEqual(bad_out.close_calls, 1)
        self.assertEqual(open_err.close_calls, 1)
        self.assertTrue(open_err.closed)

        # When drain_exc.stdout is None, fallback uses initial exc.stdout.
        drain_empty = subprocess.TimeoutExpired(["cmd"],
                                                POSIX_DRAIN_TIMEOUT_SEC,
                                                output=None,
                                                stderr=b"d_err")
        fake_none = _FakePopen(
            pid=5556,
            communicate_outcomes=[first_exc, drain_empty],
            returncode=0,
        )
        with (
                mock.patch("os.name", "posix"),
                mock.patch("subprocess.Popen", return_value=fake_none),
                mock.patch("os.killpg", create=True),
        ):
            out_none = run_in_process_group(["cmd"], timeout_sec=0.1)
        self.assertEqual(out_none.stdout, "first_out_é")
        self.assertEqual(out_none.stderr, "d_err")

        # When post-kill communicate raises OSError/ValueError, keep exc bytes.
        fake_oserr = _FakePopen(
            pid=5557,
            communicate_outcomes=[first_exc, ValueError("closed")],
            returncode=0,
        )
        with (
                mock.patch("os.name", "posix"),
                mock.patch("subprocess.Popen", return_value=fake_oserr),
                mock.patch("os.killpg", create=True),
        ):
            out_val = run_in_process_group(["cmd"], timeout_sec=0.1)
        self.assertEqual(out_val.stdout, "first_out_é")
        self.assertEqual(out_val.stderr, "first_err")

    def test_posix_interrupt_propagates_after_reaping_group(self) -> None:
        fake = _FakePopen(
            pid=6666,
            communicate_outcomes=[KeyboardInterrupt()],
            returncode=None,
            poll_values=[None],
            wait_exc=OSError("wait interrupted"),
        )
        with (
                mock.patch("os.name", "posix"),
                mock.patch("subprocess.Popen", return_value=fake),
                mock.patch("os.killpg", create=True) as killpg_mock,
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_in_process_group(["cmd"], timeout_sec=1.0)
        sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        killpg_mock.assert_called_once_with(6666, sig)
        self.assertEqual(fake.wait_calls, [POSIX_DRAIN_TIMEOUT_SEC])

    def test_windows_success_timeout_and_interrupt_paths(self) -> None:
        # Normal completion passes CREATE_NEW_PROCESS_GROUP.
        win_ok = _FakePopen(
            pid=3001,
            communicate_outcomes=[("win_out_🚀\n", "win_err\n")],
            returncode=0,
        )
        runner = FakeProcessRunner()
        with (
                mock.patch("os.name", "nt"),
                mock.patch("subprocess.Popen", return_value=win_ok) as p_mock,
        ):
            res = run_in_process_group(["tool.exe"],
                                       timeout_sec=2.0,
                                       runner=runner)
        kwargs = p_mock.call_args.kwargs
        self.assertEqual(
            kwargs["creationflags"],
            getattr(
                subprocess,
                "CREATE_NEW_PROCESS_GROUP",
                WINDOWS_CREATE_NEW_PROCESS_GROUP,
            ),
        )
        self.assertNotIn("start_new_session", kwargs)
        self.assertEqual(res.returncode, 0)
        self.assertFalse(res.timed_out)
        self.assertEqual(res.stdout, "win_out_🚀\n")
        self.assertEqual(runner.calls, [])

        # Timeout calls taskkill /F /T /PID with kill_process_group=False
        # and drains with bounded WINDOWS_DRAIN_TIMEOUT_SEC (1.0s).
        t_exc = subprocess.TimeoutExpired(["tool.exe"],
                                          0.2,
                                          output=b"partial",
                                          stderr=b"pe")
        win_to = _FakePopen(
            pid=3002,
            communicate_outcomes=[t_exc, ("decoded_你好\n", "err_é\n")],
            returncode=1,
            poll_values=[1],
        )
        runner_to = FakeProcessRunner()
        runner_to.queue_response(returncode=0)
        with (
                mock.patch("os.name", "nt"),
                mock.patch("subprocess.Popen", return_value=win_to),
        ):
            res_to = run_in_process_group(["tool.exe"],
                                          timeout_sec=0.2,
                                          runner=runner_to)
        self.assertTrue(res_to.timed_out)
        self.assertEqual(res_to.returncode, TIMEOUT_EXIT_CODE)
        self.assertEqual(res_to.stdout, "decoded_你好\n")
        self.assertEqual(res_to.stderr, "err_é\n")
        self.assertEqual(
            win_to.communicate_calls,
            [(None, 0.2), (None, WINDOWS_DRAIN_TIMEOUT_SEC)],
        )
        self.assertEqual(
            runner_to.calls[0].args,
            ("taskkill", "/F", "/T", "/PID", "3002"),
        )
        self.assertFalse(runner_to.calls[0].kill_process_group)

        # Windows timeout where post-kill drain leaves proc still alive ->
        # finally invokes proc.kill() without double-calling taskkill.
        win_stubborn = _FakePopen(
            pid=3003,
            communicate_outcomes=[
                t_exc,
                subprocess.TimeoutExpired(["tool.exe"], 1.0),
            ],
            returncode=None,
            poll_values=[None],
            kill_exc=OSError("already terminated"),
            stdout=_FakePipe(exc=OSError("bad pipe")),
        )
        runner_stubborn = FakeProcessRunner()
        runner_stubborn.queue_response(returncode=0)
        with (
                mock.patch("os.name", "nt"),
                mock.patch("subprocess.Popen", return_value=win_stubborn),
        ):
            res_st = run_in_process_group(["tool.exe"],
                                          timeout_sec=0.2,
                                          runner=runner_stubborn)
        self.assertTrue(res_st.timed_out)
        self.assertEqual(len(runner_stubborn.calls), 1)
        self.assertEqual(win_stubborn.kill_calls, 1)
        self.assertEqual(win_stubborn.wait_calls, [WINDOWS_DRAIN_TIMEOUT_SEC])

        # Windows interrupt kills tree inside finally when not yet terminated.
        win_int = _FakePopen(
            pid=3004,
            communicate_outcomes=[KeyboardInterrupt()],
            returncode=None,
            poll_values=[None],
        )
        runner_int = FakeProcessRunner()
        runner_int.queue_response(returncode=0)
        with (
                mock.patch("os.name", "nt"),
                mock.patch("subprocess.Popen", return_value=win_int),
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_in_process_group(["tool.exe"],
                                     timeout_sec=2.0,
                                     runner=runner_int)
        self.assertEqual(
            runner_int.calls[0].args,
            ("taskkill", "/F", "/T", "/PID", "3004"),
        )
        self.assertEqual(win_int.wait_calls, [WINDOWS_DRAIN_TIMEOUT_SEC])

    def test_invalid_args_and_pathlike_cwd_validation(self) -> None:
        # Reject raw str/bytes, empty sequences, and whitespace executables.
        for bad_args in ("echo hi", b"echo hi", [], [""], ["   "]):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises(UsageError) as ctx:
                    run_in_process_group(bad_args)  # type: ignore[arg-type]
                self.assertTrue(ctx.exception.remediation)
        self.assertEqual(normalize_command_args([Path("/bin/true")]),
                         ("/bin/true",))
        self.assertIsNone(normalize_cwd(None))
        self.assertEqual(normalize_cwd(Path("/tmp/work")), "/tmp/work")

        # Verify PathLike cwd is normalized before passing to Popen.
        fake = _FakePopen(pid=4001,
                          communicate_outcomes=[("ok\n", "")],
                          returncode=0)
        with (
                mock.patch("os.name", "posix"),
                mock.patch("subprocess.Popen", return_value=fake) as p_mock,
                mock.patch("os.killpg", create=True),
        ):
            res = run_in_process_group(["true"], cwd=Path("/tmp/work_测试"))
        self.assertEqual(res.stdout, "ok\n")
        self.assertEqual(p_mock.call_args.kwargs["cwd"], "/tmp/work_测试")

    def test_windows_timeout_default_runner_instantiates_lazily(self) -> None:
        # Default runner=None on Windows lazily builds SubprocessRunner(event_bus=None).
        t_exc = subprocess.TimeoutExpired(["tool.exe"], 0.2)
        win_to = _FakePopen(
            pid=3005,
            communicate_outcomes=[t_exc, ("out\n", "")],
            returncode=1,
            poll_values=[1],
        )
        lazy_fake = FakeProcessRunner()
        lazy_fake.queue_response(returncode=0)
        with (
                mock.patch("os.name", "nt"),
                mock.patch("subprocess.Popen", return_value=win_to),
                mock.patch(
                    "core.process.SubprocessRunner", return_value=lazy_fake
                ) as ctor_mock,
        ):
            res = run_in_process_group(["tool.exe"], timeout_sec=0.2)
        self.assertTrue(res.timed_out)
        ctor_mock.assert_called_once_with(event_bus=None)
        self.assertEqual(
            lazy_fake.calls[0].args,
            ("taskkill", "/F", "/T", "/PID", "3005"),
        )
        self.assertFalse(lazy_fake.calls[0].kill_process_group)


if __name__ == "__main__":
    unittest.main()
