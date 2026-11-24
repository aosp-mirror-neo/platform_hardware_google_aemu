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
"""Hermetic unit tests for `lib.formal.tlc_runner` and `lib.formal.tlc_io`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import FrozenInstanceError
import math
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from core.errors import FormalGateError
from core.process import FakeProcessCall, FakeProcessRunner, ProcessResult
from lib.formal import tlc_runner as tlc_runner_mod
from lib.formal.tlc_io import (
    load_local_module_graph,
    publish_staged_dot,
    read_required_text,
    stage_companion_files,
)
from lib.formal.tlc_output import (
    TLC_EXIT_ASSERT_INV,
    TLC_EXIT_DEADLOCK,
    TLC_EXIT_LIVENESS,
    TLC_EXIT_OK,
    TLC_EXIT_SAFETY,
)
from lib.formal.tlc_runner import (
    DEFAULT_JVM_FLAGS,
    QuantifierMode,
    TlcRunner,
)

_BASIC_BUGGY = """---- MODULE CounterB ----
EXTENDS Naturals
VARIABLE x
Init == x = 0
Inc == x < 4 /\\ x' = x + 1
Reset == x = 4 /\\ x' = 0
Next == Inc \\/ Reset
Spec == Init /\\ [][Next]_x
Safe == x <= 2
====
"""

_BASIC_FIXED = """---- MODULE CounterF ----
EXTENDS Naturals
VARIABLE x
Init == x = 0
Inc == x < 2 /\\ x' = x + 1
Reset == x = 2 /\\ x' = 0
Next == Inc \\/ Reset
Spec == Init /\\ [][Next]_x
Safe == x <= 2
====
"""

_BASIC_CFG = "SPECIFICATION Spec\nINVARIANT Safe\n"

_OK_FAST_STDOUT = """
The coverage statistics at 2026-11-20 00:00:00
<Init line 4, col 1 to line 4, col 4 of module CounterF>: 1:1
<Inc line 5, col 1 to line 5, col 3 of module CounterF>: 2:2
<Reset line 6, col 1 to line 6, col 5 of module CounterF>: 1:1
End of statistics.
4 states generated, 3 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 3.
"""

_OK_BACKEDGE_STDOUT = """
The coverage statistics at 2026-11-20 00:00:00
<Init line 4, col 1 to line 4, col 4 of module CounterF>: 1:1
<Inc line 5, col 1 to line 5, col 3 of module CounterF>: 2:2
<Reset line 6, col 1 to line 6, col 5 of module CounterF>: 0:1
End of statistics.
4 states generated, 3 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 3.
"""

_COMPANION_OK_STDOUT = """
The coverage statistics at 2026-11-20 00:00:01
<Init line 4, col 1 to line 4, col 4 of module CounterF>: 1:1
<_Progress_0 line 10, col 1 to line 10, col 11 of module CounterF>: 0:1
End of statistics.
5 states generated, 3 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 3.
"""

_BUGGY_SAFE_FAIL = """
Error: Invariant Safe is violated.
The behavior up to this point is:
State 1: <Initial predicate>
x = 0
State 2: <Inc>
x = 3
"""


def _write(directory: Path, name: str, content: str) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


def _fake_for(
        handler: Callable[[FakeProcessCall],
                          ProcessResult]) -> FakeProcessRunner:
    fake = FakeProcessRunner()
    fake.register_prefix(["/opt/java"], handler)
    return fake


def _is_companion_cfg(args: tuple[str, ...]) -> bool:
    return args[args.index("-config") + 1].endswith("_companion.cfg")


def _dump_dot_arg(args: tuple[str, ...]) -> Path | None:
    if "-dump" not in args:
        return None
    return Path(args[args.index("-dump") + 2])


class TlcRunnerPublicFacadeTest(unittest.TestCase):
    """Covers `__all__` public surface & constructor validation."""

    def test_explicit_dunder_all_excludes_internal_plumbing(self) -> None:
        exported = set(tlc_runner_mod.__all__)
        self.assertIn("TlcRunner", exported)
        self.assertIn("TlcRunResult", exported)
        self.assertIn("TlcDifferentialResult", exported)
        for internal in ("build_tlc_run_result", "Phase1CoveragePlan",
                         "fast_pass_coverage_result", "plan_phase1_coverage"):
            self.assertNotIn(internal, exported)
        for name in exported:
            self.assertTrue(hasattr(tlc_runner_mod, name), name)

    def test_constructor_accepts_default_runner_and_rejects_bad_args(
            self) -> None:
        default_runner = TlcRunner(java_bin="/opt/java",
                                   tla2tools_jar="/opt/tla2tools.jar",
                                   workers="auto")
        self.assertIsNotNone(default_runner)

        with self.assertRaisesRegex(FormalGateError, r"java_bin"):
            TlcRunner(java_bin=" ", tla2tools_jar="/opt/t.jar")
        with self.assertRaisesRegex(FormalGateError, r"tla2tools_jar"):
            TlcRunner(java_bin="/opt/java", tla2tools_jar="")
        for bad_workers in (0, -2, True, "0", "foo"):
            with self.assertRaisesRegex(FormalGateError, r"Invalid TLC worker"):
                TlcRunner(java_bin="/opt/java",
                          tla2tools_jar="/opt/t.jar",
                          workers=bad_workers)
        for bad_timeout in (0, -1.0, True, "5", math.nan, math.inf, -math.inf):
            with self.assertRaisesRegex(FormalGateError, r"timeout_sec"):
                TlcRunner(java_bin="/opt/java",
                          tla2tools_jar="/opt/t.jar",
                          timeout_sec=bad_timeout)  # type: ignore[arg-type]
        for bad_heap in (0, -64, True, "512"):
            with self.assertRaisesRegex(FormalGateError, r"max_heap_mb"):
                TlcRunner(java_bin="/opt/java",
                          tla2tools_jar="/opt/t.jar",
                          max_heap_mb=bad_heap)  # type: ignore[arg-type]

    def test_constructor_options_reflected_in_command_tokens(self) -> None:
        fake = _fake_for(lambda c: ProcessResult(
            args=c.args, returncode=TLC_EXIT_OK, stdout=_OK_FAST_STDOUT))
        runner = TlcRunner(
            java_bin="/opt/java",
            tla2tools_jar="/opt/tla2tools.jar",
            runner=fake,
            workers="2",
            max_heap_mb=512,
            timeout_sec=12.5,
            jvm_flags=DEFAULT_JVM_FLAGS,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tla = _write(root, "CounterF.tla", _BASIC_FIXED)
            cfg = _write(root, "CounterF.cfg", _BASIC_CFG)
            res = runner.run_single(tla, cfg)
        call = fake.calls[0]
        self.assertTrue(call.kill_process_group)
        self.assertEqual(call.timeout_sec, 12.5)
        self.assertEqual(call.args[0], "/opt/java")
        self.assertIn("-Xmx512m", call.args)
        for flag in DEFAULT_JVM_FLAGS:
            self.assertIn(flag, call.args)
        self.assertEqual(call.args[call.args.index("-workers") + 1], "2")
        self.assertEqual(res.returncode, TLC_EXIT_OK)


class TlcIoHelpersTest(unittest.TestCase):
    """Covers `tlc_io` error wrapping, `MODULE` name check, & `.dot` staging."""

    def test_read_required_text_wraps_missing_and_invalid_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "Missing.tla"
            with self.assertRaisesRegex(FormalGateError, r"Missing TLA spec"):
                read_required_text(missing, "TLA spec")
            bad_utf8 = root / "Bad.tla"
            bad_utf8.write_bytes(b"\xff\xfe\xfd")
            with self.assertRaisesRegex(FormalGateError, r"Failed to read"):
                read_required_text(bad_utf8, "TLA spec")

    def test_load_local_module_graph_rejects_mismatched_module_header(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root, "Main.tla",
                "---- MODULE Main ----\nEXTENDS Helper\nVARIABLE x\n"
                "Init == x = 0\n====\n")
            _write(root, "Helper.tla",
                   "---- MODULE WrongName ----\nH == 1\n====\n")
            with self.assertRaisesRegex(FormalGateError,
                                        r"Module header mismatch"):
                load_local_module_graph(root / "Main.tla", ())

    def test_load_local_module_graph_resolves_instance_and_nested_deps(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "lib"
            lib_dir.mkdir()
            _write(
                lib_dir, "Sub.tla",
                "---- MODULE Sub ----\nEXTENDS Naturals\nVARIABLE x\n"
                "Safe == x <= 2\n====\n")
            main = _write(
                root, "Main.tla",
                "---- MODULE Main ----\nEXTENDS MissingCommunity\n"
                "VARIABLE x\nS == INSTANCE Sub\nInit == x = 0\n====\n")
            r_name, _, mods, paths = load_local_module_graph(main, (lib_dir,))
            self.assertEqual(r_name, "Main")
            self.assertIn("Sub", mods)
            self.assertEqual(paths["Sub"], (lib_dir / "Sub.tla").resolve())

    def test_stage_companion_files_and_publish_dot_error_wrapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(FormalGateError,
                                        r"Failed to stage Phase-2"):
                stage_companion_files(
                    root / "nonexistent_dir",
                    module_name="M",
                    tla_text="---- MODULE M ----\n====",
                    cfg_text="INIT Init\n",
                    mod_paths={"Dep": root / "missing_dep.tla"},
                    root_name="M",
                )
            staged = root / "stage_graph"
            Path(f"{staged}.dot").write_text("digraph {}", encoding="utf-8")
            with mock.patch("lib.formal.tlc_io.shutil.move",
                            side_effect=OSError("disk full")):
                with self.assertRaisesRegex(FormalGateError,
                                            r"Failed to publish"):
                    publish_staged_dot(staged, root / "final.dot")


class TlcRunnerSingleTest(unittest.TestCase):
    """Covers `TlcRunner.run_single` flows, flag bans, and staged `.dot`."""

    def test_run_single_passes_and_publishes_auto_suffixed_dot(self) -> None:

        def handler(call: FakeProcessCall) -> ProcessResult:
            staged = _dump_dot_arg(call.args)
            self.assertIsNotNone(staged)
            # Simulate real TLC2 auto-appending `.dot` when suffix missing.
            Path(f"{staged}.dot").write_text("digraph G {}", encoding="utf-8")
            return ProcessResult(args=call.args,
                                 returncode=TLC_EXIT_OK,
                                 stdout=_OK_FAST_STDOUT)

        fake = _fake_for(handler)
        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "lib"
            lib_dir.mkdir()
            tla = _write(root, "CounterF.tla", _BASIC_FIXED)
            cfg = _write(root, "CounterF.cfg", _BASIC_CFG)
            dot_out = root / "sub" / "graph_no_ext"
            res = runner.run_single(tla,
                                    cfg,
                                    module_search_paths=[lib_dir],
                                    dump_dot_path=dot_out,
                                    extra_tlc_args=["-nowarning"],
                                    workers="auto",
                                    timeout_sec=10.0)
            self.assertTrue(res.passed)
            self.assertEqual(res.dot_path, str(dot_out.resolve()))
            self.assertTrue(dot_out.is_file())
            self.assertEqual(res.distinct_states, 3)
            self.assertEqual(res.depth, 3)
            self.assertEqual(res.all_variables, ("x",))
            with self.assertRaises(FrozenInstanceError):
                res.passed = False  # type: ignore[misc]
        args = fake.calls[0].args
        self.assertTrue(any(a.startswith("-DTLA-Library=") for a in args))
        self.assertIn("-nowarning", args)
        self.assertEqual(args[args.index("-workers") + 1], "auto")

    def test_run_single_does_not_overwrite_existing_dot_on_failure(
            self) -> None:

        def handler(call: FakeProcessCall) -> ProcessResult:
            staged = _dump_dot_arg(call.args)
            assert staged is not None
            staged.write_text("digraph bad {}", encoding="utf-8")
            return ProcessResult(
                args=call.args,
                returncode=TLC_EXIT_OK,
                stdout="1 states generated, 1 distinct states found.\n"
                "The depth of the complete state graph search is 1.\n",
            )

        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=_fake_for(handler))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tla = _write(root, "CounterF.tla", _BASIC_FIXED)
            cfg = _write(root, "CounterF.cfg", _BASIC_CFG)
            existing = root / "keep.dot"
            existing.write_text("PREEXISTING", encoding="utf-8")
            with self.assertRaisesRegex(FormalGateError, r"vacuous"):
                runner.run_single(tla, cfg, dump_dot_path=existing)
            self.assertEqual(existing.read_text(encoding="utf-8"),
                             "PREEXISTING")

    def test_run_single_rejects_bad_args_and_managed_flags(self) -> None:
        fake = FakeProcessRunner()
        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tla = _write(root, "CounterF.tla", _BASIC_FIXED)
            cfg = _write(root, "CounterF.cfg", _BASIC_CFG)
            for bad_cov in (-1, True, "1"):
                with self.assertRaisesRegex(FormalGateError,
                                            r"coverage_interval_min"):
                    runner.run_single(
                        tla, cfg,
                        coverage_interval_min=bad_cov)  # type: ignore[arg-type]
            with self.assertRaisesRegex(FormalGateError, r"non-empty"):
                runner.run_single(tla, cfg, expect_violation="   ")
            with self.assertRaisesRegex(FormalGateError, r"Cannot combine"):
                runner.run_single(tla,
                                  cfg,
                                  expect_deadlock=True,
                                  allow_deadlock=True)
            with self.assertRaisesRegex(FormalGateError, r"'-deadlock'"):
                runner.run_single(tla, cfg, extra_tlc_args=["-deadlock"])
            for flag in ("-config", "-metadir", "-coverage", "-workers",
                         "-simulate", "-generate", "-depth", "-continue"):
                with self.assertRaisesRegex(FormalGateError,
                                            r"Overriding managed TLC flag"):
                    runner.run_single(tla, cfg, extra_tlc_args=[flag])
            with self.assertRaisesRegex(FormalGateError, r"timeout_sec"):
                runner.run_single(tla, cfg, timeout_sec=math.nan)
            with self.assertRaisesRegex(FormalGateError, r"timeout_sec"):
                runner.run_single(tla, cfg, timeout_sec=True)
            self.assertEqual(len(fake.calls), 0)

    def test_run_single_allow_deadlock_and_non_vacuous_disabled(self) -> None:
        fake = _fake_for(lambda c: ProcessResult(
            args=c.args,
            returncode=TLC_EXIT_OK,
            stdout="1 states generated, 1 distinct states found.\n",
        ))
        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tla = _write(root, "CounterF.tla", _BASIC_FIXED)
            cfg = _write(root, "CounterF.cfg", _BASIC_CFG)
            res = runner.run_single(tla,
                                    cfg,
                                    allow_deadlock=True,
                                    enforce_non_vacuous=False,
                                    dump_dot_path=root / "missing.dot")
            self.assertTrue(res.passed)
            self.assertIsNone(res.dot_path)
            self.assertIn("-deadlock", fake.calls[0].args)

        fail_runner = TlcRunner(
            java_bin="/opt/java",
            tla2tools_jar="/opt/tla2tools.jar",
            runner=_fake_for(lambda c: ProcessResult(
                args=c.args, returncode=TLC_EXIT_SAFETY, stdout="error")),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tla = _write(root, "CounterF.tla", _BASIC_FIXED)
            cfg = _write(root, "CounterF.cfg", _BASIC_CFG)
            with self.assertRaisesRegex(FormalGateError, r"rc=12"):
                fail_runner.run_single(tla, cfg, enforce_non_vacuous=False)

    def test_run_single_expect_violation_and_cfg_safety(self) -> None:
        fake = _fake_for(lambda c: ProcessResult(
            args=c.args,
            returncode=TLC_EXIT_SAFETY,
            stdout=_BUGGY_SAFE_FAIL,
        ))
        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tla = _write(root, "CounterB.tla", _BASIC_BUGGY)
            cfg = _write(root, "CounterB.cfg", _BASIC_CFG)
            res = runner.run_single(tla, cfg, expect_violation="Safe")
            self.assertEqual(res.matched_target, "Safe")

            bad_cfg = _write(root, "View.cfg", f"{_BASIC_CFG}VIEW MyView\n")
            with self.assertRaisesRegex(FormalGateError, r"VIEW"):
                runner.run_single(tla, bad_cfg)


class TlcRunnerDifferentialTest(unittest.TestCase):
    """Covers `TlcRunner.run_differential` fast-pass, Phase-2, & guards."""

    def test_differential_fast_pass_by_module_name_dispatch(self) -> None:

        def handler(call: FakeProcessCall) -> ProcessResult:
            tla_name = Path(call.args[-1]).name
            if tla_name == "CounterB.tla":
                return ProcessResult(args=call.args,
                                     returncode=TLC_EXIT_SAFETY,
                                     stdout=_BUGGY_SAFE_FAIL)
            if tla_name == "CounterF.tla":
                staged = _dump_dot_arg(call.args)
                if staged is not None:
                    staged.write_text("digraph ok {}", encoding="utf-8")
                return ProcessResult(args=call.args,
                                     returncode=TLC_EXIT_OK,
                                     stdout=_OK_FAST_STDOUT)
            raise AssertionError(f"Unexpected TLC file: {tla_name}")

        fake = _fake_for(handler)
        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bt = _write(root, "CounterB.tla", _BASIC_BUGGY)
            bc = _write(root, "CounterB.cfg", _BASIC_CFG)
            ft = _write(root, "CounterF.tla", _BASIC_FIXED)
            fc = _write(root, "CounterF.cfg", _BASIC_CFG)
            dot_out = root / "fixed.dot"
            res = runner.run_differential(buggy_tla=bt,
                                          buggy_cfg=bc,
                                          fixed_tla=ft,
                                          fixed_cfg=fc,
                                          target="Safe",
                                          dump_dot_path=dot_out)
            self.assertTrue(res.passed)
            self.assertIsNone(res.companion)
            self.assertEqual(res.target, "Safe")
            self.assertEqual(res.coverage_check.quantifier_mode,
                             QuantifierMode.ALL)
            self.assertEqual(len(fake.calls), 2)
            self.assertEqual(res.fixed.dot_path, str(dot_out.resolve()))
            self.assertTrue(dot_out.is_file())
            self.assertIsNotNone(res.env_parity)

    def test_differential_phase2_companion_with_instance_and_search_dir(
            self) -> None:
        seen_companion_tla: list[str] = []
        seen_companion_libs: list[str] = []

        def handler(call: FakeProcessCall) -> ProcessResult:
            tla_path = Path(call.args[-1])
            if _is_companion_cfg(call.args):
                seen_companion_tla.append(tla_path.read_text(encoding="utf-8"))
                for arg in call.args:
                    if arg.startswith("-DTLA-Library="):
                        seen_companion_libs.append(arg)
                self.assertTrue((tla_path.parent / "SubMod.tla").is_file())
                return ProcessResult(args=call.args,
                                     returncode=TLC_EXIT_OK,
                                     stdout=_COMPANION_OK_STDOUT)
            if tla_path.name == "CounterB.tla":
                return ProcessResult(args=call.args,
                                     returncode=TLC_EXIT_SAFETY,
                                     stdout=_BUGGY_SAFE_FAIL)
            return ProcessResult(args=call.args,
                                 returncode=TLC_EXIT_OK,
                                 stdout=_OK_BACKEDGE_STDOUT)

        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=_fake_for(handler))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            shared.mkdir()
            _write(
                shared, "SubMod.tla",
                "---- MODULE SubMod ----\nVARIABLE x\nSubSafe == x <= 2\n====\n"
            )
            bt = _write(
                root, "CounterB.tla",
                "---- MODULE CounterB ----\nEXTENDS Naturals\nVARIABLE x\n"
                "S == INSTANCE SubMod\n"
                "Init == x = 0\nInc == x < 4 /\\ x' = x + 1\n"
                "Reset == x = 4 /\\ x' = 0\nNext == Inc \\/ Reset\n"
                "Spec == Init /\\ [][Next]_x\nSafe == S!SubSafe\n====\n")
            ft = _write(
                root, "CounterF.tla",
                "---- MODULE CounterF ----\nEXTENDS Naturals\nVARIABLE x\n"
                "S == INSTANCE SubMod\n"
                "Init == x = 0\nInc == x < 2 /\\ x' = x + 1\n"
                "Reset == x = 2 /\\ x' = 0\nNext == Inc \\/ Reset\n"
                "Spec == Init /\\ [][Next]_x\nSafe == S!SubSafe\n====\n")
            cfg = _write(root, "Counter.cfg", _BASIC_CFG)
            res = runner.run_differential(
                buggy_tla=bt,
                buggy_cfg=cfg,
                fixed_tla=ft,
                fixed_cfg=cfg,
                target="Safe",
                module_search_paths=[shared],
            )
            self.assertTrue(res.passed)
            self.assertIsNotNone(res.companion)
            self.assertIn("_Progress_0", seen_companion_tla[0])
            self.assertTrue(seen_companion_libs)
            self.assertIn(str(shared.resolve()), seen_companion_libs[0])
            self.assertIn(str(root.resolve()), seen_companion_libs[0])

    def test_differential_companion_failure_preserves_existing_dot(
            self) -> None:

        def handler(call: FakeProcessCall) -> ProcessResult:
            if _is_companion_cfg(call.args):
                return ProcessResult(
                    args=call.args,
                    returncode=255,
                    stdout="Error: Semantic error during companion run.\n",
                )
            if Path(call.args[-1]).name == "CounterB.tla":
                return ProcessResult(args=call.args,
                                     returncode=TLC_EXIT_SAFETY,
                                     stdout=_BUGGY_SAFE_FAIL)
            staged = _dump_dot_arg(call.args)
            if staged is not None:
                staged.write_text("digraph staged {}", encoding="utf-8")
            return ProcessResult(args=call.args,
                                 returncode=TLC_EXIT_OK,
                                 stdout=_OK_BACKEDGE_STDOUT)

        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=_fake_for(handler))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bt = _write(root, "CounterB.tla", _BASIC_BUGGY)
            bc = _write(root, "CounterB.cfg", _BASIC_CFG)
            ft = _write(root, "CounterF.tla", _BASIC_FIXED)
            fc = _write(root, "CounterF.cfg", _BASIC_CFG)
            dot_out = root / "existing.dot"
            dot_out.write_text("ORIGINAL", encoding="utf-8")
            with self.assertRaisesRegex(FormalGateError,
                                        r"Phase-2 companion check failed"):
                runner.run_differential(buggy_tla=bt,
                                        buggy_cfg=bc,
                                        fixed_tla=ft,
                                        fixed_cfg=fc,
                                        target="Safe",
                                        dump_dot_path=dot_out)
            self.assertEqual(dot_out.read_text(encoding="utf-8"), "ORIGINAL")

    def test_differential_deadlock_assert_and_validation_guards(self) -> None:

        def dl_handler(call: FakeProcessCall) -> ProcessResult:
            if Path(call.args[-1]).name == "CounterB.tla":
                return ProcessResult(
                    args=call.args,
                    returncode=TLC_EXIT_DEADLOCK,
                    stdout="Error: Deadlock reached.\n"
                    "The behavior up to this point is:\nState 1: x = 0\n",
                )
            return ProcessResult(args=call.args,
                                 returncode=TLC_EXIT_OK,
                                 stdout=_OK_FAST_STDOUT)

        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=_fake_for(dl_handler))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bt = _write(root, "CounterB.tla", _BASIC_BUGGY)
            bc = _write(root, "CounterB.cfg", _BASIC_CFG)
            ft = _write(root, "CounterF.tla", _BASIC_FIXED)
            fc = _write(root, "CounterF.cfg", _BASIC_CFG)

            with self.assertRaisesRegex(FormalGateError, r"Cannot combine"):
                runner.run_differential(buggy_tla=bt,
                                        buggy_cfg=bc,
                                        fixed_tla=ft,
                                        fixed_cfg=fc,
                                        expect_deadlock=True,
                                        allow_deadlock=True)
            with self.assertRaisesRegex(FormalGateError,
                                        r"requires a non-empty `target`"):
                runner.run_differential(buggy_tla=bt,
                                        buggy_cfg=bc,
                                        fixed_tla=ft,
                                        fixed_cfg=fc,
                                        target="   ")
            with self.assertRaisesRegex(FormalGateError, r"timeout_sec"):
                runner.run_differential(buggy_tla=bt,
                                        buggy_cfg=bc,
                                        fixed_tla=ft,
                                        fixed_cfg=fc,
                                        target="Safe",
                                        timeout_sec=math.inf)
            res = runner.run_differential(buggy_tla=bt,
                                          buggy_cfg=bc,
                                          fixed_tla=ft,
                                          fixed_cfg=fc,
                                          expect_deadlock=True,
                                          enforce_env_parity=False,
                                          workers=1,
                                          timeout_sec=5.0)
            self.assertEqual(res.target, "DEADLOCK")
            self.assertIsNone(res.env_parity)

        def assert_handler(call: FakeProcessCall) -> ProcessResult:
            cfg_name = Path(call.args[call.args.index("-config") + 1]).name
            if cfg_name == "Bug.cfg":
                return ProcessResult(
                    args=call.args,
                    returncode=TLC_EXIT_ASSERT_INV,
                    stdout='Error: The first argument of Assert evaluated to '
                    'FALSE; the second argument was: "bad_token"\n',
                )
            return ProcessResult(args=call.args,
                                 returncode=TLC_EXIT_OK,
                                 stdout=_OK_FAST_STDOUT)

        a_runner = TlcRunner(java_bin="/opt/java",
                             tla2tools_jar="/opt/tla2tools.jar",
                             runner=_fake_for(assert_handler))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tla = _write(root, "CounterF.tla", _BASIC_FIXED)
            bc = _write(root, "Bug.cfg", _BASIC_CFG)
            fc = _write(root, "Fix.cfg", _BASIC_CFG)
            res_a = a_runner.run_differential(buggy_tla=tla,
                                              buggy_cfg=bc,
                                              fixed_tla=tla,
                                              fixed_cfg=fc,
                                              target="bad_token",
                                              require_target_in_cfg=False)
            self.assertEqual(res_a.buggy.matched_target, "bad_token")

    def test_differential_liveness_and_env_parity_tampering(self) -> None:
        live_fail = ("Error: Temporal properties were violated.\n"
                     "Property Live is violated.\n"
                     "The following behavior constitutes a counter-example:\n"
                     "State 1: x = 0\n"
                     "State 2: x = 0\n")
        runner = TlcRunner(
            java_bin="/opt/java",
            tla2tools_jar="/opt/tla2tools.jar",
            runner=_fake_for(lambda c: ProcessResult(
                args=c.args,
                returncode=TLC_EXIT_LIVENESS
                if Path(c.args[-1]).name == "CounterB.tla" else TLC_EXIT_OK,
                stdout=live_fail
                if Path(c.args[-1]).name == "CounterB.tla" else _OK_FAST_STDOUT,
            )),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bt = _write(root, "CounterB.tla",
                        _BASIC_BUGGY.replace("====", "Live == <>(x = 2)\n===="))
            ft_bad = _write(
                root, "CounterF.tla",
                _BASIC_FIXED.replace("Safe == x <= 2", "Safe == TRUE").replace(
                    "====", "Live == <>(x = 2)\n===="))
            cfg = _write(root, "Counter.cfg", f"{_BASIC_CFG}PROPERTY Live\n")
            with self.assertRaisesRegex(FormalGateError,
                                        r"Shared environment operator.*Safe"):
                runner.run_differential(buggy_tla=bt,
                                        buggy_cfg=cfg,
                                        fixed_tla=ft_bad,
                                        fixed_cfg=cfg,
                                        target="Live")
            ft_ok = _write(
                root, "CounterF.tla",
                _BASIC_FIXED.replace("====", "Live == <>(x = 2)\n===="))
            res = runner.run_differential(buggy_tla=bt,
                                          buggy_cfg=cfg,
                                          fixed_tla=ft_ok,
                                          fixed_cfg=cfg,
                                          target="Live")
            self.assertEqual(res.buggy.matched_target, "Live")

    def test_differential_deleted_disjunct_per_var_companion(self) -> None:

        def handler(call: FakeProcessCall) -> ProcessResult:
            if _is_companion_cfg(call.args):
                tla_text = Path(call.args[-1]).read_text(encoding="utf-8")
                self.assertIn("(x' /= x)", tla_text)
                self.assertIn("(y' /= y)", tla_text)
                return ProcessResult(
                    args=call.args,
                    returncode=TLC_EXIT_OK,
                    stdout="The coverage statistics at 2026-11-20 00:00:00\n"
                    "<_Progress_0 line 12, col 1 to line 12, col 12 of module Fix>: 0:1\n"
                    "<_Progress_1 line 13, col 1 to line 13, col 12 of module Fix>: 0:1\n"
                    "End of statistics.\n"
                    "4 states generated, 3 distinct states found.\n"
                    "The depth of the complete state graph search is 2.\n",
                )
            if Path(call.args[-1]).name == "Bug.tla":
                return ProcessResult(args=call.args,
                                     returncode=TLC_EXIT_SAFETY,
                                     stdout=_BUGGY_SAFE_FAIL)
            return ProcessResult(
                args=call.args,
                returncode=TLC_EXIT_OK,
                stdout="The coverage statistics at 2026-11-20 00:00:00\n"
                "<StepBoth line 5, col 1 to line 5, col 9 of module Fix>: 1:1\n"
                "End of statistics.\n"
                "4 states generated, 3 distinct states found.\n"
                "The depth of the complete state graph search is 2.\n",
            )

        runner = TlcRunner(java_bin="/opt/java",
                           tla2tools_jar="/opt/tla2tools.jar",
                           runner=_fake_for(handler))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bug = _write(
                root, "Bug.tla",
                "---- MODULE Bug ----\nVARIABLE x, y\nInit == x = 0 /\\ y = 0\n"
                "Bad == x' = 5 /\\ y' = 5\n"
                "StepBoth == x = 0 /\\ x' = 1 /\\ y' = 1\n"
                "Next == Bad \\/ StepBoth\nSafe == x <= 1\n====\n")
            fix = _write(
                root, "Fix.tla",
                "---- MODULE Fix ----\nVARIABLE x, y\nInit == x = 0 /\\ y = 0\n"
                "StepBoth == x = 0 /\\ x' = 1 /\\ y' = 1\n"
                "Next == StepBoth\nSafe == x <= 1\n====\n")
            cfg = _write(root, "M.cfg",
                         "INIT Init\nNEXT Next\nINVARIANT Safe\n")
            res = runner.run_differential(buggy_tla=bug,
                                          buggy_cfg=cfg,
                                          fixed_tla=fix,
                                          fixed_cfg=cfg,
                                          target="Safe")
            self.assertTrue(res.passed)
            self.assertIsNotNone(res.companion)
            self.assertEqual(res.coverage_check.quantifier_mode,
                             QuantifierMode.ANY)

    def test_bot_review_regressions_and_utf8_unicode_paths(self) -> None:
        from lib.formal.tlc_ast import parse_tla_module
        from lib.formal.tlc_cfg import parse_tlc_cfg
        from lib.formal.tlc_disjuncts import decompose_next_disjuncts
        from lib.formal.tlc_lexer import strip_tla_comments
        from lib.formal.tlc_module_graph import (
            collect_all_operators,
            resolve_spec_init_next,
        )
        from lib.formal.tlc_output import TlcViolationKind, parse_tlc_output
        from lib.formal.tlc_spec_analysis import analyze_differential_impact
        from lib.formal.tlc_verdict import verify_expected_violation

        # 1. Cross-module LOCAL helper guard in decompose_next_disjuncts.
        base_mod = parse_tla_module(
            "---- MODULE Base ----\nVARIABLE x\n"
            "LOCAL Helper == x = 0\n"
            "BaseNext == (Helper /\\ x' = 1) \\/ (x = 1 /\\ x' = 0)\n====\n",
            source_name="Base.tla",
        )
        root_mod = parse_tla_module(
            "---- MODULE Root ----\nEXTENDS Base\nInit == x = 0\n"
            "Next == BaseNext\nSafe == x <= 1\n====\n",
            source_name="Root.tla",
        )
        mods = {"Base": base_mod, "Root": root_mod}
        merged = collect_all_operators("Root", mods)
        disj = decompose_next_disjuncts(
            "Next", merged, frozenset({"x"}), root_module="Root")
        self.assertEqual(len(disj), 1)
        self.assertEqual(disj[0].body, "BaseNext")
        cfg_ext = parse_tlc_cfg("INIT Init\nNEXT BaseNext\nINVARIANT Safe\n")
        root_ext_b = parse_tla_module(
            "---- MODULE RootB ----\nEXTENDS Base\nInit == x = 0\nSafe == x <= 1\n====\n",
            source_name="RootB.tla",
        )
        imp = analyze_differential_impact(
            {"Base": base_mod, "RootB": root_ext_b}, cfg_ext,
            {"Base": base_mod, "RootB": root_ext_b}, cfg_ext,
            buggy_root_module="RootB",
            fixed_root_module="RootB",
        )
        self.assertEqual(len(imp.fixed_disjuncts), 1)
        self.assertEqual(imp.fixed_disjuncts[0].body, "BaseNext")

        # 2. Indented outer & nested MODULE headers / trailing prose blanking.
        indented = (
            "  ---- MODULE Outer ----\n"
            "  VARIABLE x\n"
            "  ---- MODULE Inner ----\n"
            "  Foo == 1\n"
            "  ====\n"
            "  Bar == 2\n"
            "  ====\n"
            "  Trailing prose should be blanked\n"
        )
        stripped = strip_tla_comments(indented, stop_at_module_end=True)
        self.assertIn("Bar == 2", stripped)
        self.assertNotIn("Trailing prose", stripped)
        outer_mod = parse_tla_module(indented, source_name="Outer.tla")
        self.assertIn("Bar", outer_mod.operators)

        # 3. Strict SPECIFICATION conjuncts reject inline guard/constraint.
        spec_mod = parse_tla_module(
            "---- MODULE Sp ----\nVARIABLE x\nInit == x = 0\nNext == x' = 1\n"
            "BadBox == Init /\\ [][Next /\\ x' <= 2]_x\n"
            "BadInit == (Init /\\ x = 0) /\\ [][Next]_x\n"
            "Good == Init /\\ [][Next]_x /\\ WF_x(Next)\n"
            "GoodForall == Init /\\ [][Next]_x /\\ \\A p \\in {1} : WF_x(Next)\n====\n",
            source_name="Sp.tla",
        )
        for bad in ("BadBox", "BadInit"):
            with self.assertRaises(FormalGateError):
                resolve_spec_init_next(
                    parse_tlc_cfg(f"SPECIFICATION {bad}\n"),
                    spec_mod.operators)
        self.assertEqual(
            resolve_spec_init_next(
                parse_tlc_cfg("SPECIFICATION Good\n"), spec_mod.operators),
            ("Init", "Next"))
        self.assertEqual(
            resolve_spec_init_next(
                parse_tlc_cfg("SPECIFICATION GoodForall\n"), spec_mod.operators),
            ("Init", "Next"))

        # 4. Initial-state PROPERTY violation sets has_counterexample_trace.
        prop_out = (
            "Error: Property P is violated by the initial state:\n"
            "x = 0\n"
            "Finished in 00s\n"
        )
        parsed_p = parse_tlc_output(prop_out, "", returncode=12)
        self.assertEqual(parsed_p.violated_kind,
                         TlcViolationKind.ACTION_PROPERTY)
        self.assertTrue(parsed_p.has_counterexample_trace)
        self.assertEqual(
            verify_expected_violation(
                parsed_p, parse_tlc_cfg("INIT Init\nNEXT Next\nPROPERTY P\n"),
                target="P"),
            "P")

        # 5. Parse/runtime error surface retains SANY/error lines.
        sany_parsed = parse_tlc_output(
            "***Parse Error***\nError: Could not parse module.\n",
            "", returncode=150)
        with self.assertRaises(FormalGateError) as ctx_err:
            verify_expected_violation(
                sany_parsed, parse_tlc_cfg("INIT Init\nNEXT Next\n"),
                target="Safe", label="SANY")
        self.assertIn("Parse Error", str(ctx_err.exception))

        # 6. Cross-platform UTF-8 / non-ASCII paths, literals, comments.
        u_src = (
            "---- MODULE UniSpec ----\n"
            "(* 注释 测试_🚀_é *)\n"
            "VARIABLE x\n"
            "Msg == \"测试_🚀_é\"\n"
            "Init == x = 0\n"
            "Next == x' = 1 \\* 行注释 测试_🚀_é\n"
            "====\n"
            "trailing 测试_🚀_é\n"
        )
        u_mod = parse_tla_module(u_src, source_name="测试_🚀_é.tla")
        self.assertEqual(u_src[u_mod.end_marker_offset:u_mod.end_marker_offset + 4],
                         "====")
        with tempfile.TemporaryDirectory(prefix="tla_测试_🚀_é_") as td:
            root = Path(td) / "sub_测试_🚀_é"
            root.mkdir()
            inc = Path(td) / "mod_测试_🚀_é"
            inc.mkdir()
            _write(inc, "Inc.tla", "---- MODULE Inc ----\nC == 1\n====\n")
            tla = _write(
                root, "M.tla",
                "---- MODULE M ----\nEXTENDS Inc\nVARIABLE x\n"
                "(* 测试_🚀_é *)\nInit == x = 0\n"
                "Next == (x = 0 /\\ x' = C) \\/ (x = 1 /\\ x' = 0)\n"
                "Safe == x <= 1\n====\n")
            cfg = _write(root, "M_测试_🚀_é.cfg",
                         "INIT Init\nNEXT Next\nINVARIANT Safe\n")
            dot_out = root / "dump_测试_🚀_é.dot"
            def _handle_uni(call: FakeProcessCall) -> ProcessResult:
                staged = _dump_dot_arg(call.args)
                if staged is not None:
                    staged.write_text("digraph G { a -> b; }\n", encoding="utf-8")
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout=("4 states generated, 2 distinct states found.\n"
                            "The depth of the complete state graph search is 2.\n"
                            "Finished in 00s\n"),
                    stderr="",
                    duration_sec=0.01,
                    timed_out=False,
                )
            fake = _fake_for(_handle_uni)
            jar = Path(td) / "fake_测试_🚀_é.jar"
            jar.write_bytes(b"jar")
            runner = TlcRunner(runner=fake, java_bin="/opt/java",
                               tla2tools_jar=jar)
            res = runner.run_single(tla, cfg,
                                    module_search_paths=(inc,),
                                    dump_dot_path=dot_out)
            self.assertTrue(res.passed)
            self.assertTrue(dot_out.exists())


if __name__ == "__main__":
    unittest.main()
