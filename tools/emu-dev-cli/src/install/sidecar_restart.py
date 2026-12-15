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
"""Procfs discovery and restart helpers for installed `aemu-harness` sidecars."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import signal
import subprocess
import time

logger = logging.getLogger(__name__)

_EXIT_POLL_ATTEMPTS = 12
_EXIT_POLL_INTERVAL_S = 0.05
_POST_EXIT_SETTLE_DELAY_S = 0.1
_ANTIGRAVITY_MANAGED_ENV_KEY = "ANTIGRAVITY_SIDECAR_WEB_PORT"


@dataclass(frozen=True)
class _ProcMatch:
    pid: int
    cwd: Path | None
    cmdline: list[str]


@dataclass(frozen=True)
class _SidecarLaunchSpec:
    cmdline: list[str]
    cwd: str
    env: dict[str, str]

    def identity_key(self) -> tuple[str, tuple[str, ...]]:
        return self.cwd, tuple(self.cmdline)


@dataclass(frozen=True)
class _RestartContext:
    sidecars_dir: Path
    scan_root: Path
    kill_fn: Callable[[int, int], None]
    popen_fn: Callable[..., object] | None
    sleep_fn: Callable[[float], None]
    spawn_kwargs_fn: Callable[[dict[str, str]], dict[str, object]] | None = None


def _read_proc_environ(pdir: Path) -> dict[str, str] | None:
    """Reads key/value pairs from `/proc/<pid>/environ`, returning None when unreadable."""
    try:
        raw_env = (pdir / "environ").read_bytes().decode("utf-8", errors="ignore")
    except OSError as exc:
        logger.debug("Ignored error reading %s/environ: %s", pdir, exc)
        return None
    parsed: dict[str, str] = {}
    for item in raw_env.split("\x00"):
        if "=" not in item:
            continue
        key, val = item.split("=", 1)
        if key:
            parsed[key] = val
    return parsed or None


def _build_respawn_env(proc_env: dict[str, str] | None) -> dict[str, str]:
    """Returns `proc_env` or a fallback `os.environ` copy without host-managed port vars."""
    if proc_env:
        return proc_env
    return {
        k: v for k, v in os.environ.items() if k != _ANTIGRAVITY_MANAGED_ENV_KEY
    }


def _read_proc_cwd(pdir: Path) -> Path | None:
    """Reads `/proc/<pid>/cwd`, stripping Windows extended-length `\\\\?\\` link prefixes."""
    try:
        link_target = os.readlink(pdir / "cwd").removeprefix("\\\\?\\")
        return Path(link_target).resolve()
    except OSError as exc:
        logger.debug("Ignored error reading %s/cwd: %s", pdir, exc)
        return None


def _read_proc_cmdline(pdir: Path) -> list[str]:
    try:
        raw_cmd = (pdir / "cmdline").read_bytes().decode("utf-8", errors="ignore")
    except OSError as exc:
        logger.debug("Ignored error reading %s/cmdline: %s", pdir, exc)
        return []
    return [tok for tok in raw_cmd.split("\x00") if tok]


def _token_points_to_sidecar(
    token: str, sidecars_dir: Path, proc_cwd: Path | None
) -> bool:
    """Resolves `token` relative to `proc_cwd` (never the installer's CWD) before matching."""
    if "server.py" not in token:
        return False
    tok_path = Path(token)
    if not tok_path.is_absolute():
        if proc_cwd is None:
            return False
        tok_path = proc_cwd / tok_path
    try:
        return tok_path.resolve().is_relative_to(sidecars_dir)
    except OSError:
        return False


def _match_sidecar_proc(
    entry: os.DirEntry[str],
    sidecars_dir: Path,
    self_pid: int,
    proc_root: Path,
) -> _ProcMatch | None:
    """Returns `_ProcMatch` when `entry`'s `cwd` or `server.py` arg lies inside `sidecars_dir`."""
    if not entry.name.isdigit():
        return None
    pid = int(entry.name)
    if pid == self_pid:
        return None
    pdir = proc_root / entry.name
    proc_cwd = _read_proc_cwd(pdir)
    cmdline = _read_proc_cmdline(pdir)
    if proc_cwd is not None and proc_cwd.is_relative_to(sidecars_dir):
        return _ProcMatch(pid=pid, cwd=proc_cwd, cmdline=cmdline)
    for token in cmdline:
        if _token_points_to_sidecar(token, sidecars_dir, proc_cwd):
            return _ProcMatch(pid=pid, cwd=proc_cwd, cmdline=cmdline)
    return None


def _list_scandir_entries(scan_root: Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(scan_root) as entries:
            return list(entries)
    except OSError as exc:
        logger.debug("Ignored error scanning %s: %s", scan_root, exc)
        return []


def _iter_sidecar_procs(
    scan_root: Path, sidecars_dir: Path, self_pid: int
) -> Iterator[_ProcMatch]:
    """Yields sidecar `_ProcMatch` records from `scan_root` using a managed `os.scandir`."""
    for entry in _list_scandir_entries(scan_root):
        match = _match_sidecar_proc(entry, sidecars_dir, self_pid, scan_root)
        if match is not None:
            yield match


def _is_host_managed_env(proc_env: dict[str, str] | None) -> bool:
    return proc_env is not None and _ANTIGRAVITY_MANAGED_ENV_KEY in proc_env


def _reap_direct_child_if_exited(pid: int) -> bool:
    """Reaps `pid` without blocking if it is an exited direct child."""
    if not hasattr(os, "waitpid") or not hasattr(os, "WNOHANG"):
        return False
    try:
        reaped_pid, _ = os.waitpid(pid, os.WNOHANG)
        return reaped_pid == pid
    except ChildProcessError:
        return False
    except OSError as exc:
        logger.debug("Ignored waitpid error for sidecar pid=%d: %s", pid, exc)
        return False


def _probe_pid_status(pid: int, kill: Callable[[int, int], None]) -> str:
    """Probes `pid` via signal 0, returning `'exited'`, `'alive'`, or `'error'`."""
    if kill is os.kill and _reap_direct_child_if_exited(pid):
        return "exited"
    try:
        kill(pid, 0)
        return "alive"
    except ProcessLookupError:
        return "exited"
    except PermissionError as exc:
        logger.debug("Sidecar pid=%d still alive (EPERM): %s", pid, exc)
        return "error"
    except OSError as exc:
        logger.debug("Probe for sidecar pid=%d raised OSError: %s", pid, exc)
        return "error"


def _wait_for_pid_exit(
    pid: int,
    kill_fn: Callable[[int, int], None] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> bool:
    """Polls up to 600ms for `pid` to exit, settles 100ms, and confirms exit before respawn."""
    kill = kill_fn or os.kill
    sleep = sleep_fn or time.sleep
    exited = False
    for _ in range(_EXIT_POLL_ATTEMPTS):
        status = _probe_pid_status(pid, kill)
        if status == "exited":
            exited = True
            break
        if status == "error":
            return False
        sleep(_EXIT_POLL_INTERVAL_S)
    sleep(_POST_EXIT_SETTLE_DELAY_S)
    if exited:
        return True
    return _probe_pid_status(pid, kill) == "exited"


def _collect_active_unmanaged_specs(
    wanted_keys: set[tuple[str, tuple[str, ...]]],
    ignored_pids: set[int],
    ctx: _RestartContext,
) -> set[tuple[str, tuple[str, ...]]]:
    """Performs one shared post-exit `/proc` scan, checking `cwd`/`cmdline` before `environ`."""
    active_keys: set[tuple[str, tuple[str, ...]]] = set()
    self_pid = os.getpid()
    for match in _iter_sidecar_procs(ctx.scan_root, ctx.sidecars_dir, self_pid):
        if match.pid in ignored_pids or match.cwd is None:
            continue
        key = (str(match.cwd), tuple(match.cmdline))
        if key not in wanted_keys:
            continue
        proc_env = _read_proc_environ(ctx.scan_root / str(match.pid))
        if not _is_host_managed_env(proc_env):
            active_keys.add(key)
    return active_keys


def _spawn_sidecar(
    spec: _SidecarLaunchSpec, old_pid: int, ctx: _RestartContext
) -> None:
    """Starts a replacement sidecar detached in its own session with `/dev/null` stdio.

    Detaching prevents the installer's process exit or closed pipe FDs from killing the
    respawned background server.
    """
    extra_kwargs = (
        dict(ctx.spawn_kwargs_fn(spec.env))
        if ctx.spawn_kwargs_fn is not None
        else {}
    )
    spawn_env = extra_kwargs.pop("env", spec.env)
    spawn_kwargs = {
        "cwd": spec.cwd,
        "env": spawn_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
        **extra_kwargs,
    }
    try:
        if ctx.popen_fn is not None:
            ctx.popen_fn(spec.cmdline, **spawn_kwargs)
        else:
            subprocess.Popen(spec.cmdline, **spawn_kwargs)
    except OSError as exc:
        exe = spec.cmdline[0] if spec.cmdline else "<unknown>"
        logger.warning(
            "Failed to respawn harness sidecar '%s' (old pid=%d, cwd=%s): %s. "
            "Restart the sidecar or re-run 'emu-dev-cli install'.",
            exe,
            old_pid,
            spec.cwd,
            exc,
        )


def _respawn_exited_sidecars(
    specs_to_respawn: list[tuple[int, _SidecarLaunchSpec]],
    ctx: _RestartContext,
) -> None:
    """Waits for signaled PIDs, then runs one shared post-exit `/proc` scan to deduplicate.

    Ignores only confirmed-exited PIDs during the post-exit scan so any surviving sidecar
    or supervisor-restarted replacement suppresses duplicate spawns on the same port.
    """
    wait_limit_s = (
        _EXIT_POLL_ATTEMPTS * _EXIT_POLL_INTERVAL_S + _POST_EXIT_SETTLE_DELAY_S
    )
    ready: list[tuple[int, _SidecarLaunchSpec]] = []
    for old_pid, spec in specs_to_respawn:
        if _wait_for_pid_exit(old_pid, kill_fn=ctx.kill_fn, sleep_fn=ctx.sleep_fn):
            ready.append((old_pid, spec))
        else:
            logger.warning(
                "Harness sidecar pid=%d did not confirm exit within %.2fs after "
                "SIGTERM; skipping respawn for %s. Stop the lingering process "
                "manually and re-run 'emu-dev-cli install'.",
                old_pid,
                wait_limit_s,
                spec.cwd,
            )
    if not ready:
        return
    exited_pids = {old_pid for old_pid, _ in ready}
    wanted_keys = {spec.identity_key() for _, spec in ready}
    active_keys = _collect_active_unmanaged_specs(wanted_keys, exited_pids, ctx)
    for old_pid, spec in ready:
        key = spec.identity_key()
        if key in active_keys:
            continue
        _spawn_sidecar(spec, old_pid, ctx)
        active_keys.add(key)


def restart_running_harness_sidecars(
    plugin_dir: Path,
    proc_root: Path | None = None,
    kill_fn: Callable[[int, int], None] | None = None,
    popen_fn: Callable[..., object] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    *,
    pid_filter_fn: Callable[[Path, int], bool] | None = None,
    spawn_kwargs_fn: Callable[[dict[str, str]], dict[str, object]] | None = None,
) -> list[int]:
    """Terminates running `aemu-harness` sidecars and ensures updated servers are running.

    Skips processes exporting `ANTIGRAVITY_SIDECAR_WEB_PORT`, whose lifecycle is
    managed externally by the host runtime rather than `emu-dev-cli install`.
    """
    sidecars_dir = (Path(plugin_dir) / "sidecars").resolve()
    scan_root = Path(proc_root) if proc_root else Path("/proc")
    if not sidecars_dir.is_dir() or not scan_root.is_dir():
        return []

    ctx = _RestartContext(
        sidecars_dir=sidecars_dir,
        scan_root=scan_root,
        kill_fn=kill_fn or os.kill,
        popen_fn=popen_fn,
        sleep_fn=sleep_fn or time.sleep,
        spawn_kwargs_fn=spawn_kwargs_fn,
    )
    restarted_pids: list[int] = []
    specs_to_respawn: list[tuple[int, _SidecarLaunchSpec]] = []
    self_pid = os.getpid()
    for match in _iter_sidecar_procs(scan_root, sidecars_dir, self_pid):
        if pid_filter_fn is not None and not pid_filter_fn(scan_root, match.pid):
            continue
        proc_env = _read_proc_environ(scan_root / str(match.pid))
        if _is_host_managed_env(proc_env):
            continue
        try:
            ctx.kill_fn(match.pid, signal.SIGTERM)
        except OSError as exc:
            logger.debug("Ignored error signaling sidecar pid=%d: %s", match.pid, exc)
            continue
        restarted_pids.append(match.pid)
        if match.cmdline and match.cwd is not None:
            spec = _SidecarLaunchSpec(
                cmdline=match.cmdline,
                cwd=str(match.cwd),
                env=_build_respawn_env(proc_env),
            )
            specs_to_respawn.append((match.pid, spec))

    if specs_to_respawn:
        _respawn_exited_sidecars(specs_to_respawn, ctx)
    return restarted_pids


__all__ = ["restart_running_harness_sidecars"]
