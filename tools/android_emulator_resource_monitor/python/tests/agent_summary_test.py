"""Unit tests for Python AgentSummary and AgentErrorReport JSON output."""

import concurrent.futures
import dataclasses
import io
import json
import math
import os
import signal
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import emulator_resource_monitor as erm
import test_support
from test_support import _guest_model


def _sample_env():
    return erm.HostEnvironmentInfo(
        host_os='Linux-6.12.0-x86_64',
        host_specs='Mock CPU (8 cores)',
        host_cores=8,
        host_virtualization=True,
        adb_version='Android Debug Bridge version 1.0.41',
    )


def _sample_host_tuple():
    return (
        '25.0%',
        {
            'emulator-5554': ('40.0%', '1024.0 MB (32 thr, 15 cs)')
        },
        '2.0%',
        '50.0% (8.0GB/16.0GB)',
        '0.0%',
        100,
        50,
        [],
        '10.0MB',
        {
            'emulator-5554': 101
        },
        '12.0%',
        '1024.0MB',
        {},
        'N/A',
        '1.0MB/s',
        1.0,
        0.5,
        'N/A',
        {
            'emulator-5554': 'Pixel_8'
        },
    )


def _rich_session_fixture():
    summary = {
        'start_time':
            1_700_000_000.0,
        'iterations':
            2,
        'host_cpu_max':
            96.25,
        'host_ram_max':
            91.0,
        'host_ram_total_gb':
            64.0,
        'host_timeout_ticks':
            1,
        'exit_reason':
            erm.ExitReason.DURATION_ELAPSED,
        'emulators': {
            'Pixel_8_emulator-5554': {
                'name': 'Pixel_8 | Pixel 8',
                'current_serial': 'emulator-5554',
                'current_pid': 4242,
            },
            'USB123': {
                'name': 'USB123 | Pixel 9 Pro',
                'current_serial': 'USB123',
                'current_pid': None,
            },
        },
        'device_metadata': {
            'Pixel_8_emulator-5554':
                erm.DeviceSummaryMeta(
                    serial='emulator-5554',
                    avd_name='Pixel_8',
                    avd_display_name='Pixel 8 API 35',
                    model='Pixel 8',
                    pid=4242,
                    boot_state_known=True,
                    boot_observed_booting=True,
                    boot_completed=False,
                    boot_duration_secs=None,
                ),
            'USB123':
                erm.DeviceSummaryMeta(
                    serial='USB123',
                    avd_name=None,
                    avd_display_name=None,
                    model='Pixel 9 Pro',
                    pid=None,
                    boot_state_known=False,
                    boot_observed_booting=False,
                    boot_completed=False,
                    boot_duration_secs=None,
                ),
        },
        'guest_timeout_ticks': {
            'Pixel_8_emulator-5554': 2,
        },
        'time_series': [{
            'time': 0.0,
            'host_cpu': 80.0,
            'host_ram': 85.0,
            'host_gpu': 20.0,
            'host_gpu_mem': 2048.0,
            'host_disk_read_mbs': 10.5,
            'host_disk_write_mbs': 5.25,
            'host_unmapped_qemu_cpu': 12.0,
            'host_unmapped_qemu_ram': 512.0,
            'qemu_cpu_Pixel_8_emulator-5554': 120.0,
            'qemu_ram_Pixel_8_emulator-5554': 3072.0,
            'qemu_cs_Pixel_8_emulator-5554': 500.0,
            'qemu_gpu_Pixel_8_emulator-5554': 0.0,
            'emu_cpu_adj_Pixel_8_emulator-5554': 92.0,
            'emu_ram_Pixel_8_emulator-5554': 91.5,
            'emu_swap_Pixel_8_emulator-5554': 10.0,
            'emu_disk_pct_Pixel_8_emulator-5554': 96.0,
            'emu_errs_Pixel_8_emulator-5554': 3.0,
            'emu_cpu_adj_USB123': 15.0,
            'emu_ram_USB123': 40.0,
        }],
        'extra_series': [{
            'host_ram_used_gb': 54.4,
            'host_gpu_mem_gb': 2.0,
            'host_swap_in_mbs': 1.25,
            'host_swap_out_mbs': 0.75,
            'qemu_threads_Pixel_8_emulator-5554': 64.0,
            'qemu_gpu_opt_Pixel_8_emulator-5554': float('nan'),
        }],
        'netsim_summary':
            erm.NetsimSummarySnapshot(
                daemons=(erm.DaemonSummaryRecord(
                    pid=999,
                    spawner='EXTERNAL',
                    version='1.0.31',
                    grpc_port=43929,
                    ready_s=0.25,
                    status=erm.DaemonStatus.ORPHANED,
                    exit_reason=None,
                ),),
                restart_count=1,
                stale_inis=('netsim_stale.ini',),
                emulators=(erm.EmulatorNetsimSummaryRecord(
                    key='Pixel_8_emulator-5554',
                    serial='emulator-5554',
                    device_label='Pixel_8',
                    ambiguous=False,
                    state='CONNECTED',
                    ready_s=0.2,
                    connect_s=0.5,
                    chips=(erm.ChipAttachSummary(kind='BT',
                                                 attach_s=0.15,
                                                 approximate=False),),
                    unknown_chip_count=0,
                    wifi_associated_s=None,
                    disconnect_count=0,
                    connected_time_s=12.0,
                ),),
                pcap=erm.PcapSummaryRecord(
                    enabled=True,
                    files=(erm.PcapFileSummary(path='b.pcap', bytes=200),
                           erm.PcapFileSummary(path='a.pcap', bytes=100)),
                    notes=(),
                ),
            ),
    }
    save_out = erm.SaveOutcome(txt_path='/tmp/summary.txt',
                                csv_path='/tmp/summary.csv',
                                errors=('disk full',))
    return summary, save_out


def _build_fixture_json(summary, save_out, device_filter='Pixel_8'):
    agent = erm.build_agent_summary(
        summary,
        end_time=1_700_000_012.0,
        interval_secs=2.0,
        device_filter=device_filter,
        env=_sample_env(),
        save_outcome=save_out,
    )
    return agent, json.loads(erm.serialize_agent_output(agent))


class TestAgentSummaryJsonContract(test_support.MonitorTestCase):

    def test_round_half_away_from_zero_and_neg_zero_normalization(self):
        self.assertEqual(erm._round_half_away_from_zero(1.15, 1), 1.2)
        self.assertEqual(erm._round_half_away_from_zero(-1.15, 1), -1.2)
        self.assertEqual(erm._round_half_away_from_zero(2.25, 1), 2.3)
        self.assertEqual(erm._round_half_away_from_zero(2.35, 1), 2.4)
        self.assertEqual(erm._round_half_away_from_zero(-2.25, 1), -2.3)
        self.assertEqual(erm._round_half_away_from_zero(9.95, 1), 10.0)
        self.assertEqual(erm._round_half_away_from_zero(0.5, 0), 1.0)
        z1 = erm._round_half_away_from_zero(-0.04, 1)
        self.assertEqual(z1, 0.0)
        self.assertFalse(math.copysign(1.0, z1) < 0.0)
        z2 = erm._round_half_away_from_zero(-0.0, 1)
        self.assertEqual(z2, 0.0)
        self.assertFalse(math.copysign(1.0, z2) < 0.0)
        self.assertIsNone(erm._round_half_away_from_zero(float('nan'), 1))
        self.assertIsNone(erm._round_half_away_from_zero(float('inf'), 1))
        self.assertIsNone(erm._round_half_away_from_zero(float('-inf'), 1))

    def test_round_half_away_from_zero_large_finite_and_high_decimals(self):
        self.assertEqual(erm._round_half_away_from_zero(1e30, 1), 1e30)
        self.assertEqual(erm._round_half_away_from_zero(-1e30, 1), -1e30)
        self.assertIsNone(erm._round_half_away_from_zero(1e308, 1))
        self.assertEqual(erm._round_half_away_from_zero(1e20, 12), 1e20)
        self.assertIsNone(erm._round_half_away_from_zero(1.0, 400))

    def test_metric_summary_chronological_latest_trailing_nan_and_peak_floor(
            self):
        series = [{'k': 2.3}, {'k': 2.4}, {'k': float('nan')}]
        m = erm._metric_summary_from_series(series, 'k')
        self.assertEqual(m.samples, 2)
        self.assertEqual(m.avg, 2.4)
        self.assertEqual(m.peak, 2.4)
        self.assertEqual(m.p95, 2.4)
        self.assertEqual(m.latest, 2.4)

        floored = erm._metric_summary_from_series(series, 'k', peak_floor=91.25)
        self.assertEqual(floored.peak, 91.3)
        self.assertIsNone(
            erm._metric_summary_from_series([{
                'k': float('nan')
            }], 'k'))

    def test_parse_host_ram_and_gpu_mem_gb(self):
        self.assertEqual(erm._parse_host_ram_gb('50.0% (8.0GB/16.0GB)'),
                         (8.0, 16.0))
        self.assertEqual(erm._parse_host_ram_gb('N/A'), (None, None))
        self.assertAlmostEqual(erm._parse_gpu_mem_gb('1024.0MB'), 1.0)
        self.assertAlmostEqual(erm._parse_gpu_mem_gb('2.5 GB'), 2.5)
        self.assertIsNone(erm._parse_gpu_mem_gb('N/A'))

    def test_guest_timeout_ticks_skips_when_no_guest_task_pending(self):
        # PID replacement on Tick 2 when host sampling already exhausted the
        # tick interval cancels the old guest task and skips respawning a new
        # one; that must not be counted as a guest shell timeout.
        args = erm.parse_cli_args([
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0', '-i', '1.0'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        qemu_sample = {'emulator-5554': ('20.0%', '1024.0 MB (10 thr, 5 cs)')}
        host_ticks = [
            (
                '10.0%', qemu_sample, '0.0%', '30.0%', '0.0%', 0, 0, [],
                '0.0MB', {'emulator-5554': 101}, '0.0%', '0.0%', {}, 'N/A',
                '0.0MB/s', 0.0, 0.0, 'N/A', {'emulator-5554': 'Pixel_8'},
            ),
            (
                '10.0%', qemu_sample, '0.0%', '30.0%', '0.0%', 0, 0, [],
                '0.0MB', {'emulator-5554': 202}, '0.0%', '0.0%', {}, 'N/A',
                '0.0MB/s', 0.0, 0.0, 'N/A', {'emulator-5554': 'Pixel_8'},
            ),
        ]
        clock = [100.0]
        tick_idx = [0]

        def fake_host():
            idx = min(tick_idx[0], len(host_ticks) - 1)
            if idx == 1:
                # Exhaust the 1.0s interval before device-cache respawn runs.
                clock[0] += 1.0
            return host_ticks[idx]

        def fake_sleep(_):
            tick_idx[0] += 1
            if tick_idx[0] >= 2:
                raise KeyboardInterrupt

        with patch('emulator_resource_monitor.get_host_stats',
                   side_effect=fake_host), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={'emulator-5554': 'device'}), \
                patch('emulator_resource_monitor.get_guest_stats',
                      return_value=erm._GuestStatsTuple(
                          ('Pixel 8', False, '10.0%', '10.0%',
                           '30.0% (1.0GB/4.0GB, 0 errs, '
                           '10% (1G used/9G avail) data)',
                           '0.0 MB'),
                          shell_failed=False)), \
                patch('time.monotonic', side_effect=lambda: clock[0]), \
                patch('time.sleep', side_effect=fake_sleep), \
                patch('sys.stdout', io.StringIO()):
            outcome = erm.run_session(args, cfg)

        self.assertEqual(outcome.summary_data['guest_timeout_ticks'], {})

    def test_clean_opt_str_strips_unknown_placeholders(self):
        for placeholder in ('', '   ', 'Unknown', 'unknown',
                            'Unknown (offline)', 'Unknown Device',
                            '  UNKNOWN(booting) '):
            self.assertIsNone(erm._clean_opt_str(placeholder), placeholder)
        self.assertEqual(erm._clean_opt_str('  Pixel 8  '), 'Pixel 8')

        summary = {
            'start_time': 1_700_000_000.0,
            'iterations': 1,
            'exit_reason': erm.ExitReason.ONCE_COMPLETED,
            'emulators': {
                'emulator-5554': {
                    'name': 'emulator-5554 | Unknown (offline)',
                    'current_serial': 'emulator-5554',
                },
                'emulator-5556': {
                    'name': 'emulator-5556 | Unknown Device',
                    'current_serial': 'emulator-5556',
                },
            },
            'device_metadata': {},
            'time_series': [],
            'extra_series': [],
        }
        agent = erm.build_agent_summary(
            summary,
            end_time=1_700_000_001.0,
            interval_secs=2.0,
            device_filter=None,
            env=_sample_env(),
            save_outcome=erm.SaveOutcome(),
        )
        self.assertEqual(len(agent.emulators), 2)
        self.assertIsNone(agent.emulators[0].model)
        self.assertIsNone(agent.emulators[1].model)

    def test_agent_summary_meta_and_host_metrics(self):
        summary, save_out = _rich_session_fixture()
        agent, v = _build_fixture_json(summary, save_out)
        self.assertTrue(dataclasses.is_dataclass(agent))
        self.assertEqual(v['schema_version'], 1)
        self.assertEqual(v['status'], 'ok')
        self.assertEqual(
            set(v.keys()), {
                'schema_version', 'status', 'meta', 'host', 'emulators',
                'netsim', 'warnings', 'artifacts'
            })
        self.assertEqual(v['meta']['implementation'], 'python')
        self.assertEqual(v['meta']['exit_reason'], 'duration_elapsed')
        self.assertEqual(v['meta']['device_filter'], 'Pixel_8')
        self.assertEqual(v['host']['cpu_pct']['peak'], 96.3)
        self.assertEqual(v['host']['ram_pct']['peak'], 91.0)
        self.assertEqual(v['host']['swap_in_mb_s']['avg'], 1.3)
        self.assertEqual(v['host']['swap_out_mb_s']['avg'], 0.8)
        self.assertIsNone(v['host']['page_faults_per_s'])

    def test_agent_summary_emulator_and_physical_device_schema(self):
        summary, save_out = _rich_session_fixture()
        _, v = _build_fixture_json(summary, save_out)

        emus = v['emulators']
        self.assertEqual([e['key'] for e in emus],
                         ['Pixel_8_emulator-5554', 'USB123'])
        self.assertEqual(emus[0]['boot_completed'], False)
        self.assertIsNone(emus[0]['host_qemu']['gpu_pct'])
        self.assertEqual(emus[0]['host_qemu']['threads']['avg'], 64.0)
        self.assertIn('swap_mb', emus[0]['guest'])
        self.assertNotIn('swap_pct', emus[0]['guest'])
        self.assertEqual(emus[0]['guest']['swap_mb']['avg'], 10.0)
        self.assertEqual(emus[0]['guest']['emu_errors_peak'], 3)
        self.assertEqual(emus[0]['netsim']['state'], 'CONNECTED')
        self.assertEqual(emus[0]['netsim']['chips'][0]['attach_s'], 0.2)

        self.assertIsNone(emus[1]['avd_name'])
        self.assertIsNone(emus[1]['pid'])
        self.assertIsNone(emus[1]['host_qemu'])
        self.assertIsNone(emus[1]['netsim'])
        self.assertIsNone(emus[1]['boot_completed'])

    def test_agent_summary_artifacts_sorted_with_write_errors(self):
        summary, save_out = _rich_session_fixture()
        _, v = _build_fixture_json(summary, save_out, device_filter=None)
        self.assertEqual(v['artifacts']['summary_txt'], '/tmp/summary.txt')
        self.assertEqual(v['artifacts']['csv'], '/tmp/summary.csv')
        self.assertEqual(v['artifacts']['pcap_files'], ['a.pcap', 'b.pcap'])
        self.assertEqual(v['artifacts']['write_errors'], ['disk full'])

    def test_netsim_serial_fallback_prevents_cross_avd_attribution(self):

        def _make_ns(key, serial, label):
            return erm.EmulatorNetsimSummaryRecord(
                key=key,
                serial=serial,
                device_label=label,
                ambiguous=False,
                state='CONNECTED',
                ready_s=0.1,
                connect_s=0.2,
                chips=(),
                unknown_chip_count=0,
                wifi_associated_s=None,
                disconnect_count=0,
                connected_time_s=5.0,
            )

        summary = {
            'start_time': 1_700_000_000.0,
            'iterations': 2,
            'exit_reason': erm.ExitReason.DURATION_ELAPSED,
            'emulators': {
                'AVD_A_emulator-5554': {
                    'name': 'AVD_A',
                    'current_serial': 'emulator-5554',
                },
                'AVD_B_emulator-5554': {
                    'name': 'AVD_B',
                    'current_serial': 'emulator-5554',
                },
            },
            'netsim_summary':
                erm.NetsimSummarySnapshot(
                    emulators=(_make_ns('AVD_B_emulator-5554', 'emulator-5554',
                                        'AVD_B'),)),
            'time_series': [],
            'extra_series': [],
        }
        agent = erm.build_agent_summary(summary,
                                        end_time=1_700_000_002.0,
                                        interval_secs=2.0,
                                        device_filter=None,
                                        env=_sample_env(),
                                        save_outcome=erm.SaveOutcome())
        by_key = {e.key: e for e in agent.emulators}
        self.assertIsNone(by_key['AVD_A_emulator-5554'].netsim)
        self.assertEqual(by_key['AVD_B_emulator-5554'].netsim.device_label,
                         'AVD_B')

        summary['netsim_summary'] = erm.NetsimSummarySnapshot(
            emulators=(_make_ns('emulator-5554', 'emulator-5554',
                                'emulator-5554'),))
        agent_ambig = erm.build_agent_summary(summary,
                                              end_time=1_700_000_002.0,
                                              interval_secs=2.0,
                                              device_filter=None,
                                              env=_sample_env(),
                                              save_outcome=erm.SaveOutcome())
        self.assertTrue(all(e.netsim is None for e in agent_ambig.emulators))

        sole = dict(summary)
        sole['emulators'] = {
            'Pixel_8_emulator-5554': {
                'name': 'Pixel_8',
                'current_serial': 'emulator-5554',
            }
        }
        agent_sole = erm.build_agent_summary(sole,
                                             end_time=1_700_000_002.0,
                                             interval_secs=2.0,
                                             device_filter=None,
                                             env=_sample_env(),
                                             save_outcome=erm.SaveOutcome())
        self.assertEqual(agent_sole.emulators[0].netsim.serial, 'emulator-5554')

    def test_all_error_codes_and_cp1252_stdout_fallback(self):
        for report, expected_code in [
            (erm.AgentErrorReport.from_validation_error(
                erm.CliValidationError(erm.AgentErrorCode.INVALID_ARGUMENT,
                                        'bad')), 'invalid_argument'),
            (erm.AgentErrorReport.from_validation_error(
                erm.CliValidationError(erm.AgentErrorCode.ADB_NOT_FOUND,
                                        'missing')), 'adb_not_found'),
            (erm.AgentErrorReport.from_validation_error(
                erm.CliValidationError(erm.AgentErrorCode.OUTPUT_WRITE_FAILED,
                                        'ro')), 'output_write_failed'),
            (erm.AgentErrorReport.from_validation_error(
                erm.CliValidationError(erm.AgentErrorCode.DEVICE_NOT_FOUND,
                                        'gone')), 'device_not_found'),
            (erm.AgentErrorReport.create(erm.AgentErrorCode.INTERNAL_ERROR,
                                         'crash'), 'internal_error'),
        ]:
            ev = json.loads(erm.serialize_agent_output(report))
            self.assertEqual(ev['schema_version'], 1)
            self.assertEqual(ev['status'], 'error')
            self.assertEqual(ev['error']['code'], expected_code)

        captured = []

        class FakeCp1252Stdout:

            def write(self, s):
                s.encode('cp1252')
                captured.append(s)
                return len(s)

            def flush(self):
                pass

        rep = erm.AgentErrorReport.create(erm.AgentErrorCode.INVALID_ARGUMENT,
                                          'bad path 🚀')
        with patch('sys.stdout', FakeCp1252Stdout()):
            self.assertTrue(erm._emit_json_stdout(rep))
        parsed = json.loads(''.join(captured))
        self.assertEqual(parsed['error']['message'], 'bad path 🚀')

    def test_serialize_agent_output_rejects_non_finite_floats(self):
        with self.assertRaisesRegex(ValueError, r'Out of range float values'):
            erm.serialize_agent_output({'bad': float('nan')})
        with self.assertRaisesRegex(ValueError, r'Out of range float values'):
            erm.serialize_agent_output({'bad': float('inf')})

    def test_emit_json_stdout_returns_false_and_emits_internal_error_on_failure(
            self):
        for bad_payload in ({'bad': float('nan')}, {'bad': object()}):
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with patch('sys.stdout', out_buf), patch('sys.stderr', err_buf):
                ok = erm._emit_json_stdout(bad_payload)
            self.assertFalse(ok)
            doc = json.loads(out_buf.getvalue())
            self.assertEqual(doc['schema_version'], 1)
            self.assertEqual(doc['status'], 'error')
            self.assertEqual(doc['error']['code'], 'internal_error')
            self.assertIn('JSON serialization failed:', doc['error']['message'])

    def test_schema_contract_v1_keys_enums_and_rounding_match_fixture(self):
        contract_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            'schema_contract_v1.json',
        )
        with open(contract_path, 'r', encoding='utf-8') as f:
            contract = json.load(f)
        self.assertEqual(contract['schema_version'],
                         erm.AGENT_SUMMARY_SCHEMA_VERSION)

        summary, save_out = _rich_session_fixture()
        _, v = _build_fixture_json(summary, save_out)
        self.assertEqual(sorted(v.keys()),
                         sorted(contract['summary_required_top_level_keys']))
        self.assertEqual(sorted(v['meta'].keys()),
                         sorted(contract['meta_keys']))
        self.assertEqual(sorted(v['host'].keys()),
                         sorted(contract['host_keys']))
        self.assertEqual(sorted(v['host']['cpu_pct'].keys()),
                         sorted(contract['metric_summary_keys']))
        emu0 = v['emulators'][0]
        self.assertEqual(sorted(emu0.keys()), sorted(contract['emulator_keys']))
        self.assertEqual(sorted(emu0['host_qemu'].keys()),
                         sorted(contract['emulator_host_qemu_keys']))
        self.assertEqual(sorted(emu0['guest'].keys()),
                         sorted(contract['emulator_guest_keys']))
        self.assertEqual(sorted(emu0['netsim'].keys()),
                         sorted(contract['emulator_netsim_keys']))
        self.assertEqual(sorted(emu0['netsim']['chips'][0].keys()),
                         sorted(contract['netsim_chip_keys']))
        self.assertEqual(sorted(v['netsim'].keys()),
                         sorted(contract['netsim_keys']))
        self.assertEqual(sorted(v['netsim']['daemons'][0].keys()),
                         sorted(contract['netsim_daemon_keys']))
        self.assertEqual(sorted(v['netsim']['pcap'].keys()),
                         sorted(contract['netsim_pcap_keys']))
        self.assertEqual(sorted(v['netsim']['pcap']['files'][0].keys()),
                         sorted(contract['netsim_pcap_file_keys']))
        self.assertEqual(sorted(v['artifacts'].keys()),
                         sorted(contract['artifacts_keys']))
        self.assertEqual(v['status'], contract['status_values']['ok'])
        self.assertEqual(v['meta']['tool'], contract['meta_tool'])
        self.assertIn(v['meta']['implementation'],
                      contract['meta_implementations'])
        self.assertEqual(erm.EXIT_CODE_OK,
                         contract['exit_codes']['normal_or_interrupted'])
        self.assertEqual(
            erm.EXIT_CODE_ERROR,
            contract['exit_codes']
            ['error_or_missing_device_or_write_error_or_internal_error'])
        with patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                erm.parse_cli_args(['--once', '--duration', '5'])
        self.assertEqual(
            cm.exception.code,
            contract['exit_codes']['cli_syntax_or_flag_conflict'])
        self.assertGreater(len(v['warnings']), 0)
        self.assertEqual(sorted(v['warnings'][0].keys()),
                         sorted(contract['warning_keys']))

        err_v = json.loads(
            erm.serialize_agent_output(
                erm.AgentErrorReport.create(erm.AgentErrorCode.INTERNAL_ERROR,
                                            'boom')))
        self.assertEqual(err_v['status'], contract['status_values']['error'])
        self.assertEqual(sorted(err_v.keys()),
                         sorted(contract['error_required_top_level_keys']))
        self.assertEqual(sorted(err_v['error'].keys()),
                         sorted(contract['error_object_keys']))

        self.assertEqual(sorted(r.value for r in erm.ExitReason),
                         sorted(contract['enums']['exit_reason']))
        self.assertEqual(sorted(s.value for s in erm.DaemonStatus),
                         sorted(contract['enums']['daemon_status']))
        self.assertEqual(sorted(c.value for c in erm.AgentErrorCode),
                         sorted(contract['enums']['error_code']))
        self.assertEqual(sorted(c.value for c in erm.AgentWarningCode),
                         sorted(contract['enums']['warning_code']))
        self.assertEqual(sorted(s.value for s in erm.AgentWarningSeverity),
                         sorted(contract['enums']['warning_severity']))

        thresholds = contract['warning_thresholds']
        self.assertEqual(erm._HOST_CPU_WARN_PCT,
                         thresholds['host_cpu_warn_pct'])
        self.assertEqual(erm._HOST_CPU_CRIT_PCT,
                         thresholds['host_cpu_crit_pct'])
        self.assertEqual(erm._HOST_RAM_WARN_PCT,
                         thresholds['host_ram_warn_pct'])
        self.assertEqual(erm._HOST_RAM_CRIT_PCT,
                         thresholds['host_ram_crit_pct'])
        self.assertEqual(erm._GUEST_CPU_WARN_PCT,
                         thresholds['guest_cpu_warn_pct'])
        self.assertEqual(erm._GUEST_RAM_WARN_PCT,
                         thresholds['guest_ram_warn_pct'])
        self.assertEqual(erm._GUEST_DISK_WARN_PCT,
                         thresholds['guest_disk_warn_pct'])
        self.assertEqual(erm._GUEST_DISK_CRIT_PCT,
                         thresholds['guest_disk_crit_pct'])

        self.assertEqual(contract['rounding_rules']['mode'],
                         'half_away_from_zero')
        self.assertTrue(contract['rounding_rules']['normalize_neg_zero'])
        self.assertFalse(contract['rounding_rules']['allow_nan_or_inf'])
        decimals = int(contract['rounding_rules']['decimals'])
        self.assertIsNone(
            erm._round_half_away_from_zero(float('nan'), decimals))
        self.assertIsNone(
            erm._round_half_away_from_zero(float('inf'), decimals))
        self.assertIsNone(
            erm._round_half_away_from_zero(float('-inf'), decimals))
        with self.assertRaises(ValueError):
            erm.serialize_agent_output({'bad': float('nan')})
        for ex in contract['rounding_rules']['examples']:
            inp = float(ex['input'])
            expected = float(ex['expected'])
            actual = erm._round_half_away_from_zero(inp, decimals)
            self.assertEqual(actual, expected, f'rounding mismatch for {inp}')
            if expected == 0.0:
                self.assertFalse(math.copysign(1.0, actual) < 0.0,
                                 f'expected +0.0 for {inp}')

    def test_single_tick_once_json_keeps_cwd_quiet(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            prev_cwd = os.getcwd()
            out_buf = io.StringIO()
            exit_codes = []
            os.chdir(tmpdir)
            try:
                with patch('sys.argv', [
                        'emulator_resource_monitor.py', '--once', '-f', 'json',
                        '--no-netsim-log', '--auto-save-interval', '0'
                ]), \
                        patch('emulator_resource_monitor._prime_host_baseline',
                              return_value=(100, 50, 1.0)) as mock_prime, \
                        patch('emulator_resource_monitor.get_host_stats',
                              return_value=_sample_host_tuple()), \
                        patch('emulator_resource_monitor.get_devices',
                              return_value={'emulator-5554': 'device'}), \
                        patch('emulator_resource_monitor.get_guest_stats',
                              return_value=(
                                  _guest_model('Pixel 8'), False, '20.0%',
                                  '10.0%',
                                  '40.0% (1.0GB/4.0GB, 0 errs, '
                                  '15% (1G used/6G avail) data)',
                                  '0.0 MB')), \
                        patch('emulator_resource_monitor.discover_adb_path',
                              return_value='/usr/bin/adb'), \
                        patch('sys.stdout', out_buf), \
                        patch('os._exit', side_effect=exit_codes.append):
                    erm.main()
            finally:
                os.chdir(prev_cwd)

            self.assertEqual(exit_codes, [0])
            self.assertTrue(mock_prime.called)
            self.assertEqual(os.listdir(tmpdir), [],
                             'JSON mode without -o must keep cwd untouched')
            doc = json.loads(out_buf.getvalue())
            self.assertEqual(doc['schema_version'], 1)
            self.assertEqual(doc['status'], 'ok')
            self.assertIsNone(doc['artifacts']['summary_txt'])
            self.assertEqual(doc['meta']['iterations'], 1)
            self.assertEqual(doc['meta']['exit_reason'], 'once_completed')
            self.assertEqual(doc['host']['ram_total_gb'], 16.0)
            self.assertEqual(doc['emulators'][0]['host_qemu']['threads']['avg'],
                             32.0)

    def test_json_explicit_out_dir_writes_artifacts_without_console_banner(
            self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = os.path.join(tmpdir, 'json_artifacts')
            art_buf = io.StringIO()
            art_codes = []
            with patch('sys.argv', [
                    'emulator_resource_monitor.py', '--once', '-f', 'json',
                    '-o', out_dir, '--csv', '--no-netsim-log',
                    '--auto-save-interval', '0'
            ]), \
                    patch('emulator_resource_monitor._prime_host_baseline',
                          return_value=(100, 50, 1.0)), \
                    patch('emulator_resource_monitor.get_host_stats',
                          return_value=_sample_host_tuple()), \
                    patch('emulator_resource_monitor.get_devices',
                          return_value={'emulator-5554': 'device'}), \
                    patch('emulator_resource_monitor.get_guest_stats',
                          return_value=(_guest_model('Pixel 8'), False,
                                        '20.0%', '10.0%',
                                        '40.0% (1.0GB/4.0GB, 0 errs, '
                                        '15% (1G used/6G avail) data)',
                                        '0.0 MB')), \
                    patch('emulator_resource_monitor.discover_adb_path',
                          return_value='/usr/bin/adb'), \
                    patch('sys.stdout', art_buf), \
                    patch('os._exit', side_effect=art_codes.append):
                erm.main()
            self.assertEqual(art_codes, [0])
            art_doc = json.loads(art_buf.getvalue())
            self.assertEqual(art_doc['status'], 'ok')
            self.assertTrue(os.path.isfile(art_doc['artifacts']['summary_txt']))
            self.assertTrue(os.path.isfile(art_doc['artifacts']['csv']))

    def test_json_validation_and_runtime_errors_emit_single_error_report(self):
        err_buf = io.StringIO()
        err_codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--duration=0', '-f', 'json'
        ]), \
                patch('sys.stdout', err_buf), \
                patch('os._exit', side_effect=err_codes.append):
            erm.main()
        self.assertEqual(err_codes, [1])
        err_doc = json.loads(err_buf.getvalue())
        self.assertEqual(err_doc['status'], 'error')
        self.assertEqual(err_doc['error']['code'], 'invalid_argument')

        crash_buf = io.StringIO()
        crash_codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--once', '-f', 'json',
                '--no-netsim-log', '--auto-save-interval', '0'
        ]), \
                patch('emulator_resource_monitor._prime_host_baseline',
                      side_effect=RuntimeError('boom')), \
                patch('sys.stdout', crash_buf), \
                patch('sys.stderr', io.StringIO()), \
                patch('os._exit', side_effect=crash_codes.append):
            erm.main()
        self.assertEqual(crash_codes, [1])
        crash_doc = json.loads(crash_buf.getvalue())
        self.assertEqual(crash_doc['status'], 'error')
        self.assertEqual(crash_doc['error']['code'], 'internal_error')
        self.assertIn('boom', crash_doc['error']['message'])

    def test_json_startup_interrupt_emits_zero_iter_summary(self):
        int_buf = io.StringIO()
        int_codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--once', '-f', 'json',
                '--no-netsim-log', '--auto-save-interval', '0'
        ]), \
                patch('emulator_resource_monitor.get_static_hardware_info',
                      side_effect=KeyboardInterrupt), \
                patch('emulator_resource_monitor.discover_adb_path',
                      return_value='/usr/bin/adb'), \
                patch('sys.stdout', int_buf), \
                patch('os._exit', side_effect=int_codes.append):
            erm.main()
        self.assertEqual(int_codes, [0])
        int_doc = json.loads(int_buf.getvalue())
        self.assertEqual(int_doc['status'], 'ok')
        self.assertEqual(int_doc['meta']['iterations'], 0)
        self.assertEqual(int_doc['meta']['exit_reason'], 'interrupted')

    def test_json_save_summary_exception_populates_write_errors(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            save_buf = io.StringIO()
            save_codes = []
            with patch('sys.argv', [
                    'emulator_resource_monitor.py', '--once', '-f', 'json',
                    '-o', tmpdir, '--no-netsim-log', '--auto-save-interval', '0'
            ]), \
                    patch('emulator_resource_monitor._prime_host_baseline',
                          return_value=(100, 50, 1.0)), \
                    patch('emulator_resource_monitor.get_host_stats',
                          return_value=_sample_host_tuple()), \
                    patch('emulator_resource_monitor.get_devices',
                          return_value={}), \
                    patch('emulator_resource_monitor.save_summary',
                          side_effect=RuntimeError('write exploded')), \
                    patch('sys.stdout', save_buf), \
                    patch('sys.stderr', io.StringIO()), \
                    patch('os._exit', side_effect=save_codes.append):
                erm.main()
            self.assertEqual(save_codes, [1])
            save_doc = json.loads(save_buf.getvalue())
            self.assertEqual(save_doc['status'], 'ok')
            self.assertTrue(
                any('write exploded' in e
                    for e in save_doc['artifacts']['write_errors']))

    def test_json_outer_main_exception_emits_internal_error_report(self):
        outer_buf = io.StringIO()
        outer_codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--once', '-f', 'json'
        ]), \
                patch('emulator_resource_monitor.validate_cli_args',
                      side_effect=RuntimeError('unexpected validation boom')), \
                patch('sys.stdout', outer_buf), \
                patch('sys.stderr', io.StringIO()), \
                patch('os._exit', side_effect=outer_codes.append):
            erm.main()
        self.assertEqual(outer_codes, [1])
        outer_doc = json.loads(outer_buf.getvalue())
        self.assertEqual(outer_doc['status'], 'error')
        self.assertEqual(outer_doc['error']['code'], 'internal_error')
        self.assertIn('RuntimeError: unexpected validation boom',
                      outer_doc['error']['message'])
        self.assertIn('Unexpected error while producing the JSON report:',
                      outer_doc['error']['message'])
        self.assertIn('Check stderr for the traceback.',
                      outer_doc['error']['message'])

    def test_json_outer_main_keyerror_includes_context_and_type(self):
        outer_buf = io.StringIO()
        outer_codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--once', '-f', 'json',
                '--no-netsim-log', '--auto-save-interval', '0',
        ]), \
                patch('emulator_resource_monitor.build_agent_summary',
                      side_effect=KeyError('x')), \
                patch('emulator_resource_monitor._prime_host_baseline',
                      return_value=(0, 0, 1.0)), \
                patch('emulator_resource_monitor.get_host_stats',
                      return_value=_sample_host_tuple()), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={}), \
                patch('emulator_resource_monitor._collect_host_environment',
                      return_value=_sample_env()), \
                patch('sys.stdout', outer_buf), \
                patch('sys.stderr', io.StringIO()), \
                patch('os._exit', side_effect=outer_codes.append):
            erm.main()
        self.assertEqual(outer_codes, [1])
        doc = json.loads(outer_buf.getvalue())
        self.assertEqual(doc['error']['code'], 'internal_error')
        self.assertEqual(
            doc['error']['message'],
            "Unexpected error while producing the JSON report: "
            "KeyError: 'x'. Check stderr for the traceback.",
        )

    def test_json_emission_masks_shutdown_signals_and_captures_end_time(self):
        orig_int = signal.getsignal(signal.SIGINT)
        orig_term = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGINT, orig_int)
        self.addCleanup(signal.signal, signal.SIGTERM, orig_term)
        sentinel = lambda *_args: None
        signal.signal(signal.SIGINT, sentinel)
        signal.signal(signal.SIGTERM, sentinel)
        seen_signals = []
        now = [1_700_000_000.0]

        def fake_env(*_args, **_kwargs):
            seen_signals.append((
                signal.getsignal(signal.SIGINT),
                signal.getsignal(signal.SIGTERM),
            ))
            # Advance clock inside env check; duration must exclude it.
            now[0] += 5.0
            return _sample_env()

        outcome = erm.SessionOutcome(
            summary_data={
                'start_time': 1_700_000_000.0,
                'iterations': 1,
                'exit_reason': erm.ExitReason.ONCE_COMPLETED,
                'emulators': {},
                'device_metadata': {},
                'time_series': [],
                'extra_series': [],
            },
            exit_code=0,
            exit_reason=erm.ExitReason.ONCE_COMPLETED,
            target_device_seen=True,
            save_outcome=erm.SaveOutcome(),
        )
        out_buf = io.StringIO()
        codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--once', '-f', 'json',
                '--no-netsim-log', '--auto-save-interval', '0',
        ]), \
                patch('emulator_resource_monitor.run_session',
                      return_value=outcome), \
                patch('emulator_resource_monitor.time.time',
                      side_effect=lambda: now[0]), \
                patch('emulator_resource_monitor._collect_host_environment',
                      side_effect=fake_env), \
                patch('sys.stdout', out_buf), \
                patch('os._exit', side_effect=codes.append):
            erm.main()

        self.assertEqual(codes, [0])
        self.assertEqual(seen_signals, [(signal.SIG_IGN, signal.SIG_IGN)])
        self.assertEqual(
            (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)),
            (sentinel, sentinel),
        )
        doc = json.loads(out_buf.getvalue())
        self.assertEqual(doc['meta']['duration_secs'], 0.0)

    def test_json_device_port_reuse_excludes_bystander_extra_series(self):
        host_ticks = [
            ('10.0%', {
                'emulator-5554': ('15.0%', '1024.0 MB (12 thr, 5 cs)')
            }, '0.0%', '30.0% (4.0GB/16.0GB)', '0.0%', 0, 0, [], '0.0MB', {
                'emulator-5554': 101
            }, '0.0%', '0.0MB', {
                'emulator-5554': '10.0%'
            }, 'N/A', '0.0MB/s', 0.0, 0.0, 'N/A', {
                'emulator-5554': 'Target_AVD'
            }),
            ('10.0%', {
                'emulator-5554': ('95.0%', '8192.0 MB (88 thr, 999 cs)')
            }, '0.0%', '30.0% (4.0GB/16.0GB)', '0.0%', 0, 0, [], '0.0MB', {
                'emulator-5554': 303
            }, '0.0%', '0.0MB', {
                'emulator-5554': '90.0%'
            }, 'N/A', '0.0MB/s', 0.0, 0.0, 'N/A', {
                'emulator-5554': 'Bystander_AVD'
            }),
        ]
        tick_idx = [0]

        def fake_host():
            return host_ticks[min(tick_idx[0], len(host_ticks) - 1)]

        def fake_sleep(_):
            tick_idx[0] += 1
            if tick_idx[0] >= len(host_ticks):
                raise KeyboardInterrupt

        out_buf = io.StringIO()
        codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--device', 'Target_AVD', '-f',
                'json', '--no-netsim-log', '--auto-save-interval', '0', '-i',
                '1.0'
        ]), \
                patch('emulator_resource_monitor._prime_host_baseline',
                      return_value=(0, 0, 1.0)), \
                patch('emulator_resource_monitor.get_host_stats',
                      side_effect=fake_host), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={'emulator-5554': 'device'}), \
                patch('emulator_resource_monitor.get_guest_stats',
                      return_value=(_guest_model('Pixel 8'), False, '10.0%',
                                    '10.0%',
                                    '30.0% (1.0GB/4.0GB, 0 errs, '
                                    '10% (1G used/9G avail) data)',
                                    '0.0 MB')), \
                patch('emulator_resource_monitor.discover_adb_path',
                      return_value='/usr/bin/adb'), \
                patch('time.sleep', side_effect=fake_sleep), \
                patch('sys.stdout', out_buf), \
                patch('os._exit', side_effect=codes.append):
            erm.main()

        self.assertEqual(codes, [0])
        doc = json.loads(out_buf.getvalue())
        self.assertEqual(len(doc['emulators']), 1)
        hq = doc['emulators'][0]['host_qemu']
        self.assertEqual(hq['cpu_pct']['peak'], 15.0)
        self.assertEqual(hq['ram_mb']['peak'], 1024.0)
        self.assertEqual(hq['threads']['peak'], 12.0)
        self.assertEqual(hq['gpu_pct']['peak'], 10.0)

    def test_json_blank_out_dir_keeps_cwd_quiet(self):
        for raw in ('', '   ', '\t'):
            args = erm.parse_cli_args(['--format', 'json', '--out-dir', raw])
            plan = erm.OutputWritePlan.from_args(args)
            self.assertEqual(plan.target_dir, '.')
            self.assertFalse(plan.save_txt)
            self.assertFalse(plan.writes_target_dir())

        explicit_args = erm.parse_cli_args(
            ['--format', 'json', '-o', '/tmp/reports'])
        explicit_plan = erm.OutputWritePlan.from_args(explicit_args)
        self.assertTrue(explicit_plan.save_txt)
        self.assertTrue(explicit_plan.writes_target_dir())

    def test_json_device_not_found_and_loop_crash_skip_orphan_summary_files(
            self):
        with tempfile.TemporaryDirectory() as tmpdir:
            out_buf = io.StringIO()
            codes = []
            with patch('sys.argv', [
                    'emulator_resource_monitor.py', '--once', '-f', 'json',
                    '--device', 'Missing_AVD', '-o', tmpdir, '--csv',
                    '--no-netsim-log', '--auto-save-interval', '0'
            ]), \
                    patch('emulator_resource_monitor._prime_host_baseline',
                          return_value=(0, 0, 1.0)), \
                    patch('emulator_resource_monitor.get_host_stats',
                          return_value=_sample_host_tuple()), \
                    patch('emulator_resource_monitor.get_devices',
                          return_value={}), \
                    patch('emulator_resource_monitor.discover_adb_path',
                          return_value='/usr/bin/adb'), \
                    patch('sys.stdout', out_buf), \
                    patch('sys.stderr', io.StringIO()), \
                    patch('os._exit', side_effect=codes.append):
                erm.main()
            self.assertEqual(codes, [1])
            doc = json.loads(out_buf.getvalue())
            self.assertEqual(doc['status'], 'error')
            self.assertEqual(doc['error']['code'], 'device_not_found')
            self.assertEqual(
                doc['error']['message'],
                "Device 'Missing_AVD' was not found in 'adb devices' "
                "or running host emulators before the run completed. "
                "Check 'adb devices' or verify the AVD name.",
            )
            self.assertEqual(os.listdir(tmpdir), [],
                             'device_not_found must not leave orphan files')

        with tempfile.TemporaryDirectory() as tmpdir:
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            codes = []
            with patch('sys.argv', [
                    'emulator_resource_monitor.py', '--once', '-f', 'json',
                    '-o', tmpdir, '--csv', '--no-netsim-log',
                    '--auto-save-interval', '0'
            ]), \
                    patch('emulator_resource_monitor._prime_host_baseline',
                          return_value=(0, 0, 1.0)), \
                    patch('emulator_resource_monitor.get_host_stats',
                          return_value=_sample_host_tuple()), \
                    patch('emulator_resource_monitor.get_devices',
                          return_value={}), \
                    patch.object(
                        erm._MonitorSession,
                        '_apply_trends_and_render',
                        side_effect=RuntimeError('mid-loop boom')), \
                    patch('emulator_resource_monitor.discover_adb_path',
                          return_value='/usr/bin/adb'), \
                    patch('sys.stdout', out_buf), \
                    patch('sys.stderr', err_buf), \
                    patch('os._exit', side_effect=codes.append):
                erm.main()
            self.assertEqual(codes, [1])
            doc = json.loads(out_buf.getvalue())
            self.assertEqual(doc['status'], 'error')
            self.assertEqual(doc['error']['code'], 'internal_error')
            self.assertIn(
                'Internal error in the monitoring loop: mid-loop boom',
                doc['error']['message'])
            self.assertIn('Skipping final summary save in JSON mode',
                          err_buf.getvalue())
            self.assertIn(tmpdir, err_buf.getvalue())
            self.assertEqual(os.listdir(tmpdir), [],
                             'JSON loop crash must not leave orphan files')

    def test_json_serialization_fallback_forces_exit_code_1(self):
        out_buf = io.StringIO()
        codes = []
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--once', '-f', 'json',
                '--no-netsim-log', '--auto-save-interval', '0'
        ]), \
                patch('emulator_resource_monitor._prime_host_baseline',
                      return_value=(0, 0, 1.0)), \
                patch('emulator_resource_monitor.get_host_stats',
                      return_value=_sample_host_tuple()), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={}), \
                patch('emulator_resource_monitor.build_agent_summary',
                      return_value={'corrupt': float('nan')}), \
                patch('emulator_resource_monitor.discover_adb_path',
                      return_value='/usr/bin/adb'), \
                patch('sys.stdout', out_buf), \
                patch('sys.stderr', io.StringIO()), \
                patch('os._exit', side_effect=codes.append):
            erm.main()
        self.assertEqual(codes, [1])
        doc = json.loads(out_buf.getvalue())
        self.assertEqual(doc['status'], 'error')
        self.assertEqual(doc['error']['code'], 'internal_error')
        self.assertIn('JSON serialization failed:', doc['error']['message'])

    def test_json_stdout_broken_pipe_exits_1_once_and_terminates_children(self):

        class _BrokenPipeStdout:

            def __init__(self):
                self.write_calls = 0

            def write(self, _s):
                self.write_calls += 1
                raise BrokenPipeError(32, 'Broken pipe')

            def flush(self):
                raise BrokenPipeError(32, 'Broken pipe')

        broken = _BrokenPipeStdout()
        codes = []
        err_buf = io.StringIO()
        with patch('sys.argv', [
                'emulator_resource_monitor.py', '--once', '-f', 'json',
                '--no-netsim-log', '--auto-save-interval', '0'
        ]), \
                patch('emulator_resource_monitor._prime_host_baseline',
                      return_value=(0, 0, 1.0)), \
                patch('emulator_resource_monitor.get_host_stats',
                      return_value=_sample_host_tuple()), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={}), \
                patch('emulator_resource_monitor.discover_adb_path',
                      return_value='/usr/bin/adb'), \
                patch(
                    'emulator_resource_monitor._terminate_active_child_procs'
                ) as mock_term, \
                patch('sys.stdout', broken), \
                patch('sys.stderr', err_buf), \
                patch('os._exit', side_effect=codes.append):
            erm.main()
        self.assertEqual(codes, [1])
        self.assertEqual(broken.write_calls, 1,
                         'must not retry stdout write after BrokenPipeError')
        self.assertTrue(mock_term.called,
                        'child process cleanup must still run on stdout error')
        self.assertIn('Failed to write JSON output:', err_buf.getvalue())

    def test_agent_summary_warnings_and_deterministic_sorting(self):
        summary, save_out = _rich_session_fixture()
        _, v = _build_fixture_json(summary, save_out)

        ordered = [(w['severity'], w['code'], w['scope'])
                   for w in v['warnings']]
        self.assertEqual(
            ordered,
            [
                ('critical', 'high_host_cpu', 'host'),
                ('critical', 'high_disk_usage', 'Pixel_8_emulator-5554'),
                ('warning', 'high_host_ram', 'host'),
                ('warning', 'high_guest_cpu', 'Pixel_8_emulator-5554'),
                ('warning', 'high_guest_ram', 'Pixel_8_emulator-5554'),
                ('warning', 'boot_incomplete', 'Pixel_8_emulator-5554'),
                ('warning', 'host_sample_timeout', 'host'),
                ('warning', 'guest_shell_timeout', 'Pixel_8_emulator-5554'),
                ('warning', 'netsim_daemon_orphaned', 'netsim'),
                ('warning', 'netsim_daemon_restarted', 'netsim'),
                ('info', 'netsim_stale_ini', 'netsim'),
                ('info', 'unmapped_qemu_processes', 'host'),
                ('info', 'logcat_errors_detected', 'Pixel_8_emulator-5554'),
            ],
        )
        by_code = {w['code']: w['message'] for w in v['warnings']}
        self.assertEqual(
            by_code['high_host_cpu'],
            'Host CPU peaked at 96.3% (critical threshold 95%)',
        )
        self.assertEqual(
            by_code['high_host_ram'],
            'Host RAM peaked at 91.0% (warning threshold 90%)',
        )
        self.assertIn(
            'timed out or failed on 2 tick(s)',
            by_code['guest_shell_timeout'],
        )

    def test_warning_threshold_boundaries_and_tie_break_sorting(self):

        def _cpu_warnings(peak: float):
            s = {
                'start_time': 1_700_000_000.0,
                'iterations': 1,
                'exit_reason': erm.ExitReason.ONCE_COMPLETED,
                'emulators': {},
                'device_metadata': {},
                'time_series': [{
                    'host_cpu': peak,
                }],
                'extra_series': [],
            }
            return erm.build_agent_summary(
                s,
                end_time=1_700_000_001.0,
                interval_secs=2.0,
                device_filter=None,
                env=_sample_env(),
                save_outcome=erm.SaveOutcome(),
            ).warnings

        self.assertEqual(_cpu_warnings(89.9), ())

        warn_90 = _cpu_warnings(90.0)
        self.assertEqual(len(warn_90), 1)
        self.assertEqual(warn_90[0].severity, erm.AgentWarningSeverity.WARNING)
        self.assertEqual(warn_90[0].code, erm.AgentWarningCode.HIGH_HOST_CPU)
        self.assertEqual(
            warn_90[0].message,
            'Host CPU peaked at 90.0% (warning threshold 90%)',
        )

        crit_95 = _cpu_warnings(95.0)
        self.assertEqual(len(crit_95), 1)
        self.assertEqual(crit_95[0].severity, erm.AgentWarningSeverity.CRITICAL)
        self.assertEqual(crit_95[0].code, erm.AgentWarningCode.HIGH_HOST_CPU)
        self.assertEqual(
            crit_95[0].message,
            'Host CPU peaked at 95.0% (critical threshold 95%)',
        )

        s = {
            'start_time': 1_700_000_000.0,
            'iterations': 1,
            'exit_reason': erm.ExitReason.ONCE_COMPLETED,
            'emulators': {
                'Zed_emulator-5556': {
                    'name': 'Zed',
                    'current_serial': 'emulator-5556',
                },
                'Alpha_emulator-5554': {
                    'name': 'Alpha',
                    'current_serial': 'emulator-5554',
                },
            },
            'device_metadata': {},
            'time_series': [{
                'emu_cpu_adj_Zed_emulator-5556': 90.0,
                'emu_cpu_adj_Alpha_emulator-5554': 91.0,
                'emu_ram_Zed_emulator-5556': 90.0,
            }],
            'extra_series': [],
        }
        agent = erm.build_agent_summary(
            s,
            end_time=1_700_000_001.0,
            interval_secs=2.0,
            device_filter=None,
            env=_sample_env(),
            save_outcome=erm.SaveOutcome(),
        )
        keys = [(w.severity, w.code, w.scope) for w in agent.warnings]
        self.assertEqual(
            keys,
            [
                (erm.AgentWarningSeverity.WARNING,
                 erm.AgentWarningCode.HIGH_GUEST_CPU, 'Alpha_emulator-5554'),
                (erm.AgentWarningSeverity.WARNING,
                 erm.AgentWarningCode.HIGH_GUEST_CPU, 'Zed_emulator-5556'),
                (erm.AgentWarningSeverity.WARNING,
                 erm.AgentWarningCode.HIGH_GUEST_RAM, 'Zed_emulator-5556'),
            ],
        )

    def test_boot_incomplete_latch_matrix(self):
        for label, known, obs, done, expect_warn in [
            ('active_boot', True, True, False, True),
            ('unknown_boot_state', False, True, False, False),
            ('never_observed_booting', True, False, False, False),
            ('already_booted', True, True, True, False),
        ]:
            summary = {
                'start_time': 1_700_000_000.0,
                'iterations': 1,
                'exit_reason': erm.ExitReason.ONCE_COMPLETED,
                'emulators': {
                    'Pixel_8_emulator-5554': {
                        'name': 'Pixel_8',
                        'current_serial': 'emulator-5554',
                        'current_pid': 101,
                    }
                },
                'device_metadata': {
                    'Pixel_8_emulator-5554':
                        erm.DeviceSummaryMeta(
                            serial='emulator-5554',
                            avd_name='Pixel_8',
                            boot_state_known=known,
                            boot_observed_booting=obs,
                            boot_completed=done,
                        ),
                },
                'time_series': [],
                'extra_series': [],
            }
            agent = erm.build_agent_summary(
                summary,
                end_time=1_700_000_001.0,
                interval_secs=2.0,
                device_filter=None,
                env=_sample_env(),
                save_outcome=erm.SaveOutcome(),
            )
            has_warn = any(w.code == erm.AgentWarningCode.BOOT_INCOMPLETE
                           for w in agent.warnings)
            self.assertEqual(has_warn, expect_warn, label)

    def test_non_ascii_utf8_keys_paths_and_dummy_avd_normalization(self):
        utf8_key = '测试_🚀_é_emulator-5554'
        self.assertEqual(
            erm._infer_serial_and_avd(utf8_key),
            ('emulator-5554', '测试_🚀_é'),
        )
        summary = {
            'start_time': 1_700_000_000.0,
            'iterations': 1,
            'exit_reason': erm.ExitReason.ONCE_COMPLETED,
            'emulators': {
                utf8_key: {
                    'name': f'{utf8_key} | Pixel 8',
                    'current_serial': 'emulator-5554',
                },
                'dummy_emulator-5556': {
                    'name': 'dummy_emulator-5556',
                    'current_serial': 'emulator-5556',
                },
                'DUMMY_emulator-5558': {
                    'name': 'DUMMY_emulator-5558',
                    'current_serial': 'emulator-5558',
                },
            },
            'device_metadata': {
                utf8_key: erm.DeviceSummaryMeta(
                    serial='emulator-5554',
                    avd_name='测试_🚀_é',
                    avd_display_name='测试 🚀 é',
                    pid=1234,
                ),
                'dummy_emulator-5556': erm.DeviceSummaryMeta(
                    serial='emulator-5556',
                    avd_name='dummy',
                    pid=5678,
                ),
            },
            'time_series': [{
                'qemu_cs_dummy_emulator-5556': 0.0,
                f'qemu_cs_{utf8_key}': 500.0,
            }],
            'extra_series': [{
                'qemu_cs_opt_dummy_emulator-5556': float('nan'),
                f'qemu_cs_opt_{utf8_key}': 500.0,
            }],
        }
        save_out = erm.SaveOutcome(
            txt_path='/tmp/测试_🚀_é/summary.txt',
            csv_path='/tmp/测试_🚀_é/metrics.csv',
        )
        agent = erm.build_agent_summary(
            summary,
            end_time=1_700_000_001.0,
            interval_secs=2.0,
            device_filter='测试 🚀 é',
            env=_sample_env(),
            save_outcome=save_out,
        )
        doc = json.loads(erm.serialize_agent_output(agent))
        self.assertEqual(doc['meta']['device_filter'], '测试 🚀 é')
        self.assertEqual(doc['artifacts']['summary_txt'],
                         '/tmp/测试_🚀_é/summary.txt')
        self.assertEqual(doc['artifacts']['csv'],
                         '/tmp/测试_🚀_é/metrics.csv')
        by_key = {e['key']: e for e in doc['emulators']}
        self.assertEqual(by_key[utf8_key]['avd_name'], '测试_🚀_é')
        self.assertEqual(by_key[utf8_key]['avd_display_name'], '测试 🚀 é')
        self.assertEqual(by_key[utf8_key]['serial'], 'emulator-5554')
        self.assertEqual(
            by_key[utf8_key]['host_qemu']['context_switches']['avg'], 500.0)
        self.assertIsNone(by_key['dummy_emulator-5556']['avd_name'])
        self.assertIsNone(
            by_key['dummy_emulator-5556']['host_qemu']['context_switches'])
        self.assertIsNone(by_key['DUMMY_emulator-5558']['avd_name'])

    def test_deduplicated_agent_emulators_bare_key_drop_and_keep(self):
        base = {
            'emulators': {
                'emulator-5554': {
                    'name': 'emulator-5554 | Pixel 8',
                    'current_serial': 'emulator-5554',
                },
                'Pixel_8_emulator-5554': {
                    'name': 'Pixel_8 | Pixel 8',
                    'current_serial': 'emulator-5554',
                },
            },
            'time_series': [{
                'qemu_cpu_Pixel_8_emulator-5554': 10.0,
            }],
            'extra_series': [],
        }
        self.assertEqual(
            erm._deduplicated_agent_emulators(base),
            ['Pixel_8_emulator-5554'],
        )
        # Keep the bare key when unmigrated telemetry still lives under it.
        with_unmigrated = dict(base)
        with_unmigrated['extra_series'] = [{
            'qemu_threads_emulator-5554': 12.0,
        }]
        self.assertEqual(
            erm._deduplicated_agent_emulators(with_unmigrated),
            ['Pixel_8_emulator-5554', 'emulator-5554'],
        )

    def test_metric_summary_p95_uses_div_ceil_index(self):
        s20 = erm._metric_summary_from_values(range(1, 21))
        self.assertIsNotNone(s20)
        self.assertEqual(s20.p95, 19.0)
        self.assertEqual(s20.peak, 20.0)
        self.assertEqual(s20.samples, 20)

        s21 = erm._metric_summary_from_values(range(1, 22))
        self.assertIsNotNone(s21)
        self.assertEqual(s21.p95, 20.0)
        self.assertEqual(s21.peak, 21.0)

        s100 = erm._metric_summary_from_values(range(1, 101))
        self.assertIsNotNone(s100)
        self.assertEqual(s100.p95, 95.0)
        self.assertEqual(s100.peak, 100.0)

    def test_guest_timeout_ticks_counts_pending_future(self):
        args = erm.parse_cli_args([
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0', '-i', '1.0',
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        host_sample = (
            '10.0%',
            {'emulator-5554': ('20.0%', '1024.0 MB (10 thr, 5 cs)')},
            '0.0%', '30.0%', '0.0%', 0, 0, [], '0.0MB',
            {'emulator-5554': 101}, '0.0%', '0.0%', {}, 'N/A', '0.0MB/s',
            0.0, 0.0, 'N/A', {'emulator-5554': 'Pixel_8'},
        )
        gate = threading.Event()
        self.addCleanup(gate.set)

        def slow_guest(*_args, **_kwargs):
            gate.wait(timeout=5.0)
            return erm._GuestStatsTuple(
                ('Pixel 8', False, '10.0%', '10.0%',
                 '30.0% (1.0GB/4.0GB, 0 errs)', '0.0 MB'),
                shell_failed=False,
            )

        real_wait = concurrent.futures.wait

        def short_wait(fs, timeout=None):
            return real_wait(fs, timeout=min(0.02, timeout or 0.02))

        def stop_after_tick(_):
            gate.set()
            raise KeyboardInterrupt

        with patch('emulator_resource_monitor.get_host_stats',
                   return_value=host_sample), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={'emulator-5554': 'device'}), \
                patch('emulator_resource_monitor.get_guest_stats',
                      side_effect=slow_guest), \
                patch('concurrent.futures.wait', side_effect=short_wait), \
                patch('time.sleep', side_effect=stop_after_tick), \
                patch('sys.stdout', io.StringIO()):
            outcome = erm.run_session(args, cfg)

        self.assertEqual(
            outcome.summary_data['guest_timeout_ticks'],
            {'Pixel_8_emulator-5554': 1},
        )

    def test_guest_timeout_ticks_counts_shell_failed_result(self):
        args = erm.parse_cli_args([
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0', '-i', '1.0',
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        host_sample = (
            '10.0%',
            {'emulator-5554': ('20.0%', '1024.0 MB (10 thr, 5 cs)')},
            '0.0%', '30.0%', '0.0%', 0, 0, [], '0.0MB',
            {'emulator-5554': 101}, '0.0%', '0.0%', {}, 'N/A', '0.0MB/s',
            0.0, 0.0, 'N/A', {'emulator-5554': 'Pixel_8'},
        )
        guest_err = erm._GuestStatsTuple(
            ('Pixel 8', False, 'N/A', 'N/A', 'N/A', 'N/A'),
            shell_failed=True,
        )
        with patch('emulator_resource_monitor.get_host_stats',
                   return_value=host_sample), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={'emulator-5554': 'device'}), \
                patch('emulator_resource_monitor.get_guest_stats',
                      return_value=guest_err), \
                patch('time.sleep', side_effect=KeyboardInterrupt), \
                patch('sys.stdout', io.StringIO()):
            outcome = erm.run_session(args, cfg)

        self.assertEqual(
            outcome.summary_data['guest_timeout_ticks'],
            {'Pixel_8_emulator-5554': 1},
        )

    def test_record_tick_populates_extra_series_and_agent_summary(self):
        args = erm.parse_cli_args([
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0', '-i', '1.0',
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        host_ticks = [
            (
                '12.5%',
                {
                    'emulator-5554': ('25.0%', '1024.0 MB (10 thr, 250 cs)'),
                    'emulator-5556': ('15.0%', '512.0 MB (0 thr, 0 cs)'),
                },
                '0.0%', '50.0% (8.0GB/16.0GB)', '0.0%', 0, 0, [], '0.0MB',
                {'emulator-5554': 101, 'emulator-5556': 102},
                '20.0%', '512.0 MB', {'emulator-5554': '30.0%'}, 'N/A',
                '0.0MB/s', 0.0, 0.0, 'N/A',
                {'emulator-5554': 'Pixel_8', 'emulator-5556': 'Pixel_9'},
            ),
            (
                '15.0%',
                {
                    'emulator-5554': ('35.0%', '1024.0 MB (12 thr, 350 cs)'),
                    'emulator-5556': ('15.0%', '512.0 MB (0 thr, 0 cs)'),
                },
                '0.0%', '50.0% (8.0GB/16.0GB)', '0.0%', 0, 0, [], '0.0MB',
                {'emulator-5554': 101, 'emulator-5556': 102},
                '20.0%', '1.5 GB', {'emulator-5554': '40.0%'}, 'N/A',
                '0.0MB/s', 0.0, 0.0, 'N/A',
                {'emulator-5554': 'Pixel_8', 'emulator-5556': 'Pixel_9'},
            ),
        ]
        # Tick 0 is skipped for series recording in text mode; tick 1 writes
        # the KB/s swap entry and tick 2 writes the pages/s page-fault entry.
        paging_seq = iter([
            ('Calculating...', 0.0, 0.0, 0, 0),
            ('2048.0/1024.0 KB/s', 2048.0, 1024.0, 10, 20),
            ('30.0/15.0 pages/s', 30.0, 15.0, 30, 40),
        ])
        sleeps = [0]

        def fake_host():
            return host_ticks[0 if sleeps[0] <= 1 else 1]

        def fake_sleep(_):
            sleeps[0] += 1
            if sleeps[0] >= 3:
                raise KeyboardInterrupt

        guest_ok = erm._GuestStatsTuple(
            ('Pixel 8', False, '10.0%', '10.0%',
             '30.0% (1.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
             '0.0 MB'),
            shell_failed=False,
        )
        with patch('emulator_resource_monitor.get_host_stats',
                   side_effect=fake_host), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={
                          'emulator-5554': 'device',
                          'emulator-5556': 'device',
                      }), \
                patch('emulator_resource_monitor.get_guest_stats',
                      return_value=guest_ok), \
                patch('emulator_resource_monitor.compute_paging_stats',
                      side_effect=lambda *a, **kw: next(paging_seq)), \
                patch('time.sleep', side_effect=fake_sleep), \
                patch('sys.stdout', io.StringIO()):
            outcome = erm.run_session(args, cfg)

        extra = list(outcome.summary_data['extra_series'])
        self.assertEqual(len(extra), 2)
        self.assertAlmostEqual(extra[0]['host_ram_used_gb'], 8.0)
        self.assertAlmostEqual(extra[0]['host_gpu_mem_gb'], 0.5)
        self.assertAlmostEqual(extra[0]['host_swap_in_mbs'], 2.0)
        self.assertAlmostEqual(extra[0]['host_swap_out_mbs'], 1.0)
        self.assertTrue(math.isnan(extra[0]['host_page_faults']))
        self.assertAlmostEqual(
            extra[0]['qemu_cs_opt_Pixel_8_emulator-5554'], 250.0)
        self.assertTrue(
            math.isnan(extra[0]['qemu_cs_opt_Pixel_9_emulator-5556']))

        self.assertAlmostEqual(extra[1]['host_gpu_mem_gb'], 1.5)
        self.assertTrue(math.isnan(extra[1]['host_swap_in_mbs']))
        self.assertTrue(math.isnan(extra[1]['host_swap_out_mbs']))
        self.assertAlmostEqual(extra[1]['host_page_faults'], 45.0)
        self.assertAlmostEqual(
            extra[1]['qemu_cs_opt_Pixel_8_emulator-5554'], 350.0)

        agent = erm.build_agent_summary(
            outcome.summary_data,
            end_time=outcome.summary_data['start_time'] + 2.0,
            interval_secs=1.0,
            device_filter=None,
            env=_sample_env(),
            save_outcome=erm.SaveOutcome(),
        )
        self.assertEqual(agent.host.ram_total_gb, 16.0)
        self.assertEqual(agent.host.ram_used_gb.avg, 8.0)
        self.assertEqual(agent.host.gpu_mem_gb.avg, 1.0)
        self.assertEqual(agent.host.swap_in_mb_s.avg, 2.0)
        self.assertEqual(agent.host.swap_out_mb_s.avg, 1.0)
        self.assertEqual(agent.host.page_faults_per_s.avg, 45.0)
        by_key = {e.key: e for e in agent.emulators}
        self.assertEqual(
            by_key['Pixel_8_emulator-5554'].host_qemu.context_switches.avg,
            300.0,
        )
        self.assertIsNone(
            by_key['Pixel_9_emulator-5556'].host_qemu.context_switches)


if __name__ == '__main__':
    unittest.main()
