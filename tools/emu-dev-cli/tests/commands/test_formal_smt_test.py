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
"""Unit tests for `commands.formal.smt_cmd`."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

TOOL_DIR = Path(__file__).resolve().parents[2]
for _extra in (TOOL_DIR / "tests", TOOL_DIR / "src"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from commands.formal.smt_cmd import FormalVerifySmtCommand
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from lib.formal.smt_runner import (
    STATUS_COUNTEREXAMPLE,
    STATUS_VERIFIED,
    SmtDifferentialRunVerdict,
    SmtEquivalenceRunVerdict,
    SmtQueryOutcome,
)
from lib.formal.smt_types import (
    SmtDifferentialPairVerdict,
    SmtEnvironmentDigest,
    SmtSyntaxVerdict,
)
from lib.formal.toolchains import ResolutionSource, Z3Resolution
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "测试_🚀_é"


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


class _FakeZ3Resolver:

    def __init__(self,
                 *,
                 available: bool,
                 hint: str | None = "Install z3") -> None:
        self._available = available
        self._hint = hint

    def resolve_z3(self,
                   *,
                   required: bool = False,
                   probe_version: bool = False) -> Z3Resolution:
        return Z3Resolution(
            available=self._available,
            z3_bin="/usr/bin/z3" if self._available else None,
            libz3_path=None,
            version="4.13" if self._available else None,
            source=(ResolutionSource.SYSTEM_PATH
                    if self._available else ResolutionSource.UNAVAILABLE),
            fallback_hint=None if self._available else self._hint,
        )


def _sample_smt_outcome(
    *,
    verdicts: tuple[str, ...] = ("unsat",),
    returncode: int = 0,
    timed_out: bool = False,
) -> SmtQueryOutcome:
    return SmtQueryOutcome(
        label="q.smt2",
        backend="z3_cli",
        verdicts=verdicts,
        returncode=returncode,
        timed_out=timed_out,
        stdout="\n".join(verdicts),
        stderr="",
        duration_sec=0.01,
    )


def _sample_smt_syntax(
    *,
    mode: str = "state_transition_proof",
    digest: SmtEnvironmentDigest | None = None,
    has_domain_restriction: bool = False,
) -> SmtSyntaxVerdict:
    return SmtSyntaxVerdict(
        mode=mode,
        logic="QF_LIA",
        step_fn="step",
        old_step_fn="old_step" if mode == "equivalence_proof" else None,
        post_state_var="post" if mode != "equivalence_proof" else None,
        old_post_var="old_post" if mode == "equivalence_proof" else None,
        new_post_var="new_post" if mode == "equivalence_proof" else None,
        param_names=("x",),
        param_sorts=("Int",),
        return_sort="Int",
        root_call_args=("x",),
        declared_nullary_constructors=frozenset(),
        constructor_arities={},
        enum_datatype_names=frozenset(),
        zero_arity_symbols=frozenset({"x"}),
        check_sat_count=2,
        is_constant_state_reset=False,
        has_domain_restriction=has_domain_restriction,
        domain_restriction_reasons=(),
        constrained_cardinality_params=(),
        sensitivity_queries={},
        cardinality_queries={},
        progress_query=None,
        environment_digest=digest,
        private_helper_names=frozenset(),
        shared_helper_names=frozenset(),
    )


def _sample_smt_diff(*, passed: bool = True) -> SmtDifferentialRunVerdict:
    digest = SmtEnvironmentDigest(
        declarations=("(declare-const x Int)",),
        pre_assertions=("(assert (>= x 0))",),
        root_call_args=("x",),
        negated_invariant="(assert (not (>= post 0)))",
        step_fn="step",
        post_state_var="post",
        step_signature="((Int) -> Int)",
        sha256="c" * 64,
    )
    syn = _sample_smt_syntax(digest=digest, has_domain_restriction=True)
    pair_v = SmtDifferentialPairVerdict(
        buggy=syn,
        fixed=syn,
        environment_digest=digest,
        is_constant_state_reset=False,
        has_domain_restriction=True,
    )
    return SmtDifferentialRunVerdict(
        status=STATUS_VERIFIED if passed else STATUS_COUNTEREXAMPLE,
        passed=passed,
        backend="z3_cli",
        syntax_verdict=pair_v,
        environment_digest=digest,
        buggy_outcome=_sample_smt_outcome(verdicts=("sat",)),
        fixed_outcome=_sample_smt_outcome(verdicts=("unsat",)),
        sensitivity_outcomes={},
        cardinality_outcomes={},
        progress_outcome=_sample_smt_outcome(verdicts=("sat",)),
        is_constant_state_reset=False,
        has_domain_restriction=True,
        reason="" if passed else "fixed spec returned sat",
    )


def _sample_smt_equiv(*, passed: bool = True) -> SmtEquivalenceRunVerdict:
    return SmtEquivalenceRunVerdict(
        status=STATUS_VERIFIED if passed else STATUS_COUNTEREXAMPLE,
        passed=passed,
        backend="libz3",
        syntax_verdict=_sample_smt_syntax(mode="equivalence_proof"),
        main_outcome=_sample_smt_outcome(verdicts=("unsat",)),
        sensitivity_outcomes={},
        cardinality_outcomes={},
        has_domain_restriction=False,
        reason="" if passed else "counterexample found",
    )


class _FakeSmtRunner:

    def __init__(
        self,
        *,
        diff: SmtDifferentialRunVerdict | None = None,
        equiv: SmtEquivalenceRunVerdict | None = None,
        query: SmtQueryOutcome | None = None,
    ) -> None:
        self._diff = diff or _sample_smt_diff()
        self._equiv = equiv or _sample_smt_equiv()
        self._query = query or _sample_smt_outcome()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def run_differential_pair(self, pair: Any,
                              **kw: Any) -> SmtDifferentialRunVerdict:
        self.calls.append(("differential", kw))
        return self._diff

    def run_equivalence_proof(self, src: str,
                              **kw: Any) -> SmtEquivalenceRunVerdict:
        self.calls.append(("equivalence", kw))
        return self._equiv

    def evaluate_query(self, src: str, **kw: Any) -> SmtQueryOutcome:
        self.calls.append(("query", kw))
        return self._query


class FormalVerifySmtCommandTest(unittest.TestCase):
    """Covers `commands.formal.smt_cmd` modes, strictness, receipts, and guards."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ctx = ExecutionContext.for_testing(str(self.tmp))
        self.b_smt = self.tmp / f"buggy_{UNICODE_TAG}.smt2"
        self.f_smt = self.tmp / f"fixed_{UNICODE_TAG}.smt2"
        self.q_smt = self.tmp / "query.smt2"
        for f in (self.b_smt, self.f_smt, self.q_smt):
            f.write_text("(check-sat)\n", encoding="utf-8")

    def _make_cmd(self, runner: _FakeSmtRunner) -> FormalVerifySmtCommand:
        return FormalVerifySmtCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeZ3Resolver(
                available=True),  # type: ignore[arg-type]
            runner_factory=lambda **kw: runner,  # type: ignore[arg-type]
        )

    def test_differential_mode_writes_receipt_and_forwards_timeout(
        self,) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = f"src/smt_{UNICODE_TAG}.py"
        repo = _make_git_repo(rel)
        self.addCleanup(repo.cleanup)
        fake = _FakeSmtRunner()
        cmd = self._make_cmd(fake)

        res = _run_cmd(
            cmd,
            [
                "--mode",
                "differential",
                "--buggy-smt",
                str(self.b_smt),
                "--fixed-smt",
                str(self.f_smt),
                "--timeout-sec",
                "15",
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
        self.assertTrue(res.data["receipt"]["requires_stage2_scope_audit"])
        self.assertEqual(fake.calls[0][1]["timeout_sec"], 15.0)
        self.assertFalse(fake.calls[0][1]["strict"])

    def test_equivalence_mode_writes_equivalence_receipt(self) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = "src/smt_eq.py"
        repo = _make_git_repo(rel)
        self.addCleanup(repo.cleanup)
        cmd = self._make_cmd(_FakeSmtRunner())

        res = _run_cmd(
            cmd,
            [
                "--mode",
                "equivalence",
                "--smt",
                str(self.q_smt),
                "--libz3-path",
                "/usr/lib/libz3.so.4",
                "--prefer-libz3",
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
        self.assertEqual(res.data["receipt"]["proof_mode"], "equivalence_proof")

    def test_query_mode_completed_timeout_and_failed_statuses(self) -> None:
        ok_res = _run_cmd(
            self._make_cmd(_FakeSmtRunner()),
            [
                "--mode",
                "query",
                "--smt",
                str(self.q_smt),
                "--z3-bin",
                "/usr/bin/z3",
            ],
            self.ctx,
        )
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.data["status"], "completed")

        to_cmd = FormalVerifySmtCommand(
            runner_factory=lambda **kw: _FakeSmtRunner(  # type: ignore[arg-type]
                query=_sample_smt_outcome(
                    verdicts=(), returncode=124, timed_out=True)))
        to_res = _run_cmd(
            to_cmd,
            [
                "--mode",
                "query",
                "--smt",
                str(self.q_smt),
                "--z3-bin",
                "/usr/bin/z3",
            ],
            self.ctx,
        )
        self.assertFalse(to_res.ok)
        self.assertEqual(to_res.data["status"], "timeout")

        fail_cmd = FormalVerifySmtCommand(
            runner_factory=lambda **kw: _FakeSmtRunner(  # type: ignore[arg-type]
                query=_sample_smt_outcome(
                    verdicts=(), returncode=1, timed_out=False)))
        fail_res = _run_cmd(
            fail_cmd,
            [
                "--mode",
                "query",
                "--smt",
                str(self.q_smt),
                "--z3-bin",
                "/usr/bin/z3",
            ],
            self.ctx,
        )
        self.assertFalse(fail_res.ok)
        self.assertEqual(fail_res.data["status"], "failed")

    def test_strict_flag_defaults_false_and_opt_in_true(self) -> None:
        fake_fail = _FakeSmtRunner(diff=_sample_smt_diff(passed=False))
        cmd = FormalVerifySmtCommand(
            runner_factory=lambda **kw: fake_fail  # type: ignore[arg-type]
        )

        soft_res = _run_cmd(
            cmd,
            [
                "--mode",
                "differential",
                "--buggy-smt",
                str(self.b_smt),
                "--fixed-smt",
                str(self.f_smt),
                "--z3-bin",
                "/usr/bin/z3",
            ],
            self.ctx,
        )
        self.assertFalse(soft_res.ok)
        self.assertFalse(fake_fail.calls[0][1]["strict"])

        _run_cmd(
            cmd,
            [
                "--mode",
                "differential",
                "--buggy-smt",
                str(self.b_smt),
                "--fixed-smt",
                str(self.f_smt),
                "--z3-bin",
                "/usr/bin/z3",
                "--strict",
            ],
            self.ctx,
        )
        self.assertTrue(fake_fail.calls[1][1]["strict"])

    def test_write_receipt_rejected_for_query_mode(self) -> None:
        fake = _FakeSmtRunner()
        cmd = self._make_cmd(fake)

        with self.assertRaises(UsageError):
            _run_cmd(
                cmd,
                [
                    "--mode",
                    "query",
                    "--smt",
                    str(self.q_smt),
                    "--write-receipt",
                    "--target-file",
                    "src/a.py",
                ],
                self.ctx,
            )
        self.assertEqual(fake.calls, [])

    def test_proof_mode_flag_is_not_exposed_on_parser(self) -> None:
        parser = argparse.ArgumentParser(prog="verify-smt")
        FormalVerifySmtCommand().configure_parser(parser)
        option_strings = {
            opt
            for action in parser._actions
            for opt in action.option_strings
        }
        self.assertNotIn("--proof-mode", option_strings)
        self.assertNotIn("--no-strict", option_strings)
        self.assertIn("--strict", option_strings)

    def test_z3_unavailable_and_default_resolver_fallback(self) -> None:
        cmd_no_z3 = FormalVerifySmtCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeZ3Resolver(
                available=False, hint=None)  # type: ignore[arg-type]
        )
        with self.assertRaises(FormalGateError) as err_z3:
            _run_cmd(
                cmd_no_z3, ["--mode", "query", "--smt", str(self.q_smt)],
                self.ctx)
        self.assertEqual(err_z3.exception.error_code, "Z3_UNAVAILABLE")

        cmd_def = FormalVerifySmtCommand(
            runner_factory=lambda **kw: _FakeSmtRunner(
            )  # type: ignore[arg-type]
        )
        try:
            res_def = _run_cmd(
                cmd_def,
                [
                    "--mode",
                    "query",
                    "--smt",
                    str(self.q_smt),
                    "--toolchain-cache-dir",
                    str(self.tmp / "empty_tc"),
                ],
                self.ctx,
            )
            self.assertTrue(res_def.ok)
        except FormalGateError as exc:
            self.assertEqual(exc.error_code, "Z3_UNAVAILABLE")

    def test_invalid_flags_and_numeric_bounds_raise_usage_error(self) -> None:
        cmd = self._make_cmd(_FakeSmtRunner())
        for bad_argv in (
            ["--mode", "differential", "--buggy-smt", str(self.b_smt)],
            ["--mode", "equivalence"],
            ["--mode", "query"],
            [
                "--mode",
                "query",
                "--smt",
                str(self.q_smt),
                "--expected-count",
                "0",
            ],
            [
                "--mode",
                "query",
                "--smt",
                str(self.q_smt),
                "--z3-bin",
                "/z3",
                "--memory-max-mb",
                "-1",
            ],
        ):
            with self.subTest(argv=bad_argv):
                with self.assertRaises(UsageError):
                    _run_cmd(cmd, bad_argv, self.ctx)


if __name__ == "__main__":
    unittest.main()
