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
"""Shared hermetic test doubles, builders, and fixtures for Gate v2 tests."""

from __future__ import annotations

from collections.abc import Callable
import threading
from typing import Any

from core.process import FakeProcessCall, FakeProcessRunner, ProcessResult
from lib.formal.gate_v2_artifact_types import (
    LeanProofArtifact,
    SmtProofArtifact,
    SolverDispatchResult,
    TlcProofArtifact,
)
from lib.formal.gate_v2_coordinator_types import (
    SpecialistFileProposal,
    SpecialistFileRequest,
    Stage2AuditRequest,
    Stage2AuditVerdict,
)
from lib.formal.red_green_types import (
    FailureKind,
    RedGreenPhase,
    RedGreenStatus,
    RunnerKind,
)
from lib.formal.red_green_verdict import RedGreenVerdict
from lib.formal.state_surface_types import StateSurfaceFileDecision
from lib.git_primitives import empty_tree_oid
from testlib.formal_fakes import make_stateful_hunk
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "état_🚀_测试"

BUGGY_TLA = """---- MODULE Buggy ----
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

FIXED_TLA = """---- MODULE Fixed ----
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

BASIC_CFG = "SPECIFICATION Spec\nINVARIANT Safe\n"

TLC_BUGGY_FAIL = """
Error: Invariant Safe is violated.
The behavior up to this point is:
State 1: <Initial predicate>
x = 0
State 2: <Inc>
x = 3
"""

TLC_FIXED_OK = """
The coverage statistics at 2026-11-22 00:00:00
<Init line 4, col 1 to line 4, col 4 of module Fixed>: 1:1
<Inc line 5, col 1 to line 5, col 3 of module Fixed>: 2:2
<Reset line 6, col 1 to line 6, col 5 of module Fixed>: 1:1
End of statistics.
4 states generated, 3 distinct states found, 0 states left on queue.
The depth of the complete state graph search is 3.
"""

SMT_BUGGY = """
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

SMT_FIXED = SMT_BUGGY.replace("(- cur delta)", "(+ cur delta)")

SMT_RESET_BUGGY = """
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

SMT_RESET_FIXED = SMT_RESET_BUGGY.replace("St cur)", "St Idle)")

SMT_EQUIV = """
(set-logic ALL)
(declare-const a Int)
(declare-const b Int)
(define-fun old_step ((x Int) (y Int)) Int (+ x y))
(define-fun new_step ((p Int) (q Int)) Int (+ q p))
(assert (>= a 0))
(check-sat)
(assert (distinct (old_step a b) (new_step a b)))
(check-sat)
"""

CLEAN_LEAN_EQUIV = """
abbrev P (x : Nat) : Prop := True
def old_step (x : Nat) : Nat := x + 1
def new_step (x : Nat) : Nat := 1 + x
theorem step_equiv (x : Nat) : old_step x = new_step x := by
  omega
"""

RESTRICTED_LEAN_EQUIV = """
abbrev P (x : Nat) : Prop := x > 0
def old_step (x : Nat) : Nat := x + 1
def new_step (x : Nat) : Nat := 1 + x
theorem step_equiv (x : Nat) : P x → old_step x = new_step x := by
  omega
"""

PINNED_LEAN_EQUIV = """
abbrev P (x : Nat) : Prop := x = 42
def old_step (x : Nat) : Nat := x + 1
def new_step (x : Nat) : Nat := 1 + x
theorem step_equiv (x : Nat) : P x → old_step x = new_step x := by
  omega
"""

CLEAN_LEAN_DIFF = """
abbrev P (x : Nat) : Prop := True
abbrev R (x : Nat) (o : Nat) : Prop := o > x
def buggy_step (x : Nat) : Nat := x
def fixed_step (x : Nat) : Nat := x + 1
theorem diff_ok (x : Nat) : R x (fixed_step x) := by
  omega
"""

RESET_LEAN_DIFF = """
abbrev P (x : Nat) : Prop := True
abbrev R (x : Nat) (o : Nat) : Prop := o = 0
def buggy_step (x : Nat) : Nat := x
def fixed_step (x : Nat) : Nat := 0
theorem reset_ok (x : Nat) : R x (fixed_step x) := by
  rfl
"""

PINNED_LEAN_DIFF = """
abbrev P (x : Nat) : Prop := x = 7
abbrev R (x : Nat) (o : Nat) : Prop := o > x
def buggy_step (x : Nat) : Nat := x
def fixed_step (x : Nat) : Nat := x + 1
theorem diff_ok (x : Nat) : P x → R x (fixed_step x) := by
  omega
"""


def make_stateful_decision(
    rel_path: str = "src/state.py",
    *,
    ring: str = "ring1",
    disposition: str = "stateful",
    verifier_self_modification: bool = False,
    old_path: str | None = None,
    is_file_deletion: bool = False,
    hunk_count: int = 1,
    post_added_lines: tuple[int, ...] = (2, ),
    enclosing_symbol: str = "transition",
) -> StateSurfaceFileDecision:
    """Constructs a coherent `StateSurfaceFileDecision` with stateful hunks."""
    hunks = tuple(
        make_stateful_hunk(
            rel_path,
            hunk_index=i,
            ring=ring,
            old_path=old_path,
            post_added_lines=post_added_lines,
            is_file_deletion=is_file_deletion,
            enclosing_symbol=enclosing_symbol,
        ) for i in range(hunk_count))
    return StateSurfaceFileDecision(
        rel_path=rel_path,
        disposition=disposition,  # type: ignore[arg-type]
        verifier_self_modification=verifier_self_modification,
        matched_ring=ring,  # type: ignore[arg-type]
        matched_tokens=("mutex_lock", ),
        stateful_hunks=hunks,
        old_path=old_path or rel_path,
        is_file_deletion=is_file_deletion,
        diff_tier="tier_d",
    )


def green_rg_verdict(commit_sha: str | None) -> RedGreenVerdict:
    """Constructs a `GREEN_CONFIRMED` `RedGreenVerdict` for `commit_sha`."""
    return RedGreenVerdict(
        phase=RedGreenPhase.GREEN,
        status=RedGreenStatus.GREEN_CONFIRMED,
        passed=True,
        runner_kind=RunnerKind.BAZEL,
        original_argv=("bazel", "test", "//t:x"),
        effective_argv=("bazel", "test", "--nocache_test_results", "//t:x"),
        injected_flags=("--nocache_test_results", ),
        returncode=0,
        failure_kind=FailureKind.PASSED,
        commit_sha=commit_sha,
    )


def red_rg_verdict(commit_sha: str | None) -> RedGreenVerdict:
    """Constructs a `RED_CONFIRMED` `RedGreenVerdict` bound to `commit_sha`."""
    return RedGreenVerdict(
        phase=RedGreenPhase.RED,
        status=RedGreenStatus.RED_CONFIRMED,
        passed=True,
        runner_kind=RunnerKind.BAZEL,
        original_argv=("bazel", "test", "//t:x"),
        effective_argv=("bazel", "test", "--nocache_test_results", "//t:x"),
        injected_flags=("--nocache_test_results", ),
        returncode=1,
        failure_kind=FailureKind.ASSERTION_FAILURE,
        commit_sha=commit_sha,
    )


def git_diff(repo: TempGitRepo, base: str, tip: str) -> str:
    """Returns `git diff --no-color -U0 base..tip` for `repo`."""
    return repo.git.run_git(
        ["diff", "--no-color", "-U0", f"{base}..{tip}"],
        cwd=repo.path,
        check=True,
    ).stdout


def git_root_diff(repo: TempGitRepo, root_sha: str) -> str:
    """Returns `git diff --no-color -U0 <empty_tree>..root_sha` for `repo`."""
    empty = empty_tree_oid("sha1")
    return repo.git.run_git(
        ["diff", "--no-color", "-U0", f"{empty}..{root_sha}"],
        cwd=repo.path,
        check=True,
    ).stdout


def make_fake_process_runner(
    prefix: list[str],
    handler: Callable[[FakeProcessCall], ProcessResult],
) -> FakeProcessRunner:
    """Creates a `FakeProcessRunner` registered for `prefix`."""
    fake = FakeProcessRunner()
    fake.register_prefix(prefix, handler)
    return fake


class CallbackSpecialist:
    """Async `SpecialistRunner` test double recording every request."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.requests: list[SpecialistFileRequest] = []

    async def run(
        self,
        request: SpecialistFileRequest,
    ) -> SpecialistFileProposal | dict[str, Any]:
        self.requests.append(request)
        return await self._handler(request)


class CallbackVerifier:
    """Async `ExemptionVerifier` test double recording every audit request."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.requests: list[Stage2AuditRequest] = []

    async def verify(
        self,
        request: Stage2AuditRequest,
    ) -> Stage2AuditVerdict | dict[str, Any]:
        self.requests.append(request)
        return await self._handler(request)


class ThreadCheckingSmtSolver:
    """`SmtSolverProtocol` verifying offloading via `asyncio.to_thread`."""

    def __init__(self, result: SolverDispatchResult) -> None:
        self._result = result
        self.thread_ids: list[int] = []
        self.artifacts: list[SmtProofArtifact] = []

    def verify_smt(
        self,
        artifact: SmtProofArtifact,
        *,
        timeout_sec: float,
    ) -> SolverDispatchResult:
        del timeout_sec
        self.thread_ids.append(threading.get_ident())
        self.artifacts.append(artifact)
        return self._result


class FakeLeanSolver:
    """`LeanSolverProtocol` double returning a preset result or raising."""

    def __init__(self, outcome: SolverDispatchResult | BaseException) -> None:
        self._outcome = outcome
        self.received_artifacts: list[LeanProofArtifact] = []

    def verify_lean(
        self,
        artifact: LeanProofArtifact,
        *,
        timeout_sec: float,
        scratch_dir: str | None = None,
    ) -> SolverDispatchResult:
        del timeout_sec, scratch_dir
        self.received_artifacts.append(artifact)
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class FakeTlcProtocolSolver:
    """`TlcSolverProtocol` double returning a preset result or raising."""

    def __init__(self, outcome: SolverDispatchResult | BaseException) -> None:
        self._outcome = outcome
        self.received_artifacts: list[TlcProofArtifact] = []

    def verify_tlc(
        self,
        artifact: TlcProofArtifact,
        *,
        timeout_sec: float,
        scratch_dir: str | None = None,
    ) -> SolverDispatchResult:
        del timeout_sec, scratch_dir
        self.received_artifacts.append(artifact)
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class FakeSmtProtocolSolver:
    """`SmtSolverProtocol` double returning a preset result or raising."""

    def __init__(self, outcome: SolverDispatchResult | BaseException) -> None:
        self._outcome = outcome
        self.received_artifacts: list[SmtProofArtifact] = []

    def verify_smt(
        self,
        artifact: SmtProofArtifact,
        *,
        timeout_sec: float,
    ) -> SolverDispatchResult:
        del timeout_sec
        self.received_artifacts.append(artifact)
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


__all__ = [
    "BASIC_CFG",
    "BUGGY_TLA",
    "CLEAN_LEAN_DIFF",
    "CLEAN_LEAN_EQUIV",
    "CallbackSpecialist",
    "CallbackVerifier",
    "FIXED_TLA",
    "FakeLeanSolver",
    "FakeSmtProtocolSolver",
    "FakeTlcProtocolSolver",
    "PINNED_LEAN_DIFF",
    "PINNED_LEAN_EQUIV",
    "RESET_LEAN_DIFF",
    "RESTRICTED_LEAN_EQUIV",
    "SMT_BUGGY",
    "SMT_EQUIV",
    "SMT_FIXED",
    "SMT_RESET_BUGGY",
    "SMT_RESET_FIXED",
    "TLC_BUGGY_FAIL",
    "TLC_FIXED_OK",
    "ThreadCheckingSmtSolver",
    "UNICODE_TAG",
    "git_diff",
    "git_root_diff",
    "green_rg_verdict",
    "make_fake_process_runner",
    "make_stateful_decision",
    "red_rg_verdict",
]
