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
"""Unit tests covering `SmtRunner`, `LibZ3Adapter`, and verdict parsing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import tempfile
import threading
import unittest

from core.errors import FormalGateError
from core.process import FakeProcessRunner
from core.process_group import TIMEOUT_EXIT_CODE
from lib.formal import smt_libz3_adapter
from lib.formal import smt_queries
from lib.formal import smt_runner
from lib.formal import smt_runner_flows
from lib.formal import smt_runner_types
from lib.formal.smt_libz3_adapter import LibZ3Adapter
from lib.formal.smt_runner import (
    STATUS_COUNTEREXAMPLE,
    STATUS_INCONCLUSIVE,
    STATUS_REJECTED,
    STATUS_VERIFIED,
    SmtRunner,
    normalize_logic_for_cross_version,
    parse_smt_verdict_lines,
)
from lib.formal.smt_syntax_oracle import SmtDifferentialPair

_BUGGY_SRC = """
(set-logic ALL)
(declare-const s Int)
(declare-const d Int)
(declare-const s_next Int)
(define-fun step ((cur Int) (delta Int)) Int (- cur delta))
(assert (>= s 0))
(assert (> d 0))
(assert (= s_next (step s d)))
(check-sat)
(assert (not (> s_next s)))
(check-sat)
"""

_FIXED_SRC = """
(set-logic ALL)
(declare-const s Int)
(declare-const d Int)
(declare-const s_next Int)
(define-fun step ((cur Int) (delta Int)) Int (+ cur delta))
(assert (>= s 0))
(assert (> d 0))
(assert (= s_next (step s d)))
(check-sat)
(assert (not (> s_next s)))
(check-sat)
"""

_RESET_BUGGY = """
(set-logic ALL)
(declare-datatype St ((Idle) (Busy) (Err)))
(declare-const st St)
(declare-const st_next St)
(define-fun reset ((cur St)) St cur)
(assert (distinct st Idle))
(assert (= st_next (reset st)))
(check-sat)
(assert (not (= st_next Idle)))
(check-sat)
"""

_RESET_FIXED = _RESET_BUGGY.replace("St cur)", "St Idle)")

_EQUIV_SRC = """
(set-logic ALL)
(declare-const a Int)
(declare-const b Int)
(define-fun old_step ((x Int) (y Int)) Int (ite (> x y) (+ x y) (+ y x)))
(define-fun new_step ((p Int) (q Int)) Int (+ q p))
(assert (>= a 0))
(check-sat)
(assert (distinct (old_step a b) (new_step a b)))
(check-sat)
"""

_BOUND_EQUIV_SRC = """
(set-logic ALL)
(declare-const a Int)
(declare-const b Int)
(declare-const out_o Int)
(declare-const out_n Int)
(define-fun old_step ((x Int) (y Int)) Int (+ x (+ y 1)))
(define-fun new_step ((p Int) (q Int)) Int (+ (+ p 1) q))
(assert (>= a 0))
(assert (= out_o (old_step a b)))
(assert (= out_n (new_step a b)))
(check-sat)
(assert (distinct out_o out_n))
(check-sat)
"""


class _FakeFn:
    """Callable slot mimicking a `ctypes` CDLL exported C function."""

    def __init__(self, impl: Callable[..., object]) -> None:
        self._impl = impl
        self.argtypes: object = None
        self.restype: object = None

    def __call__(self, *args: object) -> object:
        return self._impl(*args)


class _FakeZ3Lib:
    """Hermetic in-memory fake for `libz3.so.4` `ctypes.CDLL` handles."""

    def __init__(
        self,
        outputs: list[bytes | str | None],
        *,
        null_cfg: bool = False,
        null_ctx: bool = False,
        cb_error: int | None = None,
        final_error: int = 0,
        error_msg: bytes = b"synthetic error",
        wait_for_interrupt: bool = False,
        eval_exc: Exception | None = None,
        with_version: bool = True,
        with_global_param: bool = True,
        with_global_param_get: bool = True,
    ) -> None:
        self._outputs = list(outputs)
        self._err_cb: Callable[[int, int], None] | None = None
        self._interrupt_ev = threading.Event()
        self.params: list[tuple[bytes, bytes]] = []
        self.global_params: list[tuple[bytes, bytes]] = []
        self.global_state: dict[bytes, bytes] = {
            b"memory_max_size": b"0",
            b"rlimit": b"0",
        }
        self.del_cfg_count = 0
        self.del_ctx_count = 0
        self.interrupted = 0
        self.scripts: list[bytes] = []

        self.Z3_mk_config = _FakeFn(lambda: 0 if null_cfg else 101)
        self.Z3_del_config = _FakeFn(
            lambda _cfg: setattr(self, "del_cfg_count", self.del_cfg_count + 1))
        self.Z3_set_param_value = _FakeFn(lambda _cfg, k, v: self.params.append(
            (k, v)))
        self.Z3_mk_context = _FakeFn(lambda _cfg: 0 if null_ctx else 202)
        self.Z3_del_context = _FakeFn(
            lambda _ctx: setattr(self, "del_ctx_count", self.del_ctx_count + 1))

        def _interrupt(_ctx: int) -> None:
            self.interrupted += 1
            self._interrupt_ev.set()

        self.Z3_interrupt = _FakeFn(_interrupt)
        self.Z3_set_error_handler = _FakeFn(
            lambda _ctx, cb: setattr(self, "_err_cb", cb))
        self.Z3_get_error_code = _FakeFn(lambda _ctx: final_error)
        self.Z3_get_error_msg = _FakeFn(lambda _ctx, _code: error_msg)

        def _eval(_ctx: int, payload: bytes) -> bytes | str | None:
            self.scripts.append(payload)
            if eval_exc is not None:
                raise eval_exc
            if wait_for_interrupt:
                # Deterministic block released immediately by Z3_interrupt.
                self._interrupt_ev.wait(timeout=2.0)
            if cb_error is not None and self._err_cb is not None:
                self._err_cb(_ctx, cb_error)
            return self._outputs.pop(0) if self._outputs else b""

        self.Z3_eval_smtlib2_string = _FakeFn(_eval)
        if with_global_param:

            def _set_gp(k: bytes, v: bytes) -> None:
                self.global_params.append((k, v))
                self.global_state[k] = v

            self.Z3_global_param_set = _FakeFn(_set_gp)
        if with_global_param_get:

            def _get_gp(k: bytes, ptr: object) -> bool:
                if k not in self.global_state:
                    return False
                ptr._obj.value = self.global_state[
                    k]  # type: ignore[attr-defined]
                return True

            self.Z3_global_param_get = _FakeFn(_get_gp)
        if with_version:

            def _ver(a: object, b: object, c: object, d: object) -> None:
                a._obj.value = 4  # type: ignore[attr-defined]
                b._obj.value = 13  # type: ignore[attr-defined]
                c._obj.value = 3  # type: ignore[attr-defined]
                d._obj.value = 0  # type: ignore[attr-defined]

            self.Z3_get_version = _FakeFn(_ver)


class SmtVerdictParserTest(unittest.TestCase):
    """Tests strict raw stdout/stderr parsing and policy markers."""

    def test_module_markers_forbid_toolchain_import(self) -> None:
        for mod in (
                smt_runner_types,
                smt_runner_flows,
                smt_libz3_adapter,
                smt_runner,
        ):
            self.assertEqual(
                getattr(mod, "__FORBIDDEN_DOTTED_IMPORTS__", ()),
                ("lib.formal.toolchains",),
            )
        self.assertTrue(smt_runner_types.__PURE_ZERO_IO__)
        self.assertTrue(smt_runner_flows.__PURE_ZERO_IO__)
        self.assertIs(
            smt_runner_types.DEFAULT_AUXILIARY_LOGIC,
            smt_queries.DEFAULT_AUXILIARY_LOGIC,
        )

    def test_valid_verdict_lines_and_comment_stripping(self) -> None:
        out = "\r\n; benign comment 测试_🚀_é\nsat\r\n\nunsat\n; trailing\n"
        self.assertEqual(
            parse_smt_verdict_lines(out, "", expected_count=2),
            ("sat", "unsat"),
        )
        self.assertEqual(
            parse_smt_verdict_lines("unknown\n", "", expected_count=1),
            ("unknown",),
        )

    def test_detects_error_and_unsupported_before_stripping_comments(
            self) -> None:
        cases = (
            ('(error "bad type")\nsat\nunsat\n', "", r"emitted error"),
            ('( error "spaced")\nsat\nunsat\n', "", r"emitted error"),
            ('; (error "commented")\nsat\nunsat\n', "", r"emitted error"),
            ("sat\nunsat\n", '(error "line 1 column 1: fail")',
             r"emitted error"),
            ("sat\nunsat\n", '(  error "whitespace after paren")',
             r"emitted error"),
            ("; ignoring unsupported logic QF_BVDT\nsat\nunsat\n", "",
             r"(?s)reported 'unsupported'.*QF_BVDT"),
            ("sat\nunsat\n", "; ignoring unsupported logic HORN_BOGUS",
             r"(?s)reported 'unsupported'.*HORN_BOGUS"),
            ("success\nsat\nunsat\n", "",
             r"Malformed SMT stdout line 'success'"),
            ("sat\nunsat\nsat\n", "",
             r"emitted 3 verdict line\(s\).*expected exact count 2"),
            ("sat\n", "",
             r"emitted 1 verdict line\(s\).*expected exact count 2"),
            ("bogus\n", "", r"Malformed SMT stdout line 'bogus'"),
        )
        for out, err, pat in cases:
            with self.subTest(out=out, err=err):
                with self.assertRaisesRegex(FormalGateError, pat):
                    parse_smt_verdict_lines(out, err, expected_count=2)

    def test_normalize_logic_for_cross_version_ast_based(self) -> None:
        self.assertEqual(
            normalize_logic_for_cross_version(
                "(set-logic QF_BVDT)\n(check-sat)"),
            "(set-logic ALL)\n(check-sat)",
        )
        self.assertEqual(
            normalize_logic_for_cross_version("(|set-logic| LIA)\n(check-sat)"),
            "(set-logic ALL)\n(check-sat)",
        )
        self.assertEqual(
            normalize_logic_for_cross_version("(check-sat)"),
            "(set-logic ALL)\n(check-sat)",
        )
        # Comment lines with `(set-logic ...)` must not shadow the real command.
        commented = ("; note: (set-logic QF_LIA)\n"
                     "(set-logic ; inline comment\n QF_BVDT)\n"
                     "(check-sat)")
        self.assertEqual(
            normalize_logic_for_cross_version(commented),
            "(set-logic ALL)\n(check-sat)",
        )
        # Quoted spaces in logic name and duplicate `set-logic` collapsed.
        dup = "(set-logic |QF LIA|)\n(set-logic QF_BVDT)\n(check-sat)"
        self.assertEqual(
            normalize_logic_for_cross_version(dup),
            "(set-logic ALL)\n(check-sat)",
        )
        # String literal containing `(set-logic X)` stays intact.
        with_str = '(assert (= s "(set-logic X)"))\n(set-logic QF_BVDT)'
        self.assertEqual(
            normalize_logic_for_cross_version(with_str),
            '(assert (= s "(set-logic X)"))\n(set-logic ALL)',
        )

    def test_timeout_and_limit_validators(self) -> None:
        bad_timeouts: tuple[object, ...] = (
            0,
            -1.0,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            "10",
        )
        for val in bad_timeouts:
            with self.subTest(val=val):
                with self.assertRaisesRegex(FormalGateError,
                                            r"finite positive number"):
                    smt_runner_types.validate_timeout_sec(
                        val)  # type: ignore[arg-type]
        self.assertEqual(smt_runner_types.validate_timeout_sec(5), 5.0)
        bad_limits: tuple[tuple[object, str], ...] = (
            (0, r"positive integer or None"),
            (-5, r"positive integer or None"),
            (True, r"positive integer or None"),
            (False, r"positive integer or None"),
            (1.5, r"positive integer or None"),
            (0x1_0000_0000, r"exceeds uint32 maximum"),
        )
        for val, pat in bad_limits:
            with self.subTest(limit=val):
                with self.assertRaisesRegex(FormalGateError, pat):
                    smt_runner_types.validate_optional_uint_limit(
                        val,  # type: ignore[arg-type]
                        name="memory_max_mb",
                    )
        self.assertIsNone(
            smt_runner_types.validate_optional_uint_limit(None, name="rlimit"))
        self.assertEqual(
            smt_runner_types.validate_optional_uint_limit(512,
                                                          name="memory_max_mb"),
            512,
        )
        self.assertTrue(
            smt_runner_types.has_timeout_stdout_token(
                "; comment\nsat\ntimeout\n"))
        self.assertFalse(
            smt_runner_types.has_timeout_stdout_token("; timeout\nsat\n"))
        with self.assertRaisesRegex(FormalGateError, r"NUL byte"):
            smt_runner_types.encode_smt_utf8("(check-sat)\x00")
        with self.assertRaisesRegex(FormalGateError,
                                    r"invalid UTF-8/surrogate"):
            smt_runner_types.encode_smt_utf8("(check-sat)\ud800")


class LibZ3AdapterUnitTest(unittest.TestCase):
    """Hermetic unit tests for `LibZ3Adapter` ctypes lifecycle and cleanup."""

    def test_happy_eval_missing_version_limits_and_str_decode(self) -> None:
        fake = _FakeZ3Lib([b"sat\nunsat\n", None, "sat\n"], with_version=True)
        adapter = LibZ3Adapter(
            "/fake/libz3.so.4",
            cdll_loader=lambda _p: fake,
            memory_max_mb=512,
            rlimit=100_000,
        )
        self.assertEqual(adapter.library_path, "/fake/libz3.so.4")
        res = adapter.evaluate("(check-sat)\n(check-sat)\n", timeout_sec=2.5)
        self.assertEqual(res.stdout, "sat\nunsat\n")
        self.assertEqual(res.version, "4.13.3.0")
        self.assertEqual(res.error_codes, ())
        self.assertFalse(res.timed_out)
        self.assertEqual(fake.del_cfg_count, 1)
        self.assertEqual(fake.del_ctx_count, 1)
        self.assertEqual(
            fake.global_params,
            [
                (b"memory_max_size", b"512"),
                (b"rlimit", b"100000"),
                (b"rlimit", b"0"),
                (b"memory_max_size", b"0"),
            ],
        )
        self.assertEqual(fake.global_state[b"memory_max_size"], b"0")
        self.assertEqual(fake.global_state[b"rlimit"], b"0")
        self.assertEqual(
            fake.params,
            [(b"timeout", b"2500"), (b"rlimit", b"100000")],
        )
        # Cached load reuses the same handle cleanly and accepts None / str.
        res2 = adapter.evaluate("(check-sat)", timeout_sec=5_000_000.0)
        self.assertEqual(res2.stdout, "")
        # Timeout ms clamped cleanly to uint32 max.
        self.assertIn((b"timeout", b"4294967295"), fake.params)
        res3 = adapter.evaluate("(check-sat) ; 测试_🚀_é", timeout_sec=1.0)
        self.assertEqual(res3.stdout, "sat\n")
        self.assertIn("测试_🚀_é".encode("utf-8"), fake.scripts[-1])
        # Missing optional Z3_get_version / Z3_global_param_set stays safe.
        no_ver = _FakeZ3Lib(
            [b"sat\n"],
            with_version=False,
            with_global_param=False,
        )
        a2 = LibZ3Adapter(
            "/fake/libz3.so.4",
            cdll_loader=lambda _p: no_ver,
            memory_max_mb=256,
        )
        self.assertEqual(
            a2.evaluate("(check-sat)", timeout_sec=1.0).version, "unknown")
        # Missing Z3_global_param_get falls back to restoring b"0" cleanly.
        no_get = _FakeZ3Lib([b"sat\n"], with_global_param_get=False)
        no_get.global_state = {b"rlimit": b"99"}
        LibZ3Adapter(
            "/fake/libz3.so.4",
            cdll_loader=lambda _p: no_get,
            memory_max_mb=128,
            rlimit=500,
        ).evaluate("(check-sat)", timeout_sec=1.0)
        self.assertEqual(
            no_get.global_params[-2:],
            [(b"rlimit", b"0"), (b"memory_max_size", b"0")],
        )

    def test_error_callbacks_loader_failures_and_mid_call_cleanup(self) -> None:
        for bad_path in ("", "   ", "\t\n"):
            with self.assertRaisesRegex(FormalGateError, r"libz3_path"):
                LibZ3Adapter(bad_path)

        def _boom(_p: str) -> object:
            raise OSError("not found")

        bad_load = LibZ3Adapter("/missing/libz3.so.4", cdll_loader=_boom)
        with self.assertRaisesRegex(FormalGateError,
                                    r"Failed to load libz3 shared library"):
            bad_load.evaluate("(check-sat)", timeout_sec=1.0)

        missing_syms = LibZ3Adapter("/bad.so", cdll_loader=lambda _p: object())
        with self.assertRaisesRegex(FormalGateError, r"missing Z3 symbols"):
            missing_syms.evaluate("(check-sat)", timeout_sec=1.0)

        fake = _FakeZ3Lib([b"sat\n"])
        a = LibZ3Adapter("/fake.so", cdll_loader=lambda _p: fake)
        with self.assertRaisesRegex(FormalGateError, r"NUL byte"):
            a.evaluate("bad\x00script", timeout_sec=1.0)
        with self.assertRaisesRegex(FormalGateError,
                                    r"invalid UTF-8/surrogate"):
            a.evaluate("(check-sat)\ud800", timeout_sec=1.0)
        for bad_t in (0.0, float("nan"), float("inf"), True):
            with self.assertRaisesRegex(FormalGateError,
                                        r"finite positive number"):
                a.evaluate("(check-sat)",
                           timeout_sec=bad_t)  # type: ignore[arg-type]

        null_cfg = _FakeZ3Lib([], null_cfg=True)
        with self.assertRaisesRegex(FormalGateError,
                                    r"failed to allocate Z3_config"):
            LibZ3Adapter("/f.so", cdll_loader=lambda _p: null_cfg).evaluate(
                "(check-sat)", timeout_sec=1.0)

        null_ctx = _FakeZ3Lib([], null_ctx=True)
        with self.assertRaisesRegex(FormalGateError,
                                    r"failed to allocate Z3_context"):
            LibZ3Adapter("/f.so", cdll_loader=lambda _p: null_ctx).evaluate(
                "(check-sat)", timeout_sec=1.0)
        self.assertEqual(null_ctx.del_cfg_count, 1)

        # Mid-call exception MUST still invoke `Z3_del_context(ctx)` and
        # restore global `gparams`.
        crash_lib = _FakeZ3Lib([], eval_exc=RuntimeError("boom in eval"))
        with self.assertRaisesRegex(RuntimeError, r"boom in eval"):
            LibZ3Adapter(
                "/f.so",
                cdll_loader=lambda _p: crash_lib,
                memory_max_mb=64,
                rlimit=123,
            ).evaluate("(check-sat)", timeout_sec=1.0)
        self.assertEqual(crash_lib.del_cfg_count, 1)
        self.assertEqual(crash_lib.del_ctx_count, 1)
        self.assertEqual(crash_lib.global_state[b"memory_max_size"], b"0")
        self.assertEqual(crash_lib.global_state[b"rlimit"], b"0")

        err_lib = _FakeZ3Lib([b"sat\n"],
                             cb_error=4,
                             final_error=7,
                             error_msg=b"parser error")
        er = LibZ3Adapter("/f.so", cdll_loader=lambda _p: err_lib).evaluate(
            "(check-sat)", timeout_sec=1.0)
        self.assertEqual(er.error_codes, (4, 7))
        self.assertIn("Z3 error 4: parser error", er.stderr)
        self.assertIn("Z3 error 7: parser error", er.stderr)

    def test_timeout_triggers_z3_interrupt_deterministically(self) -> None:
        slow = _FakeZ3Lib([b"unknown\n"], wait_for_interrupt=True)
        adapter = LibZ3Adapter("/f.so", cdll_loader=lambda _p: slow)
        res = adapter.evaluate("(check-sat)", timeout_sec=0.01)
        self.assertTrue(res.timed_out)
        self.assertEqual(slow.interrupted, 1)
        self.assertEqual(slow.del_ctx_count, 1)

    def test_global_params_serialized_across_concurrent_adapters(self) -> None:
        entered_first = threading.Event()
        release_first = threading.Event()
        observed_rlimit_in_second: list[bytes] = []

        shared_lib = _FakeZ3Lib([b"sat\n", b"sat\n"])
        orig_eval = shared_lib.Z3_eval_smtlib2_string._impl

        def _sync_eval(ctx: int, payload: bytes) -> bytes | str | None:
            if not entered_first.is_set():
                entered_first.set()
                release_first.wait(timeout=2.0)
            else:
                observed_rlimit_in_second.append(
                    shared_lib.global_state.get(b"rlimit", b"0"))
            return orig_eval(ctx, payload)

        shared_lib.Z3_eval_smtlib2_string._impl = _sync_eval
        a_limited = LibZ3Adapter("/f.so",
                                 cdll_loader=lambda _p: shared_lib,
                                 rlimit=1)
        a_unlim = LibZ3Adapter("/f.so",
                               cdll_loader=lambda _p: shared_lib,
                               rlimit=None)

        results: list[str] = []
        t1 = threading.Thread(target=lambda: results.append(
            a_limited.evaluate("(check-sat)", timeout_sec=2.0).stdout))
        t1.start()
        self.assertTrue(entered_first.wait(timeout=2.0))
        t2 = threading.Thread(target=lambda: results.append(
            a_unlim.evaluate("(check-sat)", timeout_sec=2.0).stdout))
        t2.start()
        # Give t2 a moment to block on `_GLOBAL_PARAM_LOCK` before releasing t1.
        t2.join(timeout=0.05)
        self.assertTrue(t2.is_alive())
        release_first.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertEqual(observed_rlimit_in_second, [b"0"])
        self.assertEqual(shared_lib.global_state[b"rlimit"], b"0")
        self.assertEqual(results, ["sat\n", "sat\n"])


class SmtRunnerCliAndLibZ3Test(unittest.TestCase):
    """Tests `SmtRunner` differential and equivalence verification flows."""

    def test_backend_selection_and_validation_errors(self) -> None:
        for bad_t in (0, float("nan"), float("inf"), True):
            with self.assertRaisesRegex(FormalGateError,
                                        r"finite positive number"):
                SmtRunner(default_timeout_sec=bad_t)  # type: ignore[arg-type]
        with self.assertRaisesRegex(FormalGateError, r"memory_max_mb"):
            SmtRunner(memory_max_mb=0)
        with self.assertRaisesRegex(FormalGateError, r"rlimit"):
            SmtRunner(rlimit=True)  # type: ignore[arg-type]
        for bad_bin in ("", "   ", "\t\n"):
            with self.assertRaisesRegex(FormalGateError, r"z3_bin"):
                SmtRunner(z3_bin=bad_bin)
        for bad_lib in ("", "   ", "\t\n"):
            with self.assertRaisesRegex(FormalGateError, r"libz3_path"):
                SmtRunner(libz3_path=bad_lib)
        unconf = SmtRunner()
        self.assertEqual(unconf.backend_name, "unconfigured")
        with self.assertRaisesRegex(
                FormalGateError, r"requires either `z3_bin` or `libz3_path`"):
            unconf.evaluate_query("(check-sat)", expected_count=1)
        cli_runner = SmtRunner(z3_bin="/bin/z3")
        with self.assertRaisesRegex(FormalGateError, r"finite positive number"):
            cli_runner.evaluate_query("(check-sat)",
                                      expected_count=1,
                                      timeout_sec=-1.0)
        with self.assertRaisesRegex(FormalGateError, r"NUL byte"):
            cli_runner.evaluate_query("(check-sat)\x00", expected_count=1)
        with self.assertRaisesRegex(FormalGateError,
                                    r"invalid UTF-8/surrogate"):
            cli_runner.evaluate_query("(check-sat)\ud800", expected_count=1)
        both = SmtRunner(z3_bin="/bin/z3",
                         libz3_path="/lib/libz3.so.4",
                         prefer_libz3=True)
        self.assertEqual(both.backend_name, "libz3")
        cli = SmtRunner(z3_bin="/bin/z3", libz3_path="/lib/libz3.so.4")
        self.assertEqual(cli.backend_name, "z3_cli")

    def test_differential_cli_happy_path_limits_and_cleanup(self) -> None:
        fake_proc = FakeProcessRunner()
        # Buggy -> (sat, sat), Fixed -> (sat, unsat),
        # 2 sensitivity + 1 progress:outcome + 2 cardinality -> sat (7 total).
        fake_proc.queue_response(stdout="sat\nsat\n")
        fake_proc.queue_response(stdout="sat\nunsat\n")
        for _ in range(5):
            fake_proc.queue_response(stdout="sat\n")
        with tempfile.TemporaryDirectory() as scratch:
            non_ascii_scratch = Path(scratch) / "测试_🚀_José"
            runner = SmtRunner(
                process_runner=fake_proc,
                z3_bin="/opt/z3",
                scratch_dir=non_ascii_scratch,
                default_timeout_sec=5.0,
                memory_max_mb=256,
                rlimit=50_000,
            )
            pair = SmtDifferentialPair(_BUGGY_SRC, _FIXED_SRC, "step", "s_next")
            verdict = runner.run_differential_pair(pair)
            self.assertEqual(verdict.status, STATUS_VERIFIED)
            self.assertTrue(verdict.passed)
            self.assertEqual(verdict.backend, "z3_cli")
            self.assertIsNotNone(verdict.progress_outcome)
            self.assertEqual(len(fake_proc.calls), 7)
            for call in fake_proc.calls:
                self.assertTrue(call.kill_process_group)
                self.assertEqual(
                    call.args[:5],
                    (
                        "/opt/z3",
                        "-smt2",
                        "-T:5",
                        "-memory:256",
                        "rlimit=50000",
                    ),
                )
            # Zero leftover `.smt2` temp directories in non-ASCII scratch.
            self.assertEqual(list(non_ascii_scratch.iterdir()), [])
            with self.assertRaises(TypeError):
                verdict.sensitivity_outcomes["x"] = None  # type: ignore[index]
            with self.assertRaises(FrozenInstanceError):
                verdict.status = "bad"  # type: ignore[misc]

    def test_cli_and_libz3_timeout_stdout_tokens_and_error_rc0(self) -> None:
        # Z3 CLI `-T:<sec>` emitting `timeout\n` on rc=0 or rc!=0 -> timed_out.
        for rc, out in (
            (0, "timeout\n"),
            (0, "sat\ntimeout\n"),
            (1, "timeout\n"),
        ):
            fp = FakeProcessRunner()
            fp.queue_response(returncode=rc, stdout=out)
            outcome = SmtRunner(process_runner=fp,
                                z3_bin="/bin/z3").evaluate_query(
                                    "(check-sat)\n(check-sat)\n",
                                    expected_count=2)
            self.assertTrue(outcome.timed_out)
            self.assertEqual(outcome.verdicts, ())
        # `(error ...)` on rc=0 still fails closed with FormalGateError.
        fp_err = FakeProcessRunner()
        fp_err.queue_response(returncode=0, stdout='(error "bad sort")\nsat\n')
        with self.assertRaisesRegex(FormalGateError, r"emitted error"):
            SmtRunner(process_runner=fp_err,
                      z3_bin="/bin/z3").evaluate_query("(check-sat)",
                                                       expected_count=1)
        # libz3 bare `timeout` token also classifies as timed_out.
        t_lib = _FakeZ3Lib([b"sat\ntimeout\n"])
        t_out = SmtRunner(libz3_adapter=LibZ3Adapter(
            "/f.so", cdll_loader=lambda _p: t_lib)).evaluate_query(
                "(check-sat)\n(check-sat)\n", expected_count=2)
        self.assertTrue(t_out.timed_out)
        # UTF-8 payload is accepted cleanly on CLI path.
        fp_u = FakeProcessRunner()
        fp_u.queue_response(stdout="sat\n")
        u_out = SmtRunner(process_runner=fp_u, z3_bin="/bin/z3").evaluate_query(
            "; 测试_🚀_é\n(check-sat)\n", expected_count=1)
        self.assertEqual(u_out.verdicts, ("sat",))

    def test_differential_failure_branches(self) -> None:
        pair = SmtDifferentialPair(_BUGGY_SRC, _FIXED_SRC, "step", "s_next")
        # Non-zero CLI rc without timeout or (error ...), plus empty-preview &
        # bounded-stderr checks.
        p_rc = FakeProcessRunner()
        p_rc.queue_response(returncode=2, stderr="fatal")
        with self.assertRaisesRegex(
                FormalGateError,
                r"z3 exited with code 2 on Buggy\.smt2 \(/bin/z3\): fatal",
        ) as cm_rc:
            SmtRunner(process_runner=p_rc,
                      z3_bin="/bin/z3").run_differential_pair(pair)
        self.assertEqual(cm_rc.exception.details["z3_bin"], "/bin/z3")
        p_empty = FakeProcessRunner()
        p_empty.queue_response(returncode=3, stdout="   \n", stderr="")
        with self.assertRaisesRegex(
                FormalGateError,
                r"z3 exited with code 3 on <smt> \(/bin/z3\)$",
        ):
            SmtRunner(process_runner=p_empty,
                      z3_bin="/bin/z3").evaluate_query("(check-sat)",
                                                       expected_count=1)
        # Strict=False & Strict=True across every non-verified status.
        scenarios = (
            ("bug_timeout", [{
                "timed_out": True
            }], STATUS_INCONCLUSIVE, r"inconclusive \(timeout\)"),
            ("bug_cli_timeout_token", [{
                "stdout": "sat\ntimeout\n"
            }], STATUS_INCONCLUSIVE, r"inconclusive \(timeout\)"),
            ("bug_pre_unsat_unknown", [{
                "stdout": "unsat\nunknown\n"
            }], STATUS_REJECTED, r"precondition #1 returned 'unsat'"),
            ("bug_unknown", [{
                "stdout": "sat\nunknown\n"
            }], STATUS_INCONCLUSIVE, r"inconclusive \(\('sat', 'unknown'\)\)"),
            ("bug_no_viol", [{
                "stdout": "sat\nunsat\n"
            }], STATUS_REJECTED, r"must yield \('sat', 'sat'\)"),
            ("fix_timeout", [{
                "stdout": "sat\nsat\n"
            }, {
                "timed_out": True
            }], STATUS_INCONCLUSIVE, r"inconclusive \(timeout\)"),
            ("fix_pre_unsat_unknown", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "unsat\nunknown\n"
            }], STATUS_REJECTED, r"#1 returned 'unsat'"),
            ("fix_unknown", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "unknown\nunsat\n"
            }], STATUS_INCONCLUSIVE, r"inconclusive"),
            ("fix_pre_unsat", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "unsat\nunsat\n"
            }], STATUS_REJECTED, r"#1 returned 'unsat'"),
            ("fix_counterexample", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nsat\n"
            }], STATUS_COUNTEREXAMPLE, r"counterexample exists"),
            ("sens_unsat", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED, r"sensitivity query.*returned 'unsat'"),
            ("sens_unknown", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "unknown\n"
            }], STATUS_INCONCLUSIVE, r"sensitivity query.*returned unknown"),
            ("sens_timeout", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "timed_out": True
            }], STATUS_INCONCLUSIVE, r"sensitivity query.*timed out"),
            ("prog_unsat", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED, r"progress:outcome query returned 'unsat'"),
            ("card_unsat", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED, r"cardinality query.*returned 'unsat'"),
            ("card_timeout", [{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "timed_out": True
            }], STATUS_INCONCLUSIVE, r"cardinality query.*timed out"),
        )
        for name, resps, expected_status, pat in scenarios:
            with self.subTest(name=name):
                fp = FakeProcessRunner()
                for r in resps:
                    fp.queue_response(**r)
                rnr = SmtRunner(process_runner=fp, z3_bin="/bin/z3")
                v = rnr.run_differential_pair(pair, strict=False)
                self.assertEqual(v.status, expected_status)
                self.assertFalse(v.passed)
                fp2 = FakeProcessRunner()
                for r in resps:
                    fp2.queue_response(**r)
                with self.assertRaisesRegex(FormalGateError, pat) as cm:
                    SmtRunner(process_runner=fp2,
                              z3_bin="/bin/z3").run_differential_pair(
                                  pair, strict=True)
                self.assertNotIn("ALLOWED_SMT_TOP_COMMANDS",
                                 cm.exception.remediation or "")

    def test_differential_constant_state_reset_outcomes(self) -> None:
        pair = SmtDifferentialPair(_RESET_BUGGY,
                                   _RESET_FIXED,
                                   "reset",
                                   "st_next",
                                   allow_constant_state_reset=True)
        # Sequence: Buggy (2), Fixed (2), buggy_sensitivity (1), progress:reset (1)
        for seq, want in (
            ([{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }], STATUS_VERIFIED),
            ([{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED),
            ([{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "timed_out": True
            }], STATUS_INCONCLUSIVE),
            ([{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED),
            ([{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "unknown\n"
            }], STATUS_INCONCLUSIVE),
            ([{
                "stdout": "sat\nsat\n"
            }, {
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "timed_out": True
            }], STATUS_INCONCLUSIVE),
        ):
            fp = FakeProcessRunner()
            for r in seq:
                fp.queue_response(**r)
            v = SmtRunner(process_runner=fp,
                          z3_bin="/bin/z3").run_differential_pair(pair,
                                                                  strict=False)
            self.assertEqual(v.status, want)
            self.assertTrue(v.is_constant_state_reset)
            self.assertIsNotNone(v.buggy_sensitivity_outcome)

    def test_equivalence_proof_outcomes_and_libz3_adapter(self) -> None:
        # Main (2) + 2 sensitivity + 1 progress:outcome + 1 cardinality (5).
        fake_lib = _FakeZ3Lib([
            b"sat\nunsat\n",
            b"sat\n",
            b"sat\n",
            b"sat\n",
            b"sat\n",
        ])
        adapter = LibZ3Adapter("/fake/libz3.so.4",
                               cdll_loader=lambda _p: fake_lib)
        v = SmtRunner(libz3_adapter=adapter).run_equivalence_proof(_EQUIV_SRC)
        self.assertEqual(v.status, STATUS_VERIFIED)
        self.assertTrue(v.passed)
        self.assertEqual(v.backend, "libz3")
        self.assertIsNotNone(v.progress_outcome)
        self.assertEqual(len(fake_lib.scripts), 5)
        # Bound-variable mode with strict=True.
        fp_b = FakeProcessRunner()
        fp_b.queue_response(stdout="sat\nunsat\n")
        for _ in range(4):
            fp_b.queue_response(stdout="sat\n")
        vb = SmtRunner(process_runner=fp_b,
                       z3_bin="/bin/z3").run_equivalence_proof(
                           _BOUND_EQUIV_SRC,
                           old_post_var="out_o",
                           new_post_var="out_n",
                           strict=True,
                       )
        self.assertEqual(vb.status, STATUS_VERIFIED)
        # libz3 error codes (including bounded/stripped stderr) & timeout paths.
        err_lib = _FakeZ3Lib([b"sat\n"],
                             final_error=4,
                             error_msg=b"  " + (b"x" * 500) + b"  ")
        with self.assertRaisesRegex(
                FormalGateError,
                r"libz3 reported error code\(s\) \(4,\) on <smt>: Z3 error 4:",
        ) as cm_lib_err:
            SmtRunner(libz3_adapter=LibZ3Adapter(
                "/f.so", cdll_loader=lambda _p: err_lib)).evaluate_query(
                    "(check-sat)", expected_count=1)
        self.assertLessEqual(
            len(str(cm_lib_err.exception).split(": ", 1)[1]),
            smt_runner_types.SOLVER_OUTPUT_PREVIEW_CHARS,
        )
        slow_lib = _FakeZ3Lib([b"unknown\n"], wait_for_interrupt=True)
        slow_out = SmtRunner(libz3_adapter=LibZ3Adapter(
            "/f.so", cdll_loader=lambda _p: slow_lib)).evaluate_query(
                "(check-sat)", expected_count=1, timeout_sec=0.01)
        self.assertTrue(slow_out.timed_out)
        self.assertEqual(slow_out.returncode, TIMEOUT_EXIT_CODE)
        # Equivalence failure states via CLI runner (strict=False & strict=True).
        for seq, want, pat in (
            ([{
                "timed_out": True
            }], STATUS_INCONCLUSIVE, r"inconclusive \(timeout\)"),
            ([{
                "stdout": "unsat\nunknown\n"
            }], STATUS_REJECTED, r"#1 returned 'unsat'"),
            ([{
                "stdout": "unknown\nunsat\n"
            }], STATUS_INCONCLUSIVE, r"inconclusive"),
            ([{
                "stdout": "unsat\nunsat\n"
            }], STATUS_REJECTED, r"#1 returned 'unsat'"),
            ([{
                "stdout": "sat\nsat\n"
            }], STATUS_COUNTEREXAMPLE, r"NOT equivalent"),
            ([{
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED, r"sensitivity query.*returned 'unsat'"),
            ([{
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED, r"progress:outcome query returned 'unsat'"),
            ([{
                "stdout": "sat\nunsat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "sat\n"
            }, {
                "stdout": "unsat\n"
            }], STATUS_REJECTED, r"cardinality query.*returned 'unsat'"),
        ):
            fp = FakeProcessRunner()
            for r in seq:
                fp.queue_response(**r)
            res = SmtRunner(process_runner=fp,
                            z3_bin="/bin/z3").run_equivalence_proof(
                                _EQUIV_SRC, strict=False)
            self.assertEqual(res.status, want)
            fp2 = FakeProcessRunner()
            for r in seq:
                fp2.queue_response(**r)
            with self.assertRaisesRegex(FormalGateError, pat):
                SmtRunner(process_runner=fp2,
                          z3_bin="/bin/z3").run_equivalence_proof(_EQUIV_SRC,
                                                                  strict=True)

    @unittest.skipUnless(
        os.path.exists("/usr/lib/x86_64-linux-gnu/libz3.so.4"),
        "system libz3.so.4 not available inside hermetic sandbox",
    )
    def test_optional_live_libz3_smoke_and_regressions(self) -> None:
        runner = SmtRunner(
            libz3_path="/usr/lib/x86_64-linux-gnu/libz3.so.4",
            memory_max_mb=512,
            rlimit=5_000_000,
        )
        v_diff = runner.run_differential_pair(
            SmtDifferentialPair(_BUGGY_SRC, _FIXED_SRC, "step", "s_next"))
        self.assertEqual(v_diff.status, STATUS_VERIFIED)
        v_eq = runner.run_equivalence_proof(_EQUIV_SRC)
        self.assertEqual(v_eq.status, STATUS_VERIFIED)

        # #8: Guarded boolean `(and cur en)` equivalence MUST verify cleanly.
        bool_eq = """
(set-logic ALL)
(declare-const c Bool)
(declare-const e Bool)
(define-fun old_step ((cur Bool) (en Bool)) Bool (and cur en))
(define-fun new_step ((p Bool) (q Bool)) Bool (and q p))
(check-sat)
(assert (distinct (old_step c e) (new_step c e)))
(check-sat)
"""
        self.assertEqual(
            runner.run_equivalence_proof(bool_eq).status,
            STATUS_VERIFIED,
        )
        # #8: Guarded Int reset `(ite keep cur 0)` MUST verify cleanly.
        ite_bug = """
(set-logic ALL)
(declare-const s Int)
(declare-const keep Bool)
(declare-const s_next Int)
(define-fun step ((cur Int) (k Bool)) Int (ite k cur 1))
(assert (>= s 0))
(assert (= s_next (step s keep)))
(check-sat)
(assert (and (not keep) (distinct s_next 0)))
(check-sat)
"""
        ite_fix = ite_bug.replace("(ite k cur 1)", "(ite k cur 0)")
        self.assertEqual(
            runner.run_differential_pair(
                SmtDifferentialPair(ite_bug, ite_fix, "step", "s_next")).status,
            STATUS_VERIFIED,
        )
        # #8: Pure identity step(x) = x fails standalone progress:outcome query.
        id_eq = """
(set-logic ALL)
(declare-const s Int)
(define-fun old_step ((x Int)) Int (+ x 0))
(define-fun new_step ((y Int)) Int y)
(check-sat)
(assert (distinct (old_step s) (new_step s)))
(check-sat)
"""
        id_res = runner.run_equivalence_proof(id_eq, strict=False)
        self.assertEqual(id_res.status, STATUS_REJECTED)
        self.assertIn("progress:outcome", id_res.reason)

        # #15: 2-state enum `{Idle, Busy}` constant-state reset PASSES live Z3.
        two_bug = """
(set-logic ALL)
(declare-datatype St ((Idle) (Busy)))
(declare-const st St)
(declare-const st_next St)
(define-fun reset ((cur St)) St cur)
(assert (distinct st Idle))
(assert (= st_next (reset st)))
(check-sat)
(assert (not (= st_next Idle)))
(check-sat)
"""
        two_fix = two_bug.replace("St cur)", "St Idle)")
        self.assertEqual(
            runner.run_differential_pair(
                SmtDifferentialPair(two_bug,
                                    two_fix,
                                    "reset",
                                    "st_next",
                                    allow_constant_state_reset=True)).status,
            STATUS_VERIFIED,
        )
        # #15: Buggy semantically constant `(ite (= cur cur) Busy cur)` REJECTED.
        const_bug = two_bug.replace("St cur)", "St (ite (= cur cur) Busy cur))")
        const_res = runner.run_differential_pair(
            SmtDifferentialPair(const_bug,
                                two_fix,
                                "reset",
                                "st_next",
                                allow_constant_state_reset=True),
            strict=False,
        )
        self.assertEqual(const_res.status, STATUS_REJECTED)
        self.assertIn("constant-reset sensitivity", const_res.reason)

        # #15: Constant-state reset rejecting `Fail` when `success_ctor="Ok"`.
        res_bug = """
(set-logic ALL)
(declare-datatype Res ((Fail) (Ok)))
(declare-const st Res)
(declare-const st_next Res)
(define-fun reset ((cur Res)) Res cur)
(assert (distinct st Fail))
(assert (= st_next (reset st)))
(check-sat)
(assert (not (= st_next Fail)))
(check-sat)
"""
        res_fix = res_bug.replace("Res cur)", "Res Fail)")
        fail_ctor_res = runner.run_differential_pair(
            SmtDifferentialPair(res_bug,
                                res_fix,
                                "reset",
                                "st_next",
                                success_ctor="Ok",
                                allow_constant_state_reset=True),
            strict=False,
        )
        self.assertEqual(fail_ctor_res.status, STATUS_REJECTED)
        self.assertIn("progress:reset", fail_ctor_res.reason)

        # #9: `:pattern` trigger inside precondition clones cleanly under Z3.
        trig_bug = """
(set-logic ALL)
(declare-const s Int)
(declare-const s_next Int)
(define-fun id_i ((k Int)) Int (+ k 0))
(define-fun step ((cur Int)) Int (- cur 1))
(assert (forall ((k Int)) (! (or (< k 0) (>= (+ k s) s))
                            :pattern ((id_i k)))))
(assert (>= s 0))
(assert (= s_next (step s)))
(check-sat)
(assert (not (> s_next s)))
(check-sat)
"""
        trig_fix = trig_bug.replace("(- cur 1)", "(+ cur 1)")
        self.assertEqual(
            runner.run_differential_pair(
                SmtDifferentialPair(trig_bug, trig_fix, "step",
                                    "s_next")).status,
            STATUS_VERIFIED,
        )

        # #3: Capturing 0-arity `define-fun` wrapping range `(<= 0 a) (<= a 2)`
        # triggers 4-copy cardinality rejection (`unsat`).
        pin_range = """
(set-logic ALL)
(declare-const a Int)
(define-fun old_step ((x Int)) Int (+ x 1))
(define-fun new_step ((y Int)) Int (+ 1 y))
(define-fun ok_domain () Bool (and (<= 0 a) (<= a 2)))
(assert ok_domain)
(check-sat)
(assert (distinct (old_step a) (new_step a)))
(check-sat)
"""
        pin_res = runner.run_equivalence_proof(pin_range, strict=False)
        self.assertEqual(pin_res.status, STATUS_REJECTED)
        self.assertIn("cardinality query", pin_res.reason)

        # UTF-8 quoted symbol `|测试_🚀_é|` round-trips live in `libz3.so.4`.
        utf8_bug = """
(set-logic ALL)
; comment 测试_🚀_é
(declare-const |测试_🚀_é| Int)
(declare-const s_next Int)
(define-fun step ((cur Int)) Int (- cur 1))
(assert (>= |测试_🚀_é| 0))
(assert (= s_next (step |测试_🚀_é|)))
(check-sat)
(assert (not (> s_next |测试_🚀_é|)))
(check-sat)
"""
        utf8_fix = utf8_bug.replace("(- cur 1)", "(+ cur 1)")
        self.assertEqual(
            runner.run_differential_pair(
                SmtDifferentialPair(utf8_bug, utf8_fix, "step",
                                    "s_next")).status,
            STATUS_VERIFIED,
        )

        # #2 regression: `rlimit=1` MUST take effect under `Z3_eval_smtlib2_string`
        # and restore global `gparams` before subsequent runs in the same process.
        bv_factor_query = """
(set-logic QF_BV)
(declare-const x (_ BitVec 64))
(declare-const y (_ BitVec 64))
(assert (bvugt x (_ bv1 64)))
(assert (bvugt y (_ bv1 64)))
(assert (= (bvmul x y) (_ bv18446744073709551615 64)))
(check-sat)
"""
        z3_so = "/usr/lib/x86_64-linux-gnu/libz3.so.4"
        limited_r = SmtRunner(libz3_path=z3_so, rlimit=1)
        lim_out = limited_r.evaluate_query(bv_factor_query, expected_count=1)
        self.assertEqual(lim_out.verdicts, ("unknown",))
        unlim_r = SmtRunner(libz3_path=z3_so, rlimit=None, memory_max_mb=None)
        unlim_out = unlim_r.evaluate_query(bv_factor_query, expected_count=1)
        self.assertEqual(unlim_out.verdicts, ("sat",))

        # #2 regression: `memory_max_mb=1` failure MUST restore `memory_max_size`
        # so a subsequent `memory_max_mb=None` instance still succeeds.
        low_mem_r = SmtRunner(libz3_path=z3_so, memory_max_mb=1)
        with self.assertRaisesRegex(FormalGateError,
                                    r"failed to allocate Z3_context"):
            low_mem_r.evaluate_query("(set-logic ALL)\n(check-sat)",
                                     expected_count=1)
        ok_after_mem = SmtRunner(libz3_path=z3_so, memory_max_mb=None)
        self.assertEqual(
            ok_after_mem.evaluate_query("(set-logic ALL)\n(check-sat)",
                                        expected_count=1).verdicts,
            ("sat",),
        )


if __name__ == "__main__":
    unittest.main()
