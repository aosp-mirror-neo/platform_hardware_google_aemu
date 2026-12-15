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
"""Cross-platform Host & Guest telemetry collectors and profilers for emulator binaries.

Supports Linux (KVM), macOS (HVF), and Windows (WHPX/AEHD) via:
  1. Host /proc/<pid> (with per-vCPU guest_time/stime/utime split) + psutil cross-platform fallback
  2. Linux /sys/kernel/debug/kvm/<pid>-*/ hardware VM-exit counters (when readable)
  3. Universal Android guest /proc/interrupts & /proc/vmstat hypervisor boundary counters
  4. Linux perf stat / perf record and macOS sample call-stack profilers
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
import types
from typing import Any

from core.process import SubprocessRunner
from lib.perf_telemetry_kvm import (
    compute_guest_hypervisor_deltas,
    compute_kvm_exit_deltas,
    is_nested_virtualization,
    parse_perf_report_stdio,
    parse_perf_stat_output,
    take_guest_hypervisor_snapshot,
    take_kvm_debugfs_snapshot,
)
from lib.perf_telemetry_proc import (
    ProcSnapshot,
    WorkloadTelemetry,
    cmdline_matches_port,
    compute_proc_telemetry,
    find_emulator_pid_in_procfs,
    get_clk_tck,
    take_procfs_snapshot,
)

try:
    import psutil
except ImportError:
    psutil = None  # type: ignore

logger = logging.getLogger(__name__)


def _psutil_errors() -> tuple[type[BaseException], ...]:
    err_cls = getattr(psutil, "Error", None)
    if isinstance(err_cls, type) and issubclass(err_cls, BaseException):
        return (err_cls, OSError, ValueError)
    return (OSError, ValueError)


def _read_psutil_ctx_switches(proc: Any) -> tuple[int, int]:
    try:
        ctx = proc.num_ctx_switches()
        return int(getattr(ctx, "voluntary", 0)), int(getattr(ctx, "involuntary", 0))
    except _psutil_errors() as exc:
        logger.debug("Ignored error in _read_psutil_ctx_switches: %s", exc)
        return 0, 0


def _read_psutil_thread_ticks(proc: Any, pid: int, hz: int) -> dict[str, int]:
    thread_ticks: dict[str, int] = {}
    try:
        for th in proc.threads():
            t_ticks = int((th.user_time + th.system_time) * hz)
            t_name = "qemu-main" if th.id == pid else f"tid-{th.id}"
            thread_ticks[t_name] = thread_ticks.get(t_name, 0) + t_ticks
    except _psutil_errors() as exc:
        logger.debug("Ignored error in _read_psutil_thread_ticks: %s", exc)
    return thread_ticks


def _take_psutil_snapshot(pid: int) -> ProcSnapshot | None:
    """Cross-platform host process snapshot via psutil (macOS, Windows, and Linux fallback)."""
    if psutil is None:
        return None
    try:
        proc = psutil.Process(pid)
        now = time.perf_counter()
        hz = get_clk_tck()
        cpu_t = proc.cpu_times()
        utime_ticks = int(getattr(cpu_t, "user", 0.0) * hz)
        stime_ticks = int(getattr(cpu_t, "system", 0.0) * hz)

        mem = proc.memory_info()
        rss_mib = round(getattr(mem, "rss", 0) / (1024.0 * 1024.0), 2)
        peak_bytes = getattr(mem, "peak_wset", 0) or getattr(mem, "rss", 0)
        peak_rss_mib = round(peak_bytes / (1024.0 * 1024.0), 2)
        vol_ctx, invol_ctx = _read_psutil_ctx_switches(proc)
        thread_ticks = _read_psutil_thread_ticks(proc, pid, hz)

        return ProcSnapshot(
            pid=pid,
            timestamp=now,
            utime_ticks=utime_ticks,
            stime_ticks=stime_ticks,
            rss_mib=rss_mib,
            peak_rss_mib=peak_rss_mib,
            voluntary_ctxt_switches=vol_ctx,
            nonvoluntary_ctxt_switches=invol_ctx,
            thread_ticks=thread_ticks,
        )
    except _psutil_errors() as exc:
        logger.debug("psutil snapshot failed for pid %s: %s", pid, exc)
        return None


def take_proc_snapshot(pid: int, proc_root: str = "/proc") -> ProcSnapshot | None:
    """Captures a point-in-time CPU, thread, vCPU split, and RSS snapshot of `pid`."""
    snap = take_procfs_snapshot(pid, proc_root=proc_root)
    if snap is not None or proc_root != "/proc":
        return snap
    return _take_psutil_snapshot(pid)


def _find_emulator_pid_via_psutil(
    port_str: str | None,
) -> tuple[bool, int | None]:
    """Returns `(scan_completed, pid)` so callers skip `ps` fallback after a clean scan."""
    if port_str == "":
        return True, None
    if psutil is None:
        return False, None
    try:
        ps_candidates: list[int] = []
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            name = (proc.info.get("name") or "").lower()
            cmdline = proc.info.get("cmdline") or []
            cmd_joined = " ".join(cmdline)
            if "qemu-system" not in name and "qemu-system" not in cmd_joined:
                continue
            if port_str is None:
                ps_candidates.append(int(proc.info["pid"]))
            elif cmdline_matches_port(cmd_joined, port_str):
                return True, int(proc.info["pid"])
        return True, max(ps_candidates, default=None)
    except _psutil_errors() as exc:
        logger.debug("Ignored error in _find_emulator_pid_via_psutil: %s", exc)
        return False, None


def _find_emulator_pid_via_ps(port_str: str | None) -> int | None:
    if port_str == "":
        return None
    try:
        res = SubprocessRunner().run(["ps", "-ww", "-eo", "pid=,args="], check=False)
        if res.returncode != 0:
            return None
        candidates: list[int] = []
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid_val, cmd_joined = int(parts[0]), parts[1]
            if "qemu-system" not in cmd_joined:
                continue
            if port_str is None:
                candidates.append(pid_val)
            elif cmdline_matches_port(cmd_joined, port_str):
                return pid_val
        return max(candidates, default=None)
    except OSError as exc:
        logger.debug("Ignored error in _find_emulator_pid_via_ps: %s", exc)
    return None


def find_emulator_pid(
    serial: str | None = None, proc_root: str = "/proc"
) -> int | None:
    """Locates the running `qemu-system-*` host PID for an ADB serial.

    Supports Linux, macOS, and Windows. When `serial` specifies a port, only processes whose
    command line explicitly matches that port are returned; unrelated `qemu-system` instances
    on the host are never returned.
    """
    port_str = (
        serial.split("-", 1)[1] if serial and serial.startswith("emulator-") else None
    )
    if port_str == "":
        return None
    proc_pid = find_emulator_pid_in_procfs(port_str, proc_root)
    if proc_pid is not None:
        return proc_pid
    if proc_root == "/proc":
        scanned, ps_pid = _find_emulator_pid_via_psutil(port_str)
        if scanned:
            return ps_pid
    if not os.path.isdir(proc_root):
        return _find_emulator_pid_via_ps(port_str)
    return None


def sample_host_cpu_pct(pid: int, window_sec: float = 1.0) -> float:
    """Samples host CPU% of `pid` over `window_sec` across Linux, macOS, and Windows."""
    s1 = take_proc_snapshot(pid)
    if s1 is not None:
        time.sleep(max(0.1, window_sec))
        s2 = take_proc_snapshot(pid)
        if s2 is not None:
            return compute_proc_telemetry(s1, s2).host_cpu_pct

    try:
        res = SubprocessRunner().run(["ps", "-p", str(pid), "-o", "%cpu"], check=False)
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        if len(lines) >= 2:
            return float(lines[1])
    except Exception as exc:
        logger.debug("Ignored error in sample_host_cpu_pct: %s", exc)
    return 0.0


class WorkloadProfilerSession:
    """Context manager that attaches host & guest profilers around a workload."""

    def __init__(
        self,
        pid: int | None,
        profiles: list[str] | None = None,
        perfetto_trace_path: str | None = None,
        adb_fn: Callable[[list[str], float], subprocess.CompletedProcess] | None = None,
    ) -> None:
        self.pid = pid
        self.profiles = [p.strip().lower() for p in (profiles or ["proc"]) if p]
        self.perfetto_trace_path = perfetto_trace_path
        self.adb_fn = adb_fn
        self.before_snap: ProcSnapshot | None = None
        self.after_snap: ProcSnapshot | None = None
        self.before_kvm: dict[str, int] = {}
        self.after_kvm: dict[str, int] = {}
        self.before_guest_irqs: dict[str, int] = {}
        self.after_guest_irqs: dict[str, int] = {}
        self._perf_proc: subprocess.Popen | None = None
        self._perf_data_file: str | None = None
        self._perf_mode: str | None = None
        self.telemetry = WorkloadTelemetry()

    def _start_linux_perf(self) -> None:
        perf_bin = shutil.which("perf")
        if not perf_bin:
            return
        cmd: list[str] | None = None
        if "perf-record" in self.profiles:
            fd, self._perf_data_file = tempfile.mkstemp(
                prefix="emu_perf_", suffix=".data"
            )
            os.close(fd)
            self._perf_mode = "record"
            cmd = [
                perf_bin,
                "record",
                "-F",
                "999",
                "-g",
                "-p",
                str(self.pid),
                "-o",
                self._perf_data_file,
            ]
        elif "perf-stat" in self.profiles:
            self._perf_mode = "stat"
            cmd = [
                perf_bin,
                "stat",
                "-e",
                "cycles,instructions,context-switches,cpu-migrations,page-faults",
                "-p",
                str(self.pid),
            ]
        if cmd is not None:
            self._perf_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

    def _collect_perf_record_symbols(self) -> list[dict[str, Any]]:
        if not self._perf_data_file or not os.path.exists(self._perf_data_file):
            return []
        perf_bin = shutil.which("perf") or "perf"
        rep = SubprocessRunner().run(
            [
                perf_bin,
                "report",
                "--stdio",
                "--no-children",
                "-i",
                self._perf_data_file,
            ],
            check=False,
            timeout=15.0,
        )
        if rep.returncode == 0 and rep.stdout:
            return parse_perf_report_stdio(rep.stdout)
        return []

    def _stop_linux_perf(self) -> None:
        if self._perf_proc is None:
            return
        try:
            self._perf_proc.send_signal(signal.SIGINT)
            _, stderr_out = self._perf_proc.communicate(timeout=10.0)
            if self._perf_mode == "stat" and stderr_out:
                self.telemetry.perf_stat = parse_perf_stat_output(stderr_out)
            elif self._perf_mode == "record":
                self.telemetry.top_symbols = self._collect_perf_record_symbols()
        except subprocess.TimeoutExpired as exc:
            self._perf_proc.kill()
            self._perf_proc.communicate()
            logger.debug("Linux perf profiler timed out and was killed: %s", exc)
        except Exception as exc:
            logger.debug("Linux perf profiler collection warning: %s", exc)
        finally:
            _safe_remove_temp_file(self._perf_data_file)

    def __enter__(self) -> WorkloadProfilerSession:
        if self.adb_fn is not None:
            self.before_guest_irqs = take_guest_hypervisor_snapshot(self.adb_fn)
        if self.pid:
            self.before_snap = take_proc_snapshot(self.pid)
            self.before_kvm = take_kvm_debugfs_snapshot(self.pid)
            self._start_linux_perf()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        if self.pid:
            self.after_snap = take_proc_snapshot(self.pid)
            self.after_kvm = take_kvm_debugfs_snapshot(self.pid)
            self.telemetry = compute_proc_telemetry(self.before_snap, self.after_snap)
            self.telemetry.kvm_exits = compute_kvm_exit_deltas(
                self.before_kvm, self.after_kvm
            )

        if self.adb_fn is not None and self.before_guest_irqs:
            self.after_guest_irqs = take_guest_hypervisor_snapshot(self.adb_fn)
            self.telemetry.guest_irqs = compute_guest_hypervisor_deltas(
                self.before_guest_irqs, self.after_guest_irqs
            )

        self._stop_linux_perf()
        if self.perfetto_trace_path and os.path.isfile(self.perfetto_trace_path):
            self.telemetry.perfetto_slices = query_perfetto_top_slices(
                self.perfetto_trace_path
            )


def _parse_perfetto_csv_rows(rows: list[str]) -> list[dict[str, Any]]:
    slices: list[dict[str, Any]] = []
    for row in rows:
        parts = [p.strip().strip('"') for p in row.split(",")]
        if len(parts) < 4:
            continue
        try:
            slices.append(
                {
                    "name": parts[0],
                    "count": int(parts[1]),
                    "total_ms": float(parts[2]),
                    "avg_us": float(parts[3]),
                }
            )
        except ValueError as exc:
            logger.debug("Ignored error in _parse_perfetto_csv_rows: %s", exc)
    return slices


def _safe_remove_temp_file(path: str | None) -> None:
    if not path or not os.path.exists(path):
        return
    try:
        os.remove(path)
    except OSError as exc:
        logger.debug("Ignored error in _safe_remove_temp_file(%s): %s", path, exc)


def query_perfetto_top_slices(
    trace_path: str, top_n: int = 12
) -> list[dict[str, Any]]:
    """Queries top slices by total wall duration and count if trace_processor_shell is available."""
    tp_bin = shutil.which("trace_processor_shell") or shutil.which("trace_processor")
    if not tp_bin or not os.path.isfile(trace_path):
        return []

    sql = (
        "SELECT name, COUNT(*) AS cnt, "
        "ROUND(SUM(dur) / 1e6, 2) AS total_ms, "
        "ROUND(AVG(dur) / 1e3, 2) AS avg_us "
        "FROM slice WHERE dur >= 0 "
        "GROUP BY name ORDER BY total_ms DESC "
        f"LIMIT {int(top_n)};"
    )
    q_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".sql", delete=False, encoding="utf-8"
        ) as qf:
            qf.write(sql)
            q_path = qf.name
        res = SubprocessRunner().run(
            [tp_bin, "-q", q_path, trace_path],
            check=False,
            timeout=20.0,
        )
        if res.returncode != 0 or not res.stdout:
            return []
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        if len(lines) < 2:
            return []
        return _parse_perfetto_csv_rows(lines[1:])
    except Exception as exc:
        logger.debug("Perfetto trace_processor query failed: %s", exc)
        return []
    finally:
        _safe_remove_temp_file(q_path)


__all__ = [
    "ProcSnapshot",
    "WorkloadProfilerSession",
    "WorkloadTelemetry",
    "compute_guest_hypervisor_deltas",
    "compute_kvm_exit_deltas",
    "compute_proc_telemetry",
    "find_emulator_pid",
    "is_nested_virtualization",
    "parse_perf_report_stdio",
    "parse_perf_stat_output",
    "query_perfetto_top_slices",
    "sample_host_cpu_pct",
    "take_guest_hypervisor_snapshot",
    "take_kvm_debugfs_snapshot",
    "take_proc_snapshot",
]
