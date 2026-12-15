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
"""`emu-dev-cli monitor` command group proxying the Android Emulator Resource Monitor."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import math
import re
import signal
import sys
from typing import Any

from core.command import (
    Command,
    CommandGroup,
    CommandResult,
    META_KEY_ALREADY_RENDERED,
    STATUS_ERROR,
    STATUS_SUCCESS,
    bind_command,
)
from core.context import ExecutionContext
from core.errors import ExecutionError, ExitCode, UsageError, redact_command_args
from core.process import (
    COMMAND_NOT_FOUND_EXIT_CODE,
    PERMISSION_DENIED_EXIT_CODE,
    describe_signal,
)
from lib.resource_monitor import (
    BACKEND_CHOICES,
    DEFAULT_SNAPSHOT_TIMEOUT_SEC,
    ENV_RESOURCE_MONITOR_BIN,
    RECORD_TIMEOUT_GRACE_SEC,
    ResolvedMonitorBackend,
    build_raw_monitor_args,
    resolve_monitor_backend,
    run_monitor_process,
)

MAX_DURATION_SEC = 365.0 * 86400.0
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_STARTUP_STDERR_PREFIXES: tuple[str, ...] = (
    "Executable not found:",
    "Permission denied executing ",
    "OS error executing ",
)
BackendResolver = Callable[[str], ResolvedMonitorBackend]


def _stdout_is_tty() -> bool:
    """Returns True when `sys.stdout` is attached to an interactive TTY."""
    isatty = getattr(sys.stdout, "isatty", None)
    return bool(isatty()) if callable(isatty) else False


def _validate_positive_finite(
    value: float, flag_name: str, *, max_value: float | None = None
) -> None:
    """Validates that a numeric CLI option is finite, > 0, and within `max_value`."""
    if not math.isfinite(value) or value <= 0.0:
        raise UsageError(
            f"{flag_name} must be a positive finite number (got {value}).",
            remediation=f"Pass a positive number for {flag_name}, for example '{flag_name} 15'.",
        )
    if max_value is not None and value > max_value:
        raise UsageError(
            f"{flag_name} must be at most {max_value:.0f} seconds (got {value}).",
            remediation=f"Pass a value between 0 and {max_value:.0f} seconds for {flag_name}.",
        )


def _validate_non_negative_int(value: int, flag_name: str) -> None:
    """Validates that an integer CLI option is >= 0."""
    if value < 0:
        raise UsageError(
            f"{flag_name} must be non-negative (got {value}).",
            remediation=f"Pass 0 or a positive integer for {flag_name}.",
        )


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    """Registers flags shared across snapshot, record, and live subcommands."""
    parser.add_argument(
        "--device", default=None, help="Scope telemetry to one device serial or AVD name"
    )
    parser.add_argument(
        "--adb-path", default=None, help="Explicit path to adb, bypassing PATH/SDK discovery"
    )
    parser.add_argument("--csv", action="store_true", help="Export time-series data to CSV on exit")
    parser.add_argument(
        "-o", "--out-dir", default=None, help="Directory to save session summaries and CSV files"
    )
    parser.add_argument(
        "--no-summary", action="store_true", help="Disable saving the text session summary file"
    )
    parser.add_argument(
        "--backend",
        choices=BACKEND_CHOICES,
        default="auto",
        help="Backend: auto (prefer fresh Rust binary, else bundled Python), rust, or python",
    )


def _add_session_flags(parser: argparse.ArgumentParser) -> None:
    """Registers flags shared by multi-sample sessions (`record` and `live`)."""
    parser.add_argument(
        "-i", "--interval", type=float, default=None, help="Refresh interval in seconds (default: 2.0)"
    )
    parser.add_argument("--headless", action="store_true", help="Suppress interactive TUI output")
    parser.add_argument(
        "--netsim-pcap",
        nargs="?",
        const="",
        default=None,
        metavar="DIR",
        help="Enable netsim pcap capture and harvest to DIR (default: <out-dir>/netsim_pcaps)",
    )
    parser.add_argument(
        "--netsim-pcap-max-mb",
        type=int,
        default=None,
        help="Max disk space in MB for harvested netsim pcaps (default: 500)",
    )
    parser.add_argument(
        "--no-netsim-log", action="store_true", help="Disable tailing netsimd stderr logs"
    )


def _validate_session_flags(args: argparse.Namespace) -> None:
    """Validates numeric session flags before spawning a monitor process."""
    if (interval := getattr(args, "interval", None)) is not None:
        _validate_positive_finite(interval, "--interval")
    if (pcap_max := getattr(args, "netsim_pcap_max_mb", None)) is not None:
        _validate_non_negative_int(pcap_max, "--netsim-pcap-max-mb")


def _append_common_monitor_args(
    monitor_args: list[str], args: argparse.Namespace, *, json_mode: bool
) -> None:
    """Appends common monitor flags to `monitor_args` using `--flag=value` for strings."""
    if json_mode:
        monitor_args.extend(["-f", "json"])
    if getattr(args, "device", None) is not None:
        monitor_args.append(f"--device={args.device}")
    if getattr(args, "adb_path", None) is not None:
        monitor_args.append(f"--adb-path={args.adb_path}")
    if getattr(args, "csv", False):
        monitor_args.append("--csv")
    if getattr(args, "out_dir", None) is not None:
        monitor_args.append(f"--out-dir={args.out_dir}")
    if getattr(args, "no_summary", False):
        monitor_args.append("--no-summary")


def _append_session_monitor_args(
    monitor_args: list[str], args: argparse.Namespace, *, force_headless: bool = False
) -> None:
    """Appends multi-sample session flags to `monitor_args`."""
    if (interval := getattr(args, "interval", None)) is not None:
        monitor_args.extend(["--interval", str(interval)])
    if force_headless or getattr(args, "headless", False):
        monitor_args.append("--headless")
    if (netsim_pcap := getattr(args, "netsim_pcap", None)) is not None:
        monitor_args.append("--netsim-pcap" if netsim_pcap == "" else f"--netsim-pcap={netsim_pcap}")
    if (pcap_max := getattr(args, "netsim_pcap_max_mb", None)) is not None:
        monitor_args.extend(["--netsim-pcap-max-mb", str(pcap_max)])
    if getattr(args, "no_netsim_log", False):
        monitor_args.append("--no-netsim-log")


def _backend_remediation(resolved: ResolvedMonitorBackend) -> str:
    """Returns backend-appropriate recovery guidance for monitor failures."""
    if resolved.kind == "override":
        return f"Check or unset {ENV_RESOURCE_MONITOR_BIN} ('{resolved.source_path}')."
    if resolved.kind == "rust":
        return f"Verify '{resolved.source_path}' is runnable, or pass --backend python."
    return (
        "Verify the Python runtime and psutil dependency are available, "
        "or run `emu-dev-cli update`."
    )


def _rendered_result(action: str, exit_code: int) -> CommandResult[dict[str, Any]]:
    """Builds a CommandResult whose output has already been streamed or written."""
    return CommandResult(
        data={},
        action=action,
        summary=action,
        status=STATUS_SUCCESS if exit_code == 0 else STATUS_ERROR,
        exit_code=exit_code,
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def _execute_monitor(
    *,
    action: str,
    backend_mode: str,
    backend_resolver: BackendResolver,
    monitor_args: Sequence[str],
    ctx: ExecutionContext,
    timeout_sec: float | None,
) -> CommandResult[dict[str, Any]]:
    """Resolves the backend, runs the monitor, enforces error boundaries, and renders output."""
    resolved = backend_resolver(backend_mode)
    stream_output = not ctx.config.json_mode
    result = run_monitor_process(
        ctx.process_runner, resolved, monitor_args,
        timeout_sec=timeout_sec, stream_output=stream_output,
    )
    if result.timed_out:
        shown_args = " ".join(redact_command_args(monitor_args))
        limit = f"{timeout_sec:.0f}" if timeout_sec is not None else "configured"
        remediation = (
            "Reduce --duration or pass --device to scope monitoring, then retry."
            if "--duration" in monitor_args
            else "Pass --device to scope monitoring or check adb and emulator responsiveness, then retry."
        )
        raise ExecutionError(
            f"Resource monitor did not finish within {limit} seconds (arguments: {shown_args}).",
            remediation=remediation,
        )

    startup_failed = (
        (not result.ok)
        and (not result.stdout.strip())
        and (
            result.returncode in (COMMAND_NOT_FOUND_EXIT_CODE, PERMISSION_DENIED_EXIT_CODE)
            or result.stderr.startswith(_STARTUP_STDERR_PREFIXES)
        )
    )
    if startup_failed:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise ExecutionError(
            f"Resource monitor could not be started: {detail}",
            remediation=_backend_remediation(resolved),
        )

    if result.returncode < 0:
        if stream_output and result.returncode == -int(signal.SIGINT):
            return _rendered_result(action, int(ExitCode.INTERRUPTED))
        shown_args = " ".join(redact_command_args(monitor_args))
        sig_desc = describe_signal(-result.returncode)
        raise ExecutionError(
            f"Resource monitor was stopped by {sig_desc} (arguments: {shown_args}).",
            remediation="Retry the monitor command or check host process limits.",
        )

    if not stream_output and not result.ok and not result.stdout.strip():
        cleaned = _ANSI_ESCAPE_RE.sub("", result.stderr).strip()
        if result.returncode == 2:
            detail = cleaned or f"exit code {result.returncode}"
            shown_args = " ".join(redact_command_args(monitor_args))
            raise UsageError(
                f"Resource monitor rejected arguments ({shown_args}): {detail}",
                remediation="Run `emu-dev-cli monitor raw -- --help` to see supported monitor flags.",
            )
        suffix = f": {cleaned}" if cleaned else "."
        raise ExecutionError(
            f"Resource monitor exited with code {result.returncode} without JSON output{suffix}",
            remediation=_backend_remediation(resolved),
        )

    if not stream_output:
        if result.stdout:
            sys.stdout.write(result.stdout)
            sys.stdout.flush()
        if result.stderr:
            sys.stderr.write(result.stderr)
            sys.stderr.flush()

    return _rendered_result(action, result.returncode)


class MonitorSnapshotCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Captures one host, emulator, guest, and netsim telemetry tick (`--once`)."""

    name = "snapshot"
    help_text = "Capture a single-tick resource telemetry snapshot (--once)"
    description = (
        "Runs the resource monitor with --once. Under --json, emits the canonical "
        "schema_version 1 AgentSummary or AgentErrorReport on stdout."
    )

    def __init__(self, backend_resolver: BackendResolver = resolve_monitor_backend) -> None:
        self._backend_resolver = backend_resolver

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        _add_common_flags(parser)

    def execute(self, args: argparse.Namespace, ctx: ExecutionContext) -> CommandResult[dict[str, Any]]:
        monitor_args = ["--once"]
        _append_common_monitor_args(monitor_args, args, json_mode=ctx.config.json_mode)
        return _execute_monitor(
            action="monitor_snapshot", backend_mode=str(getattr(args, "backend", "auto")),
            backend_resolver=self._backend_resolver, monitor_args=monitor_args,
            ctx=ctx, timeout_sec=DEFAULT_SNAPSHOT_TIMEOUT_SEC,
        )


class MonitorRecordCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Records resource telemetry for a bounded `--duration` in seconds."""

    name = "record"
    help_text = "Record resource telemetry for a bounded duration (--duration SECS)"
    description = (
        "Runs the resource monitor for a fixed duration in seconds and prints aggregated "
        "avg/p95/peak metrics. Automatically runs headless under --json or non-TTY stdout."
    )

    def __init__(
        self, backend_resolver: BackendResolver = resolve_monitor_backend,
        *, isatty_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._backend_resolver = backend_resolver
        self._isatty_fn = isatty_fn

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--duration", type=float, required=True,
            help="Monitoring duration in seconds (must be positive and finite)",
        )
        _add_common_flags(parser)
        _add_session_flags(parser)

    def validate(self, args: argparse.Namespace, ctx: ExecutionContext) -> argparse.Namespace:
        del ctx
        _validate_positive_finite(args.duration, "--duration", max_value=MAX_DURATION_SEC)
        _validate_session_flags(args)
        return args

    def execute(self, args: argparse.Namespace, ctx: ExecutionContext) -> CommandResult[dict[str, Any]]:
        monitor_args = ["--duration", str(args.duration)]
        _append_common_monitor_args(monitor_args, args, json_mode=ctx.config.json_mode)
        is_tty = self._isatty_fn() if self._isatty_fn is not None else _stdout_is_tty()
        _append_session_monitor_args(monitor_args, args, force_headless=ctx.config.json_mode or not is_tty)
        timeout_sec = max(DEFAULT_SNAPSHOT_TIMEOUT_SEC, float(args.duration) + RECORD_TIMEOUT_GRACE_SEC)
        return _execute_monitor(
            action="monitor_record", backend_mode=str(getattr(args, "backend", "auto")),
            backend_resolver=self._backend_resolver, monitor_args=monitor_args,
            ctx=ctx, timeout_sec=timeout_sec,
        )


class MonitorLiveCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Launches the interactive resource monitor TUI until Ctrl+C."""

    name = "live"
    help_text = "Launch the interactive terminal resource monitor until Ctrl+C"
    description = (
        "Streams the interactive resource monitor directly to the terminal with no "
        "subprocess timeout and clean Ctrl+C handling."
    )

    def __init__(self, backend_resolver: BackendResolver = resolve_monitor_backend) -> None:
        self._backend_resolver = backend_resolver

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        _add_common_flags(parser)
        _add_session_flags(parser)
        parser.add_argument(
            "--auto-save-interval",
            type=int,
            default=None,
            help="Auto-save summary interval in minutes (0 to disable; monitor default: 5)",
        )

    def validate(self, args: argparse.Namespace, ctx: ExecutionContext) -> argparse.Namespace:
        if ctx.config.json_mode:
            raise UsageError(
                "`emu-dev-cli monitor live` is an interactive TUI and does not support --json.",
                remediation=(
                    "Use `emu-dev-cli --json monitor snapshot` or "
                    "`emu-dev-cli --json monitor record --duration <secs>` for JSON output."
                ),
            )
        _validate_session_flags(args)
        if (auto_save := getattr(args, "auto_save_interval", None)) is not None:
            _validate_non_negative_int(auto_save, "--auto-save-interval")
        return args

    def execute(self, args: argparse.Namespace, ctx: ExecutionContext) -> CommandResult[dict[str, Any]]:
        monitor_args: list[str] = []
        _append_common_monitor_args(monitor_args, args, json_mode=False)
        _append_session_monitor_args(monitor_args, args)
        if (auto_save := getattr(args, "auto_save_interval", None)) is not None:
            monitor_args.extend(["--auto-save-interval", str(auto_save)])
        return _execute_monitor(
            action="monitor_live", backend_mode=str(getattr(args, "backend", "auto")),
            backend_resolver=self._backend_resolver, monitor_args=monitor_args,
            ctx=ctx, timeout_sec=None,
        )


class MonitorRawCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Passes arbitrary arguments directly through to the resource monitor."""

    name = "raw"
    help_text = "Pass arbitrary flags directly through to the resource monitor"
    description = (
        "Forwards all remaining arguments to the resolved resource monitor backend. "
        "Put '--' before monitor flags such as '--help'."
    )

    def __init__(self, backend_resolver: BackendResolver = resolve_monitor_backend) -> None:
        self._backend_resolver = backend_resolver

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--backend",
            choices=BACKEND_CHOICES,
            default="auto",
            help="Backend to run: auto (prefer fresh Rust binary, else bundled Python), rust, or python",
        )
        parser.add_argument(
            "monitor_args",
            nargs=argparse.REMAINDER,
            metavar="ARGS",
            help="Arguments forwarded to the resource monitor (prefix flags with '--')",
        )

    def execute(self, args: argparse.Namespace, ctx: ExecutionContext) -> CommandResult[dict[str, Any]]:
        monitor_args = build_raw_monitor_args(
            getattr(args, "monitor_args", None) or [], json_mode=ctx.config.json_mode
        )
        return _execute_monitor(
            action="monitor_raw", backend_mode=str(getattr(args, "backend", "auto")),
            backend_resolver=self._backend_resolver, monitor_args=monitor_args,
            ctx=ctx, timeout_sec=None,
        )


class MonitorCommand(CommandGroup):
    """Command group for Android Emulator Resource Monitor subcommands."""

    name = "monitor"
    help_text = "Monitor host, emulator, guest, and netsim CPU/RAM/GPU resources"
    description = (
        "Proxies the Android Emulator Resource Monitor for single-tick snapshots, "
        "bounded metric captures, interactive TUI monitoring, and raw passthrough."
    )
    subcommand_dest = "monitor_subcommand"
    subcommand_help = "Resource monitor subcommands"

    def __init__(self, backend_resolver: BackendResolver = resolve_monitor_backend) -> None:
        super().__init__(
            subcommands=(
                MonitorSnapshotCommand(backend_resolver=backend_resolver),
                MonitorRecordCommand(backend_resolver=backend_resolver),
                MonitorLiveCommand(backend_resolver=backend_resolver),
                MonitorRawCommand(backend_resolver=backend_resolver),
            )
        )


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Registers the `monitor` command group parser."""
    return bind_command(subparsers, MonitorCommand())
