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

"""Unit tests for `emu-dev-cli perf` telemetry, insights, target resolution, and CLI."""

import argparse
import io
import json
import os
import tempfile
import types
import unittest
from unittest.mock import patch

from commands import perf
from core.process import ProcessResult
from lib.perf_insights import (
    append_perf_history,
    diff_thread_cpu,
    diff_top_symbols,
    evaluate_ab_significance,
    format_perf_history_markdown,
    generate_diagnostic_insights,
    load_perf_history,
)
from lib.perf import (
    compare_perf_reports,
    inspect_emulator_dir_metadata,
    load_perf_report_any_format,
    render_comparison_commit_text,
    render_comparison_markdown,
    render_single_report_markdown,
    resolve_perf_target,
    resolve_profiles,
    resolve_suites,
    summarize_samples,
)
from lib.perf_telemetry import (
    ProcSnapshot,
    compute_guest_hypervisor_deltas,
    compute_kvm_exit_deltas,
    compute_proc_telemetry,
    find_emulator_pid,
    parse_perf_report_stdio,
    parse_perf_stat_output,
    query_perfetto_top_slices,
    take_proc_snapshot,
)
from lib.perf_telemetry_kvm import (
    parse_guest_proc_interrupts,
    parse_guest_proc_vmstat,
)
from lib.perf_telemetry_proc import (
    cmdline_matches_port,
    parse_proc_stat_line_ex,
    parse_proc_status,
)


class PerfTelemetryAndInsightsTest(unittest.TestCase):
    """Tests for src/lib/perf_telemetry.py, src/lib/perf_insights.py, and src/lib/perf/."""

    def test_parse_proc_stat_line_handles_spaces_and_parens_in_comm(self):
        stat_str = (
            "12345 (CPU 0/KVM (vcpu)) R 1 12345 12345 0 -1 4194560 "
            "100 0 0 0 450 150 0 0 20 0 12 0 987654 12345678 5000"
        )
        comm, utime, stime, guest_time = parse_proc_stat_line_ex(stat_str)
        self.assertEqual(comm, "CPU 0/KVM (vcpu)")
        self.assertEqual(utime, 450)
        self.assertEqual(stime, 150)
        self.assertEqual(guest_time, 0)

    def test_parse_proc_status_and_compute_telemetry(self):
        status_txt = (
            "Name:\tqemu-system-x86\n"
            "VmHWM:\t 2097152 kB\n"
            "VmRSS:\t 1048576 kB\n"
            "RssAnon:\t 524288 kB\n"
            "RssShmem:\t 524288 kB\n"
            "voluntary_ctxt_switches:\t1000\n"
            "nonvoluntary_ctxt_switches:\t250\n"
        )
        parsed = parse_proc_status(status_txt)
        self.assertAlmostEqual(parsed["VmRSS"], 1024.0)
        self.assertAlmostEqual(parsed["VmHWM"], 2048.0)
        self.assertEqual(parsed["voluntary_ctxt_switches"], 1000.0)

        s1 = ProcSnapshot(
            pid=100,
            timestamp=10.0,
            utime_ticks=1000,
            stime_ticks=500,
            rss_mib=1024.0,
            peak_rss_mib=1500.0,
            voluntary_ctxt_switches=100,
            nonvoluntary_ctxt_switches=20,
            thread_ticks={"CPU 0/KVM": 800, "libuv-loop": 400, "qemu-main": 300},
        )
        s2 = ProcSnapshot(
            pid=100,
            timestamp=12.0,
            utime_ticks=1200,
            stime_ticks=600,
            rss_mib=1100.0,
            peak_rss_mib=1600.0,
            voluntary_ctxt_switches=500,
            nonvoluntary_ctxt_switches=70,
            thread_ticks={"CPU 0/KVM": 940, "libuv-loop": 500, "qemu-main": 360},
        )
        tel = compute_proc_telemetry(s1, s2, clk_tck=100)
        self.assertAlmostEqual(tel.host_cpu_pct, 150.0)
        self.assertAlmostEqual(tel.host_user_cpu_pct, 100.0)
        self.assertAlmostEqual(tel.host_sys_cpu_pct, 50.0)
        self.assertAlmostEqual(tel.host_cpu_ms, 3000.0)
        self.assertAlmostEqual(tel.rss_mib, 1100.0)
        self.assertAlmostEqual(tel.peak_rss_mib, 1600.0)
        self.assertEqual(tel.voluntary_ctxt_switches_delta, 400)
        self.assertAlmostEqual(tel.top_threads_cpu_pct["CPU 0/KVM"], 70.0)
        self.assertAlmostEqual(tel.top_threads_cpu_pct["libuv-loop"], 50.0)
        self.assertAlmostEqual(tel.top_threads_cpu_pct["qemu-main"], 30.0)

    def test_take_proc_snapshot_from_mock_procfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_dir = os.path.join(tmp, "4242")
            t1_dir = os.path.join(pid_dir, "task", "4242")
            t2_dir = os.path.join(pid_dir, "task", "4243")
            os.makedirs(t1_dir)
            os.makedirs(t2_dir)
            stat_template = "4242 ({comm}) S 1 1 1 0 -1 0 0 0 0 0 {u} {s} 0 0 20 0 2 0 100 1000 100\n"
            with open(os.path.join(pid_dir, "stat"), "w") as f:
                f.write(stat_template.format(comm="qemu-system-x86", u=300, s=100))
            with open(os.path.join(pid_dir, "status"), "w") as f:
                f.write("VmRSS:\t 512000 kB\nVmHWM:\t 512000 kB\n")
            with open(os.path.join(t1_dir, "stat"), "w") as f:
                f.write(stat_template.format(comm="qemu-system-x86", u=100, s=50))
            with open(os.path.join(t2_dir, "stat"), "w") as f:
                f.write(stat_template.format(comm="CPU 0/KVM", u=200, s=50))

            snap = take_proc_snapshot(4242, proc_root=tmp)
            self.assertIsNotNone(snap)
            self.assertEqual(snap.utime_ticks, 300)
            self.assertEqual(snap.stime_ticks, 100)
            self.assertAlmostEqual(snap.rss_mib, 500.0)
            self.assertEqual(snap.thread_ticks["qemu-main"], 150)
            self.assertEqual(snap.thread_ticks["CPU 0/KVM"], 250)

    def test_parse_perf_stat_and_perf_report(self):
        stat_out = """
 Performance counter stats for process id '9999':

     2,500,000,000      cycles                    #    3.100 GHz
     3,750,000,000      instructions              #    1.50  insn per cycle
            14,200      context-switches          #    5.680 K/sec
               120      cpu-migrations
             1,050      page-faults

       1.002341123 seconds time elapsed
"""
        metrics = parse_perf_stat_output(stat_out)
        self.assertEqual(metrics["cycles"], 2500000000.0)
        self.assertEqual(metrics["instructions"], 3750000000.0)
        self.assertAlmostEqual(metrics["ipc"], 1.50)
        self.assertEqual(metrics["context-switches"], 14200.0)

        report_out = """
# Overhead  Command          Shared Object             Symbol
# ........  ...............  ........................  ........................................
#
    18.40%  qemu-system-x86  qemu-system-x86_64        [.] goldfish::SocketBuffer::append
    11.25%  qemu-system-x86  [kernel.kallsyms]         [k] copy_user_enhanced_fast_string
     6.10%  CPU 0/KVM        libgoldfish_vsock.so      [.] VirtioVsock::SendCreditRequest
"""
        syms = parse_perf_report_stdio(report_out)
        self.assertEqual(len(syms), 3)
        self.assertEqual(syms[0]["symbol"], "goldfish::SocketBuffer::append")
        self.assertAlmostEqual(syms[0]["overhead_pct"], 18.40)
        self.assertEqual(syms[1]["mode"], "kernel")

    def test_evaluate_ab_significance_gain_regression_and_noise(self):
        base = {
            "n": 10,
            "wall_mib_s_p50": 220.0,
            "wall_mib_s_mean": 221.0,
            "wall_mib_s_stdev": 8.0,
        }
        cand_gain = {
            "n": 10,
            "wall_mib_s_p50": 450.0,
            "wall_mib_s_mean": 448.0,
            "wall_mib_s_stdev": 10.0,
        }
        res_gain = evaluate_ab_significance(base, cand_gain)
        self.assertEqual(res_gain.verdict, "GAIN")
        self.assertIn("GAIN", res_gain.badge)
        self.assertGreater(res_gain.pct_delta_p50, 100.0)

        cand_noise = {
            "n": 10,
            "wall_mib_s_p50": 222.5,
            "wall_mib_s_mean": 223.0,
            "wall_mib_s_stdev": 12.0,
        }
        res_noise = evaluate_ab_significance(base, cand_noise)
        self.assertEqual(res_noise.verdict, "NOISE")

        cand_reg = {
            "n": 10,
            "wall_mib_s_p50": 160.0,
            "wall_mib_s_mean": 162.0,
            "wall_mib_s_stdev": 7.0,
        }
        res_reg = evaluate_ab_significance(base, cand_reg)
        self.assertEqual(res_reg.verdict, "REGRESSION")

    def test_generate_diagnostic_insights_heuristics(self):
        tests = {
            "push_256MiB_tmpfs": {
                "wall_mib_s_p50": 215.0,
                "wall_mib_s_mean": 215.0,
                "wall_mib_s_stdev": 30.0,
                "cpu_ms_per_mib": 3.45,
                "top_threads_cpu_pct": {"libuv-loop": 42.0, "CPU 0/KVM": 35.0},
            },
            "pull_256MiB_tmpfs": {
                "wall_mib_s_p50": 120.0,
                "wall_mib_s_mean": 120.0,
                "wall_mib_s_stdev": 5.0,
            },
            "push_256MiB_disk": {
                "wall_mib_s_p50": 210.0,
                "wall_mib_s_mean": 210.0,
                "wall_mib_s_stdev": 5.0,
            },
            "push_64MiB_tmpfs": {
                "wall_mib_s_p50": 220.0,
            },
            "push_100x1MiB_dir": {
                "wall_mib_s_p50": 80.0,
            },
        }
        insights = generate_diagnostic_insights(tests, label="test-build")
        joined = "\n".join(insights)
        self.assertIn("High Variance Detected", joined)
        self.assertIn("Transport-Bound", joined)
        self.assertIn("Directional Asymmetry", joined)
        self.assertIn("Metadata / Turnaround Overhead", joined)
        self.assertIn("Work Cost", joined)

    def test_load_any_format_and_compare_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            multi_path = os.path.join(tmp, "multi.json")
            multi_data = {
                "summary": {
                    "build_123": {
                        "push_256MiB_tmpfs": {
                            "n": 10,
                            "wall_mib_s_p50": 250.0,
                            "wall_mib_s_mean": 252.0,
                            "wall_mib_s_stdev": 10.0,
                            "cpu_ms_per_mib": 4.2,
                            "top_threads_cpu_pct": {"libuv-loop": 40.0, "CPU 0/KVM": 30.0},
                        }
                    },
                    "build_321": {
                        "push_256MiB_tmpfs": {
                            "n": 10,
                            "wall_mib_s_p50": 480.0,
                            "wall_mib_s_mean": 475.0,
                            "wall_mib_s_stdev": 12.0,
                            "cpu_ms_per_mib": 2.1,
                            "top_threads_cpu_pct": {"libuv-loop": 18.0, "CPU 0/KVM": 42.0},
                        }
                    },
                },
                "raw": {
                    "build_123": {"description": "Build 123 (Baseline)"},
                    "build_321": {"description": "Build 321 (Candidate)"},
                },
            }
            with open(multi_path, "w") as f:
                json.dump(multi_data, f)

            r_base = load_perf_report_any_format(f"{multi_path}:build_123")
            r_cand = load_perf_report_any_format(f"{multi_path}:build_321")
            self.assertEqual(r_base["label"], "Build 123 (Baseline)")
            self.assertEqual(r_cand["label"], "Build 321 (Candidate)")

            comp = compare_perf_reports(r_base, r_cand)
            self.assertEqual(len(comp["comparisons"]), 1)
            row = comp["comparisons"][0]
            self.assertEqual(row["verdict"], "GAIN")
            self.assertAlmostEqual(row["pct_delta_p50"], 92.0)
            self.assertIn("push_256MiB_tmpfs", comp["thread_diffs"])

            md = render_comparison_markdown(comp)
            self.assertIn("Workload Scorecard & Statistical Significance", md)
            self.assertIn("Host Emulator Per-Thread CPU Shift", md)
            self.assertIn("4.20 → 2.10", md)

            commit_txt = render_comparison_commit_text(comp)
            self.assertIn(
                "- push_256MiB_tmpfs: 250.0 -> 480.0 MiB/s p50 (+92.0%",
                commit_txt,
            )

    def test_perf_history_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist_file = os.path.join(tmp, "perf_history.jsonl")
            sample_rep = {
                "timestamp": "2026-10-10T19:00:00Z",
                "label": "build-15075377",
                "build_id": "15075377",
                "engine": "qemu-next",
                "avd": "Generic_Phone_API_36",
                "suites": ["adb-tmpfs"],
                "tests": {
                    "push_256MiB_tmpfs": {"n": 5, "wall_mib_s_p50": 465.2}
                },
            }
            append_perf_history(sample_rep, history_path=hist_file)
            loaded = load_perf_history(history_path=hist_file, limit=10)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["build_id"], "15075377")
            md = format_perf_history_markdown(loaded)
            self.assertIn("15075377", md)
            self.assertIn("465.2 MiB/s", md)

    def test_resolve_suites_and_profiles(self):
        suites, workloads = resolve_suites("adb-tmpfs,idle")
        self.assertEqual(suites, ["adb-tmpfs", "idle"])
        self.assertIn("push_256MiB_tmpfs", workloads)
        self.assertIn("idle_steady_state", workloads)

        profs = resolve_profiles("perf-record,perfetto")
        self.assertEqual(profs, ["proc", "perf-record", "perfetto"])

    def test_cli_register_and_list(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="subcommand")
        perf.register_parser(sub)

        args = parser.parse_args(["perf", "list"])
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            args._command_instance.execute(args)
        out = buf.getvalue()
        self.assertIn("Built-in Emulator Performance Suites", out)
        self.assertIn("adb-tmpfs", out)
        self.assertIn("perf-record", out)

    def test_broken_workload_in_compare(self):
        base = {
            "label": "stable-37.2.12",
            "tests": {
                "snapshot_load": {
                    "n": 3,
                    "duration_ms_p50": 2013.9,
                    "duration_ms_mean": 2013.9,
                }
            },
        }
        cand = {
            "label": "repo-release",
            "tests": {
                "snapshot_load": {
                    "n": 0,
                    "status": "broken",
                    "error": "KO: virtio-gpu-rutabaga -22",
                }
            },
        }
        comp = compare_perf_reports(base, cand)
        self.assertEqual(comp["comparisons"][0]["verdict"], "broken")
        self.assertEqual(comp["comparisons"][0]["badge"], "❌ BROKEN")
        md = render_comparison_markdown(comp)
        self.assertIn("❌ BROKEN", md)
        self.assertIn("**FAIL**", md)

    def test_resolve_perf_avd_template(self):
        from lib.perf import _resolve_perf_avd_template

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "system.img"), "wb") as f:
                f.write(b"0")
            tmpl = _resolve_perf_avd_template(avd_name="my-avd", sysimg_dir=tmp)
            self.assertEqual(tmpl["sysimg_dir"], tmp)
            self.assertEqual(tmpl["cores"], 4)

    def test_guest_interrupts_vmstat_and_kvm_deltas(self):
        rest_fields = [str(i) for i in range(45)]
        rest_fields[0] = "R"
        rest_fields[11] = "500"
        rest_fields[12] = "200"
        rest_fields[40] = "350"
        stat_line = f"999 (CPU 0/KVM) {' '.join(rest_fields)}"
        comm, utime, stime, gtime = parse_proc_stat_line_ex(stat_line)
        self.assertEqual(comm, "CPU 0/KVM")
        self.assertEqual(utime, 500)
        self.assertEqual(stime, 200)
        self.assertEqual(gtime, 350)

        intr_txt = """           CPU0       CPU1       CPU2       CPU3
 24:        120         30          0          0   PCI-MSI 32768-edge      virtio0-input.0
 28:       1000        500        200        100   PCI-MSI 49152-edge      virtio2-req.0
RES:       4000       3000       2000       1000   Rescheduling interrupts
TLB:        250        150        100         50   TLB shootdowns
"""
        irqs = parse_guest_proc_interrupts(intr_txt)
        self.assertEqual(irqs["virtio_input_irqs"], 150)
        self.assertEqual(irqs["virtio_blk_irqs"], 1800)
        self.assertEqual(irqs["reschedule_ipis"], 10000)
        self.assertEqual(irqs["tlb_shootdowns"], 550)

        vmstat_txt = "nr_free_pages 12345\npgfault 50000\npgmajfault 120\n"
        vms = parse_guest_proc_vmstat(vmstat_txt)
        self.assertEqual(vms["pgfault"], 50000)
        self.assertEqual(vms["pgmajfault"], 120)

        g1 = {
            "virtio_input_irqs": 100,
            "reschedule_ipis": 1000,
            "tlb_shootdowns": 50,
            "pgfault": 10000,
        }
        g2 = {
            "virtio_input_irqs": 280,
            "reschedule_ipis": 4500,
            "tlb_shootdowns": 350,
            "pgfault": 75536,
        }
        g_deltas = compute_guest_hypervisor_deltas(g1, g2)
        self.assertEqual(g_deltas["virtio_input_irqs"], 180)
        self.assertEqual(g_deltas["reschedule_ipis"], 3500)
        self.assertEqual(g_deltas["tlb_shootdowns"], 300)
        self.assertEqual(g_deltas["pgfault"], 65536)

        kvm1 = {"exits": 10000, "io_exits": 2000, "mmio_exits": 3000, "signal_exits": 50}
        kvm2 = {"exits": 25000, "io_exits": 8000, "mmio_exits": 7000, "signal_exits": 50}
        kvm_deltas = compute_kvm_exit_deltas(kvm1, kvm2)
        self.assertEqual(kvm_deltas["exits"], 15000)
        self.assertEqual(kvm_deltas["io_exits"], 6000)
        self.assertEqual(kvm_deltas["mmio_exits"], 4000)

    def test_perf_probe_logcat_parser_and_apk_resolution(self):
        from lib.perf_probe_client import (
            parse_perf_probe_logcat_lines,
            resolve_perf_probe_apk,
        )

        sample_logcat = (
            "10-11 00:05:00.100  4123  4123 I PerfProbeJson: "
            '{"scenario":"ready","status":"ok","lifecycle":"onCreate"}\n'
            "10-11 00:05:01.250  4123  4150 I PerfProbeJson: "
            '{"scenario":"disk_rand_4k_fsync","status":"ok","ops":250,"iops":845.2,"p50_ms":1.12,"p95_ms":2.04}\n'
        )
        records = parse_perf_probe_logcat_lines(sample_logcat)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]["scenario"], "disk_rand_4k_fsync")
        self.assertAlmostEqual(records[1]["iops"], 845.2)

        import zipfile

        with tempfile.TemporaryDirectory() as tmp_rf:
            try:
                apk_path = resolve_perf_probe_apk()
            except FileNotFoundError:
                mock_apk = os.path.join(
                    tmp_rf,
                    "_main",
                    "tools",
                    "emu-dev-cli",
                    "perf_probe",
                    "perf_probe.apk",
                )
                os.makedirs(os.path.dirname(mock_apk), exist_ok=True)
                with zipfile.ZipFile(mock_apk, "w") as zf:
                    zf.writestr("AndroidManifest.xml", b"<manifest/>")
                    zf.writestr("classes.dex", b"dex\n035\x00")
                with patch.dict(os.environ, {"RUNFILES_DIR": tmp_rf}):
                    apk_path = resolve_perf_probe_apk()

            self.assertTrue(os.path.isfile(apk_path))
            self.assertTrue(apk_path.endswith("perf_probe.apk"))
            with zipfile.ZipFile(apk_path, "r") as zf:
                names = zf.namelist()
                self.assertIn("AndroidManifest.xml", names)
                self.assertIn("classes.dex", names)
                if "resources.arsc" in names:
                    info = zf.getinfo("resources.arsc")
                    self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
                    data_offset = (
                        info.header_offset
                        + 30
                        + len(info.filename.encode("utf-8"))
                        + len(info.extra)
                    )
                    self.assertEqual(data_offset % 4, 0)

    def test_probe_suites_comparison_and_markdown(self):
        suites, workloads = resolve_suites("input,disk,memory,cpu")
        self.assertEqual(suites, ["input", "disk", "memory", "cpu"])
        self.assertIn("key_arrival_latency", workloads)
        self.assertIn("touch_to_photon", workloads)
        self.assertIn("disk_seq_128mib", workloads)
        self.assertIn("disk_rand_4k_fsync", workloads)
        self.assertIn("mem_ept_page_fault", workloads)
        self.assertIn("cpu_compute_scaling", workloads)
        self.assertIn("cpu_ipi_ping_pong", workloads)

        base_rep = {
            "label": "stable-37.2.12",
            "nested_virt": True,
            "tests": {
                "key_arrival_latency": {
                    "n": 3,
                    "duration_ms_p50": 5.2,
                    "duration_ms_mean": 5.3,
                    "duration_ms_stdev": 0.3,
                    "kernel_to_app_ms_p50": 2.1,
                    "app_to_frame_ms_p50": 3.1,
                    "vcpu_guest_pct": 62.0,
                    "vcpu_kernel_exit_pct": 24.0,
                    "vcpu_userspace_exit_pct": 14.0,
                    "guest_virtio_irqs": {"virtio0-input.0": 80},
                },
                "disk_rand_4k_fsync": {
                    "n": 3,
                    "iops_p50": 620.0,
                    "iops_mean": 618.0,
                    "iops_stdev": 15.0,
                    "p50_ms_p50": 1.55,
                    "p95_ms_p50": 2.40,
                },
                "mem_ept_page_fault": {
                    "n": 3,
                    "pages_per_sec_p50": 180000.0,
                    "pages_per_sec_mean": 179000.0,
                    "pages_per_sec_stdev": 4000.0,
                    "us_per_page_p50": 5.55,
                    "guest_tlb_shootdowns": 42,
                    "guest_pgfault_delta": 65536,
                },
                "cpu_ipi_ping_pong": {
                    "n": 3,
                    "roundtrip_us_p50": 14.5,
                    "roundtrip_us_mean": 14.6,
                    "roundtrip_us_stdev": 0.4,
                    "switches_per_sec_p50": 137900.0,
                    "guest_ipi_resched": 6000,
                },
            },
        }
        cand_rep = {
            "label": "qemu-next",
            "nested_virt": True,
            "tests": {
                "key_arrival_latency": {
                    "n": 3,
                    "duration_ms_p50": 3.8,
                    "duration_ms_mean": 3.9,
                    "duration_ms_stdev": 0.2,
                    "kernel_to_app_ms_p50": 1.5,
                    "app_to_frame_ms_p50": 2.3,
                },
                "disk_rand_4k_fsync": {
                    "n": 3,
                    "iops_p50": 890.0,
                    "iops_mean": 885.0,
                    "iops_stdev": 20.0,
                    "p50_ms_p50": 1.08,
                    "p95_ms_p50": 1.75,
                },
                "mem_ept_page_fault": {
                    "n": 3,
                    "pages_per_sec_p50": 240000.0,
                    "pages_per_sec_mean": 238000.0,
                    "pages_per_sec_stdev": 5000.0,
                    "us_per_page_p50": 4.16,
                },
                "cpu_ipi_ping_pong": {
                    "n": 3,
                    "roundtrip_us_p50": 11.2,
                    "roundtrip_us_mean": 11.3,
                    "roundtrip_us_stdev": 0.3,
                    "switches_per_sec_p50": 178500.0,
                },
            },
        }
        base_rep["insights"] = generate_diagnostic_insights(
            base_rep["tests"], label="stable-37.2.12"
        )
        single_md = render_single_report_markdown(base_rep)
        self.assertIn("Hypervisor & Guest Interrupt Telemetry", single_md)
        self.assertIn("G:62% / K:24% / U:14%", single_md)
        self.assertIn("Input Dispatch Breakdown", single_md)
        self.assertIn("Hypervisor EPT / Demand-Paging", single_md)

        comp = compare_perf_reports(base_rep, cand_rep)
        verdicts = {r["workload"]: r["verdict"] for r in comp["comparisons"]}
        self.assertEqual(verdicts["key_arrival_latency"], "GAIN")
        self.assertEqual(verdicts["disk_rand_4k_fsync"], "GAIN")
        self.assertEqual(verdicts["mem_ept_page_fault"], "GAIN")
        self.assertEqual(verdicts["cpu_ipi_ping_pong"], "GAIN")

    def test_run_snapshot_workload_load_waits_for_device(self):
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import run_snapshot_workload

        runner = FakeProcessRunner(
            default_result=ProcessResult(
                args=(),
                returncode=0,
                stdout="OK\r\n",
                stderr="",
            )
        )
        res = run_snapshot_workload(
            workload_name="snapshot_load",
            serial="emulator-5560",
            emu_pid=None,
            iterations=2,
            process_runner=runner,
        )
        recorded_cmds = [list(call.args[3:]) for call in runner.calls]
        self.assertEqual(res["n"], 2)
        self.assertIn(
            ["emu", "avd", "snapshot", "save", "emu_perf_bench_snap"],
            recorded_cmds,
        )
        self.assertIn(
            ["emu", "avd", "snapshot", "load", "emu_perf_bench_snap"],
            recorded_cmds,
        )
        self.assertIn(["wait-for-device"], recorded_cmds)
        self.assertIn(
            ["emu", "avd", "snapshot", "delete", "emu_perf_bench_snap"],
            recorded_cmds,
        )

    def test_parity_badge_winsorization_and_submetric_summary(self):
        b_parity = {
            "n": 4,
            "duration_ms_p50": 5.90,
            "duration_ms_mean": 5.90,
            "duration_ms_stdev": 0.02,
        }
        c_parity = {
            "n": 4,
            "duration_ms_p50": 5.87,
            "duration_ms_mean": 5.87,
            "duration_ms_stdev": 0.02,
        }
        sig_p = evaluate_ab_significance(
            b_parity, c_parity, metric_prefix="duration_ms", higher_is_better=False
        )
        self.assertEqual(sig_p.verdict, "NOISE")
        self.assertEqual(sig_p.badge, "🔵 PARITY")

        b_outlier = {
            "n": 3,
            "duration_ms_p50": 3827.05,
            "duration_ms_mean": 4468.51,
            "duration_ms_stdev": 1358.93,
            "samples": [
                {"duration_ms": 6035.15},
                {"duration_ms": 3827.05},
                {"duration_ms": 3543.34},
            ],
        }
        c_clean = {
            "n": 3,
            "duration_ms_p50": 2818.68,
            "duration_ms_mean": 2795.69,
            "duration_ms_stdev": 128.76,
            "samples": [
                {"duration_ms": 2818.68},
                {"duration_ms": 2911.83},
                {"duration_ms": 2656.55},
            ],
        }
        sig_w = evaluate_ab_significance(
            b_outlier, c_clean, metric_prefix="duration_ms", higher_is_better=False
        )
        self.assertEqual(sig_w.verdict, "GAIN")
        self.assertEqual(sig_w.badge, "🟢 GAIN")

        s_out = summarize_samples(
            [
                {"duration_ms": 10.0, "kernel_to_app_ms_p50": 1.40},
                {"duration_ms": 10.2, "kernel_to_app_ms_p50": 1.50},
                {"duration_ms": 10.1, "kernel_to_app_ms_p50": 1.60},
            ]
        )
        self.assertAlmostEqual(s_out["kernel_to_app_ms_p50"], 1.50)
        self.assertAlmostEqual(s_out["kernel_to_app_ms_mean"], 1.50)
        self.assertAlmostEqual(s_out["kernel_to_app_ms_stdev"], 0.10)

    def test_ensure_valid_console_auth_token_clears_short_tokens(self):
        from lib.perf import _ensure_valid_console_auth_token

        with tempfile.TemporaryDirectory() as tmp:
            tok_file = os.path.join(tmp, ".emulator_console_auth_token")
            with open(tok_file, "wb") as f:
                f.write(b"x\n")
            with patch("os.path.expanduser", return_value=tok_file):
                _ensure_valid_console_auth_token()
            with open(tok_file, "rb") as f:
                self.assertEqual(f.read(), b"")

            with open(tok_file, "wb") as f:
                f.write(b"0123456789abcdef\n")
            with patch("os.path.expanduser", return_value=tok_file):
                _ensure_valid_console_auth_token()
            with open(tok_file, "rb") as f:
                self.assertEqual(f.read(), b"0123456789abcdef\n")

    def test_order_statistic_dominance_subframe_parity_and_weekly_report(self):
        from lib.perf import render_weekly_qualification_report

        b_key = {
            "n": 5,
            "duration_ms_p50": 10.486,
            "duration_ms_mean": 10.538,
            "duration_ms_stdev": 0.270,
            "samples": [
                {"duration_ms": 10.275},
                {"duration_ms": 10.701},
                {"duration_ms": 10.486},
                {"duration_ms": 10.311},
                {"duration_ms": 10.915},
            ],
        }
        c_key = {
            "n": 5,
            "duration_ms_p50": 11.044,
            "duration_ms_mean": 10.724,
            "duration_ms_stdev": 0.829,
            "samples": [
                {"duration_ms": 10.285},
                {"duration_ms": 11.044},
                {"duration_ms": 11.336},
                {"duration_ms": 9.490},
                {"duration_ms": 11.466},
            ],
        }
        sig_key = evaluate_ab_significance(
            b_key, c_key, metric_prefix="duration_ms", higher_is_better=False
        )
        self.assertEqual(sig_key.badge, "🔵 PARITY")

        b_snap = {
            "n": 3,
            "duration_ms_p50": 1468.37,
            "duration_ms_mean": 1635.22,
            "duration_ms_stdev": 305.03,
            "samples": [
                {"duration_ms": 1987.28},
                {"duration_ms": 1468.37},
                {"duration_ms": 1450.01},
            ],
        }
        c_snap = {
            "n": 3,
            "duration_ms_p50": 1401.87,
            "duration_ms_mean": 1437.71,
            "duration_ms_stdev": 67.79,
            "samples": [
                {"duration_ms": 1515.90},
                {"duration_ms": 1401.87},
                {"duration_ms": 1395.37},
            ],
        }
        sig_snap = evaluate_ab_significance(
            b_snap, c_snap, metric_prefix="duration_ms", higher_is_better=False
        )
        self.assertEqual(sig_snap.verdict, "GAIN")
        self.assertEqual(sig_snap.badge, "🟢 GAIN")

        comp = compare_perf_reports(
            {
                "label": "stable-37.2.12",
                "build_id": "16428233",
                "engine": "qemu-now",
                "tests": {
                    "key_arrival_latency": b_key,
                    "snapshot_load": b_snap,
                },
            },
            {
                "label": "tree (qemu-next)",
                "engine": "qemu-next",
                "tests": {
                    "key_arrival_latency": c_key,
                    "snapshot_load": c_snap,
                },
            },
        )
        report_md = render_weekly_qualification_report(comp)
        self.assertIn("# Weekly Emulator Performance Qualification Report", report_md)
        self.assertIn("Executive Summary", report_md)
        self.assertIn("Full 4-Part Performance Scorecard & Telemetry", report_md)
        self.assertIn("Key Wins & Architectural Improvements", report_md)
        self.assertIn("Regressions, Broken Workloads & Root-Cause Attribution", report_md)
        self.assertIn("key_arrival_latency", report_md)
        self.assertIn("snapshot_load", report_md)
        self.assertNotIn("⚪ NOISE", report_md)

    def test_stabilize_guest_os_after_first_boot(self):
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import stabilize_guest_os_after_first_boot

        shell_cmds = []
        call_count = [0]

        def handle_adb(call):
            call_count[0] += 1
            args = list(call.args[3:])
            if args and args[0] == "shell":
                shell_cmds.append(args[1])
            stdout = ""
            if len(args) > 1 and "init.svc.bootanim" in args[1]:
                stdout = "stopped\n1\nPM_OK\n"
            elif len(args) > 1 and "dex2oat" in args[1]:
                stdout = "dex2oat64\n" if call_count[0] == 3 else ""
            return ProcessResult(
                args=call.args,
                returncode=0,
                stdout=stdout,
                stderr="",
            )

        runner = FakeProcessRunner()
        runner.register_prefix(["adb", "-s", "emulator-5560"], handle_adb)

        with patch("time.sleep", return_value=None):
            info = stabilize_guest_os_after_first_boot(
                "emulator-5560",
                timeout_sec=30.0,
                process_runner=runner,
            )
        self.assertEqual(info["last_busy_tasks"], "dex2oat64")
        joined_cmds = "\n".join(shell_cmds)
        self.assertIn("init.svc.bootanim", joined_cmds)
        self.assertIn("svc wifi disable", joined_cmds)
        self.assertIn("com.android.vending", joined_cmds)
        self.assertIn("cmd jobscheduler cancel android", joined_cmds)
        self.assertIn("window_animation_scale 0.0", joined_cmds)
        self.assertIn("dex2oat", joined_cmds)
        self.assertIn("drop_caches", joined_cmds)

    def test_parse_emulator_boot_completed_ms_and_cleanup_stale_netsim(self):
        from lib.perf import (
            _cleanup_stale_netsim,
            _parse_emulator_boot_completed_ms,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            log_now = os.path.join(tmpdir, "qemu_now.log")
            with open(log_now, "w", encoding="utf-8") as f:
                f.write("INFO         | Boot completed in 13098 ms\n")
            self.assertEqual(_parse_emulator_boot_completed_ms(log_now), 13098.0)

            log_next = os.path.join(tmpdir, "qemu_next.log")
            with open(log_next, "w", encoding="utf-8") as f:
                f.write(
                    "WARNING | Boot completed in 8847 ms\nWARNING | Boot completed in 8847 ms\n"
                )
            self.assertEqual(_parse_emulator_boot_completed_ms(log_next), 8847.0)

            netsim_ini = os.path.join(tmpdir, "netsim.ini")
            with open(netsim_ini, "w", encoding="utf-8") as f:
                f.write("grpc.port=61599\n")
            with patch.dict(os.environ, {"TMPDIR": tmpdir}):
                _cleanup_stale_netsim(force=False)
            self.assertFalse(os.path.exists(netsim_ini))


class PerfStrategiesAndSessionsTest(unittest.TestCase):
    """Hermetic tests for `src/lib/perf/` strategies, AdbDevice, and session templates."""

    def test_adb_device_and_detect_active_serial_with_fake_process_runner(self):
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import AdbDevice, detect_active_adb_serial

        runner = FakeProcessRunner()
        runner.register_prefix(
            ["adb", "devices"],
            ProcessResult(
                args=("adb", "devices"),
                returncode=0,
                stdout="List of devices attached\nemulator-5554\toffline\nemulator-5556\tdevice\n",
                stderr="",
            ),
        )
        serial = detect_active_adb_serial(process_runner=runner)
        self.assertEqual(serial, "emulator-5556")

        empty_runner = FakeProcessRunner()
        empty_runner.register_prefix(
            ["adb", "devices"],
            ProcessResult(
                args=("adb", "devices"),
                returncode=0,
                stdout="List of devices attached\n\n",
                stderr="",
            ),
        )
        with self.assertRaises(RuntimeError):
            detect_active_adb_serial(process_runner=empty_runner)

        adb = AdbDevice(serial="emulator-5556", process_runner=runner)
        runner.register_prefix(
            ["adb", "-s", "emulator-5556", "shell", "getprop", "sys.boot_completed"],
            ProcessResult(
                args=(), returncode=0, stdout="1\r\n", stderr=""
            ),
        )
        self.assertEqual(adb.getprop("sys.boot_completed"), "1")

        unicode_path = "/tmp/测试_🚀_é.bin"
        adb.push(unicode_path, "/data/local/tmp/测试_🚀_é.bin")
        adb.pull("/data/local/tmp/测试_🚀_é.bin", unicode_path)
        adb.drop_caches()
        joined_calls = "\n".join(" ".join(c.args) for c in runner.calls)
        self.assertIn(unicode_path, joined_calls)
        self.assertIn("drop_caches", joined_calls)

    def test_workload_strategy_registry_dispatches_all_builtin_workloads(self):
        from lib.perf import (
            AdbTransferWorkloadStrategy,
            BUILTIN_SUITES,
            ColdBootWorkloadStrategy,
            DisplayWorkloadStrategy,
            IdleWorkloadStrategy,
            ProbeWorkloadStrategy,
            SnapshotWorkloadStrategy,
            create_default_workload_registry,
        )

        registry = create_default_workload_registry()
        for w in BUILTIN_SUITES["all"]["workloads"]:
            strategy = registry.resolve(w)
            if w == "cold_boot":
                self.assertIsInstance(strategy, ColdBootWorkloadStrategy)
            elif w == "idle_steady_state":
                self.assertIsInstance(strategy, IdleWorkloadStrategy)
            elif w in ("snapshot_save", "snapshot_load"):
                self.assertIsInstance(strategy, SnapshotWorkloadStrategy)
            elif w == "display_gfxinfo":
                self.assertIsInstance(strategy, DisplayWorkloadStrategy)
            elif w.startswith(("push_", "pull_")):
                self.assertIsInstance(strategy, AdbTransferWorkloadStrategy)
            else:
                self.assertIsInstance(strategy, ProbeWorkloadStrategy)

        with self.assertRaises(ValueError):
            registry.resolve("unknown_workload_xyz")

    def test_measured_workload_template_adaptive_cv_early_stopping(self):
        from core.process import FakeProcessRunner
        from lib.perf import AdbDevice, MeasuredWorkloadTemplate, WorkloadContext

        class _DummyWorkload(MeasuredWorkloadTemplate):
            def __init__(self, samples_seq):
                self._samples_seq = list(samples_seq)
                self.cleaned = False

            def matches(self, workload_name: str) -> bool:
                return workload_name == "dummy"

            def run_single_iteration(
                self, workload_name: str, ctx: WorkloadContext, state, *, is_warmup: bool = False
            ):
                val = self._samples_seq.pop(0)
                return {"wall_mib_s": val}

            def teardown_workload(
                self, workload_name: str, ctx: WorkloadContext, state
            ) -> None:
                self.cleaned = True

        adb = AdbDevice("emulator-5554", process_runner=FakeProcessRunner())
        ctx = WorkloadContext(adb=adb, emu_pid=None, iterations=3, warmup=1)

        low_cv_strategy = _DummyWorkload([500.0, 500.0, 502.0, 501.0, 500.0, 500.0])
        res_early = low_cv_strategy.execute("dummy", ctx)
        self.assertEqual(res_early["n"], 3)
        self.assertTrue(low_cv_strategy.cleaned)

        high_cv_strategy = _DummyWorkload([100.0, 400.0, 900.0, 900.0, 900.0])
        ctx_noisy = WorkloadContext(adb=adb, emu_pid=None, iterations=3, warmup=0)
        res_full = high_cv_strategy.execute("dummy", ctx_noisy)
        self.assertEqual(res_full["n"], 5)

    def test_adb_transfer_and_probe_and_idle_and_display_strategies(self):
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import (
            AdbDevice,
            AdbTransferWorkloadStrategy,
            ColdBootWorkloadStrategy,
            DisplayWorkloadStrategy,
            IdleWorkloadStrategy,
            ProbeWorkloadStrategy,
            WorkloadContext,
        )

        runner = FakeProcessRunner(
            default_result=ProcessResult(
                args=(),
                returncode=0,
                stdout="64.0 MB/s (67108864 bytes in 1.000s)\n",
                stderr="",
            )
        )
        adb = AdbDevice("emulator-5554", process_runner=runner)

        transfer_strategy = AdbTransferWorkloadStrategy()
        ctx = WorkloadContext(adb=adb, emu_pid=None, iterations=2, warmup=1)
        t_res = transfer_strategy.execute("push_64MiB_tmpfs", ctx)
        self.assertEqual(t_res["n"], 2)
        self.assertIn("wall_mib_s_p50", t_res)
        self.assertAlmostEqual(t_res["adb_mb_s_p50"], 64.0)

        runner.register_prefix(
            ["adb", "-s", "emulator-5554", "shell", "cat /proc/loadavg"],
            ProcessResult(
                args=(),
                returncode=0,
                stdout="0.25 0.15 0.10 1/250 999\n",
                stderr="",
            ),
        )
        with patch("lib.perf.workloads.idle.time.sleep", return_value=None):
            idle_res = IdleWorkloadStrategy().execute("idle_steady_state", ctx)
        self.assertEqual(idle_res["n"], 1)
        self.assertAlmostEqual(idle_res["guest_loadavg_1m"], 0.25)

        runner.register_prefix(
            ["adb", "-s", "emulator-5554", "shell", "dumpsys", "gfxinfo"],
            ProcessResult(
                args=(),
                returncode=0,
                stdout=(
                    "Total frames rendered: 120\n"
                    "Janky frames: 6 (5.00%)\n"
                    "50th percentile: 8ms\n"
                    "90th percentile: 14ms\n"
                ),
                stderr="",
            ),
        )
        with patch("lib.perf.workloads.display.time.sleep", return_value=None):
            disp_res = DisplayWorkloadStrategy(duration_sec=1.0).execute(
                "display_gfxinfo", ctx
            )
        self.assertEqual(disp_res["total_frames"], 120)
        self.assertAlmostEqual(disp_res["jank_pct"], 5.0)
        self.assertAlmostEqual(disp_res["frame_p50_ms"], 8.0)
        self.assertAlmostEqual(disp_res["frame_p90_ms"], 14.0)

        runner.register_prefix(
            ["adb", "-s", "emulator-5554", "shell", "getprop", "ro.boottime.init"],
            ProcessResult(args=(), returncode=0, stdout="1200000000\n", stderr=""),
        )
        runner.register_prefix(
            ["adb", "-s", "emulator-5554", "shell", "getprop", "ro.boottime.zygote"],
            ProcessResult(args=(), returncode=0, stdout="2400000000\n", stderr=""),
        )
        boot_ctx = WorkloadContext(
            adb=adb,
            emu_pid=None,
            boot_metrics={"n": 1, "duration_ms_p50": 8500.0},
        )
        boot_res = ColdBootWorkloadStrategy().execute("cold_boot", boot_ctx)
        self.assertEqual(boot_res["duration_ms_p50"], 8500.0)
        self.assertEqual(boot_res["ro_boottime_init_ns"], 1200000000)
        self.assertEqual(boot_res["ro_boottime_zygote_ns"], 2400000000)

        class _FakeProbe:
            def ensure_installed_and_ready(self):
                pass

            def run_key_arrival_latency(self, count: int = 15):
                return {"duration_ms": 4.2, "kernel_to_app_ms_p50": 1.8}

            def run_intent_scenario(self, scenario, extras=None, **kwargs):
                return {"iops": 950.0, "p50_ms": 1.05, "p95_ms": 1.80, "duration_ms": 250.0}

        probe_ctx = WorkloadContext(
            adb=adb,
            emu_pid=None,
            iterations=2,
            warmup=0,
            probe_session=_FakeProbe(),
        )
        probe_strategy = ProbeWorkloadStrategy()
        key_res = probe_strategy.execute("key_arrival_latency", probe_ctx)
        self.assertAlmostEqual(key_res["duration_ms_p50"], 4.2)
        disk_res = probe_strategy.execute("disk_rand_4k_fsync", probe_ctx)
        self.assertAlmostEqual(disk_res["iops_p50"], 950.0)

    def test_live_device_session_and_managed_benchmark_config(self):
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import (
            BenchmarkPlan,
            EmulatorLaunchConfig,
            LiveDeviceBenchmarkSession,
            ManagedBenchmarkConfig,
            ResolvedPerfTarget,
            run_managed_emulator_benchmark,
        )

        runner = FakeProcessRunner(
            default_result=ProcessResult(
                args=(), returncode=0, stdout="1\n", stderr=""
            )
        )
        plan = BenchmarkPlan(
            suites=["boot", "idle"],
            workloads=["cold_boot", "idle_steady_state"],
            iterations=1,
            warmup=0,
            settle_seconds=0.0,
        )
        with patch("lib.perf.workloads.idle.time.sleep", return_value=None):
            session = LiveDeviceBenchmarkSession(
                serial="emulator-5554",
                plan=plan,
                label="hermetic-live",
                boot_metrics={"n": 1, "duration_ms_p50": 9100.0},
                process_runner=runner,
            )
            rep = session.run()
        self.assertEqual(rep["label"], "hermetic-live")
        self.assertIn("cold_boot", rep["tests"])
        self.assertIn("idle_steady_state", rep["tests"])
        self.assertEqual(rep["tests"]["cold_boot"]["duration_ms_p50"], 9100.0)

        bad_target = ResolvedPerfTarget(
            spec="bad", kind="emulator_dir", label="bad"
        )
        bad_cfg = ManagedBenchmarkConfig(
            launch=EmulatorLaunchConfig(target=bad_target),
            plan=plan,
        )
        with self.assertRaises(ValueError):
            run_managed_emulator_benchmark(config=bad_cfg)

    def test_resolve_perf_target_json_and_directory_and_uncached_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_file = os.path.join(tmp, "bench.json")
            with open(json_file, "w", encoding="utf-8") as f:
                f.write("{}")
            t_json = resolve_perf_target(f"{json_file}:cand_a")
            self.assertEqual(t_json.kind, "json")
            self.assertEqual(t_json.label, "cand_a")

            emu_dir = os.path.join(tmp, "emulator-linux-x64-15075377")
            os.makedirs(os.path.join(emu_dir, "lib", "qemu"), exist_ok=True)
            with open(os.path.join(emu_dir, "source.properties"), "w", encoding="utf-8") as f:
                f.write("Pkg.Revision=36.2.1\n")
            emu_bin_path = os.path.join(
                emu_dir, "emulator.exe" if os.name == "nt" else "emulator"
            )
            with open(emu_bin_path, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n")
            os.chmod(emu_bin_path, 0o755)

            t_dir = resolve_perf_target(emu_dir)
            self.assertEqual(t_dir.kind, "emulator_dir")
            self.assertEqual(t_dir.build_id, "15075377")
            self.assertEqual(t_dir.engine, "qemu-next")
            self.assertEqual(t_dir.pkg_revision, "36.2.1")

            with self.assertRaises(FileNotFoundError):
                resolve_perf_target("999999999", auto_fetch=False)

    def test_all_intent_scenario_specs_and_dir_transfers(self):
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import (
            AdbDevice,
            AdbTransferWorkloadStrategy,
            INTENT_SCENARIO_SPECS,
            ProbeWorkloadStrategy,
            WorkloadContext,
        )

        runner = FakeProcessRunner(
            default_result=ProcessResult(
                args=(),
                returncode=0,
                stdout="128.0 MB/s (2097152 bytes in 0.016s)\n",
                stderr="",
            )
        )
        adb = AdbDevice("emulator-5554", process_runner=runner)
        ctx = WorkloadContext(adb=adb, emu_pid=None, iterations=1, warmup=0)

        dir_push = AdbTransferWorkloadStrategy().execute("push_2x1MiB_dir", ctx)
        self.assertEqual(dir_push["n"], 1)
        dir_pull = AdbTransferWorkloadStrategy().execute("pull_2x1MiB_dir", ctx)
        self.assertEqual(dir_pull["n"], 1)

        with self.assertRaises(ValueError):
            AdbTransferWorkloadStrategy().execute("invalid_adb_workload", ctx)

        sample_record = {
            "write_mib_s": 512.0,
            "read_mib_s": 1024.0,
            "write_ms": 250.0,
            "read_ms": 125.0,
            "iops": 850.0,
            "p50_ms": 1.1,
            "p95_ms": 2.1,
            "duration_ms": 290.0,
            "pages_per_sec": 220000.0,
            "us_per_page": 4.5,
            "wall_mib_s": 8192.0,
            "copy_gib_s": 8.0,
            "single_thread_mops_s": 120.0,
            "multi_thread_mops_s": 420.0,
            "smp_scaling_ratio": 3.5,
            "roundtrip_us": 11.5,
            "switches_per_sec": 173900.0,
        }
        for name, spec in INTENT_SCENARIO_SPECS.items():
            metrics = spec.extract_metrics(sample_record)
            self.assertTrue(metrics, f"Empty metrics for {name}")

    def test_managed_emulator_benchmark_session_multiboot_and_error_recovery(self):
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import (
            BenchmarkPlan,
            EmulatorLaunchConfig,
            LiveDeviceBenchmarkSession,
            ManagedBenchmarkConfig,
            ManagedEmulatorBenchmarkSession,
            ResolvedPerfTarget,
            WorkloadContext,
            WorkloadStrategy,
            WorkloadStrategyRegistry,
        )

        class _FailingStrategy(WorkloadStrategy):
            def matches(self, workload_name: str) -> bool:
                return workload_name == "always_fails"

            def execute(self, workload_name: str, ctx: WorkloadContext):
                raise RuntimeError("Simulated device disconnect")

        runner = FakeProcessRunner(
            default_result=ProcessResult(
                args=(), returncode=0, stdout="1\n", stderr=""
            )
        )
        reg = WorkloadStrategyRegistry(strategies=[_FailingStrategy()])
        plan_err = BenchmarkPlan(
            suites=["custom"],
            workloads=["always_fails"],
            iterations=1,
            warmup=0,
            settle_seconds=0.0,
        )
        live_rep = LiveDeviceBenchmarkSession(
            serial="emulator-5554",
            plan=plan_err,
            registry=reg,
            process_runner=runner,
        ).run()
        self.assertEqual(live_rep["tests"]["always_fails"]["status"], "broken")
        self.assertIn(
            "Simulated device disconnect",
            live_rep["tests"]["always_fails"]["error"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            emu_bin = os.path.join(tmp, "emulator")
            with open(emu_bin, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n")
            os.chmod(emu_bin, 0o755)
            target = ResolvedPerfTarget(
                spec=tmp,
                kind="emulator_dir",
                label="test-emu (qemu-next)",
                emulator_dir=tmp,
                emulator_bin=emu_bin,
                build_id="15075377",
                engine="qemu-next",
            )
            cfg = ManagedBenchmarkConfig(
                launch=EmulatorLaunchConfig(
                    target=target,
                    avd_name="TestAvd",
                    clean_avd=True,
                    sysimg_dir=tmp,
                ),
                plan=BenchmarkPlan(
                    suites=["boot"],
                    workloads=["cold_boot"],
                    iterations=1,
                    warmup=0,
                    boots=2,
                    settle_seconds=0.0,
                ),
            )

            class _FakeProc:
                pid = 54321

                def poll(self):
                    return None

                def kill(self):
                    pass

                def wait(self, timeout=None):
                    return 0

            with (
                patch(
                    "lib.perf.session._resolve_perf_avd_template",
                    return_value={
                        "sysimg_dir": tmp,
                        "ram": 2048,
                        "cores": 4,
                        "disk_size": "6G",
                        "template_avd": "TestAvd",
                    },
                ),
                patch(
                    "lib.perf.session.create_single_avd",
                    return_value={
                        "ini_file": os.path.join(tmp, "ephem.ini"),
                        "avd_dir": os.path.join(tmp, "ephem.avd"),
                    },
                ),
                patch(
                    "lib.perf.session.spawn_emulator_process",
                    return_value=_FakeProc(),
                ),
                patch(
                    "lib.perf.session._kill_emulator_process_tree",
                    return_value=None,
                ),
                patch(
                    "lib.perf.session.find_emulator_pid",
                    return_value=54321,
                ),
            ):
                managed_session = ManagedEmulatorBenchmarkSession(
                    config=cfg,
                    process_runner=runner,
                    record_history=False,
                )
                m_rep = managed_session.run()

            self.assertEqual(m_rep["boots"], 2)
            self.assertEqual(m_rep["build_id"], "15075377")
            self.assertEqual(m_rep["tests"]["cold_boot"]["n"], 2)

    def test_secure_temp_files_and_user_cache_dir(self):
        """Verifies trace/log temp files use mkstemp and build cache uses user cache dir."""
        from lib.perf.session import _create_secure_temp_file
        from lib.perf.target_resolver import _get_perf_cache_dir

        f1 = _create_secure_temp_file(prefix="emu_perf_test_", suffix=".log")
        f2 = _create_secure_temp_file(prefix="emu_perf_test_", suffix=".pftrace")
        try:
            self.assertNotEqual(f1, f2)
            self.assertTrue(os.path.isfile(f1))
            self.assertTrue(os.path.isfile(f2))
        finally:
            for fp in (f1, f2):
                if os.path.exists(fp):
                    os.unlink(fp)

        with tempfile.TemporaryDirectory() as fake_home:
            with patch.dict(
                os.environ, {"HOME": fake_home, "USERPROFILE": fake_home}
            ):
                cache_dir = _get_perf_cache_dir()
                self.assertTrue(cache_dir.startswith(fake_home))
                self.assertTrue(os.path.isdir(cache_dir))

    def test_find_emulator_pid_strictly_matches_serial_port_and_ignores_unrelated_qemu(
        self,
    ):
        """Verifies `find_emulator_pid(serial)` never returns an unrelated highest-PID `qemu-system`."""
        from lib import perf_telemetry
        from lib.perf_telemetry import (
            _find_emulator_pid_via_ps,
            _find_emulator_pid_via_psutil,
            find_emulator_pid,
        )
        from lib.perf_telemetry_proc import find_emulator_pid_in_procfs
        from lib.perf.session import _cleanup_stale_netsim
        from core.process import FakeProcessRunner

        with tempfile.TemporaryDirectory() as fake_proc:
            dev_dir = os.path.join(fake_proc, "99999")
            os.makedirs(dev_dir)
            with open(os.path.join(dev_dir, "cmdline"), "wb") as f:
                f.write(
                    "/sdk/emulator/qemu-system-x86_64\x00-avd\x00dev_测试_🚀_é\x00-port\x005554\x00".encode(
                        "utf-8"
                    )
                )
            self.assertIsNone(find_emulator_pid("emulator-5560", proc_root=fake_proc))
            self.assertIsNone(find_emulator_pid("emulator-", proc_root=fake_proc))
            self.assertIsNone(find_emulator_pid_in_procfs("", fake_proc))
            self.assertEqual(find_emulator_pid("emulator-5554", proc_root=fake_proc), 99999)
            self.assertEqual(find_emulator_pid(None, proc_root=fake_proc), 99999)

        with patch.object(perf_telemetry, "psutil", object()):
            self.assertEqual(_find_emulator_pid_via_psutil(""), (True, None))
        with patch.object(perf_telemetry, "SubprocessRunner") as runner_cls:
            self.assertIsNone(_find_emulator_pid_via_ps(""))
            runner_cls.assert_not_called()

        fake_runner = FakeProcessRunner()
        _cleanup_stale_netsim(force=True, process_runner=fake_runner)
        self.assertEqual(fake_runner.calls, [])

    def test_boot_suite_stage_breakdown_and_warm_disk_reboot(self):
        """Verifies `--suite boot` resolves both `cold_boot` and `cold_boot_warm_disk`,
        computes additive 4-stage boot breakdowns + `pms_scan_ms`, and compares all stage rows.
        """
        from core.process import FakeProcessRunner, ProcessResult
        from lib.perf import (
            AdbDevice,
            BenchmarkPlan,
            ColdBootWorkloadStrategy,
            EmulatorLaunchConfig,
            ManagedBenchmarkConfig,
            ManagedEmulatorBenchmarkSession,
            ResolvedPerfTarget,
            WorkloadContext,
            compare_perf_reports,
            resolve_suites,
        )

        suites, workloads = resolve_suites("boot")
        self.assertEqual(suites, ["boot"])
        self.assertEqual(workloads, ["cold_boot", "cold_boot_warm_disk"])

        runner = FakeProcessRunner(
            default_result=ProcessResult(
                args=(), returncode=0, stdout="1\n", stderr=""
            )
        )
        runner.register_prefix(
            ["adb", "-s", "emulator-5560", "shell", "getprop", "ro.boottime.init"],
            ProcessResult(args=(), returncode=0, stdout="3200000000\n", stderr=""),
        )
        runner.register_prefix(
            ["adb", "-s", "emulator-5560", "shell", "getprop", "ro.boottime.zygote"],
            ProcessResult(args=(), returncode=0, stdout="8500000000\n", stderr=""),
        )
        runner.register_prefix(
            [
                "adb",
                "-s",
                "emulator-5560",
                "shell",
                "logcat -b events -d 2>/dev/null || true",
            ],
            ProcessResult(
                args=(),
                returncode=0,
                stdout=(
                    "11-11 18:00:10.000  500  500 I boot_progress_pms_start: 14000\n"
                    "11-11 18:00:13.450  500  500 I boot_progress_pms_ready: 17450\n"
                ),
                stderr="",
            ),
        )
        runner.register_prefix(
            [
                "adb",
                "-s",
                "emulator-5560",
                "shell",
                "cat /proc/cpuinfo 2>/dev/null || true",
            ],
            ProcessResult(
                args=(),
                returncode=0,
                stdout=(
                    "model name : Intel(R) Xeon(R)\n"
                    "flags : fpu sse4_2 avx avx2 bmi1 bmi2 fma aes\n"
                ),
                stderr="",
            ),
        )

        adb = AdbDevice("emulator-5560", process_runner=runner)
        ctx = WorkloadContext(
            adb=adb,
            emu_pid=None,
            boot_metrics={
                "n": 1,
                "duration_ms_p50": 85000.0,
                "duration_ms_mean": 85000.0,
                "host_wall_boot_ms": 85000.0,
                "guest_uptime_ms": 72000.0,
                "samples": [{"duration_ms": 85000.0, "host_wall_boot_ms": 85000.0}],
            },
        )
        res = ColdBootWorkloadStrategy().execute("cold_boot", ctx)
        self.assertAlmostEqual(res["host_pre_kernel_ms_p50"], 13000.0)
        self.assertAlmostEqual(res["kernel_to_init_ms_p50"], 3200.0)
        self.assertAlmostEqual(res["init_to_zygote_ms_p50"], 5300.0)
        self.assertAlmostEqual(res["zygote_to_complete_ms_p50"], 63500.0)
        self.assertAlmostEqual(
            res["host_pre_kernel_ms_p50"]
            + res["kernel_to_init_ms_p50"]
            + res["init_to_zygote_ms_p50"]
            + res["zygote_to_complete_ms_p50"],
            85000.0,
        )
        self.assertAlmostEqual(res["pms_scan_ms_p50"], 3450.0)
        self.assertIn("avx2", res["guest_cpu_info"]["key_flags"])

        comp = compare_perf_reports(
            {"label": "base", "tests": {"cold_boot": res}},
            {"label": "cand", "tests": {"cold_boot": res}},
        )
        comp_rows = [r["workload"] for r in comp["comparisons"]]
        self.assertEqual(
            comp_rows,
            [
                "cold_boot",
                "cold_boot_host_pre_kernel",
                "cold_boot_kernel_to_init",
                "cold_boot_init_to_zygote",
                "cold_boot_zygote_to_complete",
                "cold_boot_pms_scan",
            ],
        )

    def test_query_perfetto_top_slices_ignores_temp_file_cleanup_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            trace_path = os.path.join(tmp, "trace.pftrace")
            with open(trace_path, "wb") as fh:
                fh.write(b"fake-trace")
            fake_out = "name,cnt,total_ms,avg_us\nChoreographer#doFrame,10,12.5,1250.0\n"
            fake_res = ProcessResult(args=(), returncode=0, stdout=fake_out, stderr="")
            with patch(
                "lib.perf_telemetry.shutil.which",
                return_value="/usr/bin/trace_processor",
            ), patch(
                "lib.perf_telemetry.SubprocessRunner.run", return_value=fake_res
            ), patch(
                "lib.perf_telemetry.os.remove", side_effect=OSError("busy")
            ) as mock_remove:
                slices = query_perfetto_top_slices(trace_path)
            mock_remove.assert_called_once()
            q_path = mock_remove.call_args[0][0]
            if os.path.exists(q_path):
                os.unlink(q_path)
            self.assertEqual(len(slices), 1)
            self.assertEqual(slices[0]["name"], "Choreographer#doFrame")
            self.assertEqual(slices[0]["count"], 10)

    def test_stop_linux_perf_kills_child_and_reaps_pipe_on_timeout(self):
        import subprocess
        from unittest.mock import MagicMock
        from lib.perf_telemetry import WorkloadProfilerSession

        with tempfile.NamedTemporaryFile(delete=False) as tf:
            perf_data = tf.name
        session = WorkloadProfilerSession(pid=1234, profiles=["perf-record"])
        proc = MagicMock()
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd=["perf"], timeout=10.0),
            (None, ""),
        ]
        session._perf_proc = proc
        session._perf_mode = "record"
        session._perf_data_file = perf_data

        session._stop_linux_perf()

        proc.kill.assert_called_once()
        self.assertEqual(proc.communicate.call_count, 2)
        self.assertFalse(os.path.exists(perf_data))

    def test_cmdline_matches_port_respects_digit_boundaries(self):
        self.assertTrue(cmdline_matches_port("qemu-system-x86_64 -port 5554", "5554"))
        self.assertTrue(
            cmdline_matches_port("qemu-system-x86_64 -ports 5554,5555", "5554")
        )
        self.assertTrue(cmdline_matches_port("qemu-system-x86_64 tcp:5554", "5554"))
        self.assertTrue(
            cmdline_matches_port("qemu-system-x86_64 host_port=5554", "5554")
        )
        self.assertTrue(
            cmdline_matches_port("qemu-system-x86_64 host_port=5555", "5554")
        )
        self.assertFalse(
            cmdline_matches_port(
                "qemu-system-x86_64 -netdev user,hostfwd=tcp::5555-:5555", ""
            )
        )
        self.assertFalse(cmdline_matches_port("qemu-system-x86_64 -port 55540", "5554"))
        self.assertFalse(
            cmdline_matches_port("qemu-system-x86_64 -ports 55540,55541", "5554")
        )
        self.assertFalse(cmdline_matches_port("qemu-system-x86_64 tcp:55541", "5554"))
        self.assertFalse(
            cmdline_matches_port("qemu-system-x86_64 host_port=55540", "5554")
        )
        self.assertFalse(
            cmdline_matches_port("qemu-system-x86_64 host_port=55550", "5554")
        )

    def test_find_emulator_pid_ps_fallback_uses_port_boundaries(self):
        ps_out = (
            "  1001 /sdk/qemu-system-x86_64 -port 55540\n"
            "  1002 /sdk/qemu-system-x86_64 host_port=5555\n"
        )
        fake_res = ProcessResult(args=(), returncode=0, stdout=ps_out, stderr="")
        with patch("lib.perf_telemetry.psutil", None), patch(
            "lib.perf_telemetry.SubprocessRunner.run", return_value=fake_res
        ) as mock_run:
            self.assertEqual(
                find_emulator_pid("emulator-5554", proc_root="/nonexistent_proc"),
                1002,
            )
            self.assertIsNone(
                find_emulator_pid("emulator-5556", proc_root="/nonexistent_proc")
            )
            self.assertEqual(
                find_emulator_pid(None, proc_root="/nonexistent_proc"),
                1002,
            )
        self.assertEqual(mock_run.call_args_list[0].args[0], ["ps", "-ww", "-eo", "pid=,args="])

        fail_res = ProcessResult(args=(), returncode=1, stdout="", stderr="err")
        with patch("lib.perf_telemetry.psutil", None), patch(
            "lib.perf_telemetry.SubprocessRunner.run", return_value=fail_res
        ):
            self.assertIsNone(
                find_emulator_pid("emulator-5554", proc_root="/nonexistent_proc")
            )
        with patch("lib.perf_telemetry.psutil", None), patch(
            "lib.perf_telemetry.SubprocessRunner.run", side_effect=OSError("no ps")
        ):
            self.assertIsNone(
                find_emulator_pid("emulator-5554", proc_root="/nonexistent_proc")
            )

    def test_workload_profiler_session_linux_perf_discards_stdout(self):
        import subprocess
        from lib.perf_telemetry import WorkloadProfilerSession

        session = WorkloadProfilerSession(pid=1234, profiles=["perf-stat"])
        with patch("lib.perf_telemetry.shutil.which", return_value="/usr/bin/perf"), patch(
            "lib.perf_telemetry.subprocess.Popen"
        ) as mock_popen:
            session._start_linux_perf()
        mock_popen.assert_called_once()
        self.assertEqual(mock_popen.call_args.kwargs["stdout"], subprocess.DEVNULL)

    def test_find_emulator_pid_psutil_miss_does_not_fall_through_to_ps(self):
        info = {"pid": 2001, "name": "qemu-system-x86_64", "cmdline": ["-port", "55540"]}
        fake_proc = types.SimpleNamespace(info=info)
        fake_psutil = types.SimpleNamespace(
            Error=RuntimeError, process_iter=lambda _: [fake_proc]
        )
        real_isdir = os.path.isdir

        def _scoped_isdir(path: str) -> bool:
            return False if path == "/proc" else real_isdir(path)

        with patch("lib.perf_telemetry.psutil", fake_psutil), patch(
            "lib.perf_telemetry.find_emulator_pid_in_procfs", return_value=None
        ), patch("lib.perf_telemetry.os.path.isdir", side_effect=_scoped_isdir), patch(
            "lib.perf_telemetry.SubprocessRunner"
        ) as mock_runner:
            self.assertIsNone(find_emulator_pid("emulator-5554", proc_root="/proc"))
        mock_runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()


