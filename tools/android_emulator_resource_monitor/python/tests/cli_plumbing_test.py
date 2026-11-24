"""Tests for Python I/O hardening, CLI validation, and --device/--duration plumbing."""

import contextlib
import io
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import emulator_resource_monitor as erm
from emulator_resource_monitor import run_cmd as _REAL_RUN_CMD
import test_support
from test_support import _guest_model


def _host_tuple(qemu_pids=None, qemu_avds=None, qemu_stats=None):
    return ("10.0%", qemu_stats or
            {}, "2.0%", "30.0%", "0.0%", 0, 0, [], "10.0MB", qemu_pids or {},
            "0.0%", "0.0%", {}, "N/A", "0.0MB/s", 0.0, 0.0, "N/A", qemu_avds or
            {})


class TestPythonIoHardening(test_support.MockedCmdTestCase):

    def test_save_summary_outcome_paths_errors_and_quiet_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_data = {
                'start_time': 1000.0,
                'start_time_monotonic': 0.0,
                'iterations': 1,
                'hardware_specs': 'Mock Specs',
                'host_cpu_iterations': 1,
                'host_cpu_sum': 15.0,
                'host_cpu_max': 15.0,
                'host_ram_iterations': 1,
                'host_ram_sum': 40.0,
                'host_ram_max': 40.0,
                'netsim_cpu_iterations': 0,
                'netsim_cpu_sum': 0.0,
                'netsim_cpu_max': 0.0,
                'netsim_ram_iterations': 0,
                'netsim_ram_sum': 0.0,
                'netsim_ram_max': 0.0,
                'emulators': {},
                'time_series': [{
                    'time': 1.0,
                    'host_cpu': 15.0,
                    'host_ram': 40.0,
                }],
            }
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                outcome = erm.save_summary(summary_data,
                                           1005.0,
                                           save_csv=True,
                                           save_txt=True,
                                           out_dir=tmp,
                                           print_console=False,
                                           print_status_lines=False)
            self.assertEqual(buf.getvalue(), '')
            self.assertIsNotNone(outcome.txt_path)
            self.assertTrue(os.path.isfile(outcome.txt_path))
            self.assertIsNotNone(outcome.csv_path)
            self.assertTrue(os.path.isfile(outcome.csv_path))
            self.assertEqual(outcome.errors, ())

            blocker = os.path.join(tmp, 'blocker')
            with open(blocker, 'w', encoding='utf-8') as f:
                f.write('x')
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                bad = erm.save_summary(summary_data,
                                       1005.0,
                                       save_csv=True,
                                       save_txt=True,
                                       out_dir=blocker,
                                       print_console=False,
                                       print_status_lines=False)
            self.assertIsNone(bad.txt_path)
            self.assertIsNone(bad.csv_path)
            self.assertEqual(len(bad.errors), 2)
            self.assertIn(erm._SAVE_REMEDIATION_HINT, bad.errors[0])
            self.assertIn(erm._SAVE_REMEDIATION_HINT, bad.errors[1])
            stderr_text = err_buf.getvalue()
            for err_msg in bad.errors:
                self.assertIn(err_msg, stderr_text)

    @unittest.skipUnless(os.name == 'posix', 'uses POSIX pwd fallback')
    def test_expand_tilde_path_unset_home_delegates_to_expanduser(self):
        env = {k: v for k, v in os.environ.items() if k != 'HOME'}
        with patch.dict(os.environ, env, clear=True):
            expanded = erm._expand_tilde_path('~/runs')
        expected = os.path.join(os.path.expanduser('~'), 'runs')
        self.assertEqual(expanded, expected)
        self.assertFalse(expanded.startswith('~'))

    def test_run_cmd_timeout_marks_cmd_output_timed_out(self):

        class _TimeoutPopen:

            def __init__(self, *_a, **_kw):
                self.killed = False

            def poll(self):
                return 0 if self.killed else None

            def communicate(self, timeout=None):
                if not self.killed:
                    raise subprocess.TimeoutExpired(cmd=['adb'],
                                                    timeout=timeout,
                                                    output='partial stdout')
                return ('', '')

            def kill(self):
                self.killed = True

            def wait(self, timeout=None):
                return -9

        self.addCleanup(erm._reset_child_proc_shutdown)
        erm._reset_child_proc_shutdown()
        with patch.object(erm.subprocess, 'Popen', _TimeoutPopen):
            out = _REAL_RUN_CMD(['echo', 'hi'], timeout=1)
        self.assertIsInstance(out, str)
        self.assertEqual(out, 'partial stdout')
        self.assertTrue(getattr(out, 'timed_out', False))

    def test_terminate_active_child_procs_kills_live_worker_subprocess(self):
        # Always reset process-global shutdown state even on assertion failure.
        self.addCleanup(erm._reset_child_proc_shutdown)
        self.addCleanup(erm._terminate_active_child_procs, block_workers=False)
        erm._reset_child_proc_shutdown()

        started = threading.Event()
        killed = threading.Event()
        spawned_cmds = []

        class _FakePopen:

            def __init__(self, cmd, *_a, **_kw):
                spawned_cmds.append(list(cmd))
                self.killed = False

            def poll(self):
                return -9 if self.killed else None

            def communicate(self, timeout=None):
                started.set()
                killed.wait(timeout=3.0)
                return ('', '')

            def kill(self):
                self.killed = True
                killed.set()

            def wait(self, timeout=None):
                return -9

        worker_out = []

        def run_slow():
            worker_out.append(_REAL_RUN_CMD(['fake-adb', 'devices'],
                                            timeout=10))

        with patch.object(erm.subprocess, 'Popen', _FakePopen):
            t = threading.Thread(target=run_slow)
            t.start()
            self.assertTrue(started.wait(timeout=3.0),
                            'worker Popen never entered communicate()')
            with erm._ACTIVE_CHILD_PROCS_LOCK:
                self.assertEqual(len(erm._ACTIVE_CHILD_PROCS), 1)
            erm._terminate_active_child_procs(block_workers=True)
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive(),
                             'worker subprocess was not terminated')
            self.assertTrue(killed.is_set())

            # Subsequent worker run_cmd calls while shut down return immediately without spawning.
            late = []
            t2 = threading.Thread(
                target=lambda: late.append(_REAL_RUN_CMD(['fake-adb'],
                                                         timeout=5)))
            t2.start()
            t2.join(timeout=2.0)
            self.assertEqual(late, [''])
            self.assertEqual(len(spawned_cmds), 1)


class TestCliPlumbingAndValidation(test_support.MonitorTestCase):

    def test_parse_cli_args_defaults_and_once_duration_conflict(self):
        args = erm.parse_cli_args([])
        self.assertFalse(args.once)
        self.assertIsNone(args.duration)
        self.assertIsNone(args.out_dir)
        self.assertIsNone(args.adb_path)
        self.assertIsNone(args.device)
        self.assertEqual(args.interval, 2.0)

        parsed = erm.parse_cli_args([
            '--duration', '12.5', '--adb-path', '/opt/adb', '--device',
            'Pixel_8', '-o', '~/logs', '--csv'
        ])
        self.assertEqual(parsed.duration, 12.5)
        self.assertEqual(parsed.adb_path, '/opt/adb')
        self.assertEqual(parsed.device, 'Pixel_8')
        self.assertEqual(parsed.out_dir, '~/logs')
        self.assertTrue(parsed.csv)

        # --once and --duration are mutually exclusive -> exit code 2.
        with patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                erm.parse_cli_args(['--once', '--duration', '5'])
        self.assertEqual(cm.exception.code, 2)

    def test_expand_tilde_and_resolve_output_dir(self):
        self.assertEqual(erm._expand_tilde_path('~', home='/home/dev'),
                         '/home/dev')
        self.assertEqual(erm._expand_tilde_path('~/logs', home='/home/dev'),
                         '/home/dev/logs')
        self.assertEqual(
            erm._expand_tilde_path(r'~\logs', home=r'C:\Users\dev'),
            r'C:\Users\dev\logs')
        self.assertEqual(erm._expand_tilde_path('~//logs', home='/home/dev'),
                         '/home/dev/logs')
        self.assertEqual(erm._expand_tilde_path('~//', home='/home/dev'),
                         '/home/dev')
        self.assertEqual(erm._expand_tilde_path('~/logs', home=''), '~/logs')
        if os.name == 'posix':
            with patch.dict(os.environ, {'HOME': '/home/dev'}, clear=False):
                self.assertEqual(erm._expand_tilde_path('~/logs'),
                                 '/home/dev/logs')
        self.assertEqual(erm._resolve_output_dir(None, home='/home/dev'), '.')
        self.assertEqual(erm._resolve_output_dir('', home='/home/dev'), '.')
        self.assertEqual(erm._resolve_output_dir('   ', home='/home/dev'), '.')
        self.assertEqual(erm._resolve_output_dir('~/out', home='/home/dev'),
                         '/home/dev/out')

    @unittest.skipUnless(os.name == 'posix', 'uses POSIX path separators')
    def test_resolve_adb_path_unix(self):
        self.assertEqual(
            erm._resolve_adb_path_for_os('/sdk/adb', '/work', is_windows=False),
            '/sdk/adb')
        self.assertEqual(
            erm._resolve_adb_path_for_os('~/sdk/adb',
                                         '/work',
                                         home='/home/dev',
                                         is_windows=False),
            '/home/dev/sdk/adb')
        self.assertEqual(
            erm._resolve_adb_path_for_os('tools/adb', '/work',
                                         is_windows=False), '/work/tools/adb')

    def test_resolve_adb_path_simulated_windows_and_empty(self):
        win_abs = (r'C:\Users\dev user\AppData\Local\Android\Sdk'
                   r'\platform-tools\adb.exe')
        res_win = erm._resolve_adb_path_for_os(win_abs,
                                               r'C:\work',
                                               is_windows=True)
        self.assertEqual(res_win, win_abs)
        self.assertFalse(res_win.startswith(r'\\?\\'))

        res_rel = erm._resolve_adb_path_for_os(r'.\bin\adb.exe',
                                               r'C:\work',
                                               is_windows=True)
        self.assertEqual(res_rel, r'C:\work\bin\adb.exe')

        res_tilde = erm._resolve_adb_path_for_os(r'~\Sdk\adb.exe',
                                                 r'C:\work',
                                                 home=r'C:\Users\dev',
                                                 is_windows=True)
        self.assertEqual(res_tilde, r'C:\Users\dev\Sdk\adb.exe')

        # Drive-relative Windows paths pass through without prepending cwd\.
        self.assertEqual(
            erm._resolve_adb_path_for_os(r'C:platform-tools\adb.exe',
                                         r'C:\work',
                                         is_windows=True),
            r'C:platform-tools\adb.exe')
        self.assertEqual(
            erm._resolve_adb_path_for_os(r'D:adb.exe',
                                         r'C:\work',
                                         is_windows=True), r'D:adb.exe')

        with self.assertRaises(erm.CliValidationError) as cm:
            erm._resolve_adb_path_for_os('   ', '/work', is_windows=False)
        self.assertIs(cm.exception.code, erm.AgentErrorCode.INVALID_ARGUMENT)
        self.assertEqual(cm.exception.code, 'invalid_argument')
        self.assertIn('/path/to/adb', cm.exception.message)

    @unittest.skipUnless(os.name == 'posix', 'uses POSIX symlink and exec bits')
    def test_validate_adb_binary_checks_type_and_exec_bits(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            exec_adb = os.path.join(tmpdir, 'adb')
            with open(exec_adb, 'w', encoding='utf-8') as f:
                f.write('#!/bin/sh\necho ok\n')
            os.chmod(exec_adb, 0o755)

            non_exec = os.path.join(tmpdir, 'adb_noexec')
            with open(non_exec, 'w', encoding='utf-8') as f:
                f.write('#!/bin/sh\n')
            os.chmod(non_exec, 0o644)

            sym_adb = os.path.join(tmpdir, 'adb_link')
            os.symlink(exec_adb, sym_adb)

            self.assertEqual(erm._validate_adb_binary(exec_adb, False),
                             exec_adb)
            self.assertEqual(erm._validate_adb_binary(sym_adb, False), sym_adb)
            # Simulated Windows accepts regular file without POSIX +x bit.
            self.assertEqual(erm._validate_adb_binary(non_exec, True), non_exec)
            with self.assertRaises(erm.CliValidationError) as cm:
                erm._validate_adb_binary(non_exec, False)
            self.assertIs(cm.exception.code, erm.AgentErrorCode.ADB_NOT_FOUND)
            self.assertIn(erm._ADB_PATH_REMEDIATION_HINT, cm.exception.message)
            with self.assertRaises(erm.CliValidationError) as cm:
                erm._validate_adb_binary(tmpdir, False)
            self.assertIs(cm.exception.code, erm.AgentErrorCode.ADB_NOT_FOUND)
            self.assertIn(erm._ADB_PATH_REMEDIATION_HINT, cm.exception.message)

    def test_validation_error_messages_include_remediation_hints(self):
        with self.assertRaises(erm.CliValidationError) as dev_cm:
            erm.DeviceTarget.parse('   ')
        self.assertIn('emulator-5554', dev_cm.exception.message)
        self.assertIn('Pixel_8', dev_cm.exception.message)

        t1 = erm.DeviceTarget.parse('Pixel_8')
        self.assertEqual(hash(t1), hash(erm.DeviceTarget('Pixel_8')))
        self.assertIn(t1, {erm.DeviceTarget('Pixel_8')})

        with tempfile.TemporaryDirectory() as tmpdir:
            missing = os.path.join(tmpdir, 'missing_adb')
            with self.assertRaises(erm.CliValidationError) as adb_cm:
                erm._validate_adb_binary(missing, is_windows=True)
            self.assertIn(erm._ADB_PATH_REMEDIATION_HINT,
                          adb_cm.exception.message)
            with self.assertRaises(erm.CliValidationError) as dir_cm:
                erm._validate_adb_binary(tmpdir, is_windows=True)
            self.assertIn(erm._ADB_PATH_REMEDIATION_HINT,
                          dir_cm.exception.message)

            reg_file = os.path.join(tmpdir, 'not_a_dir')
            with open(reg_file, 'w', encoding='utf-8') as f:
                f.write('x')
            with self.assertRaises(erm.CliValidationError) as out_cm:
                erm._probe_output_dir_writable(reg_file)
            self.assertIn(erm._OUTPUT_DIR_REMEDIATION_HINT,
                          out_cm.exception.message)
            with patch('os.makedirs', side_effect=PermissionError('denied')):
                with self.assertRaises(erm.CliValidationError) as mk_cm:
                    erm._probe_output_dir_writable(
                        os.path.join(tmpdir, 'nested'))
            self.assertIn(erm._OUTPUT_DIR_REMEDIATION_HINT,
                          mk_cm.exception.message)
            with patch('os.open', side_effect=PermissionError('denied')):
                with self.assertRaises(erm.CliValidationError) as wr_cm:
                    erm._probe_output_dir_writable(tmpdir)
            self.assertIn(erm._OUTPUT_DIR_REMEDIATION_HINT,
                          wr_cm.exception.message)

    def test_validate_cli_args_output_write_plan_and_pcap_modes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            blocker = os.path.join(tmpdir, 'not_a_dir')
            with open(blocker, 'w', encoding='utf-8') as f:
                f.write('x')
            wants_txt = erm.parse_cli_args(['-o', blocker])
            with self.assertRaises(erm.CliValidationError) as cm:
                erm.validate_cli_args(wants_txt, cwd=tmpdir)
            self.assertIs(cm.exception.code,
                          erm.AgentErrorCode.OUTPUT_WRITE_FAILED)

            no_files = erm.parse_cli_args(['-o', blocker, '--no-summary'])
            cfg_nf = erm.validate_cli_args(no_files, cwd=tmpdir)
            self.assertFalse(cfg_nf.output_plan.writes_target_dir())
            self.assertEqual(cfg_nf.output_plan.pcap_mode,
                             erm.PcapOutputMode.DISABLED)
            self.assertIsNone(cfg_nf.output_plan.custom_pcap_dir())
            self.assertIsNone(cfg_nf.output_plan.netsim_pcap_arg())

            bare_pcap = erm.parse_cli_args(['--no-summary', '--netsim-pcap'])
            bare_plan = erm.OutputWritePlan.from_args(bare_pcap)
            self.assertEqual(bare_plan.pcap_mode,
                             erm.PcapOutputMode.IN_TARGET_DIR)
            self.assertTrue(bare_plan.writes_target_dir())
            self.assertIsNone(bare_plan.custom_pcap_dir())
            self.assertEqual(bare_plan.netsim_pcap_arg(), '')

            fake_home = os.path.join(tmpdir, 'fake_home')
            custom_pcap = erm.parse_cli_args([
                '-o', blocker, '--no-summary', '--netsim-pcap', '~/pcaps'
            ])
            cfg_pcap = erm.validate_cli_args(custom_pcap,
                                             cwd=tmpdir,
                                             home=fake_home)
            self.assertFalse(cfg_pcap.output_plan.writes_target_dir())
            self.assertEqual(cfg_pcap.output_plan.pcap_mode,
                             erm.PcapOutputMode.CUSTOM_DIR)
            self.assertEqual(cfg_pcap.output_plan.custom_pcap_dir(),
                             os.path.join(fake_home, 'pcaps'))
            self.assertEqual(cfg_pcap.output_plan.netsim_pcap_arg(),
                             os.path.join(fake_home, 'pcaps'))

    def test_sudo_separator_prevents_flag_and_env_injection(self):
        seen = []

        class _FakePopen:

            def __init__(self, cmd, *_a, **_kw):
                seen.append(list(cmd))

            def communicate(self, timeout=None):
                return ('ok', None)

        for tricky in ('-e', 'FOO=bar', '/custom/bin/adb'):
            seen.clear()
            with patch.object(erm, 'run_cmd', _REAL_RUN_CMD), \
                    patch('subprocess.Popen', _FakePopen), \
                    patch('os.geteuid', return_value=0, create=True), \
                    patch.object(erm, 'sudo_user', 'alice'):
                erm.run_cmd(['adb', 'devices'], adb_path=tricky)
            self.assertEqual(
                seen, [['sudo', '-n', '-u', 'alice', '--', tricky, 'devices']])

    def test_signal_guard_restores_handlers_including_simulated_sigbreak(self):
        fake_sigbreak = 21
        installed = []
        orig_map = {
            signal.SIGINT: 'ORIG_INT',
            signal.SIGTERM: 'ORIG_TERM',
            fake_sigbreak: 'ORIG_BREAK',
        }

        def fake_getsignal(sig):
            return orig_map.get(sig)

        def fake_signal(sig, handler):
            installed.append((sig, handler))
            return orig_map.get(sig)

        with patch.object(signal, 'SIGBREAK', fake_sigbreak, create=True), \
                patch('signal.getsignal', side_effect=fake_getsignal), \
                patch('signal.signal', side_effect=fake_signal):
            with erm._signal_guard():
                pass

        self.assertIn((fake_sigbreak, erm.handle_sigterm), installed)
        self.assertIn((fake_sigbreak, 'ORIG_BREAK'), installed)
        self.assertIn((signal.SIGINT, 'ORIG_INT'), installed)
        self.assertIn((signal.SIGTERM, 'ORIG_TERM'), installed)

    def test_validate_cli_args_falls_back_when_cwd_raises_oserror(self):
        args = erm.parse_cli_args(['--no-summary'])
        with patch('os.getcwd', side_effect=FileNotFoundError('deleted cwd')):
            cfg = erm.validate_cli_args(args)
        self.assertIsNone(cfg.adb_path)
        self.assertFalse(cfg.output_plan.writes_target_dir())

    def test_startup_interrupt_propagates_before_runtime_ready(self):
        args = erm.parse_cli_args([
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        with patch('emulator_resource_monitor.get_static_hardware_info',
                   side_effect=KeyboardInterrupt), \
                patch('emulator_resource_monitor.save_summary') as mock_save, \
                patch('sys.stdout', io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                erm.run_session(args, cfg)
        self.assertFalse(mock_save.called)

    def test_save_summary_exception_recorded_in_outcome(self):
        args = erm.parse_cli_args([
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        with patch('emulator_resource_monitor.get_host_stats',
                   return_value=_host_tuple()), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={}), \
                patch('time.sleep', side_effect=KeyboardInterrupt), \
                patch('emulator_resource_monitor.save_summary',
                      side_effect=RuntimeError('disk io failure')), \
                patch('sys.stdout', io.StringIO()), \
                patch('sys.stderr', io.StringIO()):
            out_err = erm.run_session(args, cfg)
        self.assertEqual(out_err.exit_code, 1)
        self.assertEqual(len(out_err.save_outcome.errors), 1)
        self.assertIn('disk io failure', out_err.save_outcome.errors[0])

    def test_collect_tick_samples_warns_to_stderr_when_not_in_alt_screen(self):
        args = erm.parse_cli_args([
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0', '--interval', '99'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        session = erm._MonitorSession(args, cfg)
        self.assertEqual(args.interval, 99.0,
                         'caller argparse.Namespace must not be mutated')
        self.assertEqual(session.interval, 10.0)
        session._init_runtime()
        self.addCleanup(session.executor.shutdown, wait=False)
        session.last_devices = {'emulator-5554': 'device'}
        err_buf = io.StringIO()
        with patch('emulator_resource_monitor.get_host_stats',
                   return_value=_host_tuple()), \
                patch('emulator_resource_monitor.get_devices',
                      side_effect=OSError('adb transport reset')), \
                patch('emulator_resource_monitor.get_guest_stats',
                      return_value=('Model', False, '10%', '10%', '20%', '0 MB')), \
                patch('sys.stderr', err_buf):
            tick = session._collect_tick_samples(0.0, False)
        self.assertEqual(tick.devices, {'emulator-5554': 'device'})
        self.assertIn('Device poll failed: adb transport reset',
                      err_buf.getvalue())

    def test_maybe_autosave_catches_io_errors_and_surfaces_programming_bugs(self):
        args = erm.parse_cli_args(
            ['--headless', '--no-netsim-log', '--auto-save-interval', '1'])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        session = erm._MonitorSession(args, cfg)
        session._init_runtime()
        self.addCleanup(session.executor.shutdown, wait=False)
        session.last_auto_save = 0.0

        # OSError during autosave is caught and reported to stderr when not in TUI.
        err_buf = io.StringIO()
        with patch('emulator_resource_monitor.save_summary',
                   side_effect=OSError('disk full')), \
                patch('sys.stderr', err_buf):
            session._maybe_autosave()
        self.assertIn('Autosave failed: disk full', err_buf.getvalue())

        # SaveOutcome.errors are also surfaced to stderr in non-TUI mode.
        session.last_auto_save = 0.0
        err_buf2 = io.StringIO()
        with patch('emulator_resource_monitor.save_summary',
                   return_value=erm.SaveOutcome(errors=('write denied',))), \
                patch('sys.stderr', err_buf2):
            session._maybe_autosave()
        self.assertIn('Autosave error: write denied', err_buf2.getvalue())

        # Programming errors (e.g. TypeError from kwarg drift) are NOT swallowed.
        session.last_auto_save = 0.0
        with patch('emulator_resource_monitor.save_summary',
                   side_effect=TypeError('unexpected keyword argument')):
            with self.assertRaises(TypeError):
                session._maybe_autosave()

    def test_validate_duration_and_device_target(self):
        self.assertEqual(erm._validate_duration(0.05), 0.05)
        for bad in (0.0, -1.0, float('nan'), float('inf'),
                    erm._MAX_DURATION_SECS + 1.0):
            with self.assertRaises(erm.CliValidationError) as cm:
                erm._validate_duration(bad)
            self.assertIs(cm.exception.code, erm.AgentErrorCode.INVALID_ARGUMENT)

        t = erm.DeviceTarget.parse('  Pixel 8 API 35  ')
        self.assertEqual(t.raw, 'Pixel 8 API 35')
        self.assertTrue(
            t.matches_identity('emulator-5554', 'Pixel_8_API_35',
                               'Pixel 8 API 35'))
        self.assertFalse(
            t.matches_identity('emulator-5556', 'Pixel_9', 'Pixel 9'))
        with self.assertRaises(erm.CliValidationError) as cm:
            erm.DeviceTarget.parse('   ')
        self.assertIs(cm.exception.code, erm.AgentErrorCode.INVALID_ARGUMENT)

    def test_validate_cli_args_preflight_order_and_missing_adb_rules(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Pure arg validation fails BEFORE creating --out-dir.
            never_dir = os.path.join(tmpdir, 'must_not_exist')
            bad_args = erm.parse_cli_args(['--duration=-3', '-o', never_dir])
            with self.assertRaises(erm.CliValidationError) as cm:
                erm.validate_cli_args(bad_args,
                                      cwd=tmpdir,
                                      discover_adb=lambda: None)
            self.assertIs(cm.exception.code, erm.AgentErrorCode.INVALID_ARGUMENT)
            self.assertFalse(os.path.exists(never_dir))

            # Missing adb fails when --device is set, succeeds for host-only run.
            host_only = erm.parse_cli_args(['-o', os.path.join(tmpdir, 'ok')])
            cfg = erm.validate_cli_args(host_only,
                                        cwd=tmpdir,
                                        discover_adb=lambda: None)
            self.assertIsNone(cfg.adb_path)

            scoped = erm.parse_cli_args(['--device', 'Pixel_8', '--no-summary'])
            with self.assertRaises(erm.CliValidationError) as cm:
                erm.validate_cli_args(scoped,
                                      cwd=tmpdir,
                                      discover_adb=lambda: None)
            self.assertIs(cm.exception.code, erm.AgentErrorCode.ADB_NOT_FOUND)

    def test_two_phase_device_scoping_excludes_bystander_and_handles_port_reuse(
            self):
        guest_calls = []

        # Tick 0: emulator-5554 is Target_AVD, emulator-5556 is Bystander_AVD.
        # Tick 1: port 5554 is reused by Bystander_AVD (must cancel/purge speculative task).
        # Tick 2: Target_AVD returns on 5554 with a slow query -> must NOT reuse Tick 1 bystander result.
        host_ticks = [
            _host_tuple(qemu_pids={
                'emulator-5554': 101,
                'emulator-5556': 202
            },
                        qemu_avds={
                            'emulator-5554': 'Target_AVD',
                            'emulator-5556': 'Bystander_AVD'
                        },
                        qemu_stats={
                            'emulator-5554':
                                ('20.0%', '1024.0 MB (10 thr, 5 cs)'),
                            'emulator-5556':
                                ('80.0%', '2048.0 MB (20 thr, 9 cs)')
                        }),
            _host_tuple(qemu_pids={
                'emulator-5554': 303,
                'emulator-5556': 202
            },
                        qemu_avds={
                            'emulator-5554': 'Bystander_AVD',
                            'emulator-5556': 'Bystander_AVD'
                        },
                        qemu_stats={
                            'emulator-5554':
                                ('50.0%', '1024.0 MB (10 thr, 5 cs)'),
                            'emulator-5556':
                                ('80.0%', '2048.0 MB (20 thr, 9 cs)')
                        }),
            _host_tuple(qemu_pids={
                'emulator-5554': 404,
                'emulator-5556': 202
            },
                        qemu_avds={
                            'emulator-5554': 'Target_AVD',
                            'emulator-5556': 'Bystander_AVD'
                        },
                        qemu_stats={
                            'emulator-5554':
                                ('25.0%', '1024.0 MB (10 thr, 5 cs)'),
                            'emulator-5556':
                                ('80.0%', '2048.0 MB (20 thr, 9 cs)')
                        }),
        ]
        tick_idx = [0]
        tick2_guest_started = threading.Event()
        release_tick2_guest = threading.Event()

        def fake_host():
            return host_ticks[min(tick_idx[0], len(host_ticks) - 1)]

        def fake_devices():
            return {'emulator-5554': 'device', 'emulator-5556': 'device'}

        def fake_guest(serial, known_model, is_booting, status):
            t = tick_idx[0]
            guest_calls.append((t, serial))
            if t == 1:
                return (
                    _guest_model('Bystander_Phone'), False, '99.0%', '99.0%',
                    '80.0% (3.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                    '0.0 MB')
            if t == 2:
                tick2_guest_started.set()
                release_tick2_guest.wait(timeout=2.0)
            return (_guest_model('Pixel 8'), False, '20.0%', '15.0%',
                    '40.0% (2.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                    '0.0 MB')

        def fake_sleep(_):
            tick_idx[0] += 1
            if tick_idx[0] >= len(host_ticks):
                release_tick2_guest.set()
                raise KeyboardInterrupt

        args = erm.parse_cli_args([
            '--device', 'Target_AVD', '--headless', '--no-summary',
            '--no-netsim-log', '--auto-save-interval', '0', '-i', '1.0'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=erm.DeviceTarget.parse('Target_AVD'),
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        real_wait = erm.concurrent.futures.wait
        try:
            with patch('emulator_resource_monitor.get_host_stats',
                       side_effect=fake_host), \
                    patch('emulator_resource_monitor.get_devices',
                          side_effect=fake_devices), \
                    patch('emulator_resource_monitor.get_guest_stats',
                          side_effect=fake_guest), \
                    patch('concurrent.futures.wait',
                          side_effect=lambda fs, timeout=None: (
                              release_tick2_guest.set()
                              if tick2_guest_started.is_set() else None,
                              real_wait(fs, timeout=timeout)
                          )[1]), \
                    patch('time.sleep', side_effect=fake_sleep), \
                    patch('sys.stdout', io.StringIO()):
                outcome = erm.run_session(args, cfg)
        finally:
            release_tick2_guest.set()

        self.assertEqual(outcome.exit_code, 0)
        self.assertTrue(outcome.target_device_seen)
        # Bystander serial 5556 was NEVER queried via adb shell.
        self.assertNotIn('emulator-5556', [s for _, s in guest_calls])
        # Bystander_AVD and Bystander_Phone must not appear anywhere in summary_data.
        self.assertTrue(
            all('Bystander_AVD' not in k
                for k in outcome.summary_data['emulators']),
            f"bystander leaked into emulators: {outcome.summary_data['emulators'].keys()}"
        )
        for emu_entry in outcome.summary_data['emulators'].values():
            self.assertNotIn('Bystander_Phone', emu_entry.get('name', ''))

    def test_phase2_evicts_pending_speculative_guest_on_unmatched_serial(self):
        allow_tick1_finish = threading.Event()
        tick1_finished = threading.Event()
        allow_tick2_finish = threading.Event()
        tick_idx = [-1]
        dashboard_guest_snapshots = []

        host_ticks = [
            _host_tuple(qemu_pids={'emulator-5554': 101},
                        qemu_avds={'emulator-5554': 'Target_AVD'}),
            _host_tuple(qemu_pids={'emulator-5554': 101},
                        qemu_avds={'emulator-5554': 'Bystander_AVD'}),
            _host_tuple(qemu_pids={'emulator-5554': 101},
                        qemu_avds={'emulator-5554': 'Target_AVD'}),
        ]

        def fake_host():
            tick_idx[0] += 1
            t = tick_idx[0]
            if t == 2:
                allow_tick1_finish.set()
                tick1_finished.wait(timeout=2.0)
            return host_ticks[min(t, len(host_ticks) - 1)]

        def fake_devices():
            return {'emulator-5554': 'device'}

        def fake_guest(serial, known_model, is_booting, status):
            t = tick_idx[0]
            if t == 1:
                allow_tick1_finish.wait(timeout=2.0)
                try:
                    return (
                        _guest_model('Bystander_Phone'), False, '99.0%',
                        '99.0%',
                        '80.0% (3.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                        '0.0 MB')
                finally:
                    tick1_finished.set()
            if t >= 2:
                allow_tick2_finish.wait(timeout=2.0)
                return (
                    _guest_model('Pixel 8'), False, '20.0%', '15.0%',
                    '40.0% (2.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                    '0.0 MB')
            return (_guest_model('Pixel 8'), False, '20.0%', '15.0%',
                    '40.0% (2.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                    '0.0 MB')

        def spy_dashboard(*d_args, **d_kwargs):
            guest_res = dict(d_args[4])
            it = d_args[8]
            dashboard_guest_snapshots.append((it, guest_res))
            if it >= 2:
                allow_tick2_finish.set()
                raise KeyboardInterrupt

        args = erm.parse_cli_args([
            '--device', 'Target_AVD', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0', '-i', '0.1'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=erm.DeviceTarget.parse('Target_AVD'),
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        try:
            with patch('emulator_resource_monitor.get_host_stats',
                       side_effect=fake_host), \
                    patch('emulator_resource_monitor.get_devices',
                          side_effect=fake_devices), \
                    patch('emulator_resource_monitor.get_guest_stats',
                          side_effect=fake_guest), \
                    patch('emulator_resource_monitor.setup_alt_screen'), \
                    patch('emulator_resource_monitor.restore_screen'), \
                    patch('emulator_resource_monitor.print_dashboard',
                          side_effect=spy_dashboard), \
                    patch('time.sleep'), \
                    patch('sys.stdout', io.StringIO()):
                outcome = erm.run_session(args, cfg)
        finally:
            allow_tick1_finish.set()
            allow_tick2_finish.set()

        self.assertEqual(outcome.exit_code, 0)
        tick2_snaps = [g for it, g in dashboard_guest_snapshots if it == 2]
        self.assertEqual(len(tick2_snaps), 1)
        tick2_guest = tick2_snaps[0]['emulator-5554']
        self.assertEqual(tick2_guest[3], 'Calculating...')
        self.assertNotIn('Timeout', tick2_guest[3])

    def test_short_duration_completes_tick1_and_missing_device_exits_1(self):
        args_ok = erm.parse_cli_args([
            '--duration', '0.02', '--device', 'Pixel_8', '--headless',
            '--no-summary', '--no-netsim-log', '--auto-save-interval', '0'
        ])
        cfg_ok = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=erm.DeviceTarget.parse('Pixel_8'),
            duration=0.02,
            output_plan=erm.OutputWritePlan.from_args(args_ok),
        )
        with tempfile.TemporaryDirectory() as miss_dir:
            args_miss = erm.parse_cli_args([
                '--duration', '0.02', '--device', 'NoSuchAVD', '--headless',
                '--out-dir', miss_dir, '--csv', '--no-netsim-log',
                '--auto-save-interval', '0'
            ])
            cfg_miss = erm.ValidatedCliConfig(
                adb_path=None,
                device_filter=erm.DeviceTarget.parse('NoSuchAVD'),
                duration=0.02,
                output_plan=erm.OutputWritePlan.from_args(args_miss),
            )
            clock = [1000.0]

            def fake_mono():
                return clock[0]

            def slow_host():
                clock[0] += 0.03
                return _host_tuple(qemu_pids={'emulator-5554': 101},
                                   qemu_avds={'emulator-5554': 'Pixel_8'})

            def fake_devices():
                return {'emulator-5554': 'device'}

            def fake_guest(serial, known_model, is_booting, status):
                return (_guest_model('Pixel 8'), False, '10.0%', '10.0%',
                        '30.0% (1.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                        '0.0 MB')

            with patch('emulator_resource_monitor._prime_host_baseline',
                       side_effect=lambda *a, **kw: (0, 0, clock[0])), \
                    patch('emulator_resource_monitor.get_host_stats',
                          side_effect=slow_host), \
                    patch('emulator_resource_monitor.get_devices',
                          side_effect=fake_devices), \
                    patch('emulator_resource_monitor.get_guest_stats',
                          side_effect=fake_guest), \
                    patch('time.monotonic', side_effect=fake_mono), \
                    patch('time.sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)), \
                    patch('sys.stdout', io.StringIO()), \
                    patch('sys.stderr', io.StringIO()) as err_buf:
                ok_out = erm.run_session(args_ok, cfg_ok)
                miss_out = erm.run_session(args_miss, cfg_miss)

            self.assertEqual(ok_out.exit_code, 0)
            self.assertEqual(ok_out.exit_reason, erm.ExitReason.DURATION_ELAPSED)
            self.assertEqual(ok_out.summary_data['iterations'], 1)
            self.assertTrue(ok_out.target_device_seen)

            self.assertEqual(miss_out.exit_code, 1)
            self.assertEqual(miss_out.exit_reason, erm.ExitReason.DURATION_ELAPSED)
            self.assertFalse(miss_out.target_device_seen)
            self.assertIsNone(miss_out.save_outcome.txt_path)
            self.assertIsNone(miss_out.save_outcome.csv_path)
            self.assertEqual(
                os.listdir(miss_dir), [],
                'bounded missing-device run must not leave orphan summary or CSV files'
            )
            self.assertIn("Error: Device 'NoSuchAVD' was not found",
                          err_buf.getvalue())

    def test_duration_clamps_sleep_records_tick0_and_keeps_tick0_unbounded(
            self):
        args = erm.parse_cli_args([
            '--duration', '0.18', '-i', '5.0', '--headless', '--no-summary',
            '--no-netsim-log', '--auto-save-interval', '0'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=0.18,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        clock = [500.0]
        sleep_calls = []
        wait_timeouts = []
        real_wait = erm.concurrent.futures.wait

        def spy_sleep(secs):
            sleep_calls.append(secs)
            clock[0] += secs

        def spy_wait(fs, timeout=None, *a, **kw):
            wait_timeouts.append(timeout)
            return real_wait(fs, timeout=timeout, *a, **kw)

        with patch('emulator_resource_monitor._prime_host_baseline',
                   side_effect=lambda *a, **kw: (0, 0, clock[0])), \
                patch('emulator_resource_monitor.get_host_stats',
                      return_value=_host_tuple(qemu_pids={'emulator-5554': 101},
                                               qemu_avds={
                                                   'emulator-5554': 'Pixel_8'
                                               })), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={'emulator-5554': 'device'}), \
                patch('emulator_resource_monitor.get_guest_stats',
                      return_value=(_guest_model('Pixel 8'), False, '15.0%',
                                    '10.0%',
                                    '30.0% (1.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                                    '0.0 MB')), \
                patch('concurrent.futures.wait', side_effect=spy_wait), \
                patch('time.monotonic', side_effect=lambda: clock[0]), \
                patch('time.sleep', side_effect=spy_sleep), \
                patch('sys.stdout', io.StringIO()):
            outcome = erm.run_session(args, cfg)

        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(outcome.exit_reason, 'duration_elapsed')
        self.assertEqual(outcome.summary_data['iterations'], 1)
        self.assertEqual(len(outcome.summary_data['time_series']), 1)
        self.assertTrue(
            len(wait_timeouts) >= 1 and all(t is None for t in wait_timeouts))
        self.assertEqual(len(sleep_calls), 1)
        self.assertAlmostEqual(sleep_calls[0], 0.18, places=6)

    def test_device_port_reuse_excludes_bystander_qemu_metrics(self):
        host_ticks = [
            _host_tuple(qemu_pids={'emulator-5554': 101},
                        qemu_avds={'emulator-5554': 'Target_AVD'},
                        qemu_stats={
                            'emulator-5554':
                                ('15.0%', '1024.0 MB (10 thr, 5 cs)')
                        }),
            _host_tuple(qemu_pids={'emulator-5554': 101},
                        qemu_avds={'emulator-5554': 'Target_AVD'},
                        qemu_stats={
                            'emulator-5554':
                                ('15.0%', '1024.0 MB (10 thr, 5 cs)')
                        }),
            _host_tuple(qemu_pids={'emulator-5554': 303},
                        qemu_avds={'emulator-5554': 'Bystander_AVD'},
                        qemu_stats={
                            'emulator-5554':
                                ('95.0%', '8192.0 MB (40 thr, 999 cs)')
                        }),
        ]
        tick_idx = [0]

        def fake_host():
            return host_ticks[min(tick_idx[0], len(host_ticks) - 1)]

        def fake_sleep(_):
            tick_idx[0] += 1
            if tick_idx[0] >= len(host_ticks):
                raise KeyboardInterrupt

        args = erm.parse_cli_args([
            '--device', 'Target_AVD', '--headless', '--no-summary',
            '--no-netsim-log', '--auto-save-interval', '0', '-i', '1.0'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=erm.DeviceTarget.parse('Target_AVD'),
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        with patch('emulator_resource_monitor.get_host_stats',
                   side_effect=fake_host), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={'emulator-5554': 'device'}), \
                patch('emulator_resource_monitor.get_guest_stats',
                      return_value=(_guest_model('Pixel 8'), False, '10.0%',
                                    '10.0%',
                                    '30.0% (1.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                                    '0.0 MB')), \
                patch('time.sleep', side_effect=fake_sleep), \
                patch('sys.stdout', io.StringIO()):
            outcome = erm.run_session(args, cfg)

        key = 'Target_AVD_emulator-5554'
        self.assertIn(key, outcome.summary_data['emulators'])
        e_data = outcome.summary_data['emulators'][key]
        self.assertAlmostEqual(e_data['qemu_cpu_max'], 15.0)
        self.assertAlmostEqual(e_data['qemu_ram_max'], 1024.0)
        self.assertEqual(e_data['qemu_cpu_iterations'], 1)
        ts = list(outcome.summary_data['time_series'])
        self.assertEqual(len(ts), 2)
        self.assertAlmostEqual(ts[0][f'qemu_cpu_{key}'], 15.0)
        self.assertTrue(math.isnan(ts[1][f'qemu_cpu_{key}']))
        self.assertTrue(math.isnan(ts[1][f'qemu_ram_{key}']))
        self.assertTrue(math.isnan(ts[1][f'qemu_cs_{key}']))
        self.assertTrue(math.isnan(ts[1][f'qemu_gpu_{key}']))

    def test_text_mode_duration_primes_and_records_tick1_before_jitter(self):
        args = erm.parse_cli_args([
            '--duration', '2.05', '-i', '2.0', '--headless', '--no-summary',
            '--no-netsim-log', '--auto-save-interval', '0'
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=2.05,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        primed_calls = []
        clock = [1000.0]

        def fake_mono():
            return clock[0]

        def fake_prime(os_name, wait_secs=0.2):
            primed_calls.append((os_name, wait_secs))
            return 100, 50, clock[0]

        def fake_sleep(_):
            clock[0] = 1003.0

        with patch('emulator_resource_monitor._prime_host_baseline',
                   side_effect=fake_prime), \
                patch('emulator_resource_monitor.get_host_stats',
                      return_value=_host_tuple()), \
                patch('emulator_resource_monitor.get_devices',
                      return_value={}), \
                patch('time.monotonic', side_effect=fake_mono), \
                patch('time.sleep', side_effect=fake_sleep), \
                patch('sys.stdout', io.StringIO()):
            outcome = erm.run_session(args, cfg)

        self.assertEqual(len(primed_calls), 1)
        self.assertEqual(primed_calls[0][1], 0.2)
        self.assertEqual(outcome.exit_reason, 'duration_elapsed')
        self.assertEqual(outcome.summary_data['iterations'], 1)
        self.assertEqual(len(outcome.summary_data['time_series']), 1)

    def test_bounded_missing_device_defers_autosave_until_late_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = erm.parse_cli_args([
                '--duration', '300', '-i', '10', '--device', 'Pixel_8',
                '--out-dir', tmp, '--csv', '--headless', '--no-netsim-log',
                '--auto-save-interval', '1',
            ])
            cfg = erm.ValidatedCliConfig(
                adb_path=None,
                device_filter=erm.DeviceTarget.parse('Pixel_8'),
                duration=300.0,
                output_plan=erm.OutputWritePlan.from_args(args),
            )
            session = erm._MonitorSession(args, cfg)
            session._init_runtime()
            try:
                session.summary_data['iterations'] = 1
                session.summary_data['time_series'].append({
                    'time': 1.0,
                    'host_cpu': 10.0,
                    'host_ram': 20.0,
                })
                session.last_auto_save = 1000.0
                # Past auto_save_interval while unseen: defer without resetting
                # last_auto_save and write zero autosave files.
                with patch('time.time', return_value=1100.0):
                    session._maybe_autosave()
                self.assertEqual(os.listdir(tmp), [])
                self.assertEqual(session.last_auto_save, 1000.0)

                # Once target is seen, autosave fires immediately.
                session.target_device_seen = True
                with patch('time.time', return_value=1101.0):
                    session._maybe_autosave()
                files = set(os.listdir(tmp))
                self.assertIn('device_monitor_summary_autosave.txt', files)
                self.assertIn('device_monitor_summary_autosave.csv', files)
                self.assertEqual(session.last_auto_save, 1101.0)
            finally:
                if session.executor is not None:
                    session.executor.shutdown(wait=False)

    def test_tick2_clamps_probe_wait_timeout_to_end_deadline(self):
        args = erm.parse_cli_args([
            '--duration', '10', '-i', '2.0', '--headless', '--no-summary',
            '--no-netsim-log', '--auto-save-interval', '0',
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=10.0,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        session = erm._MonitorSession(args, cfg)
        session._init_runtime()
        recorded_timeouts: list[float | None] = []
        try:
            session.end_deadline = 100.3
            pending_fut = erm.concurrent.futures.Future()
            session.active_tasks.devices = pending_fut
            session.active_tasks.host = pending_fut

            def fake_wait(_futs, timeout=None):
                recorded_timeouts.append(timeout)
                return set(), set(_futs)

            with patch('time.monotonic', return_value=100.0), \
                    patch('concurrent.futures.wait', side_effect=fake_wait):
                session._collect_tick_samples(100.0, has_deadline=True)

            self.assertTrue(recorded_timeouts)
            for to in recorded_timeouts:
                self.assertIsNotNone(to)
                self.assertAlmostEqual(to, 0.3, places=5)
        finally:
            if session.executor is not None:
                session.executor.shutdown(wait=False)

    def test_explicit_adb_path_reaches_devices_guest_and_save(self):
        args = erm.parse_cli_args([
            '--headless', '--no-netsim-log', '--auto-save-interval', '0',
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path='/opt/sdk/adb',
            device_filter=None,
            duration=None,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        seen: list[tuple[str, str | None]] = []

        def fake_devices(adb_path=None):
            seen.append(('devices', adb_path))
            return {'emulator-5554': 'device'}

        def fake_guest(_serial, _known, _boot, _status, adb_path=None):
            seen.append(('guest', adb_path))
            return (_guest_model('Pixel 8'), False, '10.0%', '10.0%',
                    '30.0% (1.0GB/4.0GB, 0 errs, 10% (1G used/9G avail) data)',
                    '0.0 MB')

        with patch('emulator_resource_monitor.get_host_stats',
                   return_value=_host_tuple(
                       qemu_pids={'emulator-5554': 101})), \
                patch('emulator_resource_monitor.get_devices',
                      side_effect=fake_devices), \
                patch('emulator_resource_monitor.get_guest_stats',
                      side_effect=fake_guest), \
                patch('emulator_resource_monitor.save_summary',
                      return_value=erm.SaveOutcome()) as mock_save, \
                patch('time.sleep', side_effect=KeyboardInterrupt), \
                patch('sys.stdout', io.StringIO()):
            erm.run_session(args, cfg)
        self.assertIn(('devices', '/opt/sdk/adb'), seen)
        self.assertIn(('guest', '/opt/sdk/adb'), seen)
        self.assertEqual(mock_save.call_args.kwargs['adb_path'], '/opt/sdk/adb')

    def test_phase2_guest_wait_clamps_to_end_deadline(self):
        args = erm.parse_cli_args([
            '--duration', '10', '-i', '10', '--device', 'Target_AVD',
            '--headless', '--no-summary', '--no-netsim-log',
            '--auto-save-interval', '0',
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=erm.DeviceTarget.parse('Target_AVD'),
            duration=10.0,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        session = erm._MonitorSession(args, cfg)
        session._init_runtime()
        self.addCleanup(session.executor.shutdown, wait=False)
        session.end_deadline = 100.3
        host = erm.concurrent.futures.Future()
        host.set_result(_host_tuple(
            qemu_pids={'emulator-5554': 101},
            qemu_avds={'emulator-5554': 'Target_AVD'}))
        devs = erm.concurrent.futures.Future()
        devs.set_result({'emulator-5554': 'device'})
        session.active_tasks.host = host
        session.active_tasks.devices = devs
        timeouts: list[float | None] = []

        def fake_wait(fs, timeout=None):
            timeouts.append(timeout)
            return set(), set(fs)

        with patch('time.monotonic', return_value=100.0), \
                patch('concurrent.futures.wait', side_effect=fake_wait), \
                patch.object(session, '_submit_guest',
                             return_value=erm.concurrent.futures.Future()):
            tick = session._collect_tick_samples(100.0, has_deadline=True)
            session._revalidate_device_scope(tick)
        self.assertTrue(timeouts)
        for to in timeouts:
            self.assertIsNotNone(to)
            self.assertLessEqual(to, 0.3 + 1e-6)

        # Past end_deadline skips spawning a phase-2 guest task altogether.
        session.active_tasks.guests.clear()
        with patch('time.monotonic', return_value=100.5), \
                patch.object(session, '_submit_guest') as mock_submit:
            session._revalidate_device_scope(tick)
        mock_submit.assert_not_called()

    def test_reconcile_respawn_clamps_and_skips_at_end_deadline(self):
        args = erm.parse_cli_args([
            '--duration', '10', '-i', '10', '--headless', '--no-summary',
            '--no-netsim-log', '--auto-save-interval', '0',
        ])
        cfg = erm.ValidatedCliConfig(
            adb_path=None,
            device_filter=None,
            duration=10.0,
            output_plan=erm.OutputWritePlan.from_args(args),
        )
        session = erm._MonitorSession(args, cfg)
        session._init_runtime()
        self.addCleanup(session.executor.shutdown, wait=False)
        session.end_deadline = 100.3
        tick = erm._TickContext(
            loop_start=100.0,
            has_deadline=True,
            raw_devices={'emulator-5554': 'device'},
            devices={'emulator-5554': 'device'},
            connected={'emulator-5554'},
            host=erm._HostSample.from_tuple(
                _host_tuple(qemu_pids={'emulator-5554': 202})),
            host_fresh=True,
            host_scan_pending=False,
            clean_spawned_guests=set(),
            last_emu_group_pids={'emulator-5554': {202}},
            last_emu_group_info={},
            last_primary_proc_id={},
        )
        session.serial_pids['emulator-5554'] = 101
        timeouts: list[float | None] = []

        def fake_wait(fs, timeout=None):
            timeouts.append(timeout)
            return set(), set(fs)

        with patch('time.monotonic', return_value=100.0), \
                patch('concurrent.futures.wait', side_effect=fake_wait), \
                patch('emulator_resource_monitor.update_device_cache',
                      return_value={'emulator-5554'}), \
                patch.object(session, '_submit_guest',
                             return_value=erm.concurrent.futures.Future()):
            session._reconcile_device_cache(tick)
        self.assertEqual(len(timeouts), 1)
        self.assertAlmostEqual(timeouts[0], 0.3, places=5)

        # Too close to end_deadline (<= 0.05s left) skips respawn entirely.
        with patch('time.monotonic', return_value=100.28), \
                patch('emulator_resource_monitor.update_device_cache',
                      return_value={'emulator-5554'}), \
                patch.object(session, '_submit_guest') as mock_submit:
            session._reconcile_device_cache(tick)
        mock_submit.assert_not_called()


if __name__ == '__main__':
    unittest.main()
