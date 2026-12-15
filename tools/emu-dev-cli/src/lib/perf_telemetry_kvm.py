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
"""KVM debugfs, guest hypervisor IRQ/vmstat, and Linux perf output parsers."""

from __future__ import annotations

from collections.abc import Callable
import glob
import logging
import os
import re
import subprocess
from typing import Any, Final

logger = logging.getLogger(__name__)

KVM_DEBUGFS_COUNTERS = (
    "exits",
    "mmio_exits",
    "io_exits",
    "signal_exits",
    "notify_window_exits",
    "pf_fixed",
    "pf_guest",
    "tdp_page_faults",
    "tlb_flush",
    "remote_tlb_flush",
    "remote_tlb_flush_requests",
    "irq_exits",
    "irq_injections",
    "irq_window_exits",
    "halt_exits",
    "halt_successful_poll",
    "halt_wakeup",
    "insn_emulation",
    "hypercalls",
)


def _read_kvm_counter_value(vm_dir: str, key: str) -> int | None:
    fpath = os.path.join(vm_dir, key)
    if not os.path.isfile(fpath):
        return None
    try:
        with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
            val_str = fh.read().strip()
    except OSError as exc:
        logger.debug("Ignored error in _read_kvm_counter_value: %s", exc)
        return None
    if val_str.lstrip("-").isdigit():
        return int(val_str)
    return None


def _accumulate_kvm_vm_dir(vm_dir: str, counters: dict[str, int]) -> None:
    for key in KVM_DEBUGFS_COUNTERS:
        val = _read_kvm_counter_value(vm_dir, key)
        if val is not None:
            counters[key] = counters.get(key, 0) + val


def take_kvm_debugfs_snapshot(
    pid: int, kvm_debugfs_root: str = "/sys/kernel/debug/kvm"
) -> dict[str, int]:
    """Reads per-VM hardware exit counters from /sys/kernel/debug/kvm/<pid>-*/ when accessible."""
    counters: dict[str, int] = {}
    if not os.path.isdir(kvm_debugfs_root):
        return counters
    try:
        vm_dirs = glob.glob(os.path.join(kvm_debugfs_root, f"{pid}-*"))
    except OSError as exc:
        logger.debug("Ignored error in take_kvm_debugfs_snapshot: %s", exc)
        return counters

    for vm_dir in vm_dirs:
        if os.path.isdir(vm_dir):
            _accumulate_kvm_vm_dir(vm_dir, counters)
    return counters


def _compute_positive_deltas(
    before: dict[str, int] | None, after: dict[str, int] | None
) -> dict[str, int]:
    """Computes positive counter deltas between two counter snapshots."""
    if not before or not after:
        return {}
    return {
        k: after_val - before.get(k, 0)
        for k, after_val in after.items()
        if after_val - before.get(k, 0) > 0
    }


def compute_kvm_exit_deltas(
    before: dict[str, int] | None, after: dict[str, int] | None
) -> dict[str, int]:
    """Computes non-zero deltas between two KVM debugfs snapshots."""
    return _compute_positive_deltas(before, after)


def _split_irq_row_tokens(tokens: list[str]) -> tuple[int, list[str]]:
    row_sum = 0
    for idx, tok in enumerate(tokens):
        if tok.isdigit():
            row_sum += int(tok)
        else:
            return row_sum, tokens[idx:]
    return row_sum, []


def _classify_virtio_irq(totals: dict[str, int], desc: str, row_sum: int) -> None:
    totals["virtio_total_irqs"] += row_sum
    if "input" in desc:
        totals["virtio_input_irqs"] += row_sum
    elif "req" in desc or "blk" in desc:
        totals["virtio_blk_irqs"] += row_sum
    elif "control" in desc or "cursor" in desc or "gpu" in desc:
        totals["virtio_gpu_irqs"] += row_sum
    elif "vsock" in desc or "vmw_vsock" in desc or "-rx" in desc or "-tx" in desc:
        totals["virtio_vsock_irqs"] += row_sum


def parse_guest_proc_interrupts(text: str) -> dict[str, int]:
    """Parses guest Android /proc/interrupts into categorized hypervisor IRQ totals.

    Works identically across x86_64 (KVM/WHPX) and arm64 (HVF) guests.
    """
    totals: dict[str, int] = {
        "virtio_input_irqs": 0,
        "virtio_blk_irqs": 0,
        "virtio_gpu_irqs": 0,
        "virtio_vsock_irqs": 0,
        "virtio_total_irqs": 0,
        "timer_irqs": 0,
        "reschedule_ipis": 0,
        "tlb_shootdowns": 0,
        "total_irqs": 0,
    }
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        prefix, rest = line.split(":", 1)
        irq_id = prefix.strip().upper()
        row_sum, desc_tokens = _split_irq_row_tokens(rest.split())
        if row_sum <= 0:
            continue

        desc = " ".join(desc_tokens).lower()
        totals["total_irqs"] += row_sum
        if irq_id == "LOC" or "arch_timer" in desc or "hrtimer" in desc:
            totals["timer_irqs"] += row_sum
        elif (
            irq_id in ("RES", "CAL")
            or irq_id.startswith("IPI")
            or "rescheduling" in desc
        ):
            totals["reschedule_ipis"] += row_sum
        elif irq_id == "TLB" or "tlb" in desc:
            totals["tlb_shootdowns"] += row_sum

        if "virtio" in desc or "goldfish" in desc:
            _classify_virtio_irq(totals, desc, row_sum)

    return totals


def parse_guest_proc_vmstat(text: str) -> dict[str, int]:
    """Extracts page fault and swap/paging counters from guest /proc/vmstat."""
    keys = ("pgfault", "pgmajfault", "pgpgin", "pgpgout")
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[0] in keys and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def take_guest_hypervisor_snapshot(
    adb_fn: Callable[[list[str], float], subprocess.CompletedProcess] | None
) -> dict[str, int]:
    """Snapshots guest /proc/interrupts and /proc/vmstat via adb shell."""
    if adb_fn is None:
        return {}
    combined: dict[str, int] = {}
    try:
        res_irq = adb_fn(["shell", "cat /proc/interrupts"], 5.0)
        if res_irq.returncode == 0 and res_irq.stdout:
            combined.update(parse_guest_proc_interrupts(res_irq.stdout))
        res_vm = adb_fn(["shell", "cat /proc/vmstat"], 5.0)
        if res_vm.returncode == 0 and res_vm.stdout:
            combined.update(parse_guest_proc_vmstat(res_vm.stdout))
    except Exception as exc:
        logger.debug("Guest hypervisor snapshot warning: %s", exc)
    return combined


def compute_guest_hypervisor_deltas(
    before: dict[str, int] | None, after: dict[str, int] | None
) -> dict[str, int]:
    """Computes positive counter deltas between two guest hypervisor snapshots."""
    return _compute_positive_deltas(before, after)


_HYPERVISOR_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^flags\s*:.*\bhypervisor\b", re.MULTILINE
)
_PERF_STAT_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^([\d,]+(?:\.\d+)?)\s+(?:[a-zA-Z]+\s+)?([a-zA-Z0-9_:-]+)"
)
_PERF_IPC_RE: Final[re.Pattern[str]] = re.compile(r"#\s*([\d.]+)\s+insn per cycle")
_PERF_REPORT_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^([\d.]+)%\s+(.+?)\s{2,}(\S+)\s+\[([.kHgu])\]\s+(.+)$"
)


def is_nested_virtualization(proc_root: str = "/proc") -> bool:
    """Detects whether the current Linux host is itself running inside a hypervisor (L1 VM)."""
    cpuinfo_path = os.path.join(proc_root, "cpuinfo")
    if not os.path.isfile(cpuinfo_path):
        return False
    try:
        with open(cpuinfo_path, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read()
        return bool(_HYPERVISOR_FLAG_RE.search(content))
    except OSError as exc:
        logger.debug("Ignored error in is_nested_virtualization: %s", exc)
        return False


def _parse_perf_stat_line(line_clean: str, metrics: dict[str, float]) -> None:
    match = _PERF_STAT_LINE_RE.match(line_clean)
    if match:
        val_str = match.group(1).replace(",", "")
        event_name = match.group(2).lower()
        try:
            metrics[event_name] = float(val_str)
        except ValueError as exc:
            logger.debug("Ignored error in _parse_perf_stat_line: %s", exc)
    ipc_match = _PERF_IPC_RE.search(line_clean)
    if ipc_match:
        try:
            metrics["ipc"] = float(ipc_match.group(1))
        except ValueError as exc:
            logger.debug("Ignored error in _parse_perf_stat_line: %s", exc)


def parse_perf_stat_output(stderr_text: str) -> dict[str, float]:
    """Parses `perf stat` output into a structured dictionary of hardware/OS counters."""
    metrics: dict[str, float] = {}
    for line in stderr_text.splitlines():
        line_clean = line.strip()
        if not line_clean or line_clean.startswith("#"):
            continue
        _parse_perf_stat_line(line_clean, metrics)

    if (
        "ipc" not in metrics
        and metrics.get("cycles", 0) > 0
        and "instructions" in metrics
    ):
        metrics["ipc"] = round(metrics["instructions"] / metrics["cycles"], 3)
    return metrics


def parse_perf_report_stdio(
    report_text: str, top_n: int = 12
) -> list[dict[str, Any]]:
    """Parses `perf report --stdio --no-children` output into top symbol entries."""
    symbols: list[dict[str, Any]] = []
    for line in report_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _PERF_REPORT_LINE_RE.match(stripped)
        if not match:
            continue
        symbols.append(
            {
                "overhead_pct": float(match.group(1)),
                "command": match.group(2).strip(),
                "shared_object": match.group(3),
                "mode": "kernel" if match.group(4) == "k" else "user",
                "symbol": match.group(5).strip(),
            }
        )
        if len(symbols) >= top_n:
            break
    return symbols


__all__ = [
    "KVM_DEBUGFS_COUNTERS",
    "compute_guest_hypervisor_deltas",
    "compute_kvm_exit_deltas",
    "is_nested_virtualization",
    "parse_guest_proc_interrupts",
    "parse_guest_proc_vmstat",
    "parse_perf_report_stdio",
    "parse_perf_stat_output",
    "take_guest_hypervisor_snapshot",
    "take_kvm_debugfs_snapshot",
]
