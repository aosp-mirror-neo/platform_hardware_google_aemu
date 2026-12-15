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
"""Unit tests for `commands.formal.red_green_cmd`."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

TOOL_DIR = Path(__file__).resolve().parents[2]
for _extra in (TOOL_DIR / "tests", TOOL_DIR / "src"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from commands.formal.red_green_cmd import FormalVerifyRedGreenCommand
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from core.process import ProcessResult

UNICODE_TAG = "测试_🚀_é"


def _parse_and_run(cmd: Any, argv: list[str], ctx: ExecutionContext) -> Any:
    parser = argparse.ArgumentParser(prog=cmd.name)
    cmd.configure_parser(parser)
    return cmd.execute(parser.parse_args(argv), ctx)


class FormalVerifyRedGreenCommandTest(unittest.TestCase):
    """Covers `verify-red-green` RED, GREEN, pair, anti-flake, and receipt flows."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cmd = FormalVerifyRedGreenCommand()

    def test_red_mode_injects_nocache_and_writes_verdict_receipt(self) -> None:
        ctx = ExecutionContext.for_testing(str(self.tmp))
        ctx.fake_process_runner.register_prefix(
            ["bazel", "test"],
            ProcessResult(
                args=("bazel", "test"),
                returncode=3,
                stdout=("FAIL: //pkg:target\n"
                        f"AssertionError: expected 1 got 2 {UNICODE_TAG}\n"
                        "Ran 1 test in 0.01s\n"),
            ),
        )
        receipt_out = self.tmp / f"rg_{UNICODE_TAG}.json"

        res = _parse_and_run(
            self.cmd,
            [
                "--mode",
                "red",
                "--red-cmd=bazel",
                "--red-cmd=test",
                "--red-cmd=//pkg:target",
                "--cwd",
                str(self.tmp),
                "--env",
                "FOO=bar",
                "--meta",
                f"tag={UNICODE_TAG}",
                "--receipt-out",
                str(receipt_out),
                "--fsync",
            ],
            ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertIn("--nocache_test_results",
                      ctx.fake_process_runner.calls[0].args)
        self.assertTrue(receipt_out.is_file())
        self.assertIn("RED", res.markdown_table)

    def test_red_mode_fails_when_command_passes(self) -> None:
        ctx = ExecutionContext.for_testing(str(self.tmp))
        ctx.fake_process_runner.register_prefix(
            ["pytest"],
            ProcessResult(args=("pytest",),
                          returncode=0,
                          stdout="2 passed in 0.1s\n"),
        )

        res = _parse_and_run(
            self.cmd,
            ["--mode", "red", "--red-cmd=pytest", "--red-cmd=t.py"],
            ctx,
        )
        self.assertFalse(res.ok)

    def test_green_mode_passes_with_explicit_runner_kind(self) -> None:
        ctx = ExecutionContext.for_testing(str(self.tmp))
        ctx.fake_process_runner.register_prefix(
            ["pytest"],
            ProcessResult(args=("pytest",),
                          returncode=0,
                          stdout="2 passed in 0.1s\n"),
        )

        res = _parse_and_run(
            self.cmd,
            [
                "--mode",
                "green",
                "--green-cmd=pytest",
                "--green-cmd=t.py",
                "--runner-kind",
                "pytest",
                "--no-inject-nocache",
            ],
            ctx,
        )

        self.assertTrue(res.ok)
        self.assertIn("GREEN", res.markdown_table)

    def test_pair_mode_succeeds_on_red_fail_and_green_pass(self) -> None:
        ctx = ExecutionContext.for_testing(str(self.tmp))
        ctx.fake_process_runner.register_prefix(
            ["pytest", "red_test.py"],
            ProcessResult(
                args=("pytest", "red_test.py"),
                returncode=1,
                stdout="FAILED test_x - AssertionError: bad\n1 failed in 0.01s\n",
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["pytest", "green_test.py"],
            ProcessResult(
                args=("pytest", "green_test.py"),
                returncode=0,
                stdout="1 passed in 0.01s\n",
            ),
        )

        res = _parse_and_run(
            self.cmd,
            [
                "--mode",
                "pair",
                "--red-cmd=pytest",
                "--red-cmd=red_test.py",
                "--green-cmd=pytest",
                "--green-cmd=green_test.py",
            ],
            ctx,
        )

        self.assertTrue(res.ok)
        self.assertIn("GREEN", res.markdown_table)

    def test_pair_mode_skips_green_when_red_does_not_fail(self) -> None:
        ctx = ExecutionContext.for_testing(str(self.tmp))
        ctx.fake_process_runner.register_prefix(
            ["pytest", "green_test.py"],
            ProcessResult(
                args=("pytest", "green_test.py"),
                returncode=0,
                stdout="1 passed in 0.01s\n",
            ),
        )

        res = _parse_and_run(
            self.cmd,
            ["--mode", "pair", "--red-cmd=pytest", "--red-cmd=green_test.py"],
            ctx,
        )

        self.assertFalse(res.ok)
        self.assertIn("skipped", res.markdown_table)

    def test_flake_masking_flag_fails_soft_and_raises_under_strict(self) -> None:
        ctx = ExecutionContext.for_testing(str(self.tmp))
        argv = [
            "--mode",
            "green",
            "--green-cmd=bazel",
            "--green-cmd=test",
            "--green-cmd=--flaky_test_attempts=3",
            "--green-cmd=//pkg:t",
        ]

        res = _parse_and_run(self.cmd, argv, ctx)
        self.assertFalse(res.ok)
        self.assertEqual(res.data["verdict"]["status"], "flake_flag_rejected")

        with self.assertRaises(FormalGateError):
            _parse_and_run(self.cmd, [*argv, "--strict"], ctx)

    def test_invalid_commands_kv_pairs_and_bounds_raise_usage_error(
        self,) -> None:
        ctx = ExecutionContext.for_testing(str(self.tmp))
        for bad_argv in (
            ["--mode", "red"],
            ["--mode", "green"],
            ["--mode", "pair"],
            ["--mode", "red", "--red-cmd=pytest", "--env", "NO_EQUALS"],
            ["--mode", "red", "--red-cmd=pytest", "--meta", "=missing_key"],
            ["--mode", "red", "--red-cmd=pytest", "--timeout-sec", "0"],
            ["--mode", "red", "--red-cmd=pytest", "--max-excerpt-chars", "-1"],
        ):
            with self.subTest(argv=bad_argv):
                with self.assertRaises(UsageError):
                    _parse_and_run(self.cmd, bad_argv, ctx)


if __name__ == "__main__":
    unittest.main()
