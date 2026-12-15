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
"""Hermetic unit tests for `commands.monitor`."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import signal
import sys
import unittest

_SRC_DIR = str(Path(__file__).resolve().parents[2] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from commands import monitor
from core.command import COMMAND_INSTANCE_ATTR
from core.context import ExecutionContext
from core.dispatcher import CliDispatcher, OutputRenderer
from core.errors import ExecutionError, ExitCode, UsageError
from core.process import (
    COMMAND_NOT_FOUND_EXIT_CODE,
    PERMISSION_DENIED_EXIT_CODE,
    TIMEOUT_EXIT_CODE,
)
from lib.resource_monitor import (
    DEFAULT_SNAPSHOT_TIMEOUT_SEC,
    ENV_RESOURCE_MONITOR_BIN,
    RECORD_TIMEOUT_GRACE_SEC,
    ResolvedMonitorBackend,
)

UNICODE_TEXT = "测试_🚀_é"
_FAKE_BACKEND = ResolvedMonitorBackend(
    kind="python",
    argv_prefix=("/fake/python3", "/fake/emulator_resource_monitor.py"),
    source_path="/fake/emulator_resource_monitor.py",
    env={"PYTHONPATH": "/fake/site-packages"},
)


def _resolver(backend: ResolvedMonitorBackend = _FAKE_BACKEND):
    seen: list[str] = []

    def _resolve(mode: str) -> ResolvedMonitorBackend:
        seen.append(mode)
        return backend

    return _resolve, seen


def _context(json_mode: bool = False) -> ExecutionContext:
    return ExecutionContext.for_testing("/tmp/emu-monitor-cmd-test", json_mode=json_mode)


def _parse_group(
    argv: list[str], *, backend_resolver=None
) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = argparse.ArgumentParser(prog="emu-dev-cli")
    subparsers = parser.add_subparsers(dest="subcommand")
    cmd = (
        monitor.MonitorCommand()
        if backend_resolver is None
        else monitor.MonitorCommand(backend_resolver=backend_resolver)
    )
    cmd.register(subparsers)
    return parser, parser.parse_args(argv)


class MonitorSnapshotCommandTest(unittest.TestCase):

    def test_text_mode_streams_with_default_timeout(self) -> None:
        resolve, seen = _resolver()
        ctx = _context(json_mode=False)
        _, args = _parse_group(
            [
                "monitor",
                "snapshot",
                "--device",
                UNICODE_TEXT,
                "--adb-path",
                "/opt/adb",
                "--csv",
                "-o",
                f"/tmp/{UNICODE_TEXT}",
                "--no-summary",
                "--backend",
                "python",
            ],
            backend_resolver=resolve,
        )

        result = monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx)

        self.assertTrue(result.ok)
        self.assertTrue(result.already_rendered)
        self.assertEqual(seen, ["python"])
        (call,) = ctx.fake_process_runner.calls
        self.assertEqual(
            call.args,
            (
                "/fake/python3",
                "/fake/emulator_resource_monitor.py",
                "--once",
                f"--device={UNICODE_TEXT}",
                "--adb-path=/opt/adb",
                "--csv",
                f"--out-dir=/tmp/{UNICODE_TEXT}",
                "--no-summary",
            ),
        )
        self.assertEqual(call.timeout_sec, DEFAULT_SNAPSHOT_TIMEOUT_SEC)
        self.assertTrue(call.stream_output)
        self.assertEqual(call.env, {"PYTHONPATH": "/fake/site-packages"})

    def test_hyphen_prefixed_option_values_forwarded_with_equals(self) -> None:
        resolve, _ = _resolver()
        ctx = _context(json_mode=False)
        _, args = _parse_group(
            ["monitor", "snapshot", "--device=-1", "--adb-path=--adb", "--out-dir=-out"],
            backend_resolver=resolve,
        )
        monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx)
        (call,) = ctx.fake_process_runner.calls
        self.assertIn("--device=-1", call.args)
        self.assertIn("--adb-path=--adb", call.args)
        self.assertIn("--out-dir=-out", call.args)

    def test_json_mode_captures_and_emits_verbatim_stdout_and_exit_codes(self) -> None:
        cases = [
            (0, {"schema_version": 1, "exit_reason": "once_completed", "tag": UNICODE_TEXT}),
            (1, {"schema_version": 1, "error": {"code": "device_not_found"}}),
            (2, {"schema_version": 1, "error": {"code": "invalid_argument"}}),
        ]
        for exit_code, payload in cases:
            with self.subTest(exit_code=exit_code):
                resolve, _ = _resolver()
                ctx = _context(json_mode=True)
                raw_json = json.dumps(payload, ensure_ascii=False) + "\n"
                ctx.fake_process_runner.set_default_response(
                    returncode=exit_code, stdout=raw_json, stderr="diag line\n"
                )
                _, args = _parse_group(["monitor", "snapshot"], backend_resolver=resolve)
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    result = monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx)

                self.assertEqual(result.exit_code, exit_code)
                self.assertEqual(result.ok, exit_code == 0)
                self.assertTrue(result.already_rendered)
                self.assertEqual(out_buf.getvalue(), raw_json)
                self.assertEqual(err_buf.getvalue(), "diag line\n")
                (call,) = ctx.fake_process_runner.calls
                self.assertFalse(call.stream_output)
                self.assertIn("-f", call.args)
                self.assertIn("json", call.args)


class MonitorRecordCommandTest(unittest.TestCase):

    def test_validates_duration_interval_and_pcap_max_mb(self) -> None:
        cmd = monitor.MonitorRecordCommand()
        ctx = _context(json_mode=True)
        for bad_duration in (0.0, -5.0, float("nan"), float("inf"), monitor.MAX_DURATION_SEC + 1.0):
            with self.subTest(bad_duration=bad_duration):
                args = argparse.Namespace(duration=bad_duration, interval=None, netsim_pcap_max_mb=None)
                with self.assertRaises(UsageError):
                    cmd.validate(args, ctx)

        for bad_interval in (0.0, -1.0, float("nan"), float("inf")):
            with self.subTest(bad_interval=bad_interval):
                args = argparse.Namespace(duration=10.0, interval=bad_interval, netsim_pcap_max_mb=None)
                with self.assertRaises(UsageError):
                    cmd.validate(args, ctx)

        with self.assertRaises(UsageError):
            cmd.validate(
                argparse.Namespace(duration=10.0, interval=1.0, netsim_pcap_max_mb=-1),
                ctx,
            )

    def test_computes_timeout_auto_headless_and_forwards_pcap_flags(self) -> None:
        resolve, _ = _resolver()
        cmd = monitor.MonitorRecordCommand(backend_resolver=resolve, isatty_fn=lambda: False)
        parser = argparse.ArgumentParser()
        cmd.configure_parser(parser)

        # Bare --netsim-pcap and non-TTY text mode -> auto --headless, timeout=max(60, 120+60)=180.
        args = parser.parse_args([
            "--duration", "120",
            "-i", "1.5",
            "--netsim-pcap",
            "--netsim-pcap-max-mb", "250",
            "--no-netsim-log",
        ])
        ctx = _context(json_mode=False)
        cmd.validate(args, ctx)
        cmd.execute(args, ctx)
        (call,) = ctx.fake_process_runner.calls
        self.assertEqual(call.timeout_sec, 120.0 + RECORD_TIMEOUT_GRACE_SEC)
        self.assertIn("--headless", call.args)
        self.assertIn("--netsim-pcap", call.args)
        self.assertIn("--netsim-pcap-max-mb", call.args)
        self.assertIn("--no-netsim-log", call.args)

        # Explicit --netsim-pcap DIR and TTY text mode -> no auto --headless, timeout=5+60=65s.
        tty_cmd = monitor.MonitorRecordCommand(backend_resolver=resolve, isatty_fn=lambda: True)
        ctx_tty = _context(json_mode=False)
        args_dir = parser.parse_args(["--duration", "5", "--netsim-pcap", "/tmp/pcaps"])
        tty_cmd.validate(args_dir, ctx_tty)
        tty_cmd.execute(args_dir, ctx_tty)
        (call_tty,) = ctx_tty.fake_process_runner.calls
        self.assertEqual(call_tty.timeout_sec, 5.0 + RECORD_TIMEOUT_GRACE_SEC)
        self.assertNotIn("--headless", call_tty.args)
        self.assertIn("--netsim-pcap=/tmp/pcaps", call_tty.args)

        # TTY with --json -> still forces --headless and captures output.
        ctx_json = _context(json_mode=True)
        tty_cmd.execute(args_dir, ctx_json)
        (call_json,) = ctx_json.fake_process_runner.calls
        self.assertIn("--headless", call_json.args)
        self.assertFalse(call_json.stream_output)


class MonitorLiveAndRawCommandTest(unittest.TestCase):

    def test_live_rejects_json_mode_and_streams_with_no_timeout(self) -> None:
        resolve, _ = _resolver()
        live_cmd = monitor.MonitorLiveCommand(backend_resolver=resolve)
        parser = argparse.ArgumentParser()
        live_cmd.configure_parser(parser)
        args = parser.parse_args(["--auto-save-interval", "10", "--device", "emulator-5554"])

        with self.assertRaises(UsageError) as raised:
            live_cmd.validate(args, _context(json_mode=True))
        self.assertIn("snapshot", raised.exception.remediation)

        bad_args = parser.parse_args(["--auto-save-interval", "-1"])
        with self.assertRaises(UsageError):
            live_cmd.validate(bad_args, _context(json_mode=False))

        ctx = _context(json_mode=False)
        live_cmd.validate(args, ctx)
        result = live_cmd.execute(args, ctx)
        self.assertTrue(result.ok)
        (call,) = ctx.fake_process_runner.calls
        self.assertIsNone(call.timeout_sec)
        self.assertTrue(call.stream_output)
        self.assertIn("--auto-save-interval", call.args)
        self.assertIn("10", call.args)

    def test_raw_strips_separator_injects_json_and_uses_no_timeout(self) -> None:
        resolve, _ = _resolver()
        _, args = _parse_group(
            ["monitor", "raw", "--backend", "rust", "--", "--once", "--device", "Pixel_8"],
            backend_resolver=resolve,
        )
        ctx_json = _context(json_mode=True)
        out_buf = io.StringIO()
        ctx_json.fake_process_runner.set_default_response(returncode=0, stdout='{"schema_version":1}\n')
        with contextlib.redirect_stdout(out_buf):
            result = monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_json)
        self.assertTrue(result.ok)
        self.assertEqual(out_buf.getvalue(), '{"schema_version":1}\n')
        (call,) = ctx_json.fake_process_runner.calls
        self.assertEqual(
            call.args,
            ("/fake/python3", "/fake/emulator_resource_monitor.py", "-f", "json", "--once", "--device", "Pixel_8"),
        )
        self.assertIsNone(call.timeout_sec)
        self.assertFalse(call.stream_output)

        ctx_text = _context(json_mode=False)
        monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_text)
        (call_text,) = ctx_text.fake_process_runner.calls
        self.assertTrue(call_text.stream_output)
        self.assertNotIn("-f", call_text.args)


class MonitorErrorBoundariesAndDispatchTest(unittest.TestCase):

    def test_missing_backend_propagates_execution_error(self) -> None:
        def _fail(_mode: str) -> ResolvedMonitorBackend:
            raise ExecutionError("monitor missing", remediation="run update")

        _, args = _parse_group(["monitor", "snapshot"], backend_resolver=_fail)
        with self.assertRaisesRegex(ExecutionError, "monitor missing"):
            monitor.MonitorCommand(backend_resolver=_fail).execute(args, _context())

    def test_timeout_startup_failure_and_signal_errors(self) -> None:
        resolve, _ = _resolver()
        _, args = _parse_group(["monitor", "snapshot"], backend_resolver=resolve)

        # Timeout on snapshot does not mention --duration; timeout on record does.
        ctx_to = _context()
        ctx_to.fake_process_runner.set_default_response(returncode=TIMEOUT_EXIT_CODE, timed_out=True)
        with self.assertRaises(ExecutionError) as snap_to:
            monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_to)
        self.assertRegex(str(snap_to.exception), r"did not finish within 60 seconds .*--once")
        self.assertNotIn("--duration", snap_to.exception.remediation)
        self.assertIn("--device", snap_to.exception.remediation)

        _, rec_args = _parse_group(["monitor", "record", "--duration", "5"], backend_resolver=resolve)
        ctx_rec_to = _context()
        ctx_rec_to.fake_process_runner.set_default_response(returncode=TIMEOUT_EXIT_CODE, timed_out=True)
        with self.assertRaises(ExecutionError) as rec_to:
            monitor.MonitorCommand(backend_resolver=resolve).execute(rec_args, ctx_rec_to)
        self.assertIn("--duration", rec_to.exception.remediation)

        # Streamed startup failure (127 with runner stderr or empty stderr)
        for stderr in ("Executable not found: /fake/python3", ""):
            with self.subTest(stream_stderr=stderr):
                ctx_stream = _context(json_mode=False)
                ctx_stream.fake_process_runner.set_default_response(
                    returncode=COMMAND_NOT_FOUND_EXIT_CODE, stderr=stderr
                )
                with self.assertRaisesRegex(ExecutionError, "could not be started"):
                    monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_stream)

        # Streamed rc=0 with stderr populated by a runner wrapper still succeeds.
        ctx_stream_ok = _context(json_mode=False)
        ctx_stream_ok.fake_process_runner.set_default_response(returncode=0, stderr="runner note")
        self.assertTrue(
            monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_stream_ok).ok
        )

        # Captured startup failures (127, 126, OSError with empty stdout)
        for rc, stderr in (
            (COMMAND_NOT_FOUND_EXIT_CODE, "Executable not found: /fake/bin"),
            (PERMISSION_DENIED_EXIT_CODE, "Permission denied executing /fake/bin"),
            (1, "OS error executing /fake/bin: Exec format error"),
        ):
            with self.subTest(rc=rc):
                ctx_cap = _context(json_mode=True)
                ctx_cap.fake_process_runner.set_default_response(returncode=rc, stdout="", stderr=stderr)
                with self.assertRaisesRegex(ExecutionError, "could not be started"):
                    monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_cap)

        # Captured non-zero exits with empty stdout become structured UsageError/ExecutionError
        # with ANSI escape codes stripped rather than leaking raw text under --json / MCP.
        ctx_bad_flags = _context(json_mode=True)
        ctx_bad_flags.fake_process_runner.set_default_response(
            returncode=2, stdout="", stderr="error: unrecognized arguments: --bogus\n"
        )
        with self.assertRaisesRegex(UsageError, "unrecognized arguments: --bogus"):
            monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_bad_flags)

        ctx_no_psutil = _context(json_mode=True)
        ctx_no_psutil.fake_process_runner.set_default_response(
            returncode=1, stdout="", stderr="\x1b[31mModuleNotFoundError: No module named 'psutil'\x1b[0m\n"
        )
        with self.assertRaises(ExecutionError) as raised_ansi:
            monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_no_psutil)
        self.assertIn("ModuleNotFoundError: No module named 'psutil'", str(raised_ansi.exception))
        self.assertNotIn("\x1b[", str(raised_ansi.exception))
        self.assertNotIn("Inspect stderr above", raised_ansi.exception.remediation)
        self.assertNotIn("--backend python", raised_ansi.exception.remediation)
        self.assertIn("psutil", raised_ansi.exception.remediation)

        # Empty stderr under --json does not repeat the exit code or cite stderr above.
        ctx_empty_err = _context(json_mode=True)
        ctx_empty_err.fake_process_runner.set_default_response(returncode=1, stdout="", stderr="  \n")
        with self.assertRaises(ExecutionError) as raised_empty:
            monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_empty_err)
        self.assertEqual(
            str(raised_empty.exception),
            "Resource monitor exited with code 1 without JSON output.",
        )
        self.assertNotIn("Inspect stderr above", raised_empty.exception.remediation)

        # Fatal signals (-9 SIGKILL and unknown -999)
        ctx_sig = _context()
        ctx_sig.fake_process_runner.set_default_response(returncode=-9)
        with self.assertRaisesRegex(ExecutionError, r"stopped by signal 9 \(SIGKILL\)"):
            monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_sig)

        ctx_unk = _context()
        ctx_unk.fake_process_runner.set_default_response(returncode=-999)
        with self.assertRaisesRegex(ExecutionError, r"stopped by signal 999 \(arguments:"):
            monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_unk)

    def test_backend_remediation_tailored_by_kind(self) -> None:
        rust_backend = ResolvedMonitorBackend(
            kind="rust",
            argv_prefix=("/fake/emulator-resource-monitor",),
            source_path="/fake/emulator-resource-monitor",
        )
        override_backend = ResolvedMonitorBackend(
            kind="override",
            argv_prefix=("/custom/monitor",),
            source_path="/custom/monitor",
        )
        cases = [
            ("rust", rust_backend, "--backend python", ENV_RESOURCE_MONITOR_BIN),
            ("override", override_backend, ENV_RESOURCE_MONITOR_BIN, "--backend python"),
            ("python", _FAKE_BACKEND, "emu-dev-cli update", "--backend python"),
        ]
        for label, backend, expected, forbidden in cases:
            for json_mode, rc, stderr in (
                (False, COMMAND_NOT_FOUND_EXIT_CODE, "Executable not found: /x"),
                (True, 1, "boom\n"),
            ):
                with self.subTest(backend=label, json_mode=json_mode):
                    resolve, _ = _resolver(backend)
                    _, args = _parse_group(["monitor", "snapshot"], backend_resolver=resolve)
                    ctx = _context(json_mode=json_mode)
                    ctx.fake_process_runner.set_default_response(returncode=rc, stdout="", stderr=stderr)
                    with self.assertRaises(ExecutionError) as raised:
                        monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx)
                    self.assertIn(expected, raised.exception.remediation)
                    self.assertNotIn(forbidden, raised.exception.remediation)

    def test_streamed_sigint_returns_interrupted_exit_code(self) -> None:
        resolve, _ = _resolver()
        _, args = _parse_group(["monitor", "live"], backend_resolver=resolve)
        ctx_stream = _context(json_mode=False)
        ctx_stream.fake_process_runner.set_default_response(returncode=-int(signal.SIGINT))
        result = monitor.MonitorCommand(backend_resolver=resolve).execute(args, ctx_stream)
        self.assertFalse(result.ok)
        self.assertTrue(result.already_rendered)
        self.assertEqual(result.exit_code, int(ExitCode.INTERRUPTED))

        # Captured --json mode still raises ExecutionError so JSON error output is emitted.
        _, snap_args = _parse_group(["monitor", "snapshot"], backend_resolver=resolve)
        ctx_json = _context(json_mode=True)
        ctx_json.fake_process_runner.set_default_response(returncode=-int(signal.SIGINT))
        with self.assertRaisesRegex(ExecutionError, r"stopped by signal .*SIGINT"):
            monitor.MonitorCommand(backend_resolver=resolve).execute(snap_args, ctx_json)

    def test_dispatcher_propagates_exit_code_and_handles_missing_subcommand(self) -> None:
        resolve, _ = _resolver()
        _, args = _parse_group(["monitor", "snapshot"], backend_resolver=resolve)
        self.assertIsInstance(getattr(args, COMMAND_INSTANCE_ATTR), monitor.MonitorSnapshotCommand)

        ctx = _context(json_mode=True)
        ctx.fake_process_runner.set_default_response(
            returncode=1, stdout='{"schema_version":1,"error":{"code":"device_not_found"}}\n'
        )
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = CliDispatcher(
                context=ctx, renderer=OutputRenderer(stdout=out_buf, stderr=err_buf)
            ).dispatch(args)
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out_buf.getvalue())["error"]["code"], "device_not_found")

        # Group without subcommand: prints help in text mode, UsageError in JSON mode.
        _, group_args = _parse_group(["monitor"], backend_resolver=resolve)
        text_out, text_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(text_out):
            rc_help = CliDispatcher(
                context=_context(json_mode=False),
                renderer=OutputRenderer(stdout=text_out, stderr=text_err),
            ).dispatch(group_args)
        self.assertEqual(rc_help, 0)
        self.assertIn("snapshot", text_out.getvalue())

        json_out, json_err = io.StringIO(), io.StringIO()
        rc_json = CliDispatcher(
            context=_context(json_mode=True),
            renderer=OutputRenderer(stdout=json_out, stderr=json_err),
        ).dispatch(group_args)
        self.assertEqual(rc_json, int(ExitCode.USAGE_ERROR))
        self.assertIn("Missing 'monitor' subcommand", json_err.getvalue())


if __name__ == "__main__":
    unittest.main()
