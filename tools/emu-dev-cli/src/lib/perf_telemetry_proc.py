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
"""Host procfs snapshot, CPU/thread delta computation, and PID lookup helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import logging
import os
import re
import time
from typing import Any, Final

logger = logging.getLogger(__name__)

_THREAD_POOL_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^([a-zA-Z0-9_-]+?)[-_]\d+$"
)
_CMDLINE_PORT_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:-port |-ports |tcp:|host_port=)"
)
_HOST_PORT_DIGITS_RE: Final[re.Pattern[str]] = re.compile(r"host_port=(\d+)(?!\d)")
_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"\d")


@dataclass
class ProcSnapshot:
    """Point-in-time snapshot of a host emulator process from /proc/<pid> or psutil."""

    pid: int
    timestamp: float
    utime_ticks: int = 0
    stime_ticks: int = 0
    rss_mib: float = 0.0
    peak_rss_mib: float = 0.0
    rss_anon_mib: float = 0.0
    rss_shmem_mib: float = 0.0
    voluntary_ctxt_switches: int = 0
    nonvoluntary_ctxt_switches: int = 0
    thread_ticks: dict[str, int] = field(default_factory=dict)
    vcpu_guest_ticks: int = 0
    vcpu_kernel_ticks: int = 0
    vcpu_userspace_ticks: int = 0


@dataclass
class WorkloadTelemetry:
    """Aggregated host/guest resource telemetry captured during a workload window."""

    wall_duration_s: float = 0.0
    host_cpu_pct: float = 0.0
    host_user_cpu_pct: float = 0.0
    host_sys_cpu_pct: float = 0.0
    host_cpu_ms: float = 0.0
    rss_mib: float = 0.0
    peak_rss_mib: float = 0.0
    voluntary_ctxt_switches_delta: int = 0
    nonvoluntary_ctxt_switches_delta: int = 0
    vcpu_guest_cpu_pct: float = 0.0
    vcpu_kvm_kernel_cpu_pct: float = 0.0
    vcpu_qemu_userspace_cpu_pct: float = 0.0
    top_threads_cpu_pct: dict[str, float] = field(default_factory=dict)
    kvm_exits: dict[str, int] = field(default_factory=dict)
    guest_irqs: dict[str, int] = field(default_factory=dict)
    perf_stat: dict[str, float] = field(default_factory=dict)
    top_symbols: list[dict[str, Any]] = field(default_factory=list)
    perfetto_slices: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_clk_tck() -> int:
    """Returns the host clock tick rate (`SC_CLK_TCK`), falling back to 100 Hz."""
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100


def parse_proc_stat_line_ex(stat_content: str) -> tuple[str, int, int, int]:
    """Parses /proc/<pid>/stat or /proc/<pid>/task/<tid>/stat content including guest_time.

    Returns (comm, utime_ticks, stime_ticks, guest_time_ticks).
    In Linux /proc/[pid]/stat:
      - field 3 (rest[0]) is state
      - field 14 (rest[11]) is utime (includes guest_time)
      - field 15 (rest[12]) is stime
      - field 43 (rest[40]) is guest_time
    """
    txt = stat_content.strip()
    lpar = txt.find("(")
    rpar = txt.rfind(")")
    if lpar == -1 or rpar == -1 or rpar <= lpar:
        raise ValueError(f"Malformed /proc stat line: {txt[:80]!r}")
    comm = txt[lpar + 1 : rpar].strip()
    rest = txt[rpar + 1 :].strip().split()
    if len(rest) < 13:
        raise ValueError(f"Truncated /proc stat fields: {txt[:80]!r}")
    utime = int(rest[11])
    stime = int(rest[12])
    guest_time = (
        int(rest[40]) if len(rest) >= 41 and rest[40].lstrip("-").isdigit() else 0
    )
    return comm, utime, stime, max(0, guest_time)


def parse_proc_status(status_content: str) -> dict[str, float]:
    """Parses memory and context-switch counters from /proc/<pid>/status."""
    out: dict[str, float] = {}
    for line in status_content.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if key in ("VmRSS", "VmHWM", "RssAnon", "RssShmem"):
            parts = val.split()
            if parts and parts[0].isdigit():
                out[key] = int(parts[0]) / 1024.0
        elif key in ("voluntary_ctxt_switches", "nonvoluntary_ctxt_switches"):
            if val.isdigit():
                out[key] = float(val)
    return out


def normalize_thread_name(comm: str, tid: int, pid: int) -> str:
    """Normalizes QEMU/AEMU thread names for clean aggregation across runs."""
    name = comm.strip()
    if not name:
        return f"tid-{tid}"
    if tid == pid and name.startswith("qemu-system"):
        return "qemu-main"
    if name.startswith("CPU ") and (
        "/KVM" in name or "/HVF" in name or "/WHPX" in name
    ):
        return name
    match = _THREAD_POOL_SUFFIX_RE.match(name)
    if match and not name.startswith("CPU"):
        return f"{match.group(1)}-*"
    return name


@dataclass(frozen=True)
class _TaskStatEntry:
    """Parsed per-thread `/proc/<pid>/task/<tid>/stat` counters."""

    norm_name: str
    raw_comm: str
    utime_ticks: int
    stime_ticks: int
    guest_ticks: int


@dataclass(frozen=True)
class _TaskThreadTicks:
    """Aggregated thread and vCPU tick totals across `/proc/<pid>/task/*`."""

    thread_ticks: dict[str, int]
    vcpu_guest_ticks: int
    vcpu_kernel_ticks: int
    vcpu_userspace_ticks: int


def _read_proc_status_metrics(proc_dir: str) -> dict[str, float]:
    status_path = os.path.join(proc_dir, "status")
    try:
        with open(status_path, "r", encoding="utf-8", errors="replace") as fh:
            return parse_proc_status(fh.read())
    except OSError as exc:
        logger.debug("Ignored error reading %s: %s", status_path, exc)
        return {}


def _read_task_stat_entry(
    task_dir: str, tid_str: str, pid: int
) -> _TaskStatEntry | None:
    t_stat_path = os.path.join(task_dir, tid_str, "stat")
    try:
        with open(t_stat_path, "r", encoding="utf-8", errors="replace") as tf:
            t_comm, t_u, t_s, t_guest = parse_proc_stat_line_ex(tf.read())
    except (OSError, ValueError) as exc:
        logger.debug("Ignored error reading %s: %s", t_stat_path, exc)
        return None
    norm_name = normalize_thread_name(t_comm, int(tid_str), pid)
    return _TaskStatEntry(
        norm_name=norm_name,
        raw_comm=t_comm,
        utime_ticks=t_u,
        stime_ticks=t_s,
        guest_ticks=t_guest,
    )


def _collect_task_thread_ticks(proc_dir: str, pid: int) -> _TaskThreadTicks:
    thread_ticks: dict[str, int] = {}
    vcpu_guest_ticks = 0
    vcpu_kernel_ticks = 0
    vcpu_userspace_ticks = 0
    task_dir = os.path.join(proc_dir, "task")
    if not os.path.isdir(task_dir):
        return _TaskThreadTicks(thread_ticks, 0, 0, 0)

    try:
        entries = os.listdir(task_dir)
    except OSError as exc:
        logger.debug("Ignored error listing %s: %s", task_dir, exc)
        return _TaskThreadTicks(thread_ticks, 0, 0, 0)

    for tid_str in entries:
        if not tid_str.isdigit():
            continue
        parsed = _read_task_stat_entry(task_dir, tid_str, pid)
        if parsed is None:
            continue
        thread_ticks[parsed.norm_name] = (
            thread_ticks.get(parsed.norm_name, 0)
            + parsed.utime_ticks
            + parsed.stime_ticks
        )
        if parsed.guest_ticks > 0 or (
            parsed.raw_comm.startswith("CPU ") and "/KVM" in parsed.raw_comm
        ):
            vcpu_guest_ticks += parsed.guest_ticks
            vcpu_kernel_ticks += parsed.stime_ticks
            vcpu_userspace_ticks += max(0, parsed.utime_ticks - parsed.guest_ticks)

    return _TaskThreadTicks(
        thread_ticks=thread_ticks,
        vcpu_guest_ticks=vcpu_guest_ticks,
        vcpu_kernel_ticks=vcpu_kernel_ticks,
        vcpu_userspace_ticks=vcpu_userspace_ticks,
    )


def take_procfs_snapshot(pid: int, proc_root: str = "/proc") -> ProcSnapshot | None:
    """Captures a Linux `/proc/<pid>` snapshot including per-thread and vCPU ticks."""
    proc_dir = os.path.join(proc_root, str(pid))
    stat_path = os.path.join(proc_dir, "stat")
    if not os.path.exists(stat_path):
        return None

    now = time.perf_counter()
    try:
        with open(stat_path, "r", encoding="utf-8", errors="replace") as fh:
            _, utime, stime, proc_guest = parse_proc_stat_line_ex(fh.read())
    except (OSError, ValueError) as exc:
        logger.debug("Failed reading %s: %s", stat_path, exc)
        return None

    status_metrics = _read_proc_status_metrics(proc_dir)
    task_ticks = _collect_task_thread_ticks(proc_dir, pid)
    vcpu_guest_ticks = task_ticks.vcpu_guest_ticks
    if vcpu_guest_ticks == 0 and proc_guest > 0:
        vcpu_guest_ticks = proc_guest

    return ProcSnapshot(
        pid=pid,
        timestamp=now,
        utime_ticks=utime,
        stime_ticks=stime,
        rss_mib=round(status_metrics.get("VmRSS", 0.0), 2),
        peak_rss_mib=round(status_metrics.get("VmHWM", 0.0), 2),
        rss_anon_mib=round(status_metrics.get("RssAnon", 0.0), 2),
        rss_shmem_mib=round(status_metrics.get("RssShmem", 0.0), 2),
        voluntary_ctxt_switches=int(
            status_metrics.get("voluntary_ctxt_switches", 0)
        ),
        nonvoluntary_ctxt_switches=int(
            status_metrics.get("nonvoluntary_ctxt_switches", 0)
        ),
        thread_ticks=task_ticks.thread_ticks,
        vcpu_guest_ticks=vcpu_guest_ticks,
        vcpu_kernel_ticks=task_ticks.vcpu_kernel_ticks,
        vcpu_userspace_ticks=task_ticks.vcpu_userspace_ticks,
    )


def _compute_top_threads_cpu_pct(
    before: ProcSnapshot,
    after: ProcSnapshot,
    hz: float,
    elapsed_s: float,
    top_n_threads: int,
) -> dict[str, float]:
    thread_deltas: list[tuple[str, float]] = []
    for t_name, after_ticks in after.thread_ticks.items():
        d_ticks = max(0, after_ticks - before.thread_ticks.get(t_name, 0))
        if d_ticks <= 0:
            continue
        t_pct = ((d_ticks / hz) / elapsed_s) * 100.0
        if t_pct >= 0.1:
            thread_deltas.append((t_name, round(t_pct, 2)))
    thread_deltas.sort(key=lambda item: item[1], reverse=True)
    return dict(thread_deltas[:top_n_threads])


def compute_proc_telemetry(
    before: ProcSnapshot | None,
    after: ProcSnapshot | None,
    clk_tck: int | None = None,
    top_n_threads: int = 8,
) -> WorkloadTelemetry:
    """Computes CPU%, CPU-ms, vCPU 3-way split, RSS, and per-thread CPU% between two snapshots."""
    if not before or not after or after.timestamp <= before.timestamp:
        return WorkloadTelemetry()

    hz = float(clk_tck or get_clk_tck())
    elapsed_s = after.timestamp - before.timestamp
    d_utime_s = max(0, after.utime_ticks - before.utime_ticks) / hz
    d_stime_s = max(0, after.stime_ticks - before.stime_ticks) / hz
    d_total_s = d_utime_s + d_stime_s

    d_vcpu_guest_s = max(0, after.vcpu_guest_ticks - before.vcpu_guest_ticks) / hz
    d_vcpu_kern_s = max(0, after.vcpu_kernel_ticks - before.vcpu_kernel_ticks) / hz
    d_vcpu_user_s = (
        max(0, after.vcpu_userspace_ticks - before.vcpu_userspace_ticks) / hz
    )
    top_threads = _compute_top_threads_cpu_pct(
        before, after, hz, elapsed_s, top_n_threads
    )

    return WorkloadTelemetry(
        wall_duration_s=round(elapsed_s, 4),
        host_cpu_pct=round((d_total_s / elapsed_s) * 100.0, 2),
        host_user_cpu_pct=round((d_utime_s / elapsed_s) * 100.0, 2),
        host_sys_cpu_pct=round((d_stime_s / elapsed_s) * 100.0, 2),
        host_cpu_ms=round(d_total_s * 1000.0, 2),
        rss_mib=after.rss_mib,
        peak_rss_mib=max(before.peak_rss_mib, after.peak_rss_mib, after.rss_mib),
        voluntary_ctxt_switches_delta=max(
            0, after.voluntary_ctxt_switches - before.voluntary_ctxt_switches
        ),
        nonvoluntary_ctxt_switches_delta=max(
            0, after.nonvoluntary_ctxt_switches - before.nonvoluntary_ctxt_switches
        ),
        vcpu_guest_cpu_pct=round((d_vcpu_guest_s / elapsed_s) * 100.0, 2),
        vcpu_kvm_kernel_cpu_pct=round((d_vcpu_kern_s / elapsed_s) * 100.0, 2),
        vcpu_qemu_userspace_cpu_pct=round((d_vcpu_user_s / elapsed_s) * 100.0, 2),
        top_threads_cpu_pct=top_threads,
    )


def cmdline_matches_port(cmd_joined: str, port_str: str) -> bool:
    """Returns True when a `qemu-system` command line targets console/adb `port_str`."""
    if not port_str:
        return False
    for match in _CMDLINE_PORT_PREFIX_RE.finditer(cmd_joined):
        end = match.end()
        if not cmd_joined.startswith(port_str, end):
            continue
        if _DIGIT_RE.match(cmd_joined, end + len(port_str)) is None:
            return True
    if port_str.isdigit():
        adb_port_str = str(int(port_str) + 1)
        return any(
            m.group(1) == adb_port_str
            for m in _HOST_PORT_DIGITS_RE.finditer(cmd_joined)
        )
    return False


def _read_proc_cmdline_args(proc_root: str, entry: str) -> list[str]:
    cmdline_path = os.path.join(proc_root, entry, "cmdline")
    try:
        with open(cmdline_path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        logger.debug("Ignored error reading %s: %s", cmdline_path, exc)
        return []
    if not raw:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]


def find_emulator_pid_in_procfs(
    port_str: str | None, proc_root: str
) -> int | None:
    """Scans Linux `proc_root` for a matching `qemu-system` PID."""
    if port_str == "" or not os.path.isdir(proc_root):
        return None
    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        logger.debug("Ignored error listing %s: %s", proc_root, exc)
        return None

    candidates: list[int] = []
    for entry in entries:
        if not entry.isdigit():
            continue
        args = _read_proc_cmdline_args(proc_root, entry)
        if not args or "qemu-system" not in os.path.basename(args[0]):
            continue
        pid = int(entry)
        if port_str is None:
            candidates.append(pid)
        elif cmdline_matches_port(" ".join(args), port_str):
            return pid

    return max(candidates, default=None)


__all__ = [
    "ProcSnapshot",
    "WorkloadTelemetry",
    "cmdline_matches_port",
    "compute_proc_telemetry",
    "find_emulator_pid_in_procfs",
    "get_clk_tck",
    "normalize_thread_name",
    "parse_proc_stat_line_ex",
    "parse_proc_status",
    "take_procfs_snapshot",
]
