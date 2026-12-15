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
"""Unit tests for `commands.formal.{lean_specs,lean_cmd}`."""

from __future__ import annotations

import argparse
import enum
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

TOOL_DIR = Path(__file__).resolve().parents[2]
for _extra in (TOOL_DIR / "tests", TOOL_DIR / "src"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from commands.formal.lean_cmd import FormalVerifyLeanCommand
from commands.formal.lean_specs import (
    LeanRunnerProtocol,
    make_lean_runner,
    parse_witness_bundle,
    run_syntax_preflight,
    summarize_run_result,
    summarize_syntax_verdict,
)
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from core.process import FakeProcessCall, ProcessResult
from lib.formal.lean_runner import (
    LeanDifferentialRequest,
    LeanEquivalenceRequest,
    LeanResetWitness,
    LeanRunner,
    LeanStandaloneRequest,
    SPEC_CANDIDATE_MODULE,
    SensitivityTactic,
)
from lib.formal.toolchains import LeanResolution, ResolutionSource
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "测试_🚀_é"

VALID_LEAN_DIFF = """
structure State where
  count : Nat
  deriving DecidableEq
abbrev pre (s : State) : Prop := True
abbrev post (s : State) (out : State) : Prop := out.count = s.count + 1
def buggyStep (s : State) : State := { count := s.count }
def fixedStep (s : State) : State := { count := s.count + 1 }
theorem fix_sound (s : State) (h : pre s) : post s (fixedStep s) := rfl
""".strip() + "\n"

VALID_LEAN_RESET = """
structure State where
  count : Nat
  deriving DecidableEq
abbrev pre (s : State) : Prop := True
abbrev post (s : State) (out : State) : Prop := out.count = 0
def buggyStep (s : State) : State := { count := s.count }
def fixedStep (_s : State) : State := { count := 0 }
theorem fix_sound (s : State) : post s (fixedStep s) := rfl
""".strip() + "\n"

VALID_LEAN_EQUIV = """
abbrev pre (x : Nat) : Prop := True
def oldStep (x : Nat) : Nat := if x == 0 then 0 else x + 1 - 1
def newStep (x : Nat) : Nat := x
theorem equiv_ok (x : Nat) (h : pre x) : oldStep x = newStep x := rfl
""".strip() + "\n"

VALID_LEAN_STANDALONE = """
import Init
def inc (x : Nat) : Nat := x + 1
theorem inc_ne (x : Nat) : inc x ≠ x := Nat.succ_ne_self x
theorem inc_wit : inc 0 ≠ 0 := inc_ne 0
""".strip() + "\n"

STANDALONE_HARNESS_STDOUT = "\n".join((
    "def inc : Nat → Nat := fun x => x + 1",
    "theorem inc_ne : ∀ (x : Nat), inc x ≠ x := fun x => Nat.succ_ne_self x",
    "theorem inc_wit : inc 0 ≠ 0 := inc_ne 0",
    "'inc' does not depend on any axioms",
    "'inc_ne' depends on axioms: [propext]",
    "'inc_wit' depends on axioms: [propext]",
)) + "\n"

FAKE_LEAN_BIN = "/opt/lean/bin/lean"


def _fake_lean_process(call: FakeProcessCall) -> ProcessResult:
    """Emulates `lean` compiling the spec, then printing the oracle harness."""
    if not call.args[-1].endswith(f"{SPEC_CANDIDATE_MODULE}.lean"):
        return ProcessResult(args=call.args,
                             returncode=0,
                             stdout=STANDALONE_HARNESS_STDOUT)
    olean_path = Path(call.args[call.args.index("-o") + 1])
    olean_path.write_bytes(b"OLEAN_FAKE_HEADER")
    return ProcessResult(args=call.args, returncode=0)


def _run_cmd(cmd: Any, argv: list[str], ctx: ExecutionContext) -> Any:
    parser = argparse.ArgumentParser(prog=cmd.name)
    cmd.configure_parser(parser)
    return cmd.execute(parser.parse_args(argv), ctx)


def _make_git_repo(rel_path: str) -> TempGitRepo:
    repo = TempGitRepo()
    repo.init()
    repo.commit_file(rel_path, "def transition(x):\n    return x\n", "v1")
    repo.commit_file(rel_path, "def transition(x):\n    return x + 1\n", "v2")
    return repo


class _DummyStatus(enum.Enum):
    FAILED = "failed"


class _AttrLeanResult:
    status = _DummyStatus.FAILED
    passed = False
    proof_mode = "standalone"
    is_constant_state_reset = True
    has_domain_restriction = False
    requires_stage2_scope_audit = True


class _MissingStatusResult:
    passed = False


class _SummaryLeanResult:

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def to_summary_dict(self) -> dict[str, Any]:
        return dict(self._payload)


class _FakeLeanRunner:
    """Protocol-compliant LeanRunnerProtocol test double."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []

    def run_differential(self, spec_path: Any, request: Any, **kw: Any) -> Any:
        self.calls.append(("differential", request, kw))
        return self._response

    def run_equivalence(self, spec_path: Any, request: Any, **kw: Any) -> Any:
        self.calls.append(("equivalence", request, kw))
        return self._response

    def run_standalone(self, spec_path: Any, request: Any, **kw: Any) -> Any:
        self.calls.append(("standalone", request, kw))
        return self._response


class _FakeLeanResolver:

    def resolve_lean(self, *, allow_download: bool = False) -> LeanResolution:
        return LeanResolution(
            lean_bin="/cache/lean4/bin/lean",
            root_dir="/cache/lean4",
            lib_dir="/cache/lean4/lib/lean",
            cadical_bin="/cache/lean4/bin/cadical",
            version="4.18.0",
            platform_tag="linux-x86_64",
            sha256="b" * 64,
            source=ResolutionSource.CACHE_HIT,
        )


class LeanSpecsAndWitnessBundleTest(unittest.TestCase):
    """Covers `lean_specs.py` protocol, witness parsing, preflight, and summary."""

    def test_parse_witness_bundle_valid_complete_payload(self) -> None:
        self.assertIsInstance(_FakeLeanRunner({}), LeanRunnerProtocol)

        sens, card, rst = parse_witness_bundle({
            "sensitivity_witnesses": [{
                "param_index": 0,
                "args_a": ["1"],
                "args_b": ["2"],
                "tactic": "bv_decide",
                "param_name": "s",
            }],
            "cardinality_witnesses": [{
                "param_index": 0,
                "witness_tuples": [["0"], ["1"], ["2"], ["3"]],
                "tactic": "decide",
                "param_name": "n",
            }],
            "reset_witness": {"state_value": "0"},
        })

        self.assertEqual((len(sens), sens[0].tactic),
                         (1, SensitivityTactic.BV_DECIDE))
        self.assertEqual((len(card), len(card[0].witness_tuples)), (1, 4))
        self.assertEqual(rst, LeanResetWitness(state_value="0"))

    def test_parse_witness_bundle_enforces_lean_runner_witness_contracts(
        self,) -> None:
        for bad in (
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": ["1"],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 1,
                    "args_a": ["1"],
                    "args_b": ["2"],
                }]
            },
            {
                "cardinality_witnesses": [{
                    "param_index": 0,
                    "witness_tuples": [["0"], ["1"]],
                }]
            },
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(FormalGateError):
                    parse_witness_bundle(bad)

    def test_parse_witness_bundle_rejects_structural_errors(self) -> None:
        for bad in (
            {"sensitivity_witnesses": "bad"},
            {"sensitivity_witnesses": ["not-obj"]},
            {"sensitivity_witnesses": [{"param_index": 0}]},
            {
                "sensitivity_witnesses": [{
                    "param_index": True,
                    "args_a": ["0"],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": -1,
                    "args_a": ["0"],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": "bad",
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": ["0"],
                    "args_b": ["1"],
                    "tactic": "omega",
                }]
            },
            {"cardinality_witnesses": "bad"},
            {"cardinality_witnesses": [123]},
            {"cardinality_witnesses": [{"param_index": 0}]},
            {
                "cardinality_witnesses": [{
                    "param_index": 0,
                    "witness_tuples": "not-list",
                }]
            },
            {
                "cardinality_witnesses": [{
                    "param_index": 0,
                    "witness_tuples": ["not-row-list"],
                }]
            },
            {"reset_witness": "bad"},
            {"reset_witness": {"tactic": "decide"}},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(UsageError):
                    parse_witness_bundle(bad)

    def test_parse_witness_bundle_rejects_non_string_coercion_and_empty_tactic(
        self,) -> None:
        for bad in (
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": ["0"],
                    "args_b": ["1"],
                    "tactic": "",
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": ["0"],
                    "args_b": ["1"],
                    "tactic": False,
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": [None],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": [1],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": [True],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": [{}],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": ["   "],
                    "args_b": ["1"],
                }]
            },
            {
                "sensitivity_witnesses": [{
                    "param_index": 0,
                    "args_a": ["0"],
                    "args_b": ["1"],
                    "param_name": 42,
                }]
            },
            {
                "cardinality_witnesses": [{
                    "param_index": 0,
                    "witness_tuples": [[1]],
                }]
            },
            {
                "cardinality_witnesses": [{
                    "param_index": 0,
                    "witness_tuples": [["0"]],
                    "param_name": False,
                }]
            },
            {"reset_witness": {"state_value": 0}},
            {"reset_witness": {"state_value": None}},
            {"reset_witness": {"state_value": True}},
            {"reset_witness": {"state_value": "   "}},
            {"reset_witness": {"state_value": "0", "tactic": ""}},
            {"reset_witness": {"state_value": "0", "tactic": False}},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(UsageError):
                    parse_witness_bundle(bad)

    def test_summarize_run_result_defaults_missing_status_to_unknown(
        self,) -> None:
        s1 = summarize_run_result(
            _SummaryLeanResult({"passed": True, "status": "verified"}),
            "a.lean",
        )
        self.assertEqual((s1["spec_path"], s1["status"]),
                         ("a.lean", "verified"))

        s2 = summarize_run_result({"passed": True, "status": "passed"},
                                  "b.lean")
        self.assertEqual((s2["spec_path"], s2["status"]), ("b.lean", "passed"))

        s3 = summarize_run_result(_AttrLeanResult(), "c.lean")
        self.assertEqual(s3["status"], "failed")
        self.assertTrue(s3["is_constant_state_reset"])

        s_missing = summarize_run_result(_MissingStatusResult(), "d.lean")
        self.assertEqual(s_missing["status"], "unknown")
        self.assertFalse(s_missing["passed"])

    def test_run_syntax_preflight_rejects_sorry_and_accepts_decide(self) -> None:
        spec = LeanStandaloneRequest(target_names=("t",))
        with self.assertRaises(FormalGateError):
            run_syntax_preflight("theorem t : True := by sorry\n", spec)
        with self.assertRaises(FormalGateError):
            run_syntax_preflight("theorem t : True := trivial\n", spec)

        verdict = run_syntax_preflight("theorem t : 1 + 1 = 2 := by decide\n",
                                       spec)
        self.assertTrue(summarize_syntax_verdict(verdict)["ok"])


class FormalVerifyLeanCommandTest(unittest.TestCase):
    """Covers `commands.formal.lean_cmd` preflight, injected runner, and guards."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ctx = ExecutionContext.for_testing(str(self.tmp))
        self.standalone_f = self.tmp / f"standalone_{UNICODE_TAG}.lean"
        self.standalone_f.write_text("theorem ok : 1 + 1 = 2 := by decide\n",
                                     encoding="utf-8")
        self.diff_f = self.tmp / "diff.lean"
        self.diff_f.write_text(VALID_LEAN_DIFF, encoding="utf-8")
        self.reset_f = self.tmp / "reset.lean"
        self.reset_f.write_text(VALID_LEAN_RESET, encoding="utf-8")
        self.eq_f = self.tmp / "equiv.lean"
        self.eq_f.write_text(VALID_LEAN_EQUIV, encoding="utf-8")

    def _diff_required_args(self, spec_path: Path) -> list[str]:
        return [
            "--spec",
            str(spec_path),
            "--mode",
            "differential",
            "--precond-name",
            "pre",
            "--postcond-name",
            "post",
            "--buggy-step-name",
            "buggyStep",
            "--fixed-step-name",
            "fixedStep",
            "--theorem-name",
            "fix_sound",
            "--witness-name",
            "witness_ok",
            "--counterexample-name",
            "cex_buggy",
        ]

    def _equiv_required_args(self, spec_path: Path) -> list[str]:
        return [
            "--spec",
            str(spec_path),
            "--mode",
            "equivalence",
            "--precond-name",
            "pre",
            "--old-step-name",
            "oldStep",
            "--new-step-name",
            "newStep",
            "--theorem-name",
            "equiv_ok",
            "--witness-name",
            "witness_ok",
        ]

    def test_syntax_only_preflight_succeeds(self) -> None:
        res = _run_cmd(
            FormalVerifyLeanCommand(),
            ["--spec", str(self.standalone_f), "--syntax-only"],
            self.ctx,
        )
        self.assertTrue(res.ok)
        self.assertTrue(res.data["syntax_only"])

    def test_default_runner_factory_runs_real_lean_runner(self) -> None:
        self.assertIsInstance(
            make_lean_runner(FAKE_LEAN_BIN, (), self.ctx.process_runner),
            LeanRunner)
        spec_f = self.tmp / "inc.lean"
        spec_f.write_text(VALID_LEAN_STANDALONE, encoding="utf-8")
        self.ctx.fake_process_runner.register_prefix([FAKE_LEAN_BIN],
                                                     _fake_lean_process)

        res = _run_cmd(
            FormalVerifyLeanCommand(),
            [
                "--spec",
                str(spec_f),
                "--lean-bin",
                FAKE_LEAN_BIN,
                "--target-name",
                "inc",
                "--theorem-name",
                "inc_ne",
                "--witness-name",
                "inc_wit",
                "--require-witness-saturation",
            ],
            self.ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertEqual(
            (res.data["status"], res.data["result"]["proof_mode"]),
            ("passed", "standalone"),
        )

    def test_differential_mode_with_injected_runner_writes_receipt(self) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = f"src/lean_{UNICODE_TAG}.py"
        repo = _make_git_repo(rel)
        self.addCleanup(repo.cleanup)
        wit_f = self.tmp / "witnesses.json"
        wit_f.write_text(json.dumps({"reset_witness": {"state_value": "0"}}),
                         encoding="utf-8")
        fake = _FakeLeanRunner({
            "passed": True,
            "status": "verified",
            "is_constant_state_reset": False,
            "has_domain_restriction": False,
        })
        cmd = FormalVerifyLeanCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeLeanResolver(
            ),  # type: ignore[arg-type]
            runner_factory=lambda _b, _p, _r: fake,
        )

        res = _run_cmd(
            cmd,
            [
                *self._diff_required_args(self.reset_f),
                "--witnesses-file",
                str(wit_f),
                "--max-heartbeats",
                "400000",
                "--write-receipt",
                "--repo",
                str(repo.path),
                "--target-file",
                rel,
                "--anchor",
                "transition:1:2",
                "--auto-diff",
                "--receipt-cache-dir",
                str(self.tmp / "formal_cache"),
            ],
            real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertIsInstance(fake.calls[0][1], LeanDifferentialRequest)
        self.assertTrue(res.data["syntax_verdict"]["is_constant_state_reset"])
        self.assertTrue(res.data["receipt"]["requires_stage2_scope_audit"])

    def test_equivalence_mode_with_injected_runner_writes_equivalence_receipt(
        self,) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = "src/lean_eq.py"
        repo = _make_git_repo(rel)
        self.addCleanup(repo.cleanup)
        fake = _FakeLeanRunner({"passed": True, "status": "verified"})
        cmd = FormalVerifyLeanCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeLeanResolver(
            ),  # type: ignore[arg-type]
            runner_factory=lambda _b, _p, _r: fake,
        )

        res = _run_cmd(
            cmd,
            [
                *self._equiv_required_args(self.eq_f),
                "--lean-bin",
                "/explicit/lean",
                "--lean-path",
                "/explicit/lib",
                "--write-receipt",
                "--repo",
                str(repo.path),
                "--target-file",
                rel,
                "--anchor",
                f"{rel}:transition:1:2:pre",
                "--anchor",
                f"{rel}:transition:1:2:post",
                "--auto-diff",
                "--receipt-cache-dir",
                str(self.tmp / "formal_cache"),
            ],
            real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertIsInstance(fake.calls[0][1], LeanEquivalenceRequest)
        self.assertEqual(res.data["receipt"]["proof_mode"], "equivalence_proof")

    def test_standalone_failed_result_returns_command_failure(self) -> None:
        cmd = FormalVerifyLeanCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeLeanResolver(
            ),  # type: ignore[arg-type]
            runner_factory=lambda _b, _p, _r: _FakeLeanRunner(
                _AttrLeanResult()),
        )

        res = _run_cmd(
            cmd,
            ["--spec", str(self.standalone_f), "--mode", "standalone"],
            self.ctx,
        )

        self.assertFalse(res.ok)
        self.assertEqual(res.data["status"], "failed")

    def test_unverified_status_fails_and_blocks_receipt_when_passed_true(
        self,) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = "src/lean_inc.py"
        repo = _make_git_repo(rel)
        self.addCleanup(repo.cleanup)
        cache_dir = self.tmp / "formal_cache"

        for response in (
            {"passed": True, "status": "inconclusive"},
            {"passed": True},
        ):
            with self.subTest(response=response):
                cmd = FormalVerifyLeanCommand(
                    resolver_factory=lambda _c, _d, _r, _dl: _FakeLeanResolver(
                    ),  # type: ignore[arg-type]
                    runner_factory=lambda _b, _p, _r, resp=response:
                    _FakeLeanRunner(resp),
                )
                res = _run_cmd(
                    cmd,
                    [
                        *self._diff_required_args(self.diff_f),
                        "--write-receipt",
                        "--repo",
                        str(repo.path),
                        "--target-file",
                        rel,
                        "--anchor",
                        "transition:1:2",
                        "--receipt-cache-dir",
                        str(cache_dir),
                    ],
                    real_ctx,
                )
                self.assertFalse(res.ok)
                self.assertFalse(cache_dir.exists())

    def test_write_receipt_rejected_for_weakened_or_non_proof_modes(
        self,) -> None:
        fake = _FakeLeanRunner({"passed": True, "status": "verified"})
        cmd = FormalVerifyLeanCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeLeanResolver(
            ),  # type: ignore[arg-type]
            runner_factory=lambda _b, _p, _r: fake,
        )

        for bad_argv in (
            [
                "--spec",
                str(self.standalone_f),
                "--syntax-only",
                "--write-receipt",
            ],
            [
                "--spec",
                str(self.standalone_f),
                "--mode",
                "standalone",
                "--write-receipt",
            ],
            [
                *self._diff_required_args(self.diff_f),
                "--no-require-sensitivity-witnesses",
                "--write-receipt",
            ],
            [
                *self._equiv_required_args(self.eq_f),
                "--no-require-cardinality-witnesses",
                "--write-receipt",
            ],
        ):
            with self.subTest(argv=bad_argv):
                with self.assertRaises(UsageError):
                    _run_cmd(cmd, bad_argv, self.ctx)
        self.assertEqual(fake.calls, [])

    def test_proof_mode_flag_is_not_exposed_on_parser(self) -> None:
        parser = argparse.ArgumentParser(prog="verify-lean")
        FormalVerifyLeanCommand().configure_parser(parser)
        option_strings = {
            opt
            for action in parser._actions
            for opt in action.option_strings
        }
        self.assertNotIn("--proof-mode", option_strings)

    def test_default_resolver_raises_when_lean_uncached(self) -> None:
        cmd = FormalVerifyLeanCommand(
            runner_factory=lambda _b, _p, _r: _FakeLeanRunner(
                {"passed": True, "status": "verified"}))

        with self.assertRaises(FormalGateError):
            _run_cmd(
                cmd,
                [
                    "--spec",
                    str(self.standalone_f),
                    "--toolchain-cache-dir",
                    str(self.tmp / "empty_tc"),
                ],
                self.ctx,
            )

    def test_missing_required_declaration_names_raise_usage_error(self) -> None:
        cmd = FormalVerifyLeanCommand()
        for bad_argv in (
            ["--spec", str(self.diff_f), "--mode", "differential", "--syntax-only"],
            ["--spec", str(self.eq_f), "--mode", "equivalence", "--syntax-only"],
        ):
            with self.subTest(argv=bad_argv):
                with self.assertRaises(UsageError):
                    _run_cmd(cmd, bad_argv, self.ctx)


if __name__ == "__main__":
    unittest.main()
