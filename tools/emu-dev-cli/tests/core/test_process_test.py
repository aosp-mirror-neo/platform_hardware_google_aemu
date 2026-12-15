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

"""Hermetic unit tests for core.process (ProcessResult, FakeProcessRunner, SubprocessRunner)."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "src",
)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from core.errors import SubprocessError, UsageError
from core.events import EventBus, SubprocessInvoked
from core.process import (
    COMMAND_NOT_FOUND_EXIT_CODE,
    FakeProcessRunner,
    PERMISSION_DENIED_EXIT_CODE,
    ProcessResult,
    SubprocessRunner,
    TIMEOUT_EXIT_CODE,
    describe_signal,
    why_not_runnable,
)


class ProcessTest(unittest.TestCase):
    """Tests FakeProcessRunner and SubprocessRunner without @patch decorators."""

    def test_fake_process_runner_queues_prefix_rules_and_emits_events(self) -> None:
        bus = EventBus(record_history=True)
        runner = FakeProcessRunner(event_bus=bus)

        runner.queue_response(returncode=0, stdout="queued_output_测试_🚀\n")
        runner.register_prefix(
            ["git", "status"],
            ProcessResult(args=(), returncode=0, stdout="clean\n"),
        )
        runner.register_prefix(
            ["bazel", "test"],
            lambda call: ProcessResult(
                args=call.args,
                returncode=1,
                stderr=f"failed in {call.cwd}",
            ),
        )

        res1 = runner.run(["echo", "hello"], cwd=Path("/tmp/测试_🚀_é"))
        self.assertTrue(res1.ok)
        self.assertEqual(res1.stdout, "queued_output_测试_🚀\n")
        self.assertEqual(runner.calls[0].cwd, os.fspath(Path("/tmp/测试_🚀_é")))

        res2 = runner.run(["git", "status", "--short"])
        self.assertTrue(res2.ok)
        self.assertEqual(res2.stdout, "clean\n")

        with self.assertRaises(SubprocessError) as ctx:
            runner.run(
                ["bazel", "test", "//emulator/..."],
                cwd="/work/aemu",
                check=True,
                remediation="Run bazel clean and retry.",
            )
        self.assertEqual(ctx.exception.returncode, 1)
        self.assertIn("failed in /work/aemu", ctx.exception.message)
        self.assertEqual(ctx.exception.remediation, "Run bazel clean and retry.")

        invoked = bus.recorded_events(SubprocessInvoked)
        self.assertEqual(len(invoked), 3)
        self.assertEqual(invoked[0].cwd, os.fspath(Path("/tmp/测试_🚀_é")))

    def test_rejects_raw_string_or_empty_command(self) -> None:
        runner = FakeProcessRunner()
        with self.assertRaises(UsageError):
            runner.run("git status")  # type: ignore[arg-type]
        with self.assertRaises(UsageError):
            runner.run([])
        with self.assertRaises(UsageError):
            runner.run(["   "])

    def test_real_subprocess_runner_utf8_timeout_and_missing_binary(self) -> None:
        bus = EventBus(record_history=True)
        runner = SubprocessRunner(event_bus=bus)

        with tempfile.TemporaryDirectory(prefix="emu_proc_测试_🚀_") as tmp_dir:
            res = runner.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('你好_🚀_' + sys.stdin.read().strip())",
                ],
                cwd=Path(tmp_dir),
                input_text="世界_é",
                check=True,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.stdout.strip(), "你好_🚀_世界_é")

            timeout_res = runner.run(
                [sys.executable, "-c", "import time; time.sleep(2.0)"],
                cwd=tmp_dir,
                timeout_sec=0.05,
                check=False,
            )
            self.assertFalse(timeout_res.ok)
            self.assertTrue(timeout_res.timed_out)
            self.assertEqual(timeout_res.returncode, TIMEOUT_EXIT_CODE)

            with self.assertRaises(SubprocessError) as timeout_err:
                timeout_res.check_returncode()
            self.assertTrue(timeout_err.exception.timed_out)

            missing_res = runner.run(
                ["/nonexistent_binary_测试_🚀_12345"],
                cwd=tmp_dir,
                check=False,
            )
            self.assertEqual(missing_res.returncode, COMMAND_NOT_FOUND_EXIT_CODE)
            with self.assertRaises(SubprocessError):
                runner.run(
                    ["/nonexistent_binary_测试_🚀_12345"],
                    cwd=tmp_dir,
                    check=True,
                )

    def test_stream_output_skips_capture_and_is_recorded_by_fake(self) -> None:
        streamed = SubprocessRunner().run(
            [sys.executable, "-c", "import sys; sys.exit(3)"],
            stream_output=True,
        )
        self.assertEqual(streamed.returncode, 3)
        self.assertEqual(streamed.stdout, "")
        self.assertEqual(streamed.stderr, "")

        fake = FakeProcessRunner()
        fake.run(["bazel", "run", "//emulator:测试_🚀"], stream_output=True)
        fake.run(["adb", "devices"])
        self.assertTrue(fake.calls[0].stream_output)
        self.assertFalse(fake.calls[1].stream_output)

    def test_kill_process_group_recorded_by_fake_runner(self) -> None:
        fake = FakeProcessRunner()
        fake.run(["tla", "-workers", "1"], kill_process_group=True)
        fake.run(["git", "status"])
        self.assertTrue(fake.calls[0].kill_process_group)
        self.assertFalse(fake.calls[1].kill_process_group)

    def test_subprocess_runner_preserves_subprocess_run_when_flag_false(
        self,) -> None:
        completed = mock.Mock(returncode=0, stdout="patched_ok\n", stderr="")
        with mock.patch("subprocess.run", return_value=completed) as run_mock:
            res = SubprocessRunner().run(["echo", "hi"],
                                         kill_process_group=False)
        run_mock.assert_called_once()
        self.assertTrue(res.ok)
        self.assertEqual(res.stdout, "patched_ok\n")

    def test_subprocess_runner_kill_process_group_utf8_timeout_and_errors(
        self,) -> None:
        bus = EventBus(record_history=True)
        runner = SubprocessRunner(event_bus=bus)

        ok = runner.run(
            [
                sys.executable,
                "-c",
                "import sys; print('pg_你好_🚀_' + sys.stdin.read().strip())",
            ],
            input_text="é",
            kill_process_group=True,
            timeout_sec=5.0,
            check=True,
        )
        self.assertTrue(ok.ok)
        self.assertEqual(ok.stdout.strip(), "pg_你好_🚀_é")

        timed_out = runner.run(
            [sys.executable, "-c", "import time; time.sleep(5.0)"],
            timeout_sec=0.1,
            kill_process_group=True,
            check=False,
        )
        self.assertTrue(timed_out.timed_out)
        self.assertEqual(timed_out.returncode, TIMEOUT_EXIT_CODE)

        missing = runner.run(
            ["/nonexistent_pg_binary_测试_🚀_12345"],
            kill_process_group=True,
            check=False,
        )
        self.assertEqual(missing.returncode, COMMAND_NOT_FOUND_EXIT_CODE)

        with mock.patch(
                "core.process.run_in_process_group",
                side_effect=PermissionError("no exec"),
        ):
            perm = runner.run(["tool"], kill_process_group=True, check=False)
            self.assertEqual(perm.returncode, PERMISSION_DENIED_EXIT_CODE)
            with self.assertRaises(SubprocessError) as perm_err:
                runner.run(["tool"], kill_process_group=True, check=True)
            self.assertIn("chmod +x", perm_err.exception.remediation or "")

        with mock.patch(
                "core.process.run_in_process_group",
                side_effect=OSError("bad exec"),
        ):
            os_err = runner.run(["tool"], kill_process_group=True, check=False)
            self.assertEqual(os_err.returncode, 1)

        events = bus.recorded_events(SubprocessInvoked)
        self.assertEqual(len(events), 6)
        self.assertTrue(events[1].timed_out)

    def test_describe_signal_and_why_not_runnable(self) -> None:
        self.assertEqual(describe_signal(9), "signal 9 (SIGKILL)")
        self.assertEqual(describe_signal(999), "signal 999")

        with tempfile.TemporaryDirectory(prefix="emu_runnable_测试_") as tmp_dir:
            root = Path(tmp_dir)
            self.assertEqual(why_not_runnable(str(root / "missing")), "does not exist")
            self.assertEqual(why_not_runnable(str(root)), "is not a file")

            script = root / "tool.py"
            script.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            script.chmod(0o644)
            self.assertIsNone(why_not_runnable(str(script), allow_python_script=True))
            if os.name != "nt":
                self.assertEqual(why_not_runnable(str(script)), "is not executable")

            exe = root / "tool.bin"
            exe.write_text("binary", encoding="utf-8")
            exe.chmod(0o755)
            self.assertIsNone(why_not_runnable(str(exe)))


if __name__ == "__main__":
    unittest.main()
