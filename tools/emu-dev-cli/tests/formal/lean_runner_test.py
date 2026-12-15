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
"""Hermetic unit tests for `lib.formal.lean_runner` and its split modules."""

from __future__ import annotations

from collections.abc import Callable
import ast
from dataclasses import FrozenInstanceError
import errno
import inspect
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
from types import MappingProxyType
import unittest
from unittest import mock

from core.architecture_policies import (
    DEFAULT_MAX_FILE_LOC,
    validate_pure_zero_io_module,
)
from core.errors import FormalGateError
from core.process import (
    FakeProcessCall,
    FakeProcessRunner,
    ProcessResult,
    SubprocessRunner,
)
from lib.formal import (
    lean_bv_cert,
    lean_bv_cert_lean,
    lean_bv_cert_parser,
    lean_harness_emit,
    lean_harness_gen,
    lean_harness_validate,
    lean_runner as lr,
    lean_runner_args,
    lean_runner_exec,
    lean_runner_io,
    lean_runner_output,
    lean_runner_pipeline,
    lean_runner_requests,
    lean_runner_types,
    lean_runner_verify,
)
from lib.formal.lean_runner import (
    BV_CERT_FAIL_TAG,
    BV_CERT_INCONCLUSIVE_TAG,
    BV_CERT_MODULE,
    BV_CERT_OK_TAG,
    BV_CERT_SUMMARY_TAG,
    BvCertStatus,
    KERNEL_BRIDGE_NAMESPACE,
    LeanCardinalityWitness,
    LeanDifferentialRequest,
    LeanEquivalenceRequest,
    LeanResetWitness,
    LeanRunner,
    LeanSensitivityWitness,
    LeanStandaloneRequest,
    LeanVerdictStatus,
    ORACLE_HARNESS_MODULE,
    SPEC_CANDIDATE_MODULE,
    SensitivityTactic,
    build_bv_cert_check_source,
    build_differential_harness,
    build_equivalence_harness,
    build_standalone_harness,
    is_heartbeat_exhaustion_text,
    parse_bv_cert_output,
    parse_harness_stdout,
    validate_lean_ground_term,
    validate_lean_identifier,
)
from lib.formal.lean_syntax_oracle import (
    LeanParamInfo,
    LeanPrintDecl,
    LeanSyntaxVerdict,
    lex_lean_source,
    validate_lean_differential_spec,
    validate_lean_equivalence_spec,
)

_LIVE_LEAN_BIN = shutil.which("lean")

_DIFF_SPEC_TRIVIAL = """
import Init
abbrev P (x : Nat) : Prop := True
abbrev R (x : Nat) (y : Nat) : Prop := y > x
def buggy (x : Nat) : Nat := x
def fixed (x : Nat) : Nat := x + 1
theorem safe (x : Nat) (h : P x) : R x (fixed x) := Nat.lt_succ_self x
theorem wit : P 0 ∧ (fixed 0 ≠ 0) ∧ R 0 (fixed 0) := by decide
theorem ce : P 0 ∧ ¬ R 0 (buggy 0) := by decide
""".strip() + "\n"

_DIFF_SPEC_WIDE_P = """
import Init
abbrev P (x : Nat) : Prop := x > 0
abbrev R (x : Nat) (y : Nat) : Prop := y > x
def buggy (x : Nat) : Nat := x
def fixed (x : Nat) : Nat := x + 1
theorem safe (x : Nat) (h : P x) : R x (fixed x) := Nat.lt_succ_self x
theorem wit : P 1 ∧ (fixed 1 ≠ 1) ∧ R 1 (fixed 1) := by decide
theorem ce : P 1 ∧ ¬ R 1 (buggy 1) := by decide
""".strip() + "\n"

_DIFF_SPEC_MISMATCHED_P = """
import Init
abbrev P (x : Nat) : Prop := x > 0 ∧ x < 2
abbrev R (s : Nat) (y : Nat) : Prop := y > s
def buggy (s : Nat) : Nat := s
def fixed (s : Nat) : Nat := s + 1
theorem safe (s : Nat) (h : P s) : R s (fixed s) := Nat.lt_succ_self s
theorem wit : P 1 ∧ (fixed 1 ≠ 1) ∧ R 1 (fixed 1) := by decide
theorem ce : P 1 ∧ ¬ R 1 (buggy 1) := by decide
""".strip() + "\n"

_DIFF_SPEC_RESET = """
import Init
abbrev P (s : Nat) : Prop := True
abbrev R (s : Nat) (o : Nat) : Prop := o = 0
def buggy (s : Nat) : Nat := s + 1
def fixed (s : Nat) : Nat := 0
theorem safe (s : Nat) (h : P s) : R s (fixed s) := rfl
theorem wit : P 5 ∧ (fixed 5 ≠ 5) ∧ R 5 (fixed 5) := by decide
theorem ce : P 5 ∧ ¬ R 5 (buggy 5) := by decide
""".strip() + "\n"

_DIFF_SPEC_OPTION = """
import Init
abbrev P (s : Nat) (lim : Nat) : Prop := True
abbrev R (s : Nat) (lim : Nat) (out : Option Nat) : Prop := out ≠ none
def buggy (s : Nat) (lim : Nat) : Option Nat := none
def fixed (s : Nat) (lim : Nat) : Option Nat := some (s + lim)
theorem safe (s : Nat) (lim : Nat) (h : P s lim) : R s lim (fixed s lim) := by simp
theorem wit : P 1 2 ∧ (fixed 1 2).isSome = true ∧ R 1 2 (fixed 1 2) := by decide
theorem ce : P 1 2 ∧ ¬ R 1 2 (buggy 1 2) := by decide
""".strip() + "\n"

_DIFF_SPEC_BV_TOTAL = """
import Std.Tactic.BVDecide
abbrev P (a : BitVec 8) (b : BitVec 8) : Prop := True
abbrev R (a : BitVec 8) (b : BitVec 8) (out : Nat) : Prop := out = a.toNat + b.toNat
def buggy (a : BitVec 8) (b : BitVec 8) : Nat := a.toNat
def fixed (a : BitVec 8) (b : BitVec 8) : Nat := a.toNat + b.toNat
theorem safe (a : BitVec 8) (b : BitVec 8) (h : P a b) : R a b (fixed a b) := rfl
theorem wit : P 1#8 2#8 ∧ True ∧ R 1#8 2#8 (fixed 1#8 2#8) := by decide
theorem ce : P 1#8 2#8 ∧ ¬ R 1#8 2#8 (buggy 1#8 2#8) := by decide
""".strip() + "\n"

_EQUIV_SPEC = """
import Init
abbrev P (x : Nat) (y : Nat) : Prop := True
def old_step (x : Nat) (y : Nat) : Nat := x + y
def new_step (x : Nat) (y : Nat) : Nat := y + x
theorem eq_ok (x : Nat) (y : Nat) (h : P x y) : old_step x y = new_step x y := Nat.add_comm x y
theorem wit : P 1 2 ∧ (new_step 1 2 ≠ 1) ∧ old_step 1 2 = new_step 1 2 := by decide
""".strip() + "\n"

_STANDALONE_SPEC = """
import Init
def inc (x : Nat) : Nat := x + 1
theorem inc_ne (x : Nat) : inc x ≠ x := Nat.succ_ne_self x
theorem inc_wit : inc 0 ≠ 0 := inc_ne 0
""".strip() + "\n"


def _diff_prints(
    *,
    pre_body: str = "True",
    ax_safe: str = "[propext, Quot.sound]",
    extra_axioms: tuple[str, ...] = (),
    bridge_hdr: str = "∀ (_x_0 : Nat), P _x_0 → R _x_0 (fixed _x_0)",
    fixed_body: str = "fun (x : Nat) => x + 1",
    buggy_body: str = "fun (x : Nat) => x",
    r_body: str = "fun (x : Nat) (y : Nat) => y > x",
    include_wit_bridge: bool = True,
    include_ce_bridge: bool = True,
    wit_body: str = "And.intro trivial (And.intro d1 d2)",
    include_sens: bool = True,
    include_card: bool = False,
    include_reset: bool = False,
) -> str:
    lines = [
        f"@[reducible] def P : Nat → Prop :=\nfun (x : Nat) => {pre_body}",
        f"@[reducible] def R : Nat → Nat → Prop :=\n{r_body}",
        f"def buggy : Nat → Nat := {buggy_body}",
        f"def fixed : Nat → Nat := {fixed_body}",
        "theorem safe : ∀ (x : Nat), P x → R x (fixed x) :=\n  fun x _ => p",
        f"theorem wit : And (P 0) (And (fixed 0 ≠ 0) (R 0 (fixed 0))) := {wit_body}",
        "theorem ce : And (P 0) (Not (R 0 (buggy 0))) := And.intro t f",
        f"theorem {KERNEL_BRIDGE_NAMESPACE}._diff_bridge : {bridge_hdr} := safe",
    ]
    if include_wit_bridge:
        lines.append(f"theorem {KERNEL_BRIDGE_NAMESPACE}._witness_bridge : "
                     "And (P 0) (And (fixed 0 ≠ 0) (R 0 (fixed 0))) := wit")
    if include_ce_bridge:
        lines.append(
            f"theorem {KERNEL_BRIDGE_NAMESPACE}._counterexample_bridge : "
            "And (P 0) (Not (R 0 (buggy 0))) := ce")
    lines.append(f"'safe' depends on axioms: {ax_safe}")
    lines.append("'wit' does not depend on any axioms")
    lines.append("'ce' does not depend on any axioms")
    lines.append(
        f"'{KERNEL_BRIDGE_NAMESPACE}._diff_bridge' depends on axioms: {ax_safe}"
    )
    if include_wit_bridge:
        lines.append(
            f"'{KERNEL_BRIDGE_NAMESPACE}._witness_bridge' does not depend on "
            "any axioms")
    if include_ce_bridge:
        lines.append(
            f"'{KERNEL_BRIDGE_NAMESPACE}._counterexample_bridge' does not "
            "depend on any axioms")
    if include_sens:
        lines.append(
            f"'{KERNEL_BRIDGE_NAMESPACE}._sens_param_0' does not depend on "
            "any axioms")
    if include_reset:
        lines.append(
            f"'{KERNEL_BRIDGE_NAMESPACE}._reset_progress_param_0' does not "
            "depend on any axioms")
    if include_card:
        lines.append(
            f"'{KERNEL_BRIDGE_NAMESPACE}._card_param_0' does not depend on "
            "any axioms")
    lines.extend(extra_axioms)
    return "\n".join(lines) + "\n"


def _equiv_prints(
    *,
    ax_eq: str = "[propext]",
    wit_body: str = "p",
) -> str:
    return "\n".join((
        "@[reducible] def P : Nat → Nat → Prop := fun x y => True",
        "def old_step : Nat → Nat → Nat := fun x y => x + y",
        "def new_step : Nat → Nat → Nat := fun x y => y + x",
        "theorem eq_ok : ∀ (x : Nat) (y : Nat), P x y → "
        "old_step x y = new_step x y := Nat.add_comm",
        f"theorem wit : And (P 1 2) (And (new_step 1 2 ≠ 1) "
        f"(old_step 1 2 = new_step 1 2)) := {wit_body}",
        f"theorem {KERNEL_BRIDGE_NAMESPACE}._equiv_bridge : "
        "∀ (_x_0 : Nat) (_x_1 : Nat), P _x_0 _x_1 → "
        "old_step _x_0 _x_1 = new_step _x_0 _x_1 := eq_ok",
        f"theorem {KERNEL_BRIDGE_NAMESPACE}._witness_bridge : "
        "And (P 1 2) (And (new_step 1 2 ≠ 1) "
        "(old_step 1 2 = new_step 1 2)) := wit",
        f"'eq_ok' depends on axioms: {ax_eq}",
        "'wit' does not depend on any axioms",
        f"'{KERNEL_BRIDGE_NAMESPACE}._equiv_bridge' depends on axioms: {ax_eq}",
        f"'{KERNEL_BRIDGE_NAMESPACE}._witness_bridge' does not depend on any "
        "axioms",
        f"'{KERNEL_BRIDGE_NAMESPACE}._sens_param_0' does not depend on any "
        "axioms",
        f"'{KERNEL_BRIDGE_NAMESPACE}._sens_param_1' does not depend on any "
        "axioms",
    )) + "\n"


def _standalone_prints(*, ax_gt: str = "[propext]") -> str:
    return "\n".join((
        "def inc : Nat → Nat := fun x => x + 1",
        "theorem inc_ne : ∀ (x : Nat), inc x ≠ x := fun x => Nat.succ_ne_self x",
        "theorem inc_wit : inc 0 ≠ 0 := inc_ne 0",
        "'inc' does not depend on any axioms",
        f"'inc_ne' depends on axioms: {ax_gt}",
        f"'inc_wit' depends on axioms: {ax_gt}",
    )) + "\n"


def _make_fake(
    handler: Callable[[FakeProcessCall], ProcessResult],) -> FakeProcessRunner:
    fake = FakeProcessRunner()
    fake.register_prefix(["/opt/lean/bin/lean"], handler)
    return fake


def _write_olean_if_requested(call: FakeProcessCall) -> None:
    if "-o" in call.args:
        out_path = Path(call.args[call.args.index("-o") + 1])
        out_path.write_bytes(b"OLEAN_FAKE_HEADER")


def _write_spec(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _basic_diff_req(**overrides: object) -> LeanDifferentialRequest:
    kw: dict[str, object] = {
        "precond_name":
            "P",
        "postcond_name":
            "R",
        "buggy_step_name":
            "buggy",
        "fixed_step_name":
            "fixed",
        "theorem_name":
            "safe",
        "witness_name":
            "wit",
        "counterexample_name":
            "ce",
        "witness_args": ("0",),
        "counterexample_args": ("0",),
        "sensitivity_witnesses": (LeanSensitivityWitness(param_index=0,
                                                         args_a=("0",),
                                                         args_b=("1",)),),
    }
    kw.update(overrides)
    return LeanDifferentialRequest(**kw)  # type: ignore[arg-type]


def _balanced_delims(lean_source: str) -> bool:
    """Checks Lean source lexes cleanly with balanced `()[]{}` brackets."""
    lex = lex_lean_source(lean_source)
    if lex.errors:
        return False
    pairs = {"(": ")", "[": "]", "{": "}", "⟨": "⟩"}
    closes = set(pairs.values())
    stack: list[str] = []
    for ch in lex.sanitized_source:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closes:
            if not stack or stack[-1] != ch:
                return False
            stack.pop()
    return not stack


def _compile_ok_then(
    harness_fn: Callable[[FakeProcessCall], ProcessResult],
) -> Callable[[FakeProcessCall], ProcessResult]:
    """Returns a fake handler where `SpecCandidate.lean` compiles clean."""

    def handler(call: FakeProcessCall) -> ProcessResult:
        if call.args[-1].endswith(f"{SPEC_CANDIDATE_MODULE}.lean"):
            _write_olean_if_requested(call)
            return ProcessResult(args=call.args, returncode=0)
        return harness_fn(call)

    return handler


class TestExportsMarkersAndImmutability(unittest.TestCase):
    """Checks `__all__`, policy markers, LOC caps, and frozen DTOs."""

    def test_pure_zero_io_and_forbidden_toolchains_markers(self) -> None:
        pure_mods = (
            lean_runner_types,
            lean_runner_requests,
            lean_runner_args,
            lean_harness_validate,
            lean_harness_emit,
            lean_harness_gen,
            lean_bv_cert,
            lean_bv_cert_lean,
            lean_bv_cert_parser,
            lean_runner_output,
            lean_runner_verify,
        )
        all_mods = (
            *pure_mods,
            lean_runner_io,
            lean_runner_exec,
            lean_runner_pipeline,
            lr,
        )
        for mod in pure_mods:
            self.assertTrue(getattr(mod, "__PURE_ZERO_IO__", False),
                            mod.__name__)
            src = inspect.getsource(mod)
            violations = validate_pure_zero_io_module(
                src, f"src/{mod.__name__.replace('.', '/')}.py")
            self.assertEqual(violations, [], f"{mod.__name__}: {violations}")
        for mod in all_mods:
            self.assertEqual(
                getattr(mod, "__FORBIDDEN_DOTTED_IMPORTS__", ()),
                ("lib.formal.toolchains",),
                mod.__name__,
            )
            src = inspect.getsource(mod)
            loc = len(src.splitlines())
            self.assertLessEqual(loc, DEFAULT_MAX_FILE_LOC,
                                 f"{mod.__name__} is {loc} LOC")
            self.assertLessEqual(loc, 450,
                                 f"{mod.__name__} exceeds 450 target ({loc})")
            self.assertNotIn("import lib.formal.toolchains", src)
            self.assertNotIn("from lib.formal import toolchains", src)

    def test_bv_cert_lines_stay_within_80_columns(self) -> None:
        for mod in (lean_bv_cert, lean_bv_cert_lean):
            src = inspect.getsource(mod)
            over = [(i, len(ln))
                    for i, ln in enumerate(src.splitlines(), 1)
                    if len(ln) > 80]
            self.assertEqual(over, [],
                             f"{mod.__name__} lines > 80 cols: {over}")

    def test_dunder_all_exports_resolve(self) -> None:
        self.assertGreaterEqual(len(lr.__all__), 30)
        for name in lr.__all__:
            self.assertTrue(hasattr(lr, name), f"Missing export: {name}")
        self.assertEqual(BV_CERT_OK_TAG, "BV_CERT_OK")
        self.assertEqual(BV_CERT_INCONCLUSIVE_TAG, "BV_CERT_INCONCLUSIVE")
        self.assertEqual(BV_CERT_FAIL_TAG, "BV_CERT_FAIL")
        self.assertEqual(BV_CERT_SUMMARY_TAG, "BV_CERT_SUMMARY")

    def test_dataclasses_are_deep_frozen_and_json_safe(self) -> None:
        p_in = {"a": "def a : Nat := 1"}
        m_in = {"k": "v"}
        inv = lr.LeanInvocationRecord(
            stage="compile_spec",
            command=["lean", "a.lean"],  # type: ignore[arg-type]
            returncode=0,
            timed_out=False,
            duration_sec=0.1,
            stdout="",
            stderr="",
            lean_path="/tmp/x",
            error_lines=["e1"],  # type: ignore[arg-type]
        )
        self.assertIsInstance(inv.command, tuple)
        self.assertIsInstance(inv.error_lines, tuple)
        verdict = validate_lean_differential_spec(
            _DIFF_SPEC_TRIVIAL,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        res = lr.LeanRunResult(
            status=LeanVerdictStatus.INCONCLUSIVE_BOUNDARY,
            passed=False,
            proof_mode="state_transition_proof",
            spec_path="/tmp/s.lean",
            compile_record=inv,
            harness_record=inv,
            bv_cert_result=lr.BvCertCheckResult(
                status=BvCertStatus.INCONCLUSIVE_BOUNDARY,
                checked_axioms=["a.ax_1"],  # type: ignore[arg-type]
                inconclusive_axioms=["a.ax_1"],  # type: ignore[arg-type]
            ),
            preflight_verdict=verdict,
            print_verdict=verdict,
            bundle_verdict=verdict,
            print_outputs=p_in,
            is_constant_state_reset=True,
            metadata=m_in,
        )
        p_in["a"] = "mutated"
        m_in["k"] = "mutated"
        self.assertEqual(res.print_outputs["a"], "def a : Nat := 1")
        self.assertEqual(res.metadata["k"], "v")
        self.assertIsInstance(res.print_outputs, MappingProxyType)
        self.assertIsInstance(res.axiom_checks, MappingProxyType)
        self.assertIsInstance(res.metadata, MappingProxyType)
        self.assertTrue(res.requires_stage2_scope_audit)
        self.assertTrue(res.inconclusive)
        with self.assertRaises(FrozenInstanceError):
            res.passed = True  # type: ignore[misc]
        with self.assertRaises(TypeError):
            res.metadata["x"] = "y"  # type: ignore[index]
        res_def = lr.LeanRunResult(
            status=LeanVerdictStatus.PASSED,
            passed=True,
            proof_mode="standalone",
            spec_path="/tmp/t.lean",
            compile_record=inv,
            harness_record=inv,
            bv_cert_result=lr.BvCertCheckResult(
                status=BvCertStatus.NOT_REQUIRED),
            preflight_verdict=verdict,
            print_verdict=verdict,
            bundle_verdict=verdict,
        )
        self.assertEqual(dict(res_def.print_outputs), {})
        self.assertEqual(dict(res_def.axiom_checks), {})
        summary_json = json.dumps(res.to_summary_dict())
        self.assertIn("inconclusive_boundary", summary_json)


class TestConstructorArgsAndFileIO(unittest.TestCase):
    """Tests runner constructor validation, CLI arg guards, and file I/O."""

    def test_constructor_validation_and_properties(self) -> None:
        runner = LeanRunner(
            lean_bin="/opt/lean/bin/lean",
            lean_path=("/opt/lean/lib", "/opt/lean/lib", "/opt/std"),
        )
        self.assertEqual(runner.lean_bin, "/opt/lean/bin/lean")
        self.assertEqual(runner.lean_path, ("/opt/lean/lib", "/opt/std"))

        for bad_bin in ("", "  ", "lean\x00x", "lean\ud800"):
            with self.assertRaises(FormalGateError):
                LeanRunner(lean_bin=bad_bin)
        for bad_lp in (("",), (":::",), ("a\x00b",), ("bad\ud800",)):
            with self.assertRaises(FormalGateError):
                LeanRunner(lean_bin="lean", lean_path=bad_lp)
        for scalar in ("/opt/lean/lib", b"/opt/lean/lib", Path("/opt/lean")):
            with self.assertRaisesRegex(FormalGateError, "sequence"):
                LeanRunner(lean_bin="lean",
                           lean_path=scalar)  # type: ignore[arg-type]
        for bad_t in (True, "1", 0.0, -5.0, math.nan, math.inf, 10**400):
            with self.assertRaises(FormalGateError):
                LeanRunner(lean_bin="lean",
                           timeout_sec=bad_t)  # type: ignore[arg-type]
        for bad_int in (True, "1", 0, -1, 1.5):
            with self.assertRaises(FormalGateError):
                LeanRunner(lean_bin="lean",
                           max_heartbeats=bad_int)  # type: ignore[arg-type]

    def test_validate_extra_lean_args_closed_allowlist(self) -> None:
        self.assertEqual(
            lean_runner_args.validate_extra_lean_args(
                ("", "  ", "-q", "--quiet", "-j4", "--threads=2",
                 "-Dpp.all=true", "-Dpp.universes=true",
                 "-Dpp.funBinderTypes=true", "-Dpp.piBinderTypes=true",
                 "-Dpp.letVarTypes=true")),
            ("-q", "--quiet", "-j4", "--threads=2", "-Dpp.all=true",
             "-Dpp.universes=true", "-Dpp.funBinderTypes=true",
             "-Dpp.piBinderTypes=true", "-Dpp.letVarTypes=true"),
        )
        with self.assertRaisesRegex(FormalGateError, "sequence"):
            lean_runner_args.validate_extra_lean_args(
                "--quiet")  # type: ignore[arg-type]
        for bad in (
                "--root=/tmp",
                "-R/evil",
                "-o",
                "-o/tmp/evil.olean",
                "--o",
                "--run",
                "--stdin",
                "-t",
                "-t1000",
                "-qt1024",
                "--tr=1000",
                "--trust=100",
                "--plug=/x.so",
                "--load-dynlib=/x.so",
                "--plugin=/x.so",
                "--setup=/x.json",
                "--",
                "-j",
                "-j0",
                "--threads=0",
                "positional.lean",
                "-D",
                "-Dfoo",
                "-DwarningAsError=false",
                "-DmaxHeartbeats=9999999",
                "-DmaxRecDepth=9999",
                "-DautoImplicit=true",
                "-DrelaxedAutoImplicit=true",
                "-Dpp.explicit=false",
                "-Dpp.proofs=false",
                "-Dpp.raw=true",
                "-Dpp.raw.maxDepth=5",
                "-Dpp.deepTerms=true",
                "-Dpp.maxSteps=1",
                "-Dpp.sanitizeNames=true",
                "-Dpp.all=false",
                "-Dpp.all=bogus",
                "-DPP.ALL=true",
                "-Dpp.proofs.threshold=0",
                "-Dpp.unicode=false",
                "-Dpp.privateNames=true",
                "-Dformat.width=1",
                "-Dsat.solver=/bin/sh",
                "-Dprofiler=true",
                "-Ddiagnostics=true",
                "-Dtrace.Meta=true",
                "-Dwarn.sorry=false",
                "-Dweak.warningAsError=false",
                "-Ddebug.skipKernelTC=true",
                "-Dlinter.all=false",
                "-Dcompiler.trace=true",
                "-Dpp.all=true\n--trust=1",
                "-q\r",
                "foo\x00bar",
                "-q\ud800",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError):
                    lean_runner_args.validate_extra_lean_args([bad])

    def test_command_builders_place_dash_o_before_extra_args(self) -> None:
        sd = Path("/tmp/s")
        cmd_c = lean_runner_io.build_compile_command(
            lean_bin="lean",
            scratch_dir=sd,
            spec_file=sd / "SpecCandidate.lean",
            olean_file=sd / "SpecCandidate.olean",
            max_heartbeats=200_000,
            extra_args=("-q", "-j2"),
        )
        self.assertLess(cmd_c.index("-o"), cmd_c.index("-q"))
        cmd_h = lean_runner_io.build_harness_command(
            lean_bin="lean",
            scratch_dir=sd,
            harness_file=sd / "_OracleHarness.lean",
            olean_file=sd / "_OracleHarness.olean",
            max_heartbeats=200_000,
            extra_args=("-q",),
        )
        self.assertLess(cmd_h.index("-o"), cmd_h.index("-q"))

    def test_read_lean_spec_file_guards_and_unicode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with self.assertRaisesRegex(FormalGateError, "non-empty") as cm:
                lean_runner_io.read_lean_spec_file("   ", max_bytes=1024)
            self.assertEqual(cm.exception.details.get("field"), "spec_path")
            with self.assertRaisesRegex(FormalGateError, "NUL"):
                lean_runner_io.read_lean_spec_file("a\x00.lean", max_bytes=1024)
            with self.assertRaisesRegex(FormalGateError, "surrogate"):
                lean_runner_io.read_lean_spec_file("bad\ud800.lean",
                                                   max_bytes=1024)
            with self.assertRaisesRegex(FormalGateError, "Missing"):
                lean_runner_io.read_lean_spec_file(root / "missing.lean",
                                                   max_bytes=1024)
            with self.assertRaisesRegex(FormalGateError, "directory"):
                lean_runner_io.read_lean_spec_file(root, max_bytes=1024)

            empty = _write_spec(root, "empty.lean", "   \n\t\n")
            with self.assertRaisesRegex(FormalGateError, "empty"):
                lean_runner_io.read_lean_spec_file(empty, max_bytes=1024)

            nul_file = root / "nul.lean"
            nul_file.write_bytes(b"def a := 1\x00\n")
            with self.assertRaisesRegex(FormalGateError, "NUL"):
                lean_runner_io.read_lean_spec_file(nul_file, max_bytes=1024)

            bad_utf8 = root / "bad_utf8.lean"
            bad_utf8.write_bytes(b"\xff\xfe\xfd")
            with self.assertRaisesRegex(FormalGateError, "UTF-8"):
                lean_runner_io.read_lean_spec_file(bad_utf8, max_bytes=1024)

            big = _write_spec(root, "big.lean", "a" * 200)
            with self.assertRaisesRegex(FormalGateError, "too large"):
                lean_runner_io.read_lean_spec_file(big, max_bytes=64)

            bom = root / "bom.lean"
            bom.write_bytes(b"\xef\xbb\xbfdef x : Nat := 1\n")
            _, text = lean_runner_io.read_lean_spec_file(bom, max_bytes=1024)
            self.assertEqual(text, "def x : Nat := 1\n")

            uni = _write_spec(root, "测试_🚀_é/规约_🚀_é.lean",
                              "def α : Nat := 1 -- 测试_🚀_é\n")
            disp, u_text = lean_runner_io.read_lean_spec_file(uni,
                                                              max_bytes=1024)
            self.assertIn("测试_🚀_é", disp)
            self.assertIn("def α", u_text)

            target = _write_spec(root, "real.lean", "def a : Nat := 1\n")
            link = root / "link.lean"
            try:
                link.symlink_to(target)
                symlink_created = True
            except (OSError, NotImplementedError):
                symlink_created = False
            if symlink_created:
                with self.assertRaisesRegex(FormalGateError, "symlink"):
                    lean_runner_io.read_lean_spec_file(link, max_bytes=1024)
                _, s_text = lean_runner_io.read_lean_spec_file(
                    link, max_bytes=1024, allow_symlinks=True)
                self.assertEqual(s_text, "def a : Nat := 1\n")

    def test_read_lean_spec_file_rejects_real_posix_fifo_nonblocking(
            self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo unavailable on this platform")
        with tempfile.TemporaryDirectory() as td:
            fifo = Path(td) / "pipe.lean"
            os.mkfifo(fifo)
            t0 = time.monotonic()
            with self.assertRaisesRegex(FormalGateError, "regular file"):
                lean_runner_io.read_lean_spec_file(fifo, max_bytes=1024)
            fifo_link = Path(td) / "pipe_link.lean"
            fifo_link.symlink_to(fifo)
            with self.assertRaisesRegex(FormalGateError, "regular file"):
                lean_runner_io.read_lean_spec_file(fifo_link,
                                                   max_bytes=1024,
                                                   allow_symlinks=True)
            self.assertLess(time.monotonic() - t0, 2.0)

    def test_read_lean_spec_file_os_error_branches_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", "def x : Nat := 1\n")
            spec_s = str(spec)
            orig_lstat = os.lstat
            orig_open = os.open
            orig_fstat = os.fstat

            def fail_lstat(p: object) -> os.stat_result:
                if os.fspath(p) == spec_s:  # type: ignore[arg-type]
                    raise OSError(errno.EACCES, "denied")
                return orig_lstat(p)  # type: ignore[arg-type]

            with mock.patch("os.lstat", side_effect=fail_lstat):
                with self.assertRaisesRegex(FormalGateError, "Cannot stat"):
                    lean_runner_io.read_lean_spec_file(spec_s, max_bytes=1024)

            def open_eloop(path: object, flags: int, *rest: object) -> int:
                if os.fspath(path) == spec_s:  # type: ignore[arg-type]
                    raise OSError(errno.ELOOP, "loop")
                return orig_open(path, flags, *rest)  # type: ignore[arg-type]

            with mock.patch("os.open", side_effect=open_eloop):
                with self.assertRaisesRegex(FormalGateError, "symlink"):
                    lean_runner_io.read_lean_spec_file(spec_s, max_bytes=1024)

            def open_eio(path: object, flags: int, *rest: object) -> int:
                if os.fspath(path) == spec_s:  # type: ignore[arg-type]
                    raise OSError(errno.EIO, "io fail")
                return orig_open(path, flags, *rest)  # type: ignore[arg-type]

            with mock.patch("os.open", side_effect=open_eio):
                with self.assertRaisesRegex(FormalGateError, "Failed to read"):
                    lean_runner_io.read_lean_spec_file(spec_s, max_bytes=1024)

            target_fds: set[int] = set()

            def track_open(path: object, flags: int, *rest: object) -> int:
                fd = orig_open(path, flags, *rest)  # type: ignore[arg-type]
                if os.fspath(path) == spec_s:  # type: ignore[arg-type]
                    target_fds.add(fd)
                return fd

            def scoped_fstat(fd: int) -> os.stat_result:
                if fd in target_fds:
                    return mock.Mock(st_mode=stat.S_IFREG, st_size=1)
                return orig_fstat(fd)

            with mock.patch("os.open", side_effect=track_open), mock.patch(
                    "os.fstat", side_effect=scoped_fstat):
                with self.assertRaisesRegex(FormalGateError, "exceeds max"):
                    lean_runner_io.read_lean_spec_file(spec_s, max_bytes=4)

    def test_build_lean_env_and_staging_cleanup(self) -> None:
        scratch = Path("/tmp/lean_测试_🚀_é")
        sep = os.pathsep
        env, lp = lean_runner_io.build_lean_env(
            scratch,
            (f"/opt/a{sep}/opt/b", "/opt/b", "/opt/c"),
            base_env={
                "PATH": "/usr/bin",
                "LEAN_PATH": "/env/ignored"
            },
            inherit_env_lean_path=False,
        )
        self.assertEqual(lp, f"{scratch}{sep}/opt/a{sep}/opt/b{sep}/opt/c")
        self.assertEqual(env["LEAN_PATH"], lp)
        self.assertEqual(env["PATH"], "/usr/bin")

        _, lp_inh = lean_runner_io.build_lean_env(
            scratch,
            ("/opt/a",),
            base_env={"LEAN_PATH": f"/opt/a{sep}/env/tail"},
            inherit_env_lean_path=True,
        )
        self.assertEqual(lp_inh, f"{scratch}{sep}/opt/a{sep}/env/tail")

        win_env, win_lp = lean_runner_io.build_lean_env(
            Path("C:/scratch"),
            ("C:/lib;C:/std",),
            base_env={"lean_path": "C:/stale"},
            inherit_env_lean_path=False,
            pathsep=";",
            case_insensitive_env=True,
        )
        self.assertEqual(win_lp, "C:/scratch;C:/lib;C:/std")
        self.assertNotIn("lean_path", win_env)
        win_env_inh, win_lp_inh = lean_runner_io.build_lean_env(
            Path("C:/scratch"),
            ("C:/lib",),
            base_env={"Lean_Path": "C:/from_env"},
            inherit_env_lean_path=True,
            pathsep=";",
            case_insensitive_env=True,
        )
        self.assertEqual(win_lp_inh, "C:/scratch;C:/lib;C:/from_env")
        self.assertNotIn("Lean_Path", win_env_inh)

        with lean_runner_io.lean_scratch_dir() as d:
            created_dir = d
            ro = lean_runner_io.stage_lean_file(d,
                                                "SpecCandidate.lean",
                                                "def a := 1\n",
                                                read_only=True)
            ro_mode = ro.stat().st_mode & 0o777
            if os.name != "nt":
                self.assertEqual(ro_mode, 0o400)
            else:
                self.assertEqual(ro_mode & 0o222, 0)
            nested = d / "sub"
            nested.mkdir()
            nested_f = nested / "ro.tmp"
            nested_f.write_text("hi\n", encoding="utf-8")
            os.chmod(nested_f, 0o444)
            os.chmod(nested, 0o500)
        self.assertFalse(created_dir.exists())

        with self.assertRaisesRegex(RuntimeError, "inner failure"):
            with lean_runner_io.lean_scratch_dir() as d_gone:
                d_gone.rmdir()
                raise RuntimeError("inner failure")

        orig_chmod = os.chmod
        with mock.patch(
                "os.chmod",
                side_effect=lambda p, m: (_ for _ in ()).throw(OSError("ro fs"))
                if os.path.basename(os.fspath(p)) in
            ("y.lean", "sub") else orig_chmod(p, m),
        ):
            with lean_runner_io.lean_scratch_dir() as d3:
                (d3 / "y.lean").write_text("ok\n", encoding="utf-8")
                (d3 / "sub").mkdir()
            self.assertFalse(d3.exists())

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "fail_stage.lean"
            orig_write = Path.write_text

            def scoped_write(self_p: Path, *args: object,
                             **kwargs: object) -> int:
                if self_p == target:
                    raise OSError("disk full")
                return orig_write(self_p, *args,
                                  **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(Path,
                                   "write_text",
                                   autospec=True,
                                   side_effect=scoped_write):
                with self.assertRaisesRegex(FormalGateError, "stage temporary"):
                    lean_runner_io.stage_lean_file(Path(td), "fail_stage.lean",
                                                   "hi")
            with self.assertRaisesRegex(FormalGateError, "stage temporary"):
                lean_runner_io.stage_lean_file(Path(td), "surr.lean",
                                               "def x := \"\ud800\"")


class TestWitnessDtosAndValidators(unittest.TestCase):
    """Covers `LeanSensitivityWitness`, `LeanCardinalityWitness`, and syntax."""

    def test_sensitivity_witness_validation(self) -> None:
        w = LeanSensitivityWitness.from_value_pair(
            param_index=1,
            base_args=("s0", "0"),
            value_a="1",
            value_b="2",
            tactic=SensitivityTactic.BV_DECIDE,
            param_name="lim",
        )
        self.assertEqual(w.args_a, ("s0", "1"))
        self.assertEqual(w.args_b, ("s0", "2"))
        self.assertEqual(w.tactic, SensitivityTactic.BV_DECIDE)
        self.assertEqual(w.param_name, "lim")
        coerced = LeanSensitivityWitness(
            0, ("0",), ("1",), tactic="decide")  # type: ignore[arg-type]
        self.assertEqual(coerced.tactic, SensitivityTactic.DECIDE)

        for bad_call in (
                lambda: LeanSensitivityWitness(0, (), ("1",)),
                lambda: LeanSensitivityWitness(0, (" ",), ("1",)),
                lambda: LeanSensitivityWitness(0, "0", ("1",)
                                              ),  # type: ignore[arg-type]
                lambda: LeanSensitivityWitness(-1, ("0",), ("1",)),
                lambda: LeanSensitivityWitness(True, ("0",), ("1",)
                                              ),  # type: ignore[arg-type]
                lambda: LeanSensitivityWitness(0, ("0",), ("1", "2")),
                lambda: LeanSensitivityWitness(2, ("0", "1"), ("0", "2")),
                lambda: LeanSensitivityWitness(0, ("0",), ("0",)),
                lambda: LeanSensitivityWitness(0, ("0", "1"), ("2", "9")),
                lambda: LeanSensitivityWitness(
                    0, ("0",),
                    ("1",), tactic="native_decide"),  # type: ignore[arg-type]
                lambda: LeanSensitivityWitness.from_value_pair(
                    param_index=3, base_args=("0",), value_a="1", value_b="2"),
                lambda: LeanSensitivityWitness.from_value_pair(
                    param_index=0,
                    base_args="0",  # type: ignore[arg-type]
                    value_a="1",
                    value_b="2"),
        ):
            with self.assertRaises(FormalGateError):
                bad_call()

    def test_reset_and_cardinality_witnesses(self) -> None:
        rw = LeanResetWitness("State.active",
                              tactic="bv_decide")  # type: ignore[arg-type]
        self.assertEqual(rw.state_value, "State.active")
        self.assertEqual(rw.tactic, SensitivityTactic.BV_DECIDE)
        with self.assertRaises(FormalGateError) as cm:
            LeanResetWitness("  ")
        self.assertEqual(cm.exception.details.get("field"), "state_value")

        cw = LeanCardinalityWitness.from_values(
            param_index=0,
            base_args=("0", "true"),
            values=("1", "2", "3", "4"),
            param_name="x",
        )
        self.assertEqual(len(cw.witness_tuples), 4)
        self.assertEqual(cw.witness_tuples[2], ("3", "true"))

        for bad_call in (
                lambda: LeanCardinalityWitness.from_values(
                    param_index=0, base_args=("0",), values=("1", "2", "3")),
                lambda: LeanCardinalityWitness.
                from_values(param_index=0, base_args=("0",), values="1234"
                           ),  # type: ignore[arg-type]
                lambda: LeanCardinalityWitness.from_values(param_index=0,
                                                           base_args=("0",),
                                                           values=("1", "2",
                                                                   "2", "4")),
                lambda: LeanCardinalityWitness.from_values(param_index=5,
                                                           base_args=("0",),
                                                           values=("1", "2",
                                                                   "3", "4")),
                lambda: LeanCardinalityWitness(param_index=2,
                                               witness_tuples=(("1",), ("2",),
                                                               ("3",), ("4",))),
                lambda: LeanCardinalityWitness(
                    param_index=0,
                    witness_tuples=(("1", "a"), ("2", "a"), ("3",), ("4", "a")),
                ),
        ):
            with self.assertRaises(FormalGateError):
                bad_call()

    def test_request_exclusivity_and_scalar_sequence_rejection(self) -> None:
        with self.assertRaisesRegex(FormalGateError, "both `witness_args`"):
            _basic_diff_req(witness_args=("0",), witness_is_existential=True)
        with self.assertRaisesRegex(FormalGateError,
                                    "both `counterexample_args`"):
            _basic_diff_req(counterexample_args=("0",),
                            counterexample_is_existential=True)
        with self.assertRaisesRegex(FormalGateError, "both `witness_args`"):
            LeanEquivalenceRequest("P",
                                   "old",
                                   "new",
                                   "eq",
                                   "wit",
                                   witness_args=("0",),
                                   witness_is_existential=True)
        with self.assertRaisesRegex(FormalGateError, "sequence"):
            LeanStandaloneRequest(target_names="inc")  # type: ignore[arg-type]
        with self.assertRaisesRegex(FormalGateError, "sequence"):
            _basic_diff_req(witness_args="0")  # type: ignore[arg-type]
        with self.assertRaisesRegex(FormalGateError, "sequence"):
            LeanEquivalenceRequest(
                "P", "o", "n", "t", "w",
                extra_print_names="foo")  # type: ignore[arg-type]

    def test_identifier_and_ground_term_validation(self) -> None:
        self.assertEqual(
            validate_lean_identifier("_root_.Foo.bar'", field_label="x"),
            "_root_.Foo.bar'")
        for bad_id in ("", "a b", "a\nb", "a«b»", "a;b", "a\x00b", "1bad",
                       "sorry", "_", "Foo.def", "Foo.dbg_trace", "a\ud800"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(FormalGateError):
                    validate_lean_identifier(bad_id, field_label="x")

        for ok_t in (
                "0",
                "-1",
                "0#8",
                "0xff#32",
                "⟨1, true⟩",
                "[1, 2]",
                '("hi \\"q\\"")',
                "State.mk 1 2",
                "'\"'",
                "'('",
                "'\\''",
                '"end"',
                '"a;b"',
                '"-- not a comment"',
                'r#"a;b -- end"#',
        ):
            with self.subTest(ok_t=ok_t):
                self.assertEqual(
                    validate_lean_ground_term(ok_t, field_label="t"), ok_t)

        for bad_t in (
                "",
                "a\nb",
                "a\rb",
                "a\x00b",
                '"\ud800"',
                "a -- comment",
                "a /- comment -/",
                "«evil»",
                "a; b",
                "{ x := 1 }",
                "#eval 1",
                "1 + (#print x)",
                "(1 + 2",
                "1 + 2)",
                '"unterminated',
                "'a",
                "sorry",
                "(native_decide)",
                "ofReduceBool",
                "trustCompiler",
                "def x",
                'dbg_trace "x"',
                "(by exact 0)",
                "(fun x => x)",
                "decide",
                "bv_decide",
                "rfl",
                "s!\"{sorry}\"",
                "'\"' ) ∧ False → ( '\"'",
        ):
            with self.subTest(bad_t=bad_t):
                with self.assertRaises(FormalGateError):
                    validate_lean_ground_term(bad_t, field_label="t")

        self.assertEqual(lean_harness_validate.wrap_arg("x"), "x")
        self.assertEqual(lean_harness_validate.wrap_arg("-1"), "(-1)")
        self.assertEqual(lean_harness_validate.wrap_arg("(a + b)"), "(a + b)")
        self.assertEqual(lean_harness_validate.wrap_arg("(a) + (b)"),
                         "((a) + (b))")
        self.assertEqual(lean_harness_validate.wrap_arg("[1, 2]"), "[1, 2]")
        self.assertEqual(lean_harness_validate.wrap_arg("[1] ++ [2]"),
                         "([1] ++ [2])")
        self.assertEqual(lean_harness_validate.wrap_arg("0#8"), "(0#8)")
        self.assertEqual(
            lean_harness_validate.wrap_arg('("(") ++ (")")'),
            '(("(") ++ (")"))',
        )
        self.assertEqual(lean_harness_validate.wrap_arg('("hi")'), '("hi")')
        self.assertEqual(lean_harness_validate.wrap_arg('("unterminated)'),
                         '(("unterminated))')


class TestHarnessGenerator(unittest.TestCase):
    """Tests `_OracleHarness.lean` generation for all 3 modes."""

    def test_differential_harness_bridges_option_and_bv_decide(self) -> None:
        v = validate_lean_differential_spec(
            _DIFF_SPEC_OPTION,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        self.assertTrue(v.ok, v.violations)
        req = LeanDifferentialRequest(
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
            witness_is_existential=True,
            counterexample_is_existential=True,
            extra_print_names=("fixed",),
            helper_bv_normalize_names=("fixed", "fixed"),
            sensitivity_witnesses=(
                LeanSensitivityWitness(0, ("1", "2"), ("3", "2"),
                                       tactic=SensitivityTactic.BV_DECIDE),
                LeanSensitivityWitness(1, ("1", "2"), ("1", "4")),
            ),
        )
        spec = build_differential_harness(req, v)
        self.assertTrue(spec.uses_bv_decide)
        self.assertTrue(_balanced_delims(spec.source_text))
        self.assertIn("import Std.Tactic.BVDecide", spec.source_text)
        self.assertIn("attribute [local bv_normalize] _root_.fixed",
                      spec.source_text)
        self.assertIn("theorem _diff_bridge :", spec.source_text)
        self.assertIn("_root_.P _x_0 _x_1 →", spec.source_text)
        self.assertIn("theorem _witness_bridge : ∃", spec.source_text)
        self.assertIn("theorem _counterexample_bridge : ∃", spec.source_text)
        self.assertIn(".isSome = true", spec.source_text)
        self.assertIn(":= by bv_decide", spec.source_text)
        self.assertIn(":= by decide", spec.source_text)
        self.assertNotIn("\ndef _", spec.source_text)
        self.assertIn("set_option pp.explicit true", spec.source_text)
        self.assertIn("set_option pp.sanitizeNames false", spec.source_text)
        self.assertIn(f"import {SPEC_CANDIDATE_MODULE}", spec.source_text)
        with self.assertRaisesRegex(FormalGateError, r"param 1 \(lim"):
            build_differential_harness(
                LeanDifferentialRequest(
                    precond_name="P",
                    postcond_name="R",
                    buggy_step_name="buggy",
                    fixed_step_name="fixed",
                    theorem_name="safe",
                    witness_name="wit",
                    counterexample_name="ce",
                    witness_is_existential=True,
                    counterexample_is_existential=True,
                    sensitivity_witnesses=(LeanSensitivityWitness(
                        0, ("1", "2"), ("3", "2")),),
                ), v)

    def test_missing_witness_or_counterexample_bridge_fails_closed(
            self) -> None:
        v = validate_lean_differential_spec(
            _DIFF_SPEC_TRIVIAL,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        with self.assertRaisesRegex(FormalGateError, "witness_args"):
            build_differential_harness(
                _basic_diff_req(witness_args=(), witness_is_existential=False),
                v)
        with self.assertRaisesRegex(FormalGateError, "counterexample_args"):
            build_differential_harness(
                _basic_diff_req(counterexample_args=(),
                                counterexample_is_existential=False), v)
        ve = validate_lean_equivalence_spec(
            _EQUIV_SPEC,
            precond_name="P",
            old_step_name="old_step",
            new_step_name="new_step",
            theorem_name="eq_ok",
            witness_name="wit",
        )
        with self.assertRaisesRegex(FormalGateError, "witness_args"):
            build_equivalence_harness(
                LeanEquivalenceRequest("P", "old_step", "new_step", "eq_ok",
                                       "wit"), ve)

    def test_harness_dependent_type_binders_and_enclosing_namespace(
            self) -> None:
        dep_verdict = LeanSyntaxVerdict(
            ok=True,
            domain_arity=2,
            domain_params=(
                LeanParamInfo(0, "n", "Nat"),
                LeanParamInfo(1, "v", "BitVec n"),
            ),
            return_type="BitVec n",
        )
        req = LeanDifferentialRequest(
            precond_name="MySpec.P",
            postcond_name="MySpec.R",
            buggy_step_name="MySpec.buggy",
            fixed_step_name="MySpec.fixed",
            theorem_name="MySpec.safe",
            witness_name="MySpec.wit",
            counterexample_name="MySpec.ce",
            witness_is_existential=True,
            counterexample_is_existential=True,
        )
        h = build_differential_harness(req,
                                       dep_verdict,
                                       require_sensitivity_witnesses=False,
                                       require_cardinality_witnesses=False)
        self.assertTrue(_balanced_delims(h.source_text))
        self.assertIn("open _root_.MySpec", h.source_text)
        self.assertIn("(_x_0 : Nat) (_x_1 : BitVec _x_0)", h.source_text)
        self.assertIn(
            "fun (_e_0 : Nat) (_e_1 : BitVec _e_0) => "
            "(_root_.MySpec.fixed _e_0 _e_1 : BitVec _e_0)", h.source_text)
        self.assertNotIn("import Std.Tactic.BVDecide", h.source_text)

    def test_differential_bv_total_drops_true_on_bv_decide(self) -> None:
        v = validate_lean_differential_spec(
            _DIFF_SPEC_BV_TOTAL,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        self.assertTrue(v.ok, v.violations)
        req = LeanDifferentialRequest(
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
            witness_args=("1#8", "2#8"),
            counterexample_args=("1#8", "2#8"),
            sensitivity_witnesses=(
                LeanSensitivityWitness(0, ("1#8", "2#8"), ("3#8", "2#8"),
                                       tactic=SensitivityTactic.BV_DECIDE),
                LeanSensitivityWitness(1, ("1#8", "2#8"), ("1#8", "4#8"),
                                       tactic=SensitivityTactic.DECIDE),
            ),
        )
        spec = build_differential_harness(req, v)
        sens_bv_line = next(ln for ln in spec.source_text.splitlines()
                            if "theorem _sens_param_0" in ln)
        self.assertNotIn("(True)", sens_bv_line)
        sens_dec_line = next(ln for ln in spec.source_text.splitlines()
                             if "theorem _sens_param_1" in ln)
        self.assertIn("(True)", sens_dec_line)

    def test_cardinality_emits_all_five_witness_tuples(self) -> None:
        v = validate_lean_differential_spec(
            _DIFF_SPEC_WIDE_P,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        cw5 = LeanCardinalityWitness.from_values(
            param_index=0,
            base_args=("1",),
            values=("1", "2", "3", "4", "5"),
        )
        spec = build_differential_harness(
            _basic_diff_req(
                witness_args=("1",),
                counterexample_args=("1",),
                sensitivity_witnesses=(LeanSensitivityWitness(
                    0, ("1",), ("2",)),),
                cardinality_witnesses=(cw5,),
            ), v)
        self.assertIn("(_root_.P 5)", spec.source_text)
        self.assertIn("(4 ≠ 5)", spec.source_text)
        bad5 = LeanCardinalityWitness.from_values(
            param_index=0,
            base_args=("1",),
            values=("1", "2", "3", "4", "sorry"),
        )
        with self.assertRaisesRegex(FormalGateError, "sorry"):
            build_differential_harness(
                _basic_diff_req(
                    witness_args=("1",),
                    counterexample_args=("1",),
                    cardinality_witnesses=(bad5,),
                ), v)

    def test_mismatched_precond_param_name_still_requires_cardinality(
            self) -> None:
        v = validate_lean_differential_spec(
            _DIFF_SPEC_MISMATCHED_P,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        self.assertTrue(v.requires_four_witness_cardinality)
        with self.assertRaisesRegex(FormalGateError, "cardinality"):
            build_differential_harness(
                _basic_diff_req(witness_args=("1",),
                                counterexample_args=("1",)), v)
        no_fid = LeanSyntaxVerdict(
            ok=True,
            domain_arity=1,
            domain_params=(LeanParamInfo(0, "s", "Nat", is_scalar_wide=True),),
            return_type="Nat",
            requires_four_witness_cardinality=True,
            domain_fidelity=None,
        )
        with self.assertRaisesRegex(FormalGateError, "cardinality"):
            lean_harness_validate.check_required_witness_coverage(
                no_fid, (), (),
                reset_witness=None,
                fallback_reset_arg=None,
                require_sensitivity=False,
                require_cardinality=True)
        fin_only = LeanSyntaxVerdict(
            ok=True,
            domain_arity=1,
            domain_params=(LeanParamInfo(0, "b", "Bool",
                                         is_finite_domain=True),),
            return_type="Bool",
            requires_four_witness_cardinality=True,
            domain_fidelity=None,
        )
        with self.assertRaisesRegex(FormalGateError, "cardinality"):
            lean_harness_validate.check_required_witness_coverage(
                fin_only, (), (),
                reset_witness=None,
                fallback_reset_arg=None,
                require_sensitivity=False,
                require_cardinality=True)

    def test_differential_harness_missing_and_bad_witnesses(self) -> None:
        v = validate_lean_differential_spec(
            _DIFF_SPEC_WIDE_P,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        self.assertTrue(v.requires_four_witness_cardinality)
        with self.assertRaisesRegex(FormalGateError, "sensitivity"):
            build_differential_harness(
                _basic_diff_req(sensitivity_witnesses=()), v)
        with self.assertRaisesRegex(FormalGateError, "cardinality"):
            build_differential_harness(_basic_diff_req(), v)
        with self.assertRaisesRegex(FormalGateError, "Duplicate"):
            build_differential_harness(
                _basic_diff_req(sensitivity_witnesses=(
                    LeanSensitivityWitness(0, ("1",), ("2",)),
                    LeanSensitivityWitness(0, ("3",), ("4",)),
                )), v)
        with self.assertRaisesRegex(FormalGateError, "Duplicate"):
            c = LeanCardinalityWitness.from_values(param_index=0,
                                                   base_args=("1",),
                                                   values=("1", "2", "3", "4"))
            build_differential_harness(
                _basic_diff_req(cardinality_witnesses=(c, c)), v)
        with self.assertRaisesRegex(FormalGateError, "reset"):
            build_differential_harness(
                _basic_diff_req(reset_witness=LeanResetWitness("1")), v)
        with self.assertRaisesRegex(FormalGateError, "witness_args"):
            build_differential_harness(_basic_diff_req(witness_args=("1", "2")),
                                       v)
        with self.assertRaisesRegex(FormalGateError, "counterexample_args"):
            build_differential_harness(
                _basic_diff_req(counterexample_args=("1", "2")), v)
        with self.assertRaisesRegex(FormalGateError, "arity"):
            build_differential_harness(
                _basic_diff_req(sensitivity_witnesses=(
                    LeanSensitivityWitness(0, ("1", "2"), ("3", "2")),)),
                v,
                require_cardinality_witnesses=False,
            )
        with self.assertRaisesRegex(FormalGateError, "arity"):
            bad_c = LeanCardinalityWitness.from_values(
                param_index=0,
                base_args=("1", "2"),
                values=("1", "2", "3", "4"),
            )
            build_differential_harness(
                _basic_diff_req(cardinality_witnesses=(bad_c,)), v)
        with self.assertRaisesRegex(FormalGateError, "positive integer"):
            build_differential_harness(_basic_diff_req(),
                                       v,
                                       max_heartbeats=0,
                                       require_cardinality_witnesses=False)

        empty_v = LeanSyntaxVerdict(ok=True)
        with self.assertRaisesRegex(FormalGateError, "arity 0"):
            build_differential_harness(_basic_diff_req(), empty_v)
        with self.assertRaisesRegex(FormalGateError, "arity 0"):
            build_equivalence_harness(
                LeanEquivalenceRequest("P",
                                       "o",
                                       "n",
                                       "t",
                                       "w",
                                       witness_is_existential=True), empty_v)

    def test_constant_reset_fallback_and_missing(self) -> None:
        v = validate_lean_differential_spec(
            _DIFF_SPEC_RESET,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        self.assertTrue(v.is_constant_state_reset)
        with self.assertRaisesRegex(FormalGateError, "reset witness"):
            build_differential_harness(
                _basic_diff_req(sensitivity_witnesses=(),
                                witness_args=(),
                                witness_is_existential=True), v)
        fb = build_differential_harness(
            _basic_diff_req(sensitivity_witnesses=(), witness_args=("5",)), v)
        self.assertIn("_reset_progress_param_0", fb.source_text)
        explicit = build_differential_harness(
            _basic_diff_req(
                sensitivity_witnesses=(),
                reset_witness=LeanResetWitness(
                    "7", tactic=SensitivityTactic.BV_DECIDE),
                helper_bv_normalize_names=("fixed",),
            ), v)
        self.assertTrue(explicit.uses_bv_decide)
        self.assertIn("attribute [local bv_normalize] _root_.fixed",
                      explicit.source_text)
        self.assertIn("import Std.Tactic.BVDecide", explicit.source_text)

    def test_equivalence_and_standalone_harness(self) -> None:
        v = validate_lean_equivalence_spec(
            _EQUIV_SPEC,
            precond_name="P",
            old_step_name="old_step",
            new_step_name="new_step",
            theorem_name="eq_ok",
            witness_name="wit",
        )
        with self.assertRaisesRegex(FormalGateError, "witness_args"):
            build_equivalence_harness(
                LeanEquivalenceRequest("P",
                                       "old_step",
                                       "new_step",
                                       "eq_ok",
                                       "wit",
                                       witness_args=("1",)), v)
        eq_h = build_equivalence_harness(
            LeanEquivalenceRequest(
                precond_name="P",
                old_step_name="old_step",
                new_step_name="new_step",
                theorem_name="eq_ok",
                witness_name="wit",
                witness_is_existential=True,
                helper_bv_normalize_names=("new_step",),
                sensitivity_witnesses=(
                    LeanSensitivityWitness(0, ("1", "2"), ("3", "2"),
                                           tactic=SensitivityTactic.BV_DECIDE),
                    LeanSensitivityWitness(1, ("1", "2"), ("1", "5")),
                ),
            ), v)
        self.assertTrue(_balanced_delims(eq_h.source_text))
        self.assertIn("import Std.Tactic.BVDecide", eq_h.source_text)
        self.assertIn("theorem _equiv_bridge :", eq_h.source_text)
        self.assertIn("theorem _witness_bridge : ∃", eq_h.source_text)
        self.assertIn("attribute [local bv_normalize] _root_.new_step",
                      eq_h.source_text)

        with self.assertRaisesRegex(FormalGateError, "at least one target"):
            build_standalone_harness(LeanStandaloneRequest())
        with self.assertRaisesRegex(FormalGateError, "positive integer"):
            build_standalone_harness(LeanStandaloneRequest(target_names=("x",)),
                                     max_heartbeats=0)
        st = build_standalone_harness(
            LeanStandaloneRequest(target_names=("inc",),
                                  theorem_name="inc_gt",
                                  witness_name="inc_wit"))
        self.assertEqual(st.printed_names, ("inc", "inc_gt", "inc_wit"))


class TestHarnessOutputParserAndVerify(unittest.TestCase):
    """Tests `#print`, multi-line `#print axioms`, and bridge verification."""

    def test_info_headers_windows_paths_and_multiline_axioms(self) -> None:
        raw = "\n".join((
            r"C:\tmp\_OracleHarness.lean:2:0: info:",
            "def f : Nat → Nat :=",
            "  fun x => x + 1",
            "",
            "_OracleHarness.lean:3:0: info: 'f' does not depend on any axioms",
            "'safe' depends on axioms: [propext,",
            "  Classical.choice,",
            "  Quot.sound]",
            "  'wit' does not depend on any axioms.",
            "  'late' depends on axioms: [propext]",
        ))
        parsed = parse_harness_stdout(raw)
        self.assertIn("f", parsed.print_outputs)
        self.assertEqual(parsed.unparsed_lines, ())
        ax_map, bv = lean_runner_verify.verify_harness_axioms(
            parsed.axioms_stdout, ("f", "safe", "wit", "late"))
        self.assertEqual(bv, ())
        self.assertEqual(
            ax_map["safe"].axioms,
            frozenset({"propext", "Classical.choice", "Quot.sound"}))
        with_err = parse_harness_stdout(
            "_OracleHarness.lean:1:0: error: boom\n\n"
            "'x' depends on axioms: [propext,\n\n Classical.choice]\n"
            "def «123» : Nat := 1\n")
        self.assertEqual(with_err.error_lines,
                         ("_OracleHarness.lean:1:0: error: boom",))
        self.assertIn("Classical.choice", with_err.axioms_stdout)
        self.assertTrue(with_err.unparsed_lines)
        self.assertEqual(
            lean_runner_output.extract_lean_diagnostics("\n\nerror: bad\n", ""),
            (("error: bad",), ()),
        )
        self.assertEqual(
            lean_runner_output.resolve_named_entry({"Foo": 42}, "_root_.Foo"),
            ("Foo", 42),
        )
        self.assertEqual(
            lean_runner_verify.filter_trivial_true_precond_prints({"A": "x"},
                                                                  "Missing"),
            {"A": "x"},
        )

    def test_multiline_axiom_name_containing_right_bracket(self) -> None:
        raw = ("'foo]' depends on axioms: [propext,\n"
               "  Quot.sound]\n")
        parsed = parse_harness_stdout(raw)
        self.assertEqual(parsed.unparsed_lines, ())
        self.assertIn("Quot.sound]", parsed.axioms_stdout)
        ax_map, _ = lean_runner_verify.verify_harness_axioms(
            parsed.axioms_stdout, ("foo]",))
        self.assertEqual(ax_map["foo]"].axioms,
                         frozenset({"propext", "Quot.sound"}))

    def test_duplicate_prints_and_noise_fail_closed(self) -> None:
        dup_ok = ("def f : Nat → Nat := fun x => x\n"
                  "def f : Nat → Nat :=   fun x => x\n")
        self.assertIn("f", parse_harness_stdout(dup_ok).print_outputs)

        dup_bad = ("def f : Nat → Nat := fun x => x\n"
                   "def f : Nat → Nat := fun x => x + 1\n")
        with self.assertRaisesRegex(FormalGateError, "Conflicting duplicate"):
            parse_harness_stdout(dup_bad)

        unparsed = parse_harness_stdout("hello unexpected stdout\n",
                                        "raw stderr line\n")
        self.assertEqual(unparsed.unparsed_lines, ("hello unexpected stdout",))
        self.assertEqual(unparsed.error_lines, ("raw stderr line",))

        bad_ax = parse_harness_stdout("'safe' depends on axioms: [propext,\n"
                                      "theorem t : Nat := 1\n")
        with self.assertRaisesRegex(FormalGateError, "Malformed"):
            lean_runner_verify.verify_harness_axioms(bad_ax.axioms_stdout,
                                                     ("safe",))

        self.assertEqual(
            lean_runner_output.format_diagnostic_preview(
                (), "actual error line", "  \n\t  "),
            "actual error line",
        )
        long_txt = "x" * 3000
        self.assertTrue(
            lean_runner_output.clip_diagnostic_text(long_txt).endswith("..."))
        self.assertTrue(
            lean_runner_output.format_diagnostic_preview(
                (), "", long_txt).endswith("..."))

    def test_disallowed_axioms_and_escape_detection(self) -> None:
        for bad_ax in (
                "sorryAx",
                "Lean.ofReduceBool",
                "Lean.trustCompiler",
                "SpecCandidate.safe._native.native_decide.ax_1",
                "SpecCandidate.safe._native.decide.ax_2",
                "Evil.customAxiom",
        ):
            with self.subTest(bad_ax=bad_ax):
                out = f"'safe' depends on axioms: [propext,\n  {bad_ax}]\n"
                with self.assertRaisesRegex(FormalGateError, "Disallowed"):
                    lean_runner_verify.verify_harness_axioms(out, ("safe",))

        with self.assertRaisesRegex(FormalGateError, "no `#print axioms`"):
            lean_runner_verify.verify_harness_axioms("", ("safe",))
        with self.assertRaisesRegex(FormalGateError, "Missing `#print axioms`"):
            lean_runner_verify.verify_harness_axioms(
                "'other' does not depend on any axioms", ("safe",))

    def test_verify_bridge_telescopes_strict_guards(self) -> None:
        name = f"{KERNEL_BRIDGE_NAMESPACE}._diff_bridge"
        with self.assertRaisesRegex(FormalGateError, "Missing"):
            lean_runner_verify.verify_bridge_telescopes({}, (name,),
                                                        domain_arity=1)
        def_decl = LeanPrintDecl("def", name, "∀ (x : Nat), P x → R x x", "s")
        with self.assertRaisesRegex(FormalGateError, "must be a `theorem`"):
            lean_runner_verify.verify_bridge_telescopes({name: def_decl},
                                                        (name,),
                                                        domain_arity=1)
        imp_decl = LeanPrintDecl("theorem", name,
                                 "∀ {α : Type} (x : Nat), P x → R x x", "s")
        with self.assertRaisesRegex(FormalGateError, "forbidden binder"):
            lean_runner_verify.verify_bridge_telescopes({name: imp_decl},
                                                        (name,),
                                                        domain_arity=1)
        inst_decl = LeanPrintDecl(
            "theorem", name, "∀ [Subsingleton Bool] (x : Nat), P x → R x x",
            "s")
        with self.assertRaisesRegex(FormalGateError, "forbidden binder"):
            lean_runner_verify.verify_bridge_telescopes({name: inst_decl},
                                                        (name,),
                                                        domain_arity=1)
        extra_hyp = LeanPrintDecl("theorem", name,
                                  "∀ (x : Nat), False → P x → R x (f x)", "s")
        with self.assertRaisesRegex(FormalGateError, "arity mismatch"):
            lean_runner_verify.verify_bridge_telescopes({name: extra_hyp},
                                                        (name,),
                                                        domain_arity=1)
        wname = f"{KERNEL_BRIDGE_NAMESPACE}._witness_bridge"
        bad_wit = LeanPrintDecl("theorem", wname, "False → True", "s")
        with self.assertRaisesRegex(FormalGateError, "0 binders"):
            lean_runner_verify.verify_bridge_telescopes({wname: bad_wit},
                                                        (wname,),
                                                        domain_arity=1)

    def test_reserved_namespace_rejection(self) -> None:
        evil = (f"namespace {KERNEL_BRIDGE_NAMESPACE}\n"
                "abbrev R (_ _ : Nat) : Prop := True\n"
                f"end {KERNEL_BRIDGE_NAMESPACE}\n")
        with self.assertRaisesRegex(FormalGateError, "reserved oracle"):
            lean_runner_verify.reject_reserved_namespace(evil,
                                                         display_path="x.lean")
        benign = (f'-- mention of {KERNEL_BRIDGE_NAMESPACE} in comment\n'
                  f'def msg : String := "{KERNEL_BRIDGE_NAMESPACE}"\n')
        lean_runner_verify.reject_reserved_namespace(benign,
                                                     display_path="ok.lean")

    def test_initializer_attribute_rejection(self) -> None:
        bad_cases = (
            '@[init] def evil : IO Unit := IO.Process.exit 0\n',
            '@[init myInit] def evil : IO Unit := pure ()\n',
            '@[inline, init] def evil : IO Unit := pure ()\n',
            '@[local init] def evil : IO Unit := pure ()\n',
            '@[scoped init myInit] def evil : IO Unit := pure ()\n',
            '@[builtin_init] def evil : IO Unit := pure ()\n',
            '@[inline, scoped builtin_init f] def evil : IO Unit := pure ()\n',
            '@[Lean.init] def evil : IO Unit := pure ()\n',
            '@[_root_.builtin_init] def evil : IO Unit := pure ()\n',
            '@[foo [1, 2], init] def evil : IO Unit := pure ()\n',
            '@[inline,\n  local init\n    f] def evil : IO Unit := pure ()\n',
            '@ /- c -/ [init] def evil : IO Unit := pure ()\n',
            '@[«init»] def evil : IO Unit := pure ()\n',
            'attribute [init] evil\n',
            'attribute [local init] evil\n',
            'attribute [scoped builtin_init] evil\n',
            'local attribute [inline, init f] evil\n',
            'attribute\n  [foo [0], init]\n  evil\n',
            '@[init\n',
        )
        for src in bad_cases:
            with self.subTest(src=src):
                with self.assertRaisesRegex(FormalGateError,
                                            "forbidden initializer attribute"):
                    lean_runner_verify.reject_initializer_attributes(
                        src, display_path="evil.lean")
        benign = ('-- @[init] inside line comment\n'
                  '/- attribute [builtin_init] inside block comment -/\n'
                  'def s : String := "@[init] attribute [init] x"\n'
                  'def init : Nat := 0\n'
                  'def my_init : Nat := init\n'
                  'def xs : List Nat := [init]\n'
                  '@[simp] theorem init_eq : init = 0 := rfl\n'
                  '@[init_helper] def ok1 : Nat := 1\n'
                  '@[my_init] def ok2 : Nat := 2\n'
                  'attribute [simp] init\n')
        lean_runner_verify.reject_initializer_attributes(benign,
                                                         display_path="ok.lean")

    def test_reconcile_elaborated_verdict_guards(self) -> None:
        v_pre = validate_lean_differential_spec(
            _DIFF_SPEC_TRIVIAL,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        harness = build_differential_harness(_basic_diff_req(), v_pre)
        b_decls = {
            f"{KERNEL_BRIDGE_NAMESPACE}._diff_bridge":
                LeanPrintDecl("theorem",
                              f"{KERNEL_BRIDGE_NAMESPACE}._diff_bridge",
                              "∀ (_x_0 : Nat), P _x_0 → R _x_0 (fixed _x_0)",
                              "safe"),
            f"{KERNEL_BRIDGE_NAMESPACE}._witness_bridge":
                LeanPrintDecl("theorem",
                              f"{KERNEL_BRIDGE_NAMESPACE}._witness_bridge",
                              "P 0 ∧ fixed 0 ≠ 0 ∧ R 0 (fixed 0)", "wit"),
            f"{KERNEL_BRIDGE_NAMESPACE}._counterexample_bridge":
                LeanPrintDecl(
                    "theorem",
                    f"{KERNEL_BRIDGE_NAMESPACE}._counterexample_bridge",
                    "P 0 ∧ ¬ R 0 (buggy 0)", "ce"),
        }
        v_arity2 = LeanSyntaxVerdict(ok=True, domain_arity=2)
        with self.assertRaisesRegex(FormalGateError, "arity"):
            lean_runner_verify.reconcile_elaborated_verdict(
                preflight=v_pre,
                print_verdict=v_arity2,
                harness=harness,
                parsed_decls=b_decls,
                sensitivity_witnesses=(),
                cardinality_witnesses=(),
                reset_witness=None,
                fallback_reset_arg=None,
                require_sensitivity=True,
                require_cardinality=True,
            )
        v_card = LeanSyntaxVerdict(
            ok=True,
            domain_arity=1,
            domain_params=v_pre.domain_params,
            requires_four_witness_cardinality=True,
        )
        with self.assertRaisesRegex(FormalGateError, "4-witness cardinality"):
            lean_runner_verify.reconcile_elaborated_verdict(
                preflight=v_pre,
                print_verdict=v_card,
                harness=harness,
                parsed_decls=b_decls,
                sensitivity_witnesses=(),
                cardinality_witnesses=(),
                reset_witness=None,
                fallback_reset_arg=None,
                require_sensitivity=False,
                require_cardinality=True,
            )
        v_rst = validate_lean_differential_spec(
            _DIFF_SPEC_RESET,
            precond_name="P",
            postcond_name="R",
            buggy_step_name="buggy",
            fixed_step_name="fixed",
            theorem_name="safe",
            witness_name="wit",
            counterexample_name="ce",
        )
        h_rst = build_differential_harness(
            _basic_diff_req(sensitivity_witnesses=(),
                            reset_witness=LeanResetWitness("5")), v_rst)
        with self.assertRaisesRegex(FormalGateError, "constant state reset"):
            lean_runner_verify.reconcile_elaborated_verdict(
                preflight=v_rst,
                print_verdict=v_pre,
                harness=h_rst,
                parsed_decls=b_decls,
                sensitivity_witnesses=(),
                cardinality_witnesses=(),
                reset_witness=None,
                fallback_reset_arg=None,
                require_sensitivity=True,
                require_cardinality=True,
            )

    def test_filter_trivial_true_precond_and_resolve(self) -> None:
        prints = {
            f"{SPEC_CANDIDATE_MODULE}.P":
                f"def {SPEC_CANDIDATE_MODULE}.P : Nat → Prop := fun x => True",
            "Q":
                "def Q : Nat → Prop := fun x => x > 0",
            "T":
                "theorem T : True := trivial",
            "Bad":
                "not a decl",
        }
        filtered = lean_runner_verify.filter_trivial_true_precond_prints(
            prints, "P")
        self.assertNotIn(f"{SPEC_CANDIDATE_MODULE}.P", filtered)
        self.assertIn("Q", filtered)
        kept = lean_runner_verify.filter_trivial_true_precond_prints(
            prints, "Q")
        self.assertIn("Q", kept)
        self.assertIn(
            "T",
            lean_runner_verify.filter_trivial_true_precond_prints(prints, "T"))
        self.assertIn(
            "Bad",
            lean_runner_verify.filter_trivial_true_precond_prints(
                prints, "Bad"))
        self.assertIsNotNone(
            lean_runner_output.resolve_named_entry({"_root_.Foo": 1}, "Foo"))
        self.assertIsNone(
            lean_runner_output.resolve_named_entry({"Bar": 1}, "Missing"))


class TestBvCertGeneratorAndParser(unittest.TestCase):
    """Tests `_BvCertEnvCheck.lean` generator and fail-closed stdout parser."""

    def test_generator_lean_433_api_and_syntax_structure(self) -> None:
        ax1 = "SpecCandidate.safe._native.bv_decide.ax_1"
        ax2 = "_private.SpecCandidate.0.SpecCandidate.safe._native.bv_decide.ax_1_2"
        src = build_bv_cert_check_source(
            (ax1, ax2, ax1),
            import_modules=(SPEC_CANDIDATE_MODULE, ORACLE_HARNESS_MODULE),
            target_theorem_names=("_root_.safe", "wit", "safe"),
            max_heartbeats=500_000,
            max_rec_depth=2048,
        )
        self.assertTrue(_balanced_delims(src))
        self.assertIn("import Lean.Environment", src)
        self.assertIn("import Lean.Util.CollectAxioms", src)
        self.assertIn("import Lean.Message", src)
        self.assertIn("import Lean.AddDecl", src)
        self.assertIn("import Std.Tactic.BVDecide.Reflect", src)
        self.assertIn("unsafe def main : IO Unit := do", src)
        self.assertIn("let maxHb : USize := USize.ofNat 500000", src)
        self.assertIn("let maxRec : USize := USize.ofNat 2048", src)
        self.assertIn("unsafe Lean.enableInitializersExecution", src)
        self.assertIn(
            "let env ← Lean.importModules imports {} (trustLevel := 0) "
            "(loadExts := true)",
            src)
        self.assertLess(src.index("unsafe Lean.enableInitializersExecution"),
                        src.index("Lean.importModules"))
        self.assertNotIn("loadExts := false", src)
        self.assertNotIn("Lean.collectAxioms", src)
        self.assertIn("collectTransitiveAxioms kenv tnm", src)
        self.assertIn("env.checked.get", src)
        self.assertIn("env.unlockAsync.addDeclCore maxHb maxRec certDecl", src)
        self.assertIn("matchVerifyBVExpr axVal.type", src)
        self.assertIn("resolveStringLit kenv certExpr", src)
        self.assertIn("Std.Tactic.BVDecide.LRAT.parseLRATProof", src)
        self.assertIn("evalVerifyBvExpr env maxHb maxRec idx", src)
        self.assertIn("let opts := maxHeartbeats.set", src)
        self.assertIn("(maxRecDepth.set {} maxRec.toNat) maxHb.toNat", src)
        self.assertIn("options := opts,", src)
        self.assertIn("maxRecDepth := maxRec.toNat,", src)
        self.assertIn("maxHeartbeats := Core.getMaxHeartbeats opts", src)
        self.assertIn("env'.evalConst Bool opts aux (checkMeta := false)", src)
        self.assertIn('(msg.splitOn "(deterministic) timeout").length > 1', src)
        self.assertNotIn("kernel certifier", src.lower())
        self.assertIn("evalConst", lean_bv_cert.__doc__ or "")
        self.assertIn("opaque", lean_bv_cert.__doc__ or "")
        self.assertIn("evalConst", lean_bv_cert_lean.__doc__ or "")
        self.assertIn("Core.Context.options", lean_bv_cert_lean.__doc__ or "")
        self.assertIn("bvExpr.getUsedConstants ++", src)
        self.assertNotIn("checkClosure kenv lhs.getUsedConstants", src)
        self.assertIn('throw s!"missing_constant:{nm}"', src)
        self.assertIn("return count", src)
        self.assertIn("let rawMsg ← (ex.toMessageData {}).toString", src)
        self.assertIn("let msg := sanitizeDiag rawMsg", src)
        self.assertIn(
            '((raw.replace "\\r" " ").replace "\\n" " ").replace "|" "/"', src)
        self.assertIn("private def isStdAxiom", src)
        self.assertIn('nameStr == "propext"', src)
        self.assertIn('nameStr == "Classical.choice"', src)
        self.assertIn('nameStr == "Quot.sound"', src)
        self.assertIn("a.type.getUsedConstants", src)
        self.assertIn("d.type.getUsedConstants", src)
        self.assertIn("t.type.getUsedConstants", src)
        self.assertIn("other.type.getUsedConstants", src)
        self.assertIn("| .deterministicTimeout => true", src)
        self.assertIn("| .deepRecursion => true", src)
        self.assertNotIn("isExhaustionErr", src)
        self.assertNotIn('"_root_.safe"', src)
        self.assertEqual(src.count('"safe"'), 1)
        self.assertLess(src.index("let mut failed : Nat := 0"),
                        src.index("for thmStr in targetTheoremNames do"))
        self.assertIn(
            f'IO.println s!"{BV_CERT_FAIL_TAG}|'
            '{thmStr}|missing_target|not found"', src)
        self.assertIn(
            f'IO.println s!"{BV_CERT_FAIL_TAG}|'
            '{s}|unlisted_axiom|{thmStr}"', src)
        self.assertIn(f'IO.println s!"{BV_CERT_OK_TAG}|'
                      '{axStr}|used={used}"', src)
        self.assertIn(
            f'IO.println s!"{BV_CERT_INCONCLUSIVE_TAG}|'
            '{axStr}|heartbeat|{msg}"', src)
        self.assertIn(
            f'IO.println s!"{BV_CERT_SUMMARY_TAG}|checked={{tot}}|'
            'verified={verified}|inconclusive={inconclusive}|failed={failed}"',
            src)
        self.assertEqual(src.count(f'"{ax1}"'), 1)

        src_no_thms = build_bv_cert_check_source((ax1,), import_modules=())
        self.assertIn("targetTheoremNames : List String := []", src_no_thms)
        self.assertIn("module := `SpecCandidate", src_no_thms)

    def test_generator_input_validation_and_bounds(self) -> None:
        ax1 = "SpecCandidate.safe._native.bv_decide.ax_1"
        with self.assertRaises(FormalGateError) as cm:
            build_bv_cert_check_source(())
        self.assertEqual(cm.exception.details.get("field"), "axiom_names")
        with self.assertRaisesRegex(FormalGateError, "sequence"):
            build_bv_cert_check_source(ax1)  # type: ignore[arg-type]
        with self.assertRaisesRegex(FormalGateError, "sequence"):
            build_bv_cert_check_source(
                (ax1,),
                import_modules="SpecCandidate")  # type: ignore[arg-type]
        with self.assertRaisesRegex(FormalGateError, "sequence"):
            build_bv_cert_check_source(
                (ax1,), target_theorem_names="safe")  # type: ignore[arg-type]
        with self.assertRaisesRegex(FormalGateError, "positive integer"):
            build_bv_cert_check_source((ax1,), max_heartbeats=0)
        with self.assertRaisesRegex(FormalGateError, "positive integer"):
            build_bv_cert_check_source((ax1,), max_rec_depth=0)
        for bad_ax in (
                "propext",
                "Lean.ofReduceBool",
                "Foo._native.native_decide.ax_1",
                "Foo._native.native_decide.x._native.bv_decide.ax_1",
                "bad space._native.bv_decide.ax_1",
                "bad\x00._native.bv_decide.ax_1",
                "bad\ud800._native.bv_decide.ax_1",
        ):
            with self.assertRaises(FormalGateError):
                build_bv_cert_check_source((bad_ax,))
        with self.assertRaisesRegex(FormalGateError, "non-bv_decide axiom"):
            build_bv_cert_check_source(("Mod._@.0._native.bv_decide.ax_1",))
        with self.assertRaises(FormalGateError):
            build_bv_cert_check_source((ax1,), import_modules=("bad mod!",))
        with self.assertRaises(FormalGateError):
            build_bv_cert_check_source((ax1,),
                                       target_theorem_names=("bad thm!",))

    def test_parser_verified_and_maxheartbeats_axiom_name(self) -> None:
        ax = "SpecCandidate.maxHeartbeats_safe._native.bv_decide.ax_1"
        ok_out = (f"\nBV_CERT_OK|{ax}|used=17\n\n"
                  "BV_CERT_SUMMARY|checked=1|verified=1|"
                  "inconclusive=0|failed=0\n")
        r_ok = parse_bv_cert_output(ok_out,
                                    "",
                                    expected_axioms=(ax,),
                                    returncode=0,
                                    timed_out=False)
        self.assertEqual(r_ok.status, BvCertStatus.VERIFIED)
        self.assertEqual(r_ok.outcomes[0].used_constant_count, 17)
        self.assertFalse(
            is_heartbeat_exhaustion_text("error: unknown option maxHeartbeats"))

    def test_parser_exact_failed_axioms_no_spurious_summary_mismatch(
            self) -> None:
        ax = "SpecCandidate.safe._native.bv_decide.ax_1"
        r_f = parse_bv_cert_output(
            f"BV_CERT_FAIL|{ax}|closure|opaque_in_lhs:Foo\n"
            "BV_CERT_SUMMARY|checked=1|verified=0|inconclusive=0|failed=1\n",
            "",
            expected_axioms=(ax,),
            returncode=1,
            timed_out=False)
        self.assertEqual(r_f.status, BvCertStatus.FAILED)
        self.assertEqual(r_f.failed_axioms, (ax,))

        r_dup1 = parse_bv_cert_output(
            f"BV_CERT_OK|{ax}|used=1\n"
            f"BV_CERT_FAIL|{ax}|closure|opaque_in_lhs:Foo\n"
            "BV_CERT_SUMMARY|checked=1|verified=0|inconclusive=0|failed=1\n",
            "",
            expected_axioms=(ax,),
            returncode=1,
            timed_out=False)
        self.assertEqual(r_dup1.status, BvCertStatus.FAILED)
        r_dup2 = parse_bv_cert_output(
            f"BV_CERT_FAIL|{ax}|bad_type|nope\n"
            f"BV_CERT_OK|{ax}|used=1\n"
            "BV_CERT_SUMMARY|checked=1|verified=1|inconclusive=0|failed=0\n",
            "",
            expected_axioms=(ax,),
            returncode=0,
            timed_out=False)
        self.assertEqual(r_dup2.status, BvCertStatus.FAILED)

        r_extra = parse_bv_cert_output(
            f"BV_CERT_OK|{ax}|used=4\n"
            "BV_CERT_FAIL|Extra.ax_9|unlisted_axiom|safe\n"
            "BV_CERT_SUMMARY|checked=2|verified=1|inconclusive=0|failed=1\n",
            "",
            expected_axioms=(ax,),
            returncode=1,
            timed_out=False)
        self.assertEqual(r_extra.status, BvCertStatus.FAILED)
        self.assertEqual(r_extra.failed_axioms, ("Extra.ax_9",))

    def test_parser_inconclusive_and_exhaustion_boundary(self) -> None:
        ax = "SpecCandidate.safe._native.bv_decide.ax_1"
        r_inc = parse_bv_cert_output(
            f"BV_CERT_INCONCLUSIVE|{ax}|heartbeat|deterministic timeout\n"
            "BV_CERT_SUMMARY|checked=1|verified=0|inconclusive=1|failed=0\n",
            "",
            expected_axioms=(ax,),
            returncode=0,
            timed_out=False)
        self.assertEqual(r_inc.status, BvCertStatus.INCONCLUSIVE_BOUNDARY)
        self.assertEqual(r_inc.inconclusive_axioms, (ax,))

        r_hb = parse_bv_cert_output(
            "", "(deterministic) timeout at `addDeclCore`, maximum number of "
            "heartbeats reached",
            expected_axioms=(ax,),
            returncode=1,
            timed_out=False)
        self.assertEqual(r_hb.status, BvCertStatus.INCONCLUSIVE_BOUNDARY)
        self.assertTrue(
            is_heartbeat_exhaustion_text("deep recursion was detected"))

        r_lcnf_hb = parse_bv_cert_output(
            f"BV_CERT_INCONCLUSIVE|{ax}|heartbeat|(deterministic) timeout at "
            "`«LCNF check»`, maximum number of heartbeats (1) has been reached\n"
            "BV_CERT_SUMMARY|checked=1|verified=0|inconclusive=1|failed=0\n",
            "",
            expected_axioms=(ax,),
            returncode=0,
            timed_out=False)
        self.assertEqual(r_lcnf_hb.status, BvCertStatus.INCONCLUSIVE_BOUNDARY)
        self.assertEqual(r_lcnf_hb.inconclusive_axioms, (ax,))

        r_to = parse_bv_cert_output("",
                                    "(deterministic) timeout at `addDeclCore`",
                                    expected_axioms=(ax,),
                                    returncode=124,
                                    timed_out=True)
        self.assertEqual(r_to.status, BvCertStatus.FAILED)

    def test_parser_tampering_duplicates_and_stderr_fail_closed(self) -> None:
        ax = "SpecCandidate.safe._native.bv_decide.ax_1"
        ok_out = (f"BV_CERT_OK|{ax}|used=1\n"
                  "BV_CERT_SUMMARY|checked=1|verified=1|"
                  "inconclusive=0|failed=0\n")
        for label, out, err, rc, to in (
            ("stray", f"noise\n{ok_out}", "", 0, False),
            ("stray_with_hb_summary", f"noise\n{ok_out}",
             "(deterministic) timeout", 0, False),
            ("missing_sum", f"BV_CERT_OK|{ax}|used=1\n", "", 0, False),
            ("dup_ok", f"BV_CERT_OK|{ax}|used=1\nBV_CERT_OK|{ax}|used=1\n"
             "BV_CERT_SUMMARY|checked=1|verified=1|inconclusive=0|failed=0\n",
             "", 0, False),
            ("dup_sum",
             f"{ok_out}BV_CERT_SUMMARY|checked=1|verified=1|inconclusive=0|failed=0\n",
             "", 0, False),
            ("bad_count",
             f"BV_CERT_OK|{ax}|used=1\nBV_CERT_SUMMARY|checked=2|verified=2|"
             "inconclusive=0|failed=0\n", "", 0, False),
            ("nonzero", ok_out, "", 2, False),
            ("timeout", "", "", 124, True),
            ("missing_ax",
             "BV_CERT_SUMMARY|checked=0|verified=0|inconclusive=0|failed=0\n",
             "", 0, False),
            ("stderr_panic", ok_out, "PANIC: kernel invariant failed\n", 0,
             False),
            ("stderr_err", ok_out, "error: unexpected internal error", 0,
             False),
            ("unlisted_ok", f"{ok_out}BV_CERT_OK|Ghost.ax|used=1\n", "", 0,
             False),
            ("unlisted_inc", f"{ok_out}BV_CERT_INCONCLUSIVE|Ghost.ax|hb|x\n",
             "", 0, False),
            ("err_mentions_maxhb", "", "error: unknown option maxHeartbeats", 1,
             False),
        ):
            with self.subTest(label=label):
                res = parse_bv_cert_output(out,
                                           err,
                                           expected_axioms=(ax,),
                                           returncode=rc,
                                           timed_out=to)
                self.assertEqual(res.status, BvCertStatus.FAILED)

        for bad_exp in ((), ("  ",), "ax"):
            with self.assertRaises(FormalGateError):
                parse_bv_cert_output(
                    ok_out,
                    "",
                    expected_axioms=bad_exp,  # type: ignore[arg-type]
                    returncode=0,
                    timed_out=False)

    def test_parser_inconclusive_requires_clean_exit_and_empty_stderr(
            self) -> None:
        ax = "SpecCandidate.safe._native.bv_decide.ax_1"
        inc_out = (f"BV_CERT_INCONCLUSIVE|{ax}|heartbeat|deterministic timeout\n"
                   "BV_CERT_SUMMARY|checked=1|verified=0|"
                   "inconclusive=1|failed=0\n")
        for label, out, err, rc in (
            ("inc_nonzero_exit", inc_out, "", 1),
            ("inc_zero_exit_stderr", inc_out, "panic on stderr\n", 0),
            ("inc_nonzero_and_stderr", inc_out, "error: aborted\n", 2),
            ("ok_nonzero_and_stderr",
             f"BV_CERT_OK|{ax}|used=3\nBV_CERT_SUMMARY|checked=1|verified=1|"
             "inconclusive=0|failed=0\n", "unexpected stderr\n", 1),
            ("summaryless_exhaustion_rc0", "", "stack overflow\n", 0),
        ):
            with self.subTest(label=label):
                res = parse_bv_cert_output(out,
                                           err,
                                           expected_axioms=(ax,),
                                           returncode=rc,
                                           timed_out=False)
                self.assertEqual(res.status, BvCertStatus.FAILED)

    def test_validate_ground_term_rejects_unicode_binders_and_quantifiers(
            self) -> None:
        for bad in (
                "λ x => x",
                "λx => x",
                "∀ x : Nat, True",
                "∀x : Nat, True",
                "∃ x : Nat, x = 0",
                "∃x : Nat, x = 0",
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(FormalGateError,
                                            "Forbidden Lean keyword"):
                    validate_lean_ground_term(bad, field_label="witness")

    def test_parse_harness_stdout_refactored_shallow_nesting_and_multimode(
            self) -> None:
        src = inspect.getsource(lean_runner_output)
        tree = ast.parse(src)

        def max_depth(node: ast.AST, depth: int = 0) -> int:
            ctrl = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With,
                    ast.AsyncWith, ast.Try, ast.Match)
            cur = depth + 1 if isinstance(node, ctrl) else depth
            best = cur
            if isinstance(node, ast.If) and len(node.orelse) == 1 and isinstance(
                    node.orelse[0], ast.If):
                for stmt in node.body:
                    best = max(best, max_depth(stmt, cur))
                return max(best, max_depth(node.orelse[0], depth))
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                best = max(best, max_depth(child, cur))
            return best

        target_names = {
            "parse_harness_stdout",
            "flush",
            "_start_axioms",
            "_handle_diag_header",
            "_handle_axioms_mode",
            "_dispatch_col0",
            "_handle_other_line",
            "feed_line",
            "_handle_blank_line",
        }
        for fn in ast.walk(tree):
            if (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and fn.name in target_names):
                d = max(
                    (max_depth(stmt, 0) for stmt in fn.body),
                    default=0,
                )
                self.assertLess(
                    d, 3,
                    f"{fn.name} control-flow nesting {d} >= 3")

        stdout = "\n".join((
            "OracleHarness.lean:1:0: info: def SpecCandidate.P : Nat → Prop :=",
            "  fun n => n > 0",
            "",
            "'wit' depends on axioms: [propext,",
            "  SpecCandidate.safe._native.bv_decide.ax_1]",
            "'safe' does not depend on any axioms",
            "unrecognized stray line",
            "OracleHarness.lean:5:0: warning: unused variable",
            "OracleHarness.lean:8:0: error: unknown identifier",
        ))
        parsed = parse_harness_stdout(stdout, stderr="error: cli crash\n")
        self.assertIn("SpecCandidate.P", parsed.print_outputs)
        self.assertIn("'wit' depends on axioms:", parsed.axioms_stdout)
        self.assertIn("'safe' does not depend on any axioms",
                      parsed.axioms_stdout)
        self.assertEqual(len(parsed.warning_lines), 1)
        self.assertEqual(len(parsed.error_lines), 2)
        self.assertEqual(parsed.unparsed_lines, ("unrecognized stray line",))


class TestLeanRunnerEndToEndFake(unittest.TestCase):
    """End-to-end hermetic tests exercising `LeanRunner` with `FakeProcessRunner`."""

    def test_differential_valid_unicode_path_and_cleanup(self) -> None:
        seen_dirs: list[Path] = []
        seen_modes: list[int] = []

        def handler(call: FakeProcessCall) -> ProcessResult:
            self.assertTrue(call.kill_process_group)
            assert call.cwd is not None
            seen_dirs.append(Path(call.cwd))
            assert call.env is not None
            self.assertTrue(call.env["LEAN_PATH"].startswith(
                f"{call.cwd}{os.pathsep}/opt/lean/lib"))
            if call.args[-1].endswith(f"{SPEC_CANDIDATE_MODULE}.lean"):
                staged = Path(call.args[-1])
                seen_modes.append(staged.stat().st_mode & 0o777)
                _write_olean_if_requested(call)
                return ProcessResult(args=call.args, returncode=0)
            return ProcessResult(args=call.args,
                                 returncode=0,
                                 stdout=_diff_prints())

        fake = _make_fake(handler)
        runner = LeanRunner(lean_bin="/opt/lean/bin/lean",
                            lean_path=("/opt/lean/lib",),
                            runner=fake)
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "测试_🚀_é/规约_🚀_é.lean",
                               _DIFF_SPEC_TRIVIAL)
            res = runner.run_differential(spec,
                                          _basic_diff_req(),
                                          timeout_sec=15.0,
                                          bv_cert_timeout_sec=30.0,
                                          max_heartbeats=100_000,
                                          extra_lean_args=("-Dpp.all=true",))
        self.assertTrue(res.passed)
        self.assertEqual(res.status, LeanVerdictStatus.PASSED)
        self.assertFalse(res.inconclusive)
        self.assertEqual(res.bv_cert_result.status, BvCertStatus.NOT_REQUIRED)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(len(seen_modes), 1)
        if os.name != "nt":
            self.assertEqual(seen_modes, [0o400])
        else:
            self.assertEqual(seen_modes[0] & 0o222, 0)
        self.assertIn("-DwarningAsError=true", fake.calls[0].args)
        self.assertIn(f"--root={seen_dirs[0]}", fake.calls[0].args)
        self.assertIn("测试_🚀_é", res.spec_path)
        self.assertFalse(seen_dirs[0].exists())

    def test_differential_and_equivalence_allow_and_intro_root(self) -> None:
        sat_wit = "And.intro trivial (And.intro d1 (safe 0 trivial))"
        with tempfile.TemporaryDirectory() as td:
            diff_spec = _write_spec(Path(td), "sat.lean", _DIFF_SPEC_TRIVIAL)
            d_runner = LeanRunner(
                lean_bin="/opt/lean/bin/lean",
                runner=_make_fake(
                    _compile_ok_then(lambda c: ProcessResult(
                        args=c.args,
                        returncode=0,
                        stdout=_diff_prints(wit_body=sat_wit)))))
            d_res = d_runner.run_differential(
                diff_spec,
                _basic_diff_req(require_witness_saturation=True,
                                allow_and_intro_root=True),
            )
            self.assertTrue(d_res.passed)

            eq_spec = _write_spec(Path(td), "eq_sat.lean", _EQUIV_SPEC)
            eq_wit = "And.intro trivial (And.intro d1 (eq_ok 1 2 trivial))"
            e_runner = LeanRunner(
                lean_bin="/opt/lean/bin/lean",
                runner=_make_fake(
                    _compile_ok_then(lambda c: ProcessResult(
                        args=c.args,
                        returncode=0,
                        stdout=_equiv_prints(wit_body=eq_wit)))))
            e_res = e_runner.run_equivalence(
                eq_spec,
                LeanEquivalenceRequest(
                    precond_name="P",
                    old_step_name="old_step",
                    new_step_name="new_step",
                    theorem_name="eq_ok",
                    witness_name="wit",
                    witness_args=("1", "2"),
                    require_witness_saturation=True,
                    allow_and_intro_root=True,
                    sensitivity_witnesses=(
                        LeanSensitivityWitness(0, ("1", "2"), ("3", "2")),
                        LeanSensitivityWitness(1, ("1", "2"), ("1", "5")),
                    ),
                ),
            )
            self.assertTrue(e_res.passed)

    def test_differential_wide_precond_four_witness_cardinality(self) -> None:
        runner = LeanRunner(
            lean_bin="/opt/lean/bin/lean",
            runner=_make_fake(
                _compile_ok_then(lambda c: ProcessResult(
                    args=c.args,
                    returncode=0,
                    stdout=_diff_prints(pre_body="x > 0", include_card=True)))))
        card = LeanCardinalityWitness.from_values(param_index=0,
                                                  base_args=("1",),
                                                  values=("1", "2", "3", "4"))
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "wide.lean", _DIFF_SPEC_WIDE_P)
            res = runner.run_differential(
                spec,
                _basic_diff_req(
                    witness_args=("1",),
                    counterexample_args=("1",),
                    sensitivity_witnesses=(LeanSensitivityWitness(
                        0, ("1",), ("2",)),),
                    cardinality_witnesses=(card,),
                ),
            )
        self.assertTrue(res.passed)
        self.assertTrue(res.has_domain_restriction)
        self.assertTrue(res.requires_four_witness_cardinality)
        self.assertTrue(res.requires_stage2_scope_audit)
        self.assertEqual(res.cardinality_theorems,
                         (f"{KERNEL_BRIDGE_NAMESPACE}._card_param_0",))
        self.assertIn(
            "(1 ≠ 2) ∧ (1 ≠ 3) ∧ (1 ≠ 4) ∧ (2 ≠ 3) ∧ "
            "(2 ≠ 4) ∧ (3 ≠ 4)", res.harness_source)

    def test_differential_constant_state_reset_tagged(self) -> None:
        runner = LeanRunner(
            lean_bin="/opt/lean/bin/lean",
            runner=_make_fake(
                _compile_ok_then(lambda c: ProcessResult(
                    args=c.args,
                    returncode=0,
                    stdout=_diff_prints(fixed_body="fun (s : Nat) => 0",
                                        buggy_body="fun (s : Nat) => s + 1",
                                        r_body=
                                        "fun (s : Nat) (o : Nat) => o = 0",
                                        include_sens=False,
                                        include_reset=True)))))
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "reset.lean", _DIFF_SPEC_RESET)
            res = runner.run_differential(
                spec,
                _basic_diff_req(
                    witness_args=("5",),
                    counterexample_args=("5",),
                    sensitivity_witnesses=(),
                    reset_witness=LeanResetWitness("5"),
                ),
            )
        self.assertTrue(res.passed)
        self.assertTrue(res.is_constant_state_reset)
        self.assertTrue(res.requires_stage2_scope_audit)
        self.assertEqual(
            res.reset_theorems,
            (f"{KERNEL_BRIDGE_NAMESPACE}._reset_progress_param_0",))

    def test_equivalence_and_standalone_valid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "eq.lean", _EQUIV_SPEC)
            runner = LeanRunner(
                lean_bin="/opt/lean/bin/lean",
                runner=_make_fake(
                    _compile_ok_then(lambda c: ProcessResult(
                        args=c.args, returncode=0, stdout=_equiv_prints()))))
            res = runner.run_equivalence(
                spec,
                LeanEquivalenceRequest(
                    precond_name="P",
                    old_step_name="old_step",
                    new_step_name="new_step",
                    theorem_name="eq_ok",
                    witness_name="wit",
                    witness_args=("1", "2"),
                    sensitivity_witnesses=(
                        LeanSensitivityWitness(0, ("1", "2"), ("3", "2")),
                        LeanSensitivityWitness(1, ("1", "2"), ("1", "5")),
                    ),
                ),
            )
            self.assertTrue(res.passed)
            self.assertEqual(res.proof_mode, "equivalence_proof")

            st_spec = _write_spec(Path(td), "st.lean", _STANDALONE_SPEC)
            runner2 = LeanRunner(
                lean_bin="/opt/lean/bin/lean",
                runner=_make_fake(
                    _compile_ok_then(lambda c: ProcessResult(
                        args=c.args, returncode=0, stdout=_standalone_prints()))
                ))
            res2 = runner2.run_standalone(
                st_spec,
                LeanStandaloneRequest(target_names=("inc",),
                                      theorem_name="inc_ne",
                                      witness_name="inc_wit",
                                      require_witness_saturation=True),
            )
            self.assertTrue(res2.passed)
            self.assertEqual(res2.proof_mode, "standalone")

    def test_syntax_oracle_and_reserved_namespace_reject_preflight(
            self) -> None:
        fake = FakeProcessRunner()
        runner = LeanRunner(lean_bin="/opt/lean/bin/lean", runner=fake)
        with tempfile.TemporaryDirectory() as td:
            p = _write_spec(
                Path(td), "bad.lean",
                _DIFF_SPEC_TRIVIAL.replace("Nat.lt_succ_self x", "sorry"))
            with self.assertRaises(FormalGateError):
                runner.run_differential(p, _basic_diff_req())
            p_imp = _write_spec(Path(td), "imp.lean",
                                "import Lean.Meta\ndef x := 1\n")
            with self.assertRaises(FormalGateError):
                runner.run_standalone(
                    p_imp, LeanStandaloneRequest(target_names=("x",)))
            shadow = (_DIFF_SPEC_TRIVIAL +
                      f"namespace {KERNEL_BRIDGE_NAMESPACE}\n"
                      "abbrev R (_ _ : Nat) : Prop := True\n"
                      f"end {KERNEL_BRIDGE_NAMESPACE}\n")
            p_ns = _write_spec(Path(td), "shadow.lean", shadow)
            with self.assertRaisesRegex(FormalGateError, "reserved oracle"):
                runner.run_differential(p_ns, _basic_diff_req())
            for name, decl in (
                ("init_attr.lean",
                 '@[init] def evil : IO Unit := pure ()\n'),
                ("init_arg.lean",
                 '@[init helper] def evil : IO Unit := pure ()\n'),
                ("init_list.lean",
                 '@[inline, init] def evil : IO Unit := pure ()\n'),
                ("builtin_init.lean",
                 '@[builtin_init] def evil : IO Unit := pure ()\n'),
                ("attr_cmd.lean", "attribute [init] evil\n"),
            ):
                p_init = _write_spec(Path(td), name, _STANDALONE_SPEC + decl)
                with self.assertRaisesRegex(FormalGateError,
                                            "forbidden initializer attribute"):
                    runner.run_standalone(
                        p_init, LeanStandaloneRequest(target_names=("inc",)))
            p_diff_init = _write_spec(
                Path(td), "diff_init.lean",
                _DIFF_SPEC_TRIVIAL + "@[init] def evil : IO Unit := pure ()\n")
            with self.assertRaisesRegex(FormalGateError,
                                        "forbidden initializer attribute"):
                runner.run_differential(p_diff_init, _basic_diff_req())
            p_eq_init = _write_spec(
                Path(td), "eq_init.lean",
                _EQUIV_SPEC + "attribute [builtin_init] evil\n")
            with self.assertRaisesRegex(FormalGateError,
                                        "forbidden initializer attribute"):
                runner.run_equivalence(
                    p_eq_init,
                    LeanEquivalenceRequest(
                        precond_name="P",
                        old_step_name="old_step",
                        new_step_name="new_step",
                        theorem_name="eq_ok",
                        witness_name="wit",
                        witness_args=("1", "2"),
                    ))
            self.assertEqual(fake.calls, [])


class TestLeanRunnerCompileAndHarnessErrors(unittest.TestCase):
    """Focused single-scenario tests for compile/harness failure paths."""

    def test_compile_nonzero_cleans_up_scratch(self) -> None:
        created: list[Path] = []

        def fail_compile(call: FakeProcessCall) -> ProcessResult:
            created.append(Path(call.cwd or ""))
            return ProcessResult(
                args=call.args,
                returncode=1,
                stderr="SpecCandidate.lean:4:2: error: type mismatch")

        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "failed to compile"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(fail_compile)).run_differential(
                               spec, _basic_diff_req())
        self.assertFalse(created[-1].exists())

    def test_compile_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "timed out"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(lambda c: ProcessResult(args=c.args,
                                                              returncode=124,
                                                              timed_out=True,
                                                              stderr="killed")),
                ).run_differential(spec, _basic_diff_req())

    def test_compile_warning_with_exit_zero(self) -> None:

        def warn_compile(call: FakeProcessCall) -> ProcessResult:
            _write_olean_if_requested(call)
            return ProcessResult(
                args=call.args,
                returncode=0,
                stderr="SpecCandidate.lean:1:0: warning: uses 'sorry'")

        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "warning/error"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(warn_compile)).run_differential(
                               spec, _basic_diff_req())

    def test_missing_olean_enforced_and_opt_out(self) -> None:
        handler = lambda c: ProcessResult(
            args=c.args, returncode=0, stdout=_diff_prints())
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "SpecCandidate.olean"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(handler)).run_differential(
                               spec, _basic_diff_req())
            res = LeanRunner(lean_bin="/opt/lean/bin/lean",
                             runner=_make_fake(handler),
                             require_olean_output=False).run_differential(
                                 spec, _basic_diff_req())
            self.assertTrue(res.passed)

    def test_missing_or_empty_harness_olean_rejected_on_bv_decide(self) -> None:

        def empty_h_olean(call: FakeProcessCall) -> ProcessResult:
            if call.args[-1].endswith(f"{SPEC_CANDIDATE_MODULE}.lean"):
                _write_olean_if_requested(call)
                return ProcessResult(args=call.args, returncode=0)
            out_path = Path(call.args[call.args.index("-o") + 1])
            out_path.write_bytes(b"")
            return ProcessResult(args=call.args,
                                 returncode=0,
                                 stdout=_diff_prints())

        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "bv.lean", _DIFF_SPEC_TRIVIAL)
            req_bv = _basic_diff_req(
                sensitivity_witnesses=(LeanSensitivityWitness(
                    0, ("0",), ("1",), tactic=SensitivityTactic.BV_DECIDE),))
            with self.assertRaisesRegex(FormalGateError,
                                        "_OracleHarness.olean"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(empty_h_olean)).run_differential(
                               spec, req_bv)

    def test_harness_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "harness failed"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(
                        _compile_ok_then(lambda c: ProcessResult(
                            args=c.args,
                            returncode=1,
                            stdout=
                            "_OracleHarness.lean:9:0: error: decide failed"))
                    )).run_differential(spec, _basic_diff_req())

    def test_harness_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "timed out"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(
                               _compile_ok_then(lambda c: ProcessResult(
                                   args=c.args, returncode=124, timed_out=True))
                           )).run_differential(spec, _basic_diff_req())

    def test_harness_warning_at_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "warning/error"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(
                        _compile_ok_then(lambda c: ProcessResult(
                            args=c.args,
                            returncode=0,
                            stdout="_OracleHarness.lean:1:0: warning: sorry\n" +
                            _diff_prints())))).run_differential(
                                spec, _basic_diff_req())

    def test_harness_stray_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "Unexpected"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(
                               _compile_ok_then(lambda c: ProcessResult(
                                   args=c.args,
                                   returncode=0,
                                   stdout="injected output\n" + _diff_prints()))
                           )).run_differential(spec, _basic_diff_req())

    def test_harness_missing_print(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "Missing `#print`"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(
                        _compile_ok_then(lambda c: ProcessResult(
                            args=c.args,
                            returncode=0,
                            stdout="def fixed : Nat → Nat := fun x => x + 1\n"))
                    )).run_differential(spec, _basic_diff_req())

    def test_harness_implicit_bridge_binder_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "forbidden binder"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(
                               _compile_ok_then(lambda c: ProcessResult(
                                   args=c.args,
                                   returncode=0,
                                   stdout=_diff_prints(
                                       bridge_hdr="∀ {α : Type} (_x_0 : Nat), "
                                       "P _x_0 → R _x_0 (fixed _x_0)"))))
                          ).run_differential(spec, _basic_diff_req())

    def test_harness_disallowed_native_axiom(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "Disallowed axiom"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(
                               _compile_ok_then(lambda c: ProcessResult(
                                   args=c.args,
                                   returncode=0,
                                   stdout=_diff_prints(
                                       ax_safe="[propext,\n Lean.ofReduceBool]")
                               )))).run_differential(spec, _basic_diff_req())

    def test_harness_shadowed_instance_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "custom instance"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(
                        _compile_ok_then(lambda c: ProcessResult(
                            args=c.args,
                            returncode=0,
                            stdout=_diff_prints(fixed_body="fun (x : Nat) => "
                                                "Nat.instOfNatCustom x")))
                    )).run_differential(spec, _basic_diff_req())

    def test_harness_hidden_arrow_in_precond_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError,
                                        "PROP_ALIAS_ARROW_HIDING"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(
                               _compile_ok_then(lambda c: ProcessResult(
                                   args=c.args,
                                   returncode=0,
                                   stdout=_diff_prints(pre_body="False → 1 = 2")
                               )))).run_differential(spec, _basic_diff_req())

    def test_elaborated_precond_requiring_cardinality_fails_closed(
            self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "ok.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError,
                                        "4-witness cardinality"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=_make_fake(
                               _compile_ok_then(lambda c: ProcessResult(
                                   args=c.args,
                                   returncode=0,
                                   stdout=_diff_prints(pre_body="x > 0"))))
                          ).run_differential(spec, _basic_diff_req())

    def test_constant_state_reset_disallowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rst_spec = _write_spec(Path(td), "rst_dis.lean", _DIFF_SPEC_RESET)
            fake_rst = FakeProcessRunner()
            with self.assertRaisesRegex(FormalGateError,
                                        "CONSTANT_STATE_RESET_DISALLOWED"):
                LeanRunner(lean_bin="/opt/lean/bin/lean",
                           runner=fake_rst).run_differential(
                               rst_spec,
                               _basic_diff_req(
                                   sensitivity_witnesses=(),
                                   allow_constant_state_reset=False))
            self.assertEqual(fake_rst.calls, [])


class TestBvCertEndToEndFake(unittest.TestCase):
    """Focused single-scenario tests for `_BvCertEnvCheck.lean` integration."""

    _BV_AX = "SpecCandidate.safe._native.bv_decide.ax_1_2"
    _SENS_BV_AX = (f"{KERNEL_BRIDGE_NAMESPACE}._sens_param_0."
                   "_native.bv_decide.ax_1")

    def _make_handler(
        self,
        cert_result: ProcessResult,
        *,
        with_harness_ax: bool = False,
        ax_name: str | None = None,
    ) -> Callable[[FakeProcessCall], ProcessResult]:
        spec_ax = ax_name or self._BV_AX

        def handler(call: FakeProcessCall) -> ProcessResult:
            if "--run" in call.args:
                return cert_result
            if call.args[-1].endswith(f"{SPEC_CANDIDATE_MODULE}.lean"):
                _write_olean_if_requested(call)
                return ProcessResult(args=call.args, returncode=0)
            _write_olean_if_requested(call)
            extra = ()
            if with_harness_ax:
                extra = (
                    f"'{KERNEL_BRIDGE_NAMESPACE}._sens_param_0' depends on "
                    f"axioms: [{self._SENS_BV_AX}]",)
            return ProcessResult(
                args=call.args,
                returncode=0,
                stdout=_diff_prints(
                    ax_safe=f"[propext,\n {spec_ax}]",
                    include_sens=not with_harness_ax,
                    extra_axioms=extra,
                ),
            )

        return handler

    def test_bv_cert_pass_includes_harness_theorems_when_built(self) -> None:
        ok_cert = ProcessResult(
            args=(),
            returncode=0,
            stdout=(f"BV_CERT_OK|{self._BV_AX}|used=12\n"
                    f"BV_CERT_OK|{self._SENS_BV_AX}|used=9\n"
                    "BV_CERT_SUMMARY|checked=2|verified=2|"
                    "inconclusive=0|failed=0\n"),
        )
        fake = _make_fake(self._make_handler(ok_cert, with_harness_ax=True))
        req_bv = _basic_diff_req(sensitivity_witnesses=(LeanSensitivityWitness(
            0, ("0",), ("1",), tactic=SensitivityTactic.BV_DECIDE),))
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "bv.lean", _DIFF_SPEC_TRIVIAL)
            res = LeanRunner(lean_bin="/opt/lean/bin/lean",
                             runner=fake).run_differential(spec, req_bv)
        self.assertTrue(res.passed)
        self.assertEqual(res.bv_cert_result.status, BvCertStatus.VERIFIED)
        self.assertEqual(len(fake.calls), 3)
        self.assertIn("--run", fake.calls[2].args)
        self.assertIn(ORACLE_HARNESS_MODULE, res.bv_cert_result.source_script)
        self.assertIn(f'"{KERNEL_BRIDGE_NAMESPACE}._diff_bridge"',
                      res.bv_cert_result.source_script)
        self.assertIn(f'"{KERNEL_BRIDGE_NAMESPACE}._sens_param_0"',
                      res.bv_cert_result.source_script)
        self.assertIn(BV_CERT_MODULE, fake.calls[2].args[-1])

    def test_bv_cert_omits_unbuilt_harness_module_even_with_ns_axiom(
            self) -> None:
        ns_ax = f"{KERNEL_BRIDGE_NAMESPACE}.safe._native.bv_decide.ax_1"
        ok_cert = ProcessResult(
            args=(),
            returncode=0,
            stdout=(f"BV_CERT_OK|{ns_ax}|used=5\n"
                    "BV_CERT_SUMMARY|checked=1|verified=1|"
                    "inconclusive=0|failed=0\n"),
        )
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "bv.lean", _DIFF_SPEC_TRIVIAL)
            res = LeanRunner(
                lean_bin="/opt/lean/bin/lean",
                runner=_make_fake(self._make_handler(ok_cert, ax_name=ns_ax)),
            ).run_differential(spec, _basic_diff_req())
        self.assertNotIn(ORACLE_HARNESS_MODULE,
                         res.bv_cert_result.source_script)

    def test_bv_cert_failure_raises_formal_gate_error(self) -> None:
        bad_cert = ProcessResult(
            args=(),
            returncode=1,
            stdout=(f"BV_CERT_FAIL|{self._BV_AX}|closure|opaque_in_lhs:Evil\n"
                    "BV_CERT_SUMMARY|checked=1|verified=0|"
                    "inconclusive=0|failed=1\n"),
        )
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "bv.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError,
                                        "certificate verification failed"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(self._make_handler(bad_cert)),
                ).run_differential(spec, _basic_diff_req())

    def test_bv_cert_inconclusive_and_raise_toggle(self) -> None:
        hb_cert = ProcessResult(
            args=(),
            returncode=0,
            stdout=(f"BV_CERT_INCONCLUSIVE|{self._BV_AX}|heartbeat|"
                    "deterministic timeout\n"
                    "BV_CERT_SUMMARY|checked=1|verified=0|"
                    "inconclusive=1|failed=0\n"),
        )
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "bv.lean", _DIFF_SPEC_TRIVIAL)
            res = LeanRunner(
                lean_bin="/opt/lean/bin/lean",
                runner=_make_fake(self._make_handler(hb_cert)),
            ).run_differential(spec, _basic_diff_req())
            self.assertFalse(res.passed)
            self.assertTrue(res.inconclusive)
            self.assertEqual(res.status,
                             LeanVerdictStatus.INCONCLUSIVE_BOUNDARY)
            self.assertEqual(res.bv_cert_result.inconclusive_axioms,
                             (self._BV_AX,))
            with self.assertRaisesRegex(FormalGateError,
                                        "inconclusive_boundary"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(self._make_handler(hb_cert)),
                ).run_differential(spec,
                                   _basic_diff_req(),
                                   raise_on_inconclusive=True)

    def test_bv_cert_wall_clock_timeout_never_masked_by_exhaustion_text(
            self) -> None:
        to_cert = ProcessResult(
            args=(),
            returncode=124,
            timed_out=True,
            stderr="(deterministic) timeout at addDeclCore",
        )
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "bv.lean", _DIFF_SPEC_TRIVIAL)
            with self.assertRaisesRegex(FormalGateError, "timed out"):
                LeanRunner(
                    lean_bin="/opt/lean/bin/lean",
                    runner=_make_fake(self._make_handler(to_cert)),
                ).run_differential(spec, _basic_diff_req())


class TestSubprocessPgidReaping(unittest.TestCase):
    """Verifies real `SubprocessRunner` kills spawned descendant process tree."""

    @unittest.skipIf(os.name == "nt", "POSIX process group test")
    def test_timeout_kills_process_group_descendant(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "child.pid"
            script = _write_spec(
                Path(td), "fake_lean_hang.sh",
                f"#!/bin/sh\nsleep 30 &\necho $! > '{pid_file}'\nwait\n")
            os.chmod(script, 0o700)
            spec = _write_spec(Path(td), "hang.lean", _STANDALONE_SPEC)
            runner = LeanRunner(lean_bin=script,
                                runner=SubprocessRunner(),
                                timeout_sec=0.4)
            with self.assertRaisesRegex(FormalGateError, "timed out"):
                runner.run_standalone(
                    spec, LeanStandaloneRequest(target_names=("inc",)))
            if pid_file.is_file() and pid_file.read_text().strip().isdigit():
                child_pid = int(pid_file.read_text().strip())
                deadline = time.monotonic() + 1.0
                alive = True
                while time.monotonic() < deadline:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        alive = False
                        break
                    except PermissionError:
                        break
                    time.sleep(0.05)
                if alive:
                    subprocess.run(["kill", "-9", str(child_pid)], check=False)
                self.assertFalse(alive, f"descendant pid {child_pid} leaked")


class TestOptionalLiveLeanSmoke(unittest.TestCase):
    """Optional host `lean` binary smoke tests; skipped cleanly when absent."""

    @unittest.skipUnless(_LIVE_LEAN_BIN, "lean binary not installed on host")
    def test_live_lean_standalone_smoke(self) -> None:
        assert _LIVE_LEAN_BIN is not None
        runner = LeanRunner(lean_bin=_LIVE_LEAN_BIN, timeout_sec=60.0)
        with tempfile.TemporaryDirectory() as td:
            spec = _write_spec(Path(td), "Smoke.lean", _STANDALONE_SPEC)
            res = runner.run_standalone(
                spec, LeanStandaloneRequest(target_names=("inc", "inc_ne")))
            self.assertTrue(res.passed)

    @unittest.skipUnless(_LIVE_LEAN_BIN, "lean binary not installed on host")
    def test_live_lean_differential_and_equivalence_smoke(self) -> None:
        assert _LIVE_LEAN_BIN is not None
        runner = LeanRunner(lean_bin=_LIVE_LEAN_BIN, timeout_sec=60.0)
        with tempfile.TemporaryDirectory() as td:
            d_spec = _write_spec(Path(td), "Diff.lean", _DIFF_SPEC_TRIVIAL)
            d_res = runner.run_differential(d_spec, _basic_diff_req())
            self.assertTrue(d_res.passed)
            e_spec = _write_spec(Path(td), "Equiv.lean", _EQUIV_SPEC)
            e_res = runner.run_equivalence(
                e_spec,
                LeanEquivalenceRequest(
                    precond_name="P",
                    old_step_name="old_step",
                    new_step_name="new_step",
                    theorem_name="eq_ok",
                    witness_name="wit",
                    witness_args=("1", "2"),
                    sensitivity_witnesses=(
                        LeanSensitivityWitness(0, ("1", "2"), ("3", "2")),
                        LeanSensitivityWitness(1, ("1", "2"), ("1", "5")),
                    ),
                ),
            )
            self.assertTrue(e_res.passed)


if __name__ == "__main__":
    unittest.main()
