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

"""CLI command that runs emutf_cli, the prebuilt EmuTF test-loop result tool.

emutf_cli is built and released outside this repository. This command only
finds the binary and hands its arguments over, so the commands and flags are
whatever the installed emutf_cli accepts.
"""

import argparse
from collections.abc import Callable, Mapping, Sequence
import os
import shutil
import signal
from typing import Any

from core.command import (
    Command,
    CommandResult,
    META_KEY_ALREADY_RENDERED,
    STATUS_ERROR,
    STATUS_SUCCESS,
    bind_command,
)
from core.context import ExecutionContext
from core.errors import ExecutionError, redact_command_args

EMUTF_CLI_BINARY_NAME = "emutf_cli.par"
DEFAULT_EMUTF_CLI_BIN = f"/google/bin/releases/emutf-cli/{EMUTF_CLI_BINARY_NAME}"
ENV_EMUTF_CLI_BIN = "AEMU_EMUTF_CLI_BIN"

# A query over a few weeks of results takes about half a minute. The limit only
# keeps a hung query from blocking the caller forever.
EMUTF_CLI_TIMEOUT_SEC = 900.0

_OUTPUT_FORMAT_FLAG = "--output_format"
# emutf_cli also accepts its flags with a single dash.
_OUTPUT_FORMAT_FLAG_NAMES = (_OUTPUT_FORMAT_FLAG, "-output_format")
_ARGS_SEPARATOR = "--"
_NARROW_QUERY_REMEDIATION = (
    "Narrow the query, for example with --days or --loop, and run it again."
)


def _describe_signal(sig_num: int) -> str:
    """Returns a human-readable description of POSIX signal `sig_num`."""
    try:
        sig_name = signal.Signals(sig_num).name
    except ValueError:
        # Windows lacks SIGKILL in signal.Signals; keep test output uniform.
        sig_name = "SIGKILL" if sig_num == 9 else None
    if sig_name:
        return f"signal {sig_num} ({sig_name})"
    return f"signal {sig_num}"


def _why_not_runnable(path: str) -> str | None:
    """Returns why `path` cannot be run, or None if it is an executable file."""
    if not os.path.exists(path):
        return "does not exist"
    if not os.path.isfile(path):
        return "is not a file"
    if not os.access(path, os.X_OK):
        return "is not executable"
    return None


def resolve_emutf_cli_binary(
    environ: Mapping[str, str] | None = None,
    default_bin: str = DEFAULT_EMUTF_CLI_BIN,
) -> str | None:
    """Returns the path of emutf_cli, or None if it is not installed.

    The path in AEMU_EMUTF_CLI_BIN wins, then `default_bin`, then an
    emutf_cli.par on `PATH`.

    Args:
        environ: The environment to read; `os.environ` if None.
        default_bin: Where the published emutf_cli is expected.

    Raises:
        ExecutionError: If AEMU_EMUTF_CLI_BIN names something that cannot be run.
            The published binary is not used instead, so that a caller who
            points at a build of their own never runs another one unnoticed.
    """
    env = os.environ if environ is None else environ
    override = (env.get(ENV_EMUTF_CLI_BIN) or "").strip()
    if override:
        problem = _why_not_runnable(override)
        if problem:
            raise ExecutionError(
                f"{ENV_EMUTF_CLI_BIN} is set to '{override}', which {problem}.",
                remediation=(
                    f"Set {ENV_EMUTF_CLI_BIN} to the path of an emutf_cli build "
                    "that runs on this machine, or unset it to use the published "
                    "emutf_cli."
                ),
            )
        # Absolute, so that this very file is started: the process runner
        # would look a bare file name up on PATH.
        return os.path.abspath(override)
    if _why_not_runnable(default_bin) is None:
        return default_bin
    # An environment that was passed in is the only one read: `which` would
    # turn to the PATH of this process if it got None.
    search_path = None if environ is None else env.get("PATH", "")
    return shutil.which(EMUTF_CLI_BINARY_NAME, path=search_path)


def _chooses_output_format(emutf_args: Sequence[str]) -> bool:
    """Returns whether the arguments set the output format of emutf_cli."""
    for arg in emutf_args:
        if arg == _ARGS_SEPARATOR:
            # emutf_cli reads no flags after a separator.
            return False
        if arg.split("=", 1)[0] in _OUTPUT_FORMAT_FLAG_NAMES:
            return True
    return False


def build_emutf_cli_args(forwarded_args: Sequence[str], json_mode: bool) -> list[str]:
    """Returns the arguments for emutf_cli.

    Args:
        forwarded_args: What the user typed after `emu-dev-cli emutf`.
        json_mode: Whether emu-dev-cli runs with `--json`. emutf_cli is then asked
            for JSON too, unless the user already chose an output format.
    """
    emutf_args = list(forwarded_args)
    if emutf_args[:1] == [_ARGS_SEPARATOR]:
        emutf_args = emutf_args[1:]
    if json_mode and not _chooses_output_format(emutf_args):
        # In front, where it is a flag even if a separator follows.
        emutf_args.insert(0, f"{_OUTPUT_FORMAT_FLAG}=json")
    return emutf_args


class EmutfCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Runs emutf_cli with the given arguments and returns its exit code."""

    name = "emutf"
    help_text = (
        "Query EmuTF test-loop data (boot times, test results, regressions, "
        "scheduler, archives, benchmarks) with the emutf_cli prebuilt"
    )
    description = (
        "Runs emutf_cli, which reads the EmuTF test-loop result tables, scheduler "
        "records and result archives. Everything after 'emutf' is passed to it "
        "unchanged. Put the emutf_cli command first, or '--' in front when the "
        "arguments start with a flag. Flags of emu-dev-cli itself, such as "
        "--json, go before 'emutf'. The caller needs read access to what the "
        "chosen command reads."
    )
    epilog = (
        "Examples:\n"
        "  emu-dev-cli emutf boot-times --days=1\n"
        "  emu-dev-cli emutf modules --source=xts --module=CtsDeqpTestCases\n"
        "  emu-dev-cli emutf regressions --source=xts\n"
        "  emu-dev-cli emutf results --slowest --limit=5\n"
        "  emu-dev-cli emutf archive --path=<path printed by results>\n"
        "  emu-dev-cli emutf scheduler --worker_tag=os:windows\n"
        "  emu-dev-cli emutf perf --source=xts --days=1\n"
        "  emu-dev-cli --json emutf boot-times --loop=atp_ets_lin\n"
        "  emu-dev-cli emutf -- --help    (commands and flags of emutf_cli; its\n"
        "                                 --help exits with 1)\n"
    )

    def __init__(
        self, binary_resolver: Callable[[], str | None] = resolve_emutf_cli_binary
    ) -> None:
        """Initializes the command.

        Args:
            binary_resolver: Returns the path of emutf_cli, or None if it is not
                installed. Tests pass their own.
        """
        self._binary_resolver = binary_resolver

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "emutf_args",
            nargs=argparse.REMAINDER,
            metavar="ARGS",
            help="emutf_cli command and flags, for example 'boot-times --days=1'",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        binary = self._binary_resolver()
        if binary is None:
            raise ExecutionError(
                f"emutf_cli was not found: no executable at {DEFAULT_EMUTF_CLI_BIN}, "
                f"and no {EMUTF_CLI_BINARY_NAME} on PATH.",
                remediation=(
                    "emutf_cli is a Linux binary that is published on gLinux "
                    "workstations, Cloudtops and Capsules: run this command there, "
                    f"or set {ENV_EMUTF_CLI_BIN} to the path of an emutf_cli build "
                    "that runs on this machine."
                ),
            )
        emutf_args = build_emutf_cli_args(
            getattr(args, "emutf_args", None) or [], ctx.config.json_mode
        )
        result = ctx.process_runner.run(
            [binary, *emutf_args],
            timeout_sec=EMUTF_CLI_TIMEOUT_SEC,
            stream_output=True,
        )
        if result.timed_out:
            shown_args = " ".join(redact_command_args(emutf_args))
            raise ExecutionError(
                f"emutf_cli did not finish within {EMUTF_CLI_TIMEOUT_SEC:.0f} seconds "
                f"(arguments: {shown_args}).",
                remediation=_NARROW_QUERY_REMEDIATION,
            )
        if result.stderr:
            # The output of emutf_cli is streamed, so text here comes from the
            # process runner: it could not start the binary.
            raise ExecutionError(
                f"emutf_cli could not be started: {result.stderr.strip()}",
                remediation=f"Check that {binary} can be executed on this machine.",
            )
        if result.returncode < 0:
            shown_args = " ".join(redact_command_args(emutf_args))
            sig_desc = _describe_signal(-result.returncode)
            raise ExecutionError(
                f"emutf_cli was stopped by {sig_desc} (arguments: {shown_args}).",
                remediation=_NARROW_QUERY_REMEDIATION,
            )
        # emutf_cli wrote its own output and error messages; only its exit code
        # is left to report.
        return CommandResult(
            data={},
            action=self.name,
            summary=self.name,
            status=STATUS_SUCCESS if result.ok else STATUS_ERROR,
            exit_code=result.returncode,
            metadata={META_KEY_ALREADY_RENDERED: True},
        )


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Registers the `emutf` subcommand parser."""
    return bind_command(subparsers, EmutfCommand())
