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
"""Hermetic unit tests for `lib.resource_monitor`."""

from __future__ import annotations

import importlib.machinery
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from core.context import ExecutionContext
from core.errors import ExecutionError, UsageError
from lib import resource_monitor as rm

UNICODE_SEGMENT = "测试_🚀_é"


def _make_executable(path: Path, text: str = "#!/bin/sh\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _make_rust_project(rust_dir: Path, *, binary_mtime: float, src_mtime: float) -> Path:
    cargo_toml = rust_dir / "Cargo.toml"
    cargo_lock = rust_dir / "Cargo.lock"
    main_rs = rust_dir / "src" / "main.rs"
    cargo_toml.parent.mkdir(parents=True, exist_ok=True)
    main_rs.parent.mkdir(parents=True, exist_ok=True)
    cargo_toml.write_text('[package]\nname = "rust"\n', encoding="utf-8")
    cargo_lock.write_text("# lock\n", encoding="utf-8")
    main_rs.write_text("fn main() {}\n", encoding="utf-8")
    for p in (cargo_toml, cargo_lock, main_rs):
        os.utime(p, (src_mtime, src_mtime))
    bin_name = "rust.exe" if os.name == "nt" else "rust"
    binary = _make_executable(rust_dir / "target" / "release" / bin_name)
    os.utime(binary, (binary_mtime, binary_mtime))
    return binary


class ResolveMonitorBackendTest(unittest.TestCase):

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._dir = Path(tmp.name).resolve()
        self._empty_bin = self._dir / "empty_bin"
        self._empty_bin.mkdir()
        self._release_lib = self._dir / "release_lib"
        self._release_lib.mkdir()
        self._isolated_mod = self._dir / "isolated" / "lib" / "resource_monitor.py"

    def _resolve(self, backend: str = "auto", **kwargs):
        defaults = {
            "environ": {"PATH": str(self._empty_bin)},
            "python_executable": "/fake/python3",
            "release_lib_dir": self._release_lib,
            "workspace_roots": (),
            "runfiles_roots": (),
            "module_path": self._isolated_mod,
            "psutil_root_finder": lambda: "/fake/site-packages",
        }
        defaults.update(kwargs)
        return rm.resolve_monitor_backend(backend, **defaults)

    def test_invalid_backend_raises_usage_error(self) -> None:
        with self.assertRaises(UsageError):
            self._resolve(backend="invalid")

    def test_override_binary_takes_precedence_and_handles_unicode(self) -> None:
        override = _make_executable(self._dir / UNICODE_SEGMENT / "custom_monitor")
        bundled = self._release_lib / "tools" / rm.MONITOR_SCRIPT_NAME
        bundled.parent.mkdir(parents=True, exist_ok=True)
        bundled.write_text("# bundled\n", encoding="utf-8")

        resolved = self._resolve(
            environ={
                "PATH": str(self._empty_bin),
                rm.ENV_RESOURCE_MONITOR_BIN: str(override),
            }
        )
        self.assertEqual(resolved.kind, "override")
        self.assertEqual(resolved.argv_prefix, (str(override),))
        self.assertEqual(resolved.source_path, str(override))

    def test_override_relative_path_is_normalized_to_absolute(self) -> None:
        override = _make_executable(self._dir / "rel_monitor")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self._dir)

        resolved = self._resolve(
            environ={
                "PATH": str(self._empty_bin),
                rm.ENV_RESOURCE_MONITOR_BIN: "rel_monitor",
            }
        )
        self.assertTrue(os.path.isabs(resolved.source_path))
        self.assertTrue(os.path.samefile(resolved.source_path, override))

    def test_override_python_script_uses_python_executable_and_pythonpath(self) -> None:
        script = self._dir / UNICODE_SEGMENT / "custom_monitor.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("print('ok')\n", encoding="utf-8")

        resolved = self._resolve(
            backend="python",
            environ={
                "PATH": str(self._empty_bin),
                "PYTHONPATH": "/existing/path",
                rm.ENV_RESOURCE_MONITOR_BIN: str(script),
            },
        )
        self.assertEqual(resolved.kind, "override")
        self.assertEqual(resolved.argv_prefix, ("/fake/python3", str(script)))
        assert resolved.env is not None
        entries = resolved.env["PYTHONPATH"].split(os.pathsep)
        self.assertEqual(
            entries, ["/fake/site-packages", str(self._release_lib), "/existing/path"]
        )

    def test_invalid_override_fails_fast_without_fallback(self) -> None:
        bundled = self._release_lib / "tools" / rm.MONITOR_SCRIPT_NAME
        bundled.parent.mkdir(parents=True, exist_ok=True)
        bundled.write_text("# bundled\n", encoding="utf-8")

        non_exec = self._dir / "non_exec_bin"
        non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
        non_exec.chmod(0o644)

        cases = [
            (str(self._dir / "missing_bin"), "does not exist"),
            (str(self._empty_bin), "is not a file"),
        ]
        if os.name != "nt":
            cases.append((str(non_exec), "is not executable"))

        for bad_path, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ExecutionError) as raised:
                    self._resolve(
                        environ={
                            "PATH": str(self._empty_bin),
                            rm.ENV_RESOURCE_MONITOR_BIN: bad_path,
                        }
                    )
                self.assertIn(rm.ENV_RESOURCE_MONITOR_BIN, str(raised.exception))
                self.assertIn(expected, str(raised.exception))

    def test_override_conflicts_with_explicit_backend_mismatch(self) -> None:
        binary = _make_executable(self._dir / "rust_bin")
        with self.assertRaises(ExecutionError) as raised:
            self._resolve(
                backend="python",
                environ={
                    "PATH": str(self._empty_bin),
                    rm.ENV_RESOURCE_MONITOR_BIN: str(binary),
                },
            )
        self.assertIn("--backend python", str(raised.exception))

        script = self._dir / "monitor.py"
        script.write_text("print('hi')\n", encoding="utf-8")
        with self.assertRaises(ExecutionError) as raised_rust:
            self._resolve(
                backend="rust",
                environ={
                    "PATH": str(self._empty_bin),
                    rm.ENV_RESOURCE_MONITOR_BIN: str(script),
                },
            )
        self.assertIn("--backend rust", str(raised_rust.exception))

    def test_stale_workspace_rust_binary_falls_back_in_auto_and_fails_in_rust_mode(
        self,
    ) -> None:
        ws = self._dir / "ws"
        mon_dir = ws / "hardware" / "google" / "aemu" / "tools" / "android_emulator_resource_monitor"
        _make_rust_project(mon_dir / "rust", binary_mtime=1000.0, src_mtime=2000.0)
        py_script = mon_dir / "python" / rm.MONITOR_SCRIPT_NAME
        py_script.parent.mkdir(parents=True, exist_ok=True)
        py_script.write_text("# python fallback\n", encoding="utf-8")

        resolved = self._resolve(backend="auto", workspace_roots=[ws])
        self.assertEqual(resolved.kind, "python")
        self.assertEqual(resolved.argv_prefix, ("/fake/python3", str(py_script)))

        with self.assertRaises(ExecutionError) as raised:
            self._resolve(backend="rust", workspace_roots=[ws])
        self.assertIn("cargo build --release", raised.exception.remediation)
        self.assertIn("--backend python", raised.exception.remediation)

    def test_fresh_workspace_rust_binary_selected_in_auto_and_rust_modes(self) -> None:
        ws = self._dir / "ws"
        mon_dir = ws / "hardware" / "google" / "aemu" / "tools" / "android_emulator_resource_monitor"
        binary = _make_rust_project(mon_dir / "rust", binary_mtime=3000.0, src_mtime=2000.0)
        py_script = mon_dir / "python" / rm.MONITOR_SCRIPT_NAME
        py_script.parent.mkdir(parents=True, exist_ok=True)
        py_script.write_text("# python fallback\n", encoding="utf-8")

        for mode in ("auto", "rust"):
            with self.subTest(mode=mode):
                resolved = self._resolve(backend=mode, workspace_roots=[ws])
                self.assertEqual(resolved.kind, "rust")
                self.assertEqual(resolved.argv_prefix, (str(binary),))

        # Explicit --backend python skips even a fresh Rust binary.
        resolved_py = self._resolve(backend="python", workspace_roots=[ws])
        self.assertEqual(resolved_py.kind, "python")
        self.assertEqual(resolved_py.argv_prefix, ("/fake/python3", str(py_script)))

    def test_is_workspace_rust_binary_fresh_checks_cargo_lock_and_rs_files(self) -> None:
        rust_dir = self._dir / "rust_proj"
        binary = _make_rust_project(rust_dir, binary_mtime=2000.0, src_mtime=1000.0)
        self.assertTrue(rm.is_workspace_rust_binary_fresh(binary, rust_dir))

        os.utime(rust_dir / "Cargo.lock", (2500.0, 2500.0))
        self.assertFalse(rm.is_workspace_rust_binary_fresh(binary, rust_dir))

        os.utime(binary, (3000.0, 3000.0))
        self.assertTrue(rm.is_workspace_rust_binary_fresh(binary, rust_dir))

        nested_rs = rust_dir / "src" / "sub" / "mod.rs"
        nested_rs.parent.mkdir(parents=True, exist_ok=True)
        nested_rs.write_text("pub fn x() {}\n", encoding="utf-8")
        os.utime(nested_rs, (3500.0, 3500.0))
        self.assertFalse(rm.is_workspace_rust_binary_fresh(binary, rust_dir))

    def test_bundled_python_fallback_from_release_lib_and_runfiles(self) -> None:
        rf = self._dir / "emu.runfiles"
        rf_script = (
            rf / "aemu" / "tools" / "android_emulator_resource_monitor" / "python" / rm.MONITOR_SCRIPT_NAME
        )
        rf_script.parent.mkdir(parents=True, exist_ok=True)
        rf_script.write_text("# runfiles\n", encoding="utf-8")

        resolved_rf = self._resolve(backend="auto", runfiles_roots=[rf])
        self.assertEqual(resolved_rf.kind, "python")
        self.assertEqual(resolved_rf.source_path, str(rf_script))

        # Bundled release/lib/tools script takes priority over runfiles.
        bundled = self._release_lib / "tools" / rm.MONITOR_SCRIPT_NAME
        bundled.parent.mkdir(parents=True, exist_ok=True)
        bundled.write_text("# release\n", encoding="utf-8")

        resolved_rel = self._resolve(backend="auto", runfiles_roots=[rf])
        self.assertEqual(resolved_rel.kind, "python")
        self.assertEqual(resolved_rel.source_path, str(bundled))

    def test_bundled_python_fallback_from_bzlmod_external_runfiles(self) -> None:
        rf = self._dir / "emu_ext.runfiles"
        rf_script = (
            rf
            / "_main"
            / "external"
            / "aemu+"
            / "tools"
            / "android_emulator_resource_monitor"
            / "python"
            / rm.MONITOR_SCRIPT_NAME
        )
        rf_script.parent.mkdir(parents=True, exist_ok=True)
        rf_script.write_text("# bzlmod external runfiles\n", encoding="utf-8")

        resolved = self._resolve(backend="auto", runfiles_roots=[rf])
        self.assertEqual(resolved.kind, "python")
        self.assertEqual(resolved.source_path, str(rf_script))

    def test_non_runnable_or_missing_source_workspace_rust_not_reported_as_older(self) -> None:
        ws = self._dir / "ws_nonexec"
        mon_dir = ws / "hardware" / "google" / "aemu" / "tools" / "android_emulator_resource_monitor"
        binary = _make_rust_project(mon_dir / "rust", binary_mtime=3000.0, src_mtime=2000.0)

        if os.name != "nt":
            binary.chmod(0o644)
            with self.assertRaises(ExecutionError) as raised:
                self._resolve(backend="rust", workspace_roots=[ws])
            self.assertNotIn("older than sources", str(raised.exception))
            self.assertIn("not executable", str(raised.exception))
            binary.chmod(0o755)

        # Missing Cargo.toml / Rust sources reports missing sources rather than older mtime.
        (mon_dir / "rust" / "Cargo.toml").unlink()
        with self.assertRaises(ExecutionError) as raised_src:
            self._resolve(backend="rust", workspace_roots=[ws])
        self.assertNotIn("older than sources", str(raised_src.exception))
        self.assertIn("sources", str(raised_src.exception))

        # Directory at target/release/rust reports "is not a file".
        ws_dir = self._dir / "ws_isdir"
        bin_name = rm._WORKSPACE_RUST_BIN_NAMES[0]  # pylint: disable=protected-access
        fake_dir = (
            ws_dir
            / "hardware"
            / "google"
            / "aemu"
            / "tools"
            / "android_emulator_resource_monitor"
            / "rust"
            / "target"
            / "release"
            / bin_name
        )
        fake_dir.mkdir(parents=True)
        with self.assertRaises(ExecutionError) as raised_dir:
            self._resolve(backend="rust", workspace_roots=[ws_dir])
        self.assertNotIn("older than sources", str(raised_dir.exception))
        self.assertIn("is not a file", str(raised_dir.exception))

    def test_windows_rust_binary_names_require_exe_extension(self) -> None:
        if os.name == "nt":
            self.assertTrue(all(n.endswith(".exe") for n in rm.RUST_BINARY_NAMES))
            self.assertTrue(
                all(n.endswith(".exe") for n in rm._WORKSPACE_RUST_BIN_NAMES)  # pylint: disable=protected-access
            )

    def test_missing_backend_lists_searched_locations_and_remediation(self) -> None:
        with self.assertRaises(ExecutionError) as raised:
            self._resolve(backend="auto")
        self.assertIn("not found", str(raised.exception))
        self.assertIn(rm.ENV_RESOURCE_MONITOR_BIN, raised.exception.remediation)

    def test_rust_backend_missing_anywhere_lists_searched_locations(self) -> None:
        with self.assertRaises(ExecutionError) as raised:
            self._resolve(backend="rust")
        self.assertIn("No Rust resource monitor binary was found", str(raised.exception))
        self.assertIn("cargo build --release", raised.exception.remediation)
        self.assertIn("--backend python", raised.exception.remediation)

    def test_installed_and_path_rust_binary_precedence(self) -> None:
        ws = self._dir / "ws"
        mon_dir = ws / "hardware" / "google" / "aemu" / "tools" / "android_emulator_resource_monitor"
        ws_bin = _make_rust_project(mon_dir / "rust", binary_mtime=3000.0, src_mtime=2000.0)
        path_dir = self._dir / "path_bin"
        bin_name = rm.RUST_BINARY_NAMES[0]
        path_bin = _make_executable(path_dir / bin_name)

        # PATH Rust binary beats fresh workspace binary.
        resolved_path = self._resolve(
            backend="auto",
            environ={"PATH": str(path_dir)},
            workspace_roots=[ws],
        )
        self.assertEqual(resolved_path.kind, "rust")
        self.assertEqual(resolved_path.source_path, str(path_bin))

        # Installed <release_lib_dir>/bin binary beats PATH and workspace binaries.
        installed_bin = _make_executable(self._release_lib / "bin" / bin_name)
        resolved_inst = self._resolve(
            backend="auto",
            environ={"PATH": str(path_dir)},
            workspace_roots=[ws],
        )
        self.assertEqual(resolved_inst.kind, "rust")
        self.assertEqual(resolved_inst.source_path, str(installed_bin))
        self.assertNotEqual(resolved_inst.source_path, str(ws_bin))

    def test_default_runfiles_roots_and_sibling_monitor_dir(self) -> None:
        rf1 = self._dir / "rf_env"
        rf2 = self._dir / "rf_srcdir"
        rf_anc = self._dir / "tool.runfiles"
        mod_in_rf = rf_anc / "aemu" / "tools" / "emu-dev-cli" / "src" / "lib" / "resource_monitor.py"
        for d in (rf1, rf2, mod_in_rf.parent):
            d.mkdir(parents=True, exist_ok=True)
        roots = rm._default_runfiles_roots(  # pylint: disable=protected-access
            {"RUNFILES_DIR": str(rf1), "TEST_SRCDIR": str(rf2)}, mod_in_rf
        )
        self.assertEqual(roots, [rf1, rf2, rf_anc])

        # Sibling tools/android_emulator_resource_monitor discovery
        sib_root = self._dir / "repo" / "tools"
        sib_mon = sib_root / "android_emulator_resource_monitor"
        sib_mod = sib_root / "emu-dev-cli" / "src" / "lib" / "resource_monitor.py"
        sib_mon.mkdir(parents=True, exist_ok=True)
        sib_mod.parent.mkdir(parents=True, exist_ok=True)
        sib_mod.write_text("# mod\n", encoding="utf-8")
        self.assertEqual(
            rm._sibling_monitor_dir(sib_mod), sib_mon.resolve()  # pylint: disable=protected-access
        )
        self.assertIsNone(
            rm._sibling_monitor_dir(self._isolated_mod)  # pylint: disable=protected-access
        )

    def test_find_psutil_site_packages_and_empty_child_env(self) -> None:
        pkg_dir = self._dir / "sp" / "psutil"
        pkg_dir.mkdir(parents=True)
        spec_locs = importlib.machinery.ModuleSpec("psutil", None, is_package=True)
        spec_locs.submodule_search_locations = [str(pkg_dir)]
        with patch("lib.resource_monitor.importlib.util.find_spec", return_value=spec_locs):
            self.assertEqual(
                rm._find_psutil_site_packages(),  # pylint: disable=protected-access
                str((self._dir / "sp").resolve()),
            )

        init_origin = pkg_dir / "__init__.py"
        spec_init = importlib.machinery.ModuleSpec("psutil", None, origin=str(init_origin))
        with patch("lib.resource_monitor.importlib.util.find_spec", return_value=spec_init):
            self.assertEqual(
                rm._find_psutil_site_packages(),  # pylint: disable=protected-access
                str((self._dir / "sp").resolve()),
            )

        single_origin = self._dir / "sp_single" / "psutil.py"
        single_origin.parent.mkdir(parents=True)
        spec_single = importlib.machinery.ModuleSpec("psutil", None, origin=str(single_origin))
        with patch("lib.resource_monitor.importlib.util.find_spec", return_value=spec_single):
            self.assertEqual(
                rm._find_psutil_site_packages(),  # pylint: disable=protected-access
                str((self._dir / "sp_single").resolve()),
            )

        for side_effect in (None, ImportError("no psutil"), ValueError("bad spec")):
            with self.subTest(side_effect=side_effect):
                kwargs = (
                    {"side_effect": side_effect}
                    if isinstance(side_effect, Exception)
                    else {"return_value": None}
                )
                with patch("lib.resource_monitor.importlib.util.find_spec", **kwargs):
                    self.assertIsNone(
                        rm._find_psutil_site_packages()  # pylint: disable=protected-access
                    )

        # When neither psutil nor an existing release_lib_dir is found, env stays None.
        missing_lib = self._dir / "does_not_exist_lib"
        self.assertIsNone(
            rm._build_python_child_env(  # pylint: disable=protected-access
                {"PATH": ""}, missing_lib, psutil_root_finder=lambda: None
            )
        )

    def test_direct_aemu_checkout_layout_resolves_python_monitor(self) -> None:
        aemu_root = self._dir / "aemu_direct"
        script = (
            aemu_root / "tools" / "android_emulator_resource_monitor" / "python" / rm.MONITOR_SCRIPT_NAME
        )
        script.parent.mkdir(parents=True)
        script.write_text("# direct aemu checkout\n", encoding="utf-8")

        resolved = self._resolve(backend="auto", workspace_roots=[aemu_root])
        self.assertEqual(resolved.kind, "python")
        self.assertEqual(resolved.source_path, str(script.resolve()))


class BuildRawMonitorArgsTest(unittest.TestCase):

    def test_strips_leading_separator_and_preserves_args(self) -> None:
        self.assertEqual(
            rm.build_raw_monitor_args(["--", "--once", "--device", UNICODE_SEGMENT], json_mode=False),
            ["--once", "--device", UNICODE_SEGMENT],
        )

    def test_injects_json_format_unless_explicitly_set_before_separator(self) -> None:
        self.assertEqual(
            rm.build_raw_monitor_args(["--once"], json_mode=True),
            ["-f", "json", "--once"],
        )
        self.assertEqual(
            rm.build_raw_monitor_args(["--", "--once"], json_mode=True),
            ["-f", "json", "--once"],
        )
        for existing in (
            ["-f", "text"],
            ["--format", "text"],
            ["--format=text"],
            ["-f=text"],
            ["-ftext"],
            ["-1f", "text"],
            ["-1ftext"],
            ["-1f=text"],
        ):
            with self.subTest(existing=existing):
                self.assertEqual(
                    rm.build_raw_monitor_args(["--once", *existing], json_mode=True),
                    ["--once", *existing],
                )
        # Value-taking short flags whose values contain 'f' must not suppress `-f json`.
        for value_flag in (["-ofile"], ["-1ofile"], ["-ifast"]):
            with self.subTest(value_flag=value_flag):
                self.assertEqual(
                    rm.build_raw_monitor_args(value_flag, json_mode=True),
                    ["-f", "json", *value_flag],
                )
        # Flags after a remaining `--` are positional, so `-f json` is still added.
        self.assertEqual(
            rm.build_raw_monitor_args(["--once", "--", "--format=text"], json_mode=True),
            ["-f", "json", "--once", "--", "--format=text"],
        )


class SigintDeferralAndRunTest(unittest.TestCase):

    def test_defer_sigint_installs_and_restores_handler_on_main_thread(self) -> None:
        original = signal.getsignal(signal.SIGINT)
        with rm._defer_sigint():  # pylint: disable=protected-access
            inside = signal.getsignal(signal.SIGINT)
            self.assertIsNot(inside, signal.SIG_IGN)
            self.assertTrue(callable(inside))
            self.assertIsNot(inside, original)
        self.assertIs(signal.getsignal(signal.SIGINT), original)

        with self.assertRaises(RuntimeError):
            with rm._defer_sigint():  # pylint: disable=protected-access
                raise RuntimeError("boom")
        self.assertIs(signal.getsignal(signal.SIGINT), original)

        # Preserve a pre-existing SIG_IGN disposition (e.g., backgrounded shell job).
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            with rm._defer_sigint():  # pylint: disable=protected-access
                self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGINT, original)
        self.assertIs(signal.getsignal(signal.SIGINT), original)

    def test_defer_sigint_is_noop_off_main_thread(self) -> None:
        original = signal.getsignal(signal.SIGINT)
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                with rm._defer_sigint():  # pylint: disable=protected-access
                    self.assertIs(signal.getsignal(signal.SIGINT), original)
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                errors.append(exc)

        thread = threading.Thread(target=_worker)
        thread.start()
        thread.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertIs(signal.getsignal(signal.SIGINT), original)

    def test_run_monitor_process_forwards_args_env_timeout_and_stream(self) -> None:
        ctx = ExecutionContext.for_testing("/tmp/emu-monitor-lib-test")
        backend = rm.ResolvedMonitorBackend(
            kind="python",
            argv_prefix=("/fake/python3", "/fake/monitor.py"),
            source_path="/fake/monitor.py",
            env={"PYTHONPATH": "/fake/site-packages"},
        )
        result = rm.run_monitor_process(
            ctx.process_runner,
            backend,
            ["--once", "-f", "json"],
            timeout_sec=60.0,
            stream_output=False,
        )
        self.assertTrue(result.ok)
        (call,) = ctx.fake_process_runner.calls
        self.assertEqual(
            call.args, ("/fake/python3", "/fake/monitor.py", "--once", "-f", "json")
        )
        self.assertEqual(call.env, {"PYTHONPATH": "/fake/site-packages"})
        self.assertEqual(call.timeout_sec, 60.0)
        self.assertFalse(call.stream_output)

    def test_run_monitor_process_streaming_and_captured_defer_sigint(self) -> None:
        for stream_output in (True, False):
            with self.subTest(stream_output=stream_output):
                ctx = ExecutionContext.for_testing("/tmp/emu-monitor-lib-sigint")
                backend = rm.ResolvedMonitorBackend(
                    kind="rust",
                    argv_prefix=("/fake/emulator-resource-monitor",),
                    source_path="/fake/emulator-resource-monitor",
                )
                original = signal.getsignal(signal.SIGINT)
                observed: list[object] = []

                def _capture_handler(call):
                    observed.append(signal.getsignal(signal.SIGINT))
                    from core.process import ProcessResult

                    return ProcessResult(args=call.args, returncode=0)

                ctx.fake_process_runner.register_prefix(
                    ["/fake/emulator-resource-monitor"], _capture_handler
                )
                result = rm.run_monitor_process(
                    ctx.process_runner,
                    backend,
                    ["--interval", "1"],
                    timeout_sec=None if stream_output else 60.0,
                    stream_output=stream_output,
                )
                self.assertTrue(result.ok)
                self.assertEqual(len(observed), 1)
                self.assertIsNot(observed[0], signal.SIG_IGN)
                self.assertTrue(callable(observed[0]))
                self.assertIsNot(observed[0], original)
                self.assertIs(signal.getsignal(signal.SIGINT), original)


if __name__ == "__main__":
    unittest.main()
