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

"""Hermetic unit tests for `commands.emutf`, the emutf_cli pass-through."""

import argparse
import os
from pathlib import Path
import sys
import tempfile
import unittest

_SRC_DIR = str(Path(__file__).resolve().parents[2] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from commands import emutf
from core.command import COMMAND_INSTANCE_ATTR
from core.context import ExecutionContext
from core.dispatcher import CliDispatcher
from core.errors import ExecutionError
from core.process import COMMAND_NOT_FOUND_EXIT_CODE, TIMEOUT_EXIT_CODE

_FAKE_BINARY = "/fake/bin/emutf_cli.par"
_JSON_FLAG = "--output_format=json"


def _command(binary: str | None = _FAKE_BINARY) -> emutf.EmutfCommand:
    """Returns the command with a resolver that finds emutf_cli at `binary`."""
    return emutf.EmutfCommand(binary_resolver=lambda: binary)


def _args(*emutf_args: str) -> argparse.Namespace:
    return argparse.Namespace(emutf_args=list(emutf_args))


def _context(json_mode: bool = False) -> ExecutionContext:
    return ExecutionContext.for_testing("/tmp/emu-emutf-test", json_mode=json_mode)


class BuildEmutfCliArgsTest(unittest.TestCase):

    def test_passes_the_arguments_unchanged(self) -> None:
        self.assertEqual(
            emutf.build_emutf_cli_args(
                ["modules", "--module=CtsDeqpTestCases", "--days", "3"],
                json_mode=False,
            ),
            ["modules", "--module=CtsDeqpTestCases", "--days", "3"],
        )

    def test_drops_a_leading_separator(self) -> None:
        self.assertEqual(
            emutf.build_emutf_cli_args(["--", "--help"], json_mode=False),
            ["--help"],
        )

    def test_json_mode_applies_behind_a_dropped_leading_separator(self) -> None:
        cases = [
            (
                ["--", "--days=1", "boot-times"],
                [_JSON_FLAG, "--days=1", "boot-times"],
            ),
            (
                ["--", "--output_format=table", "boot-times"],
                ["--output_format=table", "boot-times"],
            ),
        ]
        for forwarded, expected in cases:
            with self.subTest(forwarded=forwarded):
                self.assertEqual(
                    emutf.build_emutf_cli_args(forwarded, json_mode=True), expected
                )

    def test_json_mode_asks_for_json(self) -> None:
        self.assertEqual(
            emutf.build_emutf_cli_args(["boot-times"], json_mode=True),
            [_JSON_FLAG, "boot-times"],
        )

    def test_json_mode_keeps_the_output_format_the_user_chose(self) -> None:
        for chosen in (
            ["--output_format=table"],
            ["--output_format", "table"],
            ["-output_format=table"],
        ):
            with self.subTest(chosen=chosen):
                self.assertEqual(
                    emutf.build_emutf_cli_args(
                        ["boot-times", *chosen], json_mode=True
                    ),
                    ["boot-times", *chosen],
                )

    def test_json_mode_ignores_an_output_format_behind_a_separator(self) -> None:
        # emutf_cli reads no flags behind "--", so the format is still to choose.
        forwarded = ["boot-times", "--", "--output_format=table"]

        self.assertEqual(
            emutf.build_emutf_cli_args(forwarded, json_mode=True),
            [_JSON_FLAG, *forwarded],
        )


class ResolveEmutfCliBinaryTest(unittest.TestCase):

    def setUp(self) -> None:
        super().setUp()
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self._dir = Path(temp_dir.name)
        self._empty_dir = self._dir / "empty"
        self._empty_dir.mkdir()
        self._no_default = str(self._dir / "no_published_emutf_cli.par")

    def _executable(self, *parts: str) -> str:
        path = self._dir.joinpath(*parts)
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    def _environ(self, override: str | None = None) -> dict[str, str]:
        environ = {"PATH": str(self._empty_dir)}
        if override is not None:
            environ[emutf.ENV_EMUTF_CLI_BIN] = override
        return environ

    def test_prefers_the_executable_named_by_the_env_override(self) -> None:
        override = self._executable("测试_é_emutf_cli.par")
        published = self._executable("published", emutf.EMUTF_CLI_BINARY_NAME)

        self.assertEqual(
            emutf.resolve_emutf_cli_binary(self._environ(override), published),
            override,
        )

    def test_override_without_a_directory_becomes_an_absolute_path(self) -> None:
        # The process runner would look a bare file name up on PATH.
        binary = self._executable(emutf.EMUTF_CLI_BINARY_NAME)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self._dir)

        resolved = emutf.resolve_emutf_cli_binary(
            self._environ(emutf.EMUTF_CLI_BINARY_NAME), self._no_default
        )

        self.assertIsNotNone(resolved)
        self.assertTrue(os.path.isabs(resolved))
        self.assertTrue(os.path.samefile(resolved, binary))

    def test_env_override_that_cannot_be_run_is_an_error(self) -> None:
        published = self._executable("published", emutf.EMUTF_CLI_BINARY_NAME)
        not_executable = self._dir / "not_executable.par"
        not_executable.write_text("#!/bin/sh\n", encoding="utf-8")
        not_executable.chmod(0o644)
        cases = [
            (str(self._dir / "no_such_emutf_cli.par"), "does not exist"),
            (str(self._empty_dir), "is not a file"),
        ]
        if os.name != "nt":  # Windows has no execute permission to take away.
            cases.append((str(not_executable), "is not executable"))
        for override, problem in cases:
            with self.subTest(problem=problem):
                with self.assertRaises(ExecutionError) as raised:
                    emutf.resolve_emutf_cli_binary(
                        self._environ(override), published
                    )

                message = str(raised.exception)
                self.assertIn(emutf.ENV_EMUTF_CLI_BIN, message)
                self.assertIn(override, message)
                self.assertIn(problem, message)

    def test_uses_the_published_binary_without_an_override(self) -> None:
        published = self._executable("published", emutf.EMUTF_CLI_BINARY_NAME)

        self.assertEqual(
            emutf.resolve_emutf_cli_binary(self._environ(), published), published
        )

    @unittest.skipIf(os.name == "nt", "emutf_cli.par is not a Windows executable")
    def test_falls_back_to_path(self) -> None:
        on_path = self._executable("on_path", emutf.EMUTF_CLI_BINARY_NAME)
        environ = {"PATH": str(Path(on_path).parent)}

        self.assertEqual(
            emutf.resolve_emutf_cli_binary(environ, self._no_default), on_path
        )

    def test_returns_none_when_emutf_cli_is_nowhere(self) -> None:
        self.assertIsNone(
            emutf.resolve_emutf_cli_binary(self._environ(), self._no_default)
        )

    @unittest.skipIf(os.name == "nt", "emutf_cli.par is not a Windows executable")
    def test_reads_only_the_environment_it_was_given(self) -> None:
        on_path = self._executable("on_path", emutf.EMUTF_CLI_BINARY_NAME)
        self.addCleanup(self._restore_path, os.environ.get("PATH"))
        os.environ["PATH"] = str(Path(on_path).parent)

        self.assertIsNone(emutf.resolve_emutf_cli_binary({}, self._no_default))

    def _restore_path(self, previous: str | None) -> None:
        if previous is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = previous


class EmutfCommandTest(unittest.TestCase):

    def test_runs_emutf_cli_with_the_given_arguments(self) -> None:
        ctx = _context()

        result = _command().execute(_args("boot-times", "--days=1"), ctx)

        self.assertTrue(result.ok)
        self.assertTrue(result.already_rendered)
        (call,) = ctx.fake_process_runner.calls
        self.assertEqual(call.args, (_FAKE_BINARY, "boot-times", "--days=1"))
        self.assertTrue(call.stream_output)
        self.assertEqual(call.timeout_sec, emutf.EMUTF_CLI_TIMEOUT_SEC)

    def test_json_mode_asks_emutf_cli_for_json(self) -> None:
        ctx = _context(json_mode=True)

        _command().execute(_args("regressions", "--source=xts"), ctx)

        (call,) = ctx.fake_process_runner.calls
        self.assertEqual(
            call.args, (_FAKE_BINARY, _JSON_FLAG, "regressions", "--source=xts")
        )

    def test_returns_the_exit_code_of_emutf_cli(self) -> None:
        ctx = _context()
        ctx.fake_process_runner.set_default_response(returncode=1)

        result = _command().execute(_args("scheduler"), ctx)

        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 1)
        self.assertTrue(result.already_rendered)

    def test_missing_binary_is_an_error_that_says_where_it_was_looked_for(
        self,
    ) -> None:
        ctx = _context()

        with self.assertRaises(ExecutionError) as raised:
            _command(binary=None).execute(_args("boot-times"), ctx)

        self.assertIn(emutf.DEFAULT_EMUTF_CLI_BIN, str(raised.exception))
        self.assertIn(emutf.ENV_EMUTF_CLI_BIN, raised.exception.remediation)
        self.assertEqual(ctx.fake_process_runner.calls, [])

    def test_timeout_is_an_error_that_names_the_arguments(self) -> None:
        ctx = _context()
        ctx.fake_process_runner.set_default_response(
            returncode=TIMEOUT_EXIT_CODE, timed_out=True
        )

        limit = f"{emutf.EMUTF_CLI_TIMEOUT_SEC:.0f}"
        with self.assertRaisesRegex(
            ExecutionError,
            f"did not finish within {limit} seconds .*modules --days=365",
        ):
            _command().execute(_args("modules", "--days=365"), ctx)

    def test_binary_that_cannot_be_started_is_an_error(self) -> None:
        ctx = _context()
        ctx.fake_process_runner.set_default_response(
            returncode=COMMAND_NOT_FOUND_EXIT_CODE,
            stderr=f"Executable not found: {_FAKE_BINARY}",
        )

        with self.assertRaisesRegex(
            ExecutionError,
            f"could not be started: Executable not found: {_FAKE_BINARY}",
        ):
            _command().execute(_args("boot-times"), ctx)

    def test_signal_killed_emutf_cli_is_an_error_that_names_the_signal(self) -> None:
        ctx = _context()
        ctx.fake_process_runner.set_default_response(returncode=-9)

        with self.assertRaisesRegex(
            ExecutionError,
            r"stopped by signal 9 \(SIGKILL\) \(arguments: modules --days=365\)",
        ) as raised:
            _command().execute(_args("modules", "--days=365"), ctx)

        self.assertIn("--days", raised.exception.remediation)

    def test_unknown_signal_number_still_reports_numeric_signal(self) -> None:
        ctx = _context()
        ctx.fake_process_runner.set_default_response(returncode=-999)

        with self.assertRaisesRegex(
            ExecutionError,
            r"stopped by signal 999 \(arguments: boot-times\)",
        ):
            _command().execute(_args("boot-times"), ctx)


class EmutfParserTest(unittest.TestCase):

    def _parse(self, *argv: str) -> argparse.Namespace:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        subparsers = parser.add_subparsers(dest="subcommand")
        emutf.register_parser(subparsers)
        return parser.parse_args(list(argv))

    def test_everything_after_the_command_goes_to_emutf_cli(self) -> None:
        args = self._parse("emutf", "regressions", "--source=xts", "--days", "3")

        self.assertEqual(
            args.emutf_args, ["regressions", "--source=xts", "--days", "3"]
        )
        self.assertIsInstance(
            getattr(args, COMMAND_INSTANCE_ATTR), emutf.EmutfCommand
        )

    def test_separator_lets_the_arguments_start_with_a_flag(self) -> None:
        args = self._parse("emutf", "--", "--days=1", "boot-times")

        self.assertEqual(
            emutf.build_emutf_cli_args(args.emutf_args, json_mode=False),
            ["--days=1", "boot-times"],
        )

    def test_dispatcher_exits_with_the_exit_code_of_emutf_cli(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        subparsers = parser.add_subparsers(dest="subcommand")
        _command().register(subparsers)
        args = parser.parse_args(["emutf", "boot-times"])
        ctx = _context()
        ctx.fake_process_runner.set_default_response(returncode=3)

        exit_code = CliDispatcher().dispatch(args, ctx=ctx)

        self.assertEqual(exit_code, 3)


if __name__ == "__main__":
    unittest.main()
