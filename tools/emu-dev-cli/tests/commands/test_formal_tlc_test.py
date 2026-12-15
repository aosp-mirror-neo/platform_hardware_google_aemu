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
"""Unit tests for `commands.formal.tlc_cmd`."""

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

from commands.formal.tlc_cmd import FormalCheckTlcCommand
from core.context import ExecutionContext
from core.errors import FormalGateError, UsageError
from lib.formal.tlc_cfg import TlcCfgSpec
from lib.formal.tlc_output import TlcViolationKind
from lib.formal.tlc_runner import (
    DifferentialImpact,
    QuantifierMode,
    TlcCoverageCheckResult,
    TlcDifferentialResult,
    TlcRunResult,
)
from lib.formal.toolchains import (
    JavaResolution,
    ResolutionSource,
    TlaToolsResolution,
)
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


def _sample_tlc_run(
    *,
    passed: bool = True,
    returncode: int = 0,
    matched_target: str | None = None,
    violated_kind: TlcViolationKind | None = None,
) -> TlcRunResult:
    return TlcRunResult(
        passed=passed,
        returncode=returncode,
        timed_out=False,
        duration_sec=0.05,
        command=("java", "-jar", "tla2tools.jar"),
        stdout="Model checking completed.",
        stderr="",
        states_generated=12,
        distinct_states=6,
        depth=3,
        violated_kind=violated_kind,
        violated_name=matched_target,
        assert_message=None,
        coverage=(),
        cfg=TlcCfgSpec(),
        matched_target=matched_target,
        all_variables=("x",),
        dot_path=None,
    )


def _sample_tlc_diff(*, passed: bool = True) -> TlcDifferentialResult:
    buggy = _sample_tlc_run(
        passed=True,
        returncode=12,
        matched_target="SafetyInv",
        violated_kind=TlcViolationKind.INVARIANT,
    )
    fixed = _sample_tlc_run(passed=passed, returncode=0 if passed else 12)
    impact = DifferentialImpact(
        buggy_init_op="Init",
        buggy_next_op="Next",
        fixed_init_op="Init",
        fixed_next_op="Next",
        all_variables=("x",),
        changed_ops=frozenset({"Next"}),
        deleted_ops=frozenset(),
        fixed_disjuncts=(),
        impacted_disjuncts=(),
        deleted_disjuncts=(),
        deleted_obligations=(),
    )
    cov = TlcCoverageCheckResult(
        impacted_count=1,
        fast_passed_disjuncts=("StepA",),
        companion_checked_disjuncts=(),
        deleted_disjunct_checks=(),
        companion_ran=False,
        quantifier_mode=QuantifierMode.ALL,
        progress_firings={"StepA": 3},
    )
    return TlcDifferentialResult(
        passed=passed,
        target="SafetyInv",
        buggy=buggy,
        fixed=fixed,
        companion=None,
        impact=impact,
        coverage_check=cov,
        env_parity=None,
    )


class _FakeTlcResolver:

    def resolve_tlc_pair(
        self,
        *,
        explicit_java_bin: str | None = None,
        explicit_jar: str | None = None,
        allow_download: bool = False,
    ) -> tuple[JavaResolution, TlaToolsResolution]:
        java = JavaResolution(
            path=str(explicit_java_bin or "/opt/java"),
            version="21",
            major=21,
            max_classfile_major=65,
            source=ResolutionSource.SYSTEM_PATH,
            label="jdk21",
        )
        jar = TlaToolsResolution(
            path=str(explicit_jar or "/cache/tla2tools.jar"),
            version="1.8",
            sha256="a" * 64,
            tlc_classfile_major=55,
            tlc_classfile_minor=0,
            max_classfile_major=55,
            source=ResolutionSource.CACHE_HIT,
        )
        return java, jar


class _FakeTlcRunner:

    def __init__(
        self,
        single_res: TlcRunResult | None = None,
        diff_res: TlcDifferentialResult | None = None,
    ) -> None:
        self._single_res = single_res or _sample_tlc_run()
        self._diff_res = diff_res or _sample_tlc_diff()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def run_single(self, tla: Any, cfg: Any, **kwargs: Any) -> TlcRunResult:
        self.calls.append(("single", kwargs))
        return self._single_res

    def run_differential(self, **kwargs: Any) -> TlcDifferentialResult:
        self.calls.append(("differential", kwargs))
        return self._diff_res


class FormalCheckTlcCommandTest(unittest.TestCase):
    """Covers `commands.formal.tlc_cmd` modes, receipts, and fail-closed guards."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ctx = ExecutionContext.for_testing(str(self.tmp))

    def _make_cmd(self, runner: _FakeTlcRunner) -> FormalCheckTlcCommand:
        return FormalCheckTlcCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeTlcResolver(
            ),  # type: ignore[arg-type]
            runner_factory=lambda **kw: runner,  # type: ignore[arg-type]
        )

    def test_single_mode_passes_and_forwards_validated_timeout(self) -> None:
        fake_runner = _FakeTlcRunner()
        cmd = self._make_cmd(fake_runner)

        res = _run_cmd(
            cmd,
            [
                "--mode",
                "single",
                "--tla",
                f"/tmp/Spec_{UNICODE_TAG}.tla",
                "--cfg",
                f"/tmp/Spec_{UNICODE_TAG}.cfg",
                "--extra-tlc-arg=-cleanup",
                "--no-enforce-non-vacuous",
                "--timeout-sec",
                "45",
            ],
            self.ctx,
        )

        self.assertTrue(res.ok)
        self.assertEqual(res.data["distinct_states"], 6)
        self.assertIn("Distinct States", res.markdown_table)
        self.assertEqual(fake_runner.calls[0][1]["timeout_sec"], 45.0)

    def test_differential_mode_passes_and_writes_receipt(self) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = f"src/tlc_{UNICODE_TAG}.py"
        repo = _make_git_repo(rel)
        self.addCleanup(repo.cleanup)
        fake_runner = _FakeTlcRunner()
        cmd = self._make_cmd(fake_runner)
        cache_dir = self.tmp / "formal_cache"

        res = _run_cmd(
            cmd,
            [
                "--mode",
                "differential",
                "--buggy-tla",
                "Buggy.tla",
                "--buggy-cfg",
                "Buggy.cfg",
                "--fixed-tla",
                "Fixed.tla",
                "--fixed-cfg",
                "Fixed.cfg",
                "--target",
                "SafetyInv",
                "--java-bin",
                "/custom/java",
                "--tla2tools-jar",
                "/custom/tla2tools.jar",
                "--write-receipt",
                "--repo",
                str(repo.path),
                "--target-file",
                rel,
                "--anchor",
                "transition:1:2",
                "--auto-diff",
                "--receipt-cache-dir",
                str(cache_dir),
            ],
            real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertEqual(res.data["java_bin"], "/custom/java")
        self.assertTrue(Path(res.data["receipt"]["receipt_path"]).is_file())
        self.assertIn("SafetyInv", res.markdown_table)

    def test_differential_mode_forwards_parity_relaxations_without_receipt(
        self,) -> None:
        fake_runner = _FakeTlcRunner()

        res = _run_cmd(
            self._make_cmd(fake_runner),
            [
                "--mode",
                "differential",
                "--buggy-tla",
                "B.tla",
                "--buggy-cfg",
                "B.cfg",
                "--fixed-tla",
                "F.tla",
                "--fixed-cfg",
                "F.cfg",
                "--allow-init-diff",
                "--allowed-differing-op",
                "Helper",
            ],
            self.ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertNotIn("receipt", res.data)
        forwarded = fake_runner.calls[0][1]
        self.assertTrue(forwarded["allow_init_diff"])
        self.assertEqual(forwarded["allowed_differing_ops"], ("Helper",))

    def test_default_resolver_raises_when_toolchain_uncached(self) -> None:
        cmd = FormalCheckTlcCommand(
            runner_factory=lambda **kw: _FakeTlcRunner(
            )  # type: ignore[arg-type]
        )

        with self.assertRaises(FormalGateError):
            _run_cmd(
                cmd,
                [
                    "--mode",
                    "single",
                    "--tla",
                    "A.tla",
                    "--cfg",
                    "A.cfg",
                    "--toolchain-cache-dir",
                    str(self.tmp / "empty_tc"),
                ],
                self.ctx,
            )

    def test_failing_runs_return_failure_without_writing_receipt(self) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = "src/fail.py"
        repo = _make_git_repo(rel)
        self.addCleanup(repo.cleanup)
        cache_dir = self.tmp / "formal_cache"
        cmd = self._make_cmd(
            _FakeTlcRunner(
                single_res=_sample_tlc_run(passed=False, returncode=12),
                diff_res=_sample_tlc_diff(passed=False),
            ))

        self.assertFalse(
            _run_cmd(
                cmd,
                ["--mode", "single", "--tla", "A.tla", "--cfg", "A.cfg"],
                real_ctx,
            ).ok)
        diff_fail = _run_cmd(
            cmd,
            [
                "--mode",
                "differential",
                "--buggy-tla",
                "B.tla",
                "--buggy-cfg",
                "B.cfg",
                "--fixed-tla",
                "F.tla",
                "--fixed-cfg",
                "F.cfg",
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
        self.assertFalse(diff_fail.ok)
        self.assertFalse(cache_dir.exists())

    def test_write_receipt_rejected_for_single_and_weakened_modes(self) -> None:
        fake_runner = _FakeTlcRunner()
        cmd = self._make_cmd(fake_runner)
        diff_base = [
            "--mode",
            "differential",
            "--buggy-tla",
            "B.tla",
            "--buggy-cfg",
            "B.cfg",
            "--fixed-tla",
            "F.tla",
            "--fixed-cfg",
            "F.cfg",
            "--write-receipt",
        ]

        for bad_argv in (
            [
                "--mode",
                "single",
                "--tla",
                "A.tla",
                "--cfg",
                "A.cfg",
                "--write-receipt",
            ],
            [*diff_base, "--no-enforce-env-parity"],
            [*diff_base, "--no-require-target-in-cfg"],
            [*diff_base, "--allow-init-diff"],
            [*diff_base, "--allowed-differing-op", "SafetyInv"],
        ):
            with self.subTest(argv=bad_argv):
                with self.assertRaisesRegex(UsageError, "--write-receipt"):
                    _run_cmd(cmd, bad_argv, self.ctx)
        self.assertEqual(fake_runner.calls, [])

    def test_proof_mode_flag_is_not_exposed_on_parser(self) -> None:
        parser = argparse.ArgumentParser(prog="check-tla")
        FormalCheckTlcCommand().configure_parser(parser)
        option_strings = {
            opt
            for action in parser._actions
            for opt in action.option_strings
        }
        self.assertNotIn("--proof-mode", option_strings)

    def test_invalid_flags_and_numeric_bounds_raise_usage_error(self) -> None:
        cmd = self._make_cmd(_FakeTlcRunner())
        for bad_argv in (
            ["--mode", "single", "--tla", "A.tla"],
            ["--mode", "differential", "--buggy-tla", "B.tla"],
            [
                "--mode",
                "single",
                "--tla",
                "A.tla",
                "--cfg",
                "A.cfg",
                "--timeout-sec",
                "-1",
            ],
            [
                "--mode",
                "single",
                "--tla",
                "A.tla",
                "--cfg",
                "A.cfg",
                "--max-heap-mb",
                "0",
            ],
        ):
            with self.subTest(argv=bad_argv):
                with self.assertRaises(UsageError):
                    _run_cmd(cmd, bad_argv, self.ctx)


if __name__ == "__main__":
    unittest.main()
