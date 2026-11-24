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
"""Process-group-isolated subprocess execution with descendant reaping."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
import os
import signal
import subprocess
from typing import TYPE_CHECKING

from core.errors import UsageError

if TYPE_CHECKING:
    from core.process import ProcessRunner

TIMEOUT_EXIT_CODE: int = 124
POSIX_DRAIN_TIMEOUT_SEC: float = 2.0
WINDOWS_DRAIN_TIMEOUT_SEC: float = 1.0
TASKKILL_TIMEOUT_SEC: float = 5.0
WINDOWS_CREATE_NEW_PROCESS_GROUP: int = 0x00000200


@dataclass(frozen=True)
class ProcessGroupOutcome:
    """Immutable outcome from a process-group-isolated subprocess run."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool


def coerce_subprocess_text(raw: str | bytes | None) -> str:
    """Decodes subprocess/TimeoutExpired text payloads into UTF-8 text."""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) else ""


_coerce_text = coerce_subprocess_text


def normalize_command_args(
    args: Sequence[str | os.PathLike[str]],
) -> tuple[str, ...]:
    """Validates and normalizes argv to a non-empty tuple of strings."""
    if isinstance(args, (str, bytes)):
        raise UsageError(
            "Subprocess command must be a sequence of arguments, not a raw string.",
            remediation=(
                "Pass a list or tuple of arguments such as ['git', 'status'] "
                "with shell=False."
            ),
        )
    normalized = tuple(os.fspath(arg) for arg in args)
    if not normalized or not str(normalized[0]).strip():
        raise UsageError(
            "Subprocess command sequence cannot be empty.",
            remediation=(
                "Provide a valid executable name as the first element of args."
            ),
        )
    return tuple(str(tok) for tok in normalized)


def normalize_cwd(cwd: str | os.PathLike[str] | None) -> str | None:
    """Converts a working directory path to string if provided."""
    if cwd is None:
        return None
    return os.fspath(cwd)


def _valid_pid(raw_pid: object) -> int | None:
    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
        return raw_pid if raw_pid > 0 else None
    return None


def _kill_posix_group(proc: subprocess.Popen[str]) -> None:
    pid = _valid_pid(getattr(proc, "pid", None))
    killpg = getattr(os, "killpg", None)
    if pid is not None and killpg is not None:
        try:
            killpg(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()


def _kill_windows_tree(
    proc: subprocess.Popen[str],
    runner: ProcessRunner | None,
) -> None:
    pid = _valid_pid(getattr(proc, "pid", None))
    if pid is not None and runner is not None:
        cmd = ["taskkill", "/F", "/T", "/PID", str(pid)]
        with suppress(Exception):
            res = runner.run(
                cmd,
                check=False,
                timeout_sec=TASKKILL_TIMEOUT_SEC,
                kill_process_group=False,
            )
            if res.ok:
                return
    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()


def _resolve_windows_runner(runner: ProcessRunner | None) -> ProcessRunner:
    if runner is not None:
        return runner
    from core.process import SubprocessRunner  # pylint: disable=import-outside-toplevel

    return SubprocessRunner(event_bus=None)


def _close_pipes(proc: subprocess.Popen[str]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None and not getattr(stream, "closed", False):
            with suppress(OSError, ValueError):
                stream.close()


def _finalize_process_group(
    proc: subprocess.Popen[str],
    *,
    is_win: bool,
    terminated: bool,
    drain: float,
    runner: ProcessRunner | None,
) -> None:
    """Reaps any surviving process group members and closes pipe handles."""
    try:
        if not is_win and (not terminated or proc.poll() is None):
            _kill_posix_group(proc)
        if proc.poll() is None:
            if is_win and terminated:
                with suppress(OSError):
                    proc.kill()
            elif is_win:
                _kill_windows_tree(proc, _resolve_windows_runner(runner))
            with suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=drain)
    finally:
        _close_pipes(proc)


def run_in_process_group(
    args: Sequence[str | os.PathLike[str]],
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    timeout_sec: float | None = None,
    input_text: str | None = None,
    stream_output: bool = False,
    runner: ProcessRunner | None = None,
) -> ProcessGroupOutcome:
    """Runs `args` in its own session/group and reaps descendants on exit."""
    argv = list(normalize_command_args(args))
    norm_cwd = normalize_cwd(cwd)
    is_win = os.name == "nt"
    if is_win:
        flag = getattr(
            subprocess,
            "CREATE_NEW_PROCESS_GROUP",
            WINDOWS_CREATE_NEW_PROCESS_GROUP,
        )
        grp_kw: dict[str, object] = {"creationflags": flag}
    else:
        grp_kw = {"start_new_session": True}
    pipe = None if stream_output else subprocess.PIPE
    proc: subprocess.Popen[str] = subprocess.Popen(
        argv,
        cwd=norm_cwd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=pipe,
        stderr=pipe,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        **grp_kw,  # type: ignore[arg-type]
    )
    drain = WINDOWS_DRAIN_TIMEOUT_SEC if is_win else POSIX_DRAIN_TIMEOUT_SEC
    terminated = False
    try:
        raw_out, raw_err = proc.communicate(
            input=input_text, timeout=timeout_sec
        )
        rc = proc.returncode
        code = rc if isinstance(rc, int) and not isinstance(rc, bool) else 0
        return ProcessGroupOutcome(
            code,
            coerce_subprocess_text(raw_out),
            coerce_subprocess_text(raw_err),
            False,
        )
    except subprocess.TimeoutExpired as exc:
        terminated = True
        if is_win:
            _kill_windows_tree(proc, _resolve_windows_runner(runner))
        else:
            _kill_posix_group(proc)
        try:
            raw_out, raw_err = proc.communicate(timeout=drain)
            out = coerce_subprocess_text(raw_out)
            err = coerce_subprocess_text(raw_err)
        except subprocess.TimeoutExpired as d_exc:
            out = coerce_subprocess_text(d_exc.stdout or exc.stdout)
            err = coerce_subprocess_text(d_exc.stderr or exc.stderr)
        except (OSError, ValueError):
            out = coerce_subprocess_text(exc.stdout)
            err = coerce_subprocess_text(exc.stderr)
        return ProcessGroupOutcome(TIMEOUT_EXIT_CODE, out, err, True)
    finally:
        _finalize_process_group(
            proc,
            is_win=is_win,
            terminated=terminated,
            drain=drain,
            runner=runner,
        )
