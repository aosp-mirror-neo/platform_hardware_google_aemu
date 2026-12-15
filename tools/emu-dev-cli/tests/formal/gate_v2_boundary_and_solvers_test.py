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
"""Unit tests for Gate v2 boundary preconditions, B1 resolver, and solvers."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest import mock

from core.process import FakeProcessCall, FakeProcessRunner, ProcessResult
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    MergeCommitInChainError,
)
from lib.commit_provider_types import TreeDiffEntry
from lib.formal import (
    gate_v2_artifact_types as art_mod,
    gate_v2_b1_resolver as b1_mod,
    gate_v2_boundary as bnd_mod,
    gate_v2_coordinator_types as types_mod,
    gate_v2_lean_dispatch as lean_mod,
    gate_v2_smt_dispatch as smt_mod,
    gate_v2_solver_dispatch as sol_mod,
    gate_v2_solver_protocols as proto_mod,
)
from lib.formal.anchor_primitives import FormalGateError
from lib.formal.anchors import FileCoverageDisposition, SymbolAnchor
from lib.formal.receipt_b1_b2 import compute_authoring_file_provenance
from lib.formal.receipt_cache_io import (
    resolve_authoring_receipt_path,
    save_authoring_receipt,
)
from lib.formal.receipt_types import AuthoringFileReceipt
from lib.formal.receipt_validator import ReceiptSoundnessValidator
from lib.formal.red_green_pair import RedGreenPairVerdict
from lib.formal.red_green_types import (
    FailureKind,
    FlagViolation,
    RedGreenPhase,
    RedGreenStatus,
    RunnerKind,
)
from lib.formal.red_green_verdict import RedGreenVerdict
from lib.formal.smt_runner import SmtRunner
from lib.formal.state_surface_types import StateSurfaceFileDecision
from lib.formal.tlc_output import TLC_EXIT_OK, TLC_EXIT_SAFETY
from lib.formal.tlc_runner import TlcRunner
from testlib.commit_provider_stub import StubCommitFileProvider
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_diff_span,
    make_oid,
    make_stateful_hunk,
)
from testlib.gate_v2_fakes import (
    BASIC_CFG,
    BUGGY_TLA,
    CLEAN_LEAN_DIFF,
    CLEAN_LEAN_EQUIV,
    FIXED_TLA,
    FakeLeanSolver,
    FakeSmtProtocolSolver,
    FakeTlcProtocolSolver,
    PINNED_LEAN_DIFF,
    PINNED_LEAN_EQUIV,
    RESET_LEAN_DIFF,
    RESTRICTED_LEAN_EQUIV,
    SMT_BUGGY,
    SMT_EQUIV,
    SMT_FIXED,
    SMT_RESET_BUGGY,
    SMT_RESET_FIXED,
    TLC_BUGGY_FAIL,
    TLC_FIXED_OK,
    UNICODE_TAG,
    git_diff,
    green_rg_verdict,
    make_fake_process_runner,
    make_stateful_decision,
    red_rg_verdict,
)
from testlib.git_repo import TempGitRepo

UNICODE_DIR = f"src/{UNICODE_TAG}"


def _make_tlc_artifact(**overrides: object) -> art_mod.TlcProofArtifact:
    base: dict[str, object] = {
        "buggy_tla_source": BUGGY_TLA,
        "buggy_cfg_source": BASIC_CFG,
        "fixed_tla_source": FIXED_TLA,
        "fixed_cfg_source": BASIC_CFG,
        "target": "Safe",
        "module_sources": {
            "Helper": "---- MODULE Helper ----\n===="
        },
    }
    base.update(overrides)
    return art_mod.TlcProofArtifact(**base)  # type: ignore[arg-type]


def _make_tlc_handler(mode: str):

    def _handle(call: FakeProcessCall) -> ProcessResult:
        tla_arg = call.args[-1]
        is_buggy = "Buggy.tla" in tla_arg
        if mode == "timeout":
            return ProcessResult(
                args=call.args,
                returncode=124,
                stdout="",
                stderr="timeout",
                timed_out=True,
            )
        if mode == "fixed_ce":
            return ProcessResult(
                args=call.args,
                returncode=TLC_EXIT_SAFETY,
                stdout=TLC_BUGGY_FAIL,
                stderr="",
            )
        if mode == "rejected":
            return ProcessResult(
                args=call.args,
                returncode=2,
                stdout="SANY parse error",
                stderr="",
            )
        if is_buggy:
            return ProcessResult(
                args=call.args,
                returncode=TLC_EXIT_SAFETY,
                stdout=TLC_BUGGY_FAIL,
                stderr="",
            )
        return ProcessResult(
            args=call.args,
            returncode=TLC_EXIT_OK,
            stdout=TLC_FIXED_OK,
            stderr="",
        )

    return _handle


def _make_smt_runner(outputs: list[tuple[int, str, bool]]) -> SmtRunner:
    idx = {"n": 0}

    def _handle(call: FakeProcessCall) -> ProcessResult:
        if idx["n"] < len(outputs):
            rc, out, to = outputs[idx["n"]]
            idx["n"] += 1
        else:
            rc, out, to = (0, "sat\n", False)
        return ProcessResult(
            args=call.args,
            returncode=rc,
            stdout=out,
            stderr="",
            timed_out=to,
        )

    return SmtRunner(
        z3_bin="/usr/bin/z3",
        process_runner=make_fake_process_runner(["/usr/bin/z3"], _handle),
    )


class CommitBoundaryPreconditionsTest(unittest.TestCase):
    """Covers `gate_v2_boundary.verify_commit_boundary_preconditions`."""

    def test_real_git_repo_single_commit_isolation_and_non_ascii_paths(
            self) -> None:
        with TempGitRepo() as repo:
            root_sha = repo.head_sha()
            c1 = repo.commit_file(
                f"tests/state_{UNICODE_TAG}_test.py",
                "def test_ok():\n    assert True\n",
                "test: add regression test in C1",
            )
            c2 = repo.commit_file(
                f"{UNICODE_DIR}/worker.py",
                "import threading\nlock = threading.Lock()\n",
                "feat: add worker in C2 without test",
            )
            stacked_diff = git_diff(repo, root_sha, c2)
            provider = GitBlobCommitFileProvider(repo.path)

            ev_c1 = bnd_mod.verify_commit_boundary_preconditions(
                provider, c1, parent_sha=root_sha)
            self.assertTrue(ev_c1.satisfies_boundary)
            self.assertTrue(ev_c1.has_test_delta)
            self.assertEqual(len(ev_c1.changed_test_files), 1)

            # C2 MUST NOT inherit C1's test edit even when stacked_diff has it.
            ev_c2 = bnd_mod.verify_commit_boundary_preconditions(
                provider, c2, diff_text=stacked_diff)
            self.assertFalse(ev_c2.satisfies_boundary)
            self.assertFalse(ev_c2.has_test_delta)
            self.assertEqual(ev_c2.parent_sha, c1)
            self.assertIn("No single-commit test edit", ev_c2.missing_reason)

            # Exact 40-char C2 GREEN RedGreenVerdict satisfies boundary.
            ev_c2_rg = bnd_mod.verify_commit_boundary_preconditions(
                provider,
                c2,
                diff_text=stacked_diff,
                red_green_verdict=green_rg_verdict(c2),
            )
            self.assertTrue(ev_c2_rg.satisfies_boundary)
            self.assertTrue(ev_c2_rg.red_green_verdict_bound)
            self.assertEqual(ev_c2_rg.red_green_status, "green_confirmed")

    def test_root_commit_with_and_without_test_delta(self) -> None:
        with TempGitRepo() as repo:
            root_sha = repo.head_sha()
            ev_root = bnd_mod.verify_commit_boundary_preconditions(
                GitBlobCommitFileProvider(repo.path), root_sha)
            self.assertTrue(ev_root.is_root_commit)
            self.assertIsNone(ev_root.parent_sha)
            self.assertFalse(ev_root.has_test_delta)

        with TempGitRepo() as test_root_repo:
            test_root_repo.git.run_git(
                ["checkout", "--orphan", "orphan_test_root"],
                cwd=test_root_repo.path,
                check=True,
            )
            test_root_repo.git.run_git(
                ["rm", "-rf", "."],
                cwd=test_root_repo.path,
                check=True,
            )
            orphan_root = test_root_repo.commit_file(
                "tests/root_unit_test.py",
                "def test_root():\n    assert True\n",
                "init: root commit with test",
            )
            ev_orphan = bnd_mod.verify_commit_boundary_preconditions(
                GitBlobCommitFileProvider(test_root_repo.path), orphan_root)
            self.assertTrue(ev_orphan.is_root_commit)
            self.assertTrue(ev_orphan.has_test_delta)
            self.assertEqual(ev_orphan.changed_test_files,
                             ("tests/root_unit_test.py", ))

    def test_mode_only_test_file_change_does_not_credit_has_test_delta(
            self) -> None:
        with TempGitRepo() as repo:
            c1 = repo.commit_file(
                "tests/sample_test.py",
                "def test_one():\n    assert True\n",
                "add test",
            )
            os.chmod(repo.path / "tests/sample_test.py", 0o755)
            repo.git.run_git(["add", "tests/sample_test.py"],
                             cwd=repo.path,
                             check=True)
            repo.git.run_git(["commit", "-m", "chmod +x test only"],
                             cwd=repo.path,
                             check=True)
            c2 = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            ev = bnd_mod.verify_commit_boundary_preconditions(provider,
                                                              c2,
                                                              parent_sha=c1)
            self.assertFalse(ev.has_test_delta)
            self.assertEqual(ev.changed_test_files, ())
            self.assertIn("tests/sample_test.py",
                          ev.single_commit_changed_files)

        # Synthetic identical-blob mode-only TreeDiffEntry also excluded.
        class _ModeOnlyProvider(InMemoryCommitFileProvider):

            def diff_trees(self, tree_a: str, tree_b: str,
                           **_k: object) -> tuple[TreeDiffEntry, ...]:
                del tree_a, tree_b
                blob = make_oid("same_blob")
                return (TreeDiffEntry("M", "tests/m_test.py",
                                      "tests/m_test.py", blob, blob, "100644",
                                      "100755"), )

        prov = _ModeOnlyProvider()
        p1 = prov.add_commit(make_oid("mp1"), {"tests/m_test.py": "x\n"})
        c_m = prov.add_commit(make_oid("mc1"), {"tests/m_test.py": "x\n"},
                              parents=(p1, ))
        ev_syn = bnd_mod.verify_commit_boundary_preconditions(prov, c_m)
        self.assertFalse(ev_syn.has_test_delta)
        self.assertEqual(ev_syn.changed_test_files, ())

    def test_stacked_diff_never_recredits_mode_only_test_change(self) -> None:
        with TempGitRepo() as repo:
            base = repo.head_sha()
            repo.commit_file(
                "tests/sample_test.py",
                "def test_one():\n    assert True\n",
                "add test",
            )
            os.chmod(repo.path / "tests/sample_test.py", 0o755)
            repo.git.run_git(["add", "tests/sample_test.py"],
                             cwd=repo.path,
                             check=True)
            repo.git.run_git(["commit", "-m", "chmod +x test only"],
                             cwd=repo.path,
                             check=True)
            c2 = repo.head_sha()
            # The stacked diff still carries C1's added test lines.
            stacked_diff = git_diff(repo, base, c2)
            self.assertIn("+def test_one():", stacked_diff)
            ev = bnd_mod.verify_commit_boundary_preconditions(
                GitBlobCommitFileProvider(repo.path),
                c2,
                diff_text=stacked_diff)
            self.assertFalse(ev.has_test_delta)
            self.assertFalse(ev.satisfies_boundary)
            self.assertEqual(ev.changed_test_files, ())
            self.assertEqual(ev.single_commit_changed_files,
                             ("tests/sample_test.py", ))

        class _ModeOnlyProvider(InMemoryCommitFileProvider):

            def diff_trees(self, tree_a: str, tree_b: str,
                           **_k: object) -> tuple[TreeDiffEntry, ...]:
                del tree_a, tree_b
                blob = make_oid("same_blob")
                return (
                    TreeDiffEntry("M", "tests/m_test.py", "tests/m_test.py",
                                  blob, blob, "100644", "100755"),
                    TreeDiffEntry("M", "tests/real_test.py",
                                  "tests/real_test.py", make_oid("old_blob"),
                                  make_oid("new_blob"), "100644", "100644"),
                )

        prov = _ModeOnlyProvider()
        files = {"tests/m_test.py": "x\n", "tests/real_test.py": "y\n"}
        p1 = prov.add_commit(make_oid("sp1"), files)
        c_m = prov.add_commit(make_oid("sc1"), files, parents=(p1, ))
        ev_syn = bnd_mod.verify_commit_boundary_preconditions(
            prov,
            c_m,
            diffs_by_file={
                "tests/m_test.py":
                make_diff_span("tests/m_test.py", post_added_lines=(1, )),
                "tests/real_test.py":
                make_diff_span("tests/real_test.py", post_added_lines=(1, )),
            },
        )
        # Only the test whose blob really changed in this commit is credited.
        self.assertEqual(ev_syn.changed_test_files, ("tests/real_test.py", ))
        self.assertEqual(ev_syn.single_commit_changed_files,
                         ("tests/m_test.py", "tests/real_test.py"))

    def test_merge_shallow_orphan_and_parent_mismatch_fail_closed(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = prov.add_commit(make_oid("p1"), {"a.py": "x = 1\n"})
        p2 = prov.add_commit(make_oid("p2"), {"b.py": "y = 2\n"})
        merge_sha = prov.add_commit(
            make_oid("merge"),
            {
                "a.py": "x = 1\n",
                "b.py": "y = 2\n"
            },
            parents=(p1, p2),
        )
        shallow_sha = prov.add_commit(make_oid("shallow"), {"a.py": "x = 1\n"},
                                      shallow_graft=True)
        orphan_sha = prov.add_commit(make_oid("orphan"), {"a.py": "x = 1\n"},
                                     parents=(make_oid("missing_p"), ))
        normal_sha = prov.add_commit(
            make_oid("normal"),
            {
                "a.py": "x = 2\n",
                "tests/a_test.py": "assert True\n"
            },
            parents=(p1, ),
        )

        for sha, kw, expected_code in (
            (merge_sha, {}, "MERGE_COMMIT_IN_CHAIN"),
            (shallow_sha, {}, "SHALLOW_HISTORY_BOUNDARY"),
            (orphan_sha, {}, "SHALLOW_HISTORY_BOUNDARY"),
            (normal_sha, {
                "parent_sha": p2
            }, "PARENT_SHA_MISMATCH"),
            (make_oid("unknown"), {}, "COMMIT_PARENTS_UNAVAILABLE"),
        ):
            with self.subTest(expected_code=expected_code):
                with self.assertRaises(FormalGateError) as ctx:
                    bnd_mod.verify_commit_boundary_preconditions(
                        prov, sha, **kw)  # type: ignore[arg-type]
                self.assertEqual(ctx.exception.error_code, expected_code)

        # InMemory root snapshot fallback works when empty_tree_oid is absent.
        ev_root = bnd_mod.verify_commit_boundary_preconditions(prov, p1)
        self.assertTrue(ev_root.is_root_commit)
        self.assertIn("a.py", ev_root.single_commit_changed_files)

        root_test_sha = prov.add_commit(
            make_oid("root_with_test"),
            {"tests/root_test.py": "assert True\n"},
        )
        self.assertTrue(
            bnd_mod.verify_commit_boundary_preconditions(
                prov, root_test_sha).has_test_delta)

    def test_provider_errors_and_stub_provider_fallback(self) -> None:
        normal_sha = make_oid("norm_stub")
        p1 = make_oid("stub_p1")
        p2 = make_oid("stub_p2")

        class _BadParentsProvider(StubCommitFileProvider):

            def get_commit_parents(self, commit_sha: str) -> object:
                del commit_sha
                return "not_CommitParentsInfo"

        with self.assertRaises(FormalGateError) as ctx_inv:
            bnd_mod.verify_commit_boundary_preconditions(
                _BadParentsProvider(), normal_sha)
        self.assertEqual(ctx_inv.exception.error_code,
                         "COMMIT_PARENTS_INVALID")

        class _DirectMergeProvider(StubCommitFileProvider):

            def get_commit_parents(self, commit_sha: str) -> object:
                raise MergeCommitInChainError("direct merge",
                                              commit_sha=commit_sha,
                                              parents=(p1, p2))

        with self.assertRaises(FormalGateError) as ctx_dm:
            bnd_mod.verify_commit_boundary_preconditions(
                _DirectMergeProvider(), normal_sha)
        self.assertEqual(ctx_dm.exception.error_code, "MERGE_COMMIT_IN_CHAIN")

        class _DiffFailProvider(InMemoryCommitFileProvider):

            def diff_trees(self, tree_a: str, tree_b: str,
                           **_k: object) -> tuple[object, ...]:
                del tree_a, tree_b
                raise CommitFileProviderError("boom", error_code="DIFF_BOOM")

        dfp = _DiffFailProvider()
        dp1 = dfp.add_commit(make_oid("dp1"), {"a.py": "1"})
        dp2 = dfp.add_commit(make_oid("dp2"), {"a.py": "2"}, parents=(dp1, ))
        with self.assertRaises(FormalGateError) as ctx_df:
            bnd_mod.verify_commit_boundary_preconditions(dfp, dp2)
        self.assertEqual(ctx_df.exception.error_code,
                         "SINGLE_COMMIT_DIFF_FAILED")

        zero_span = make_diff_span("tests/zero_test.py",
                                   post_added_lines=(),
                                   pre_removed_lines=())
        real_span = make_diff_span("tests/real_test.py",
                                   post_added_lines=(1, ))
        empty_path_span = types.SimpleNamespace(
            old_path="",
            new_path="",
            pre_removed_lines=(),
            post_added_lines=(1, ),
            is_deletion=False,
            is_addition=False,
            is_rename=False,
            is_copy=False,
            is_binary=False,
        )
        stub = StubCommitFileProvider()
        ev_stub = bnd_mod.verify_commit_boundary_preconditions(
            stub,
            normal_sha,
            diffs_by_file={
                "empty": empty_path_span,  # type: ignore[dict-item]
                "tests/zero_test.py": zero_span,
                "tests/real_test.py": real_span,
            },
        )
        self.assertEqual(ev_stub.changed_test_files, ("tests/real_test.py", ))
        ev_parent = bnd_mod.verify_commit_boundary_preconditions(stub,
                                                                 normal_sha,
                                                                 parent_sha=p1)
        self.assertEqual(ev_parent.parent_sha, p1)

    def test_provider_failures_raise_actionable_formal_gate_errors(
            self) -> None:
        normal_sha = make_oid("norm_actionable")

        class _BadParentsProvider(StubCommitFileProvider):

            def get_commit_parents(self, commit_sha: str) -> object:
                del commit_sha
                return ["not", "CommitParentsInfo"]

        with self.assertRaises(FormalGateError) as ctx_inv:
            bnd_mod.verify_commit_boundary_preconditions(
                _BadParentsProvider(), normal_sha)
        self.assertEqual(ctx_inv.exception.error_code,
                         "COMMIT_PARENTS_INVALID")
        self.assertIn("returned list", ctx_inv.exception.message)
        self.assertIn(normal_sha[:12], ctx_inv.exception.message)
        self.assertIn("CommitParentsInfo", ctx_inv.exception.remediation)

        class _RootSnapshotFailProvider(InMemoryCommitFileProvider):

            def build_tree_snapshot_view(self, commit_sha: str,
                                         **_k: object) -> object:
                del commit_sha
                raise CommitFileProviderError("snapshot boom",
                                              error_code="SNAP_BOOM")

        rfp = _RootSnapshotFailProvider()
        root_sha = rfp.add_commit(make_oid("root_snap_fail"),
                                  {"a.py": "x = 1\n"})
        with self.assertRaises(FormalGateError) as ctx_root:
            bnd_mod.verify_commit_boundary_preconditions(rfp, root_sha)
        self.assertEqual(ctx_root.exception.error_code,
                         "SINGLE_COMMIT_DIFF_FAILED")
        self.assertIn(root_sha[:12], ctx_root.exception.message)
        self.assertIn("snapshot boom", ctx_root.exception.message)
        self.assertIn("root commit tree", ctx_root.exception.remediation)
        self.assertIsInstance(ctx_root.exception.__cause__,
                              CommitFileProviderError)

    def test_rename_add_and_delete_entries_record_every_changed_path(
            self) -> None:

        class _MixedDiffProvider(InMemoryCommitFileProvider):

            def diff_trees(self, tree_a: str, tree_b: str,
                           **_k: object) -> tuple[TreeDiffEntry, ...]:
                del tree_a, tree_b
                moved = make_oid("moved_blob")
                return (
                    TreeDiffEntry("R", "tests/old_test.py",
                                  "tests/new_test.py", moved, moved, "100644",
                                  "100644"),
                    TreeDiffEntry("A", None, "src/added.py", None,
                                  make_oid("added_blob"), "", "100644"),
                    TreeDiffEntry("D", "docs/gone.md", None,
                                  make_oid("gone_blob"), None, "100644", ""),
                )

        prov = _MixedDiffProvider()
        p1 = prov.add_commit(make_oid("mix_p"), {"a.py": "1\n"})
        c1 = prov.add_commit(make_oid("mix_c"), {"a.py": "2\n"},
                             parents=(p1, ))
        ev = bnd_mod.verify_commit_boundary_preconditions(prov, c1)
        self.assertEqual(
            ev.single_commit_changed_files,
            ("docs/gone.md", "src/added.py", "tests/new_test.py",
             "tests/old_test.py"),
        )
        self.assertEqual(ev.changed_test_files,
                         ("tests/new_test.py", "tests/old_test.py"))

    def test_red_green_verdict_accepts_exact_sha_green_and_pair(self) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = prov.add_commit(make_oid("rg_ok_p"), {"src/a.py": "x = 1\n"})
        c1 = prov.add_commit(make_oid("rg_ok_c"), {"src/a.py": "x = 2\n"},
                             parents=(p1, ))
        pair_ok = RedGreenPairVerdict.from_verdicts(red_rg_verdict(p1),
                                                    green_rg_verdict(c1))
        ev_pair = bnd_mod.verify_commit_boundary_preconditions(
            prov, c1, red_green_verdict=pair_ok.to_dict())
        self.assertTrue(ev_pair.red_green_verdict_bound)
        ev_dict = bnd_mod.verify_commit_boundary_preconditions(
            prov, c1, red_green_verdict=green_rg_verdict(c1).to_dict())
        self.assertTrue(ev_dict.red_green_verdict_bound)

    def test_red_green_verdict_rejects_invalid_candidates_without_mutation(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p1 = prov.add_commit(make_oid("rg_p"), {"src/a.py": "x = 1\n"})
        c1 = prov.add_commit(make_oid("rg_c"), {"src/a.py": "x = 2\n"},
                             parents=(p1, ))
        other_sha = make_oid("rg_other")

        timeout_v = RedGreenVerdict(
            phase=RedGreenPhase.GREEN,
            status=RedGreenStatus.TIMEOUT,
            passed=False,
            runner_kind=RunnerKind.BAZEL,
            original_argv=("bazel", "test", "//t:x"),
            effective_argv=("bazel", "test", "//t:x"),
            timed_out=True,
            failure_kind=FailureKind.TIMEOUT,
            commit_sha=c1,
        )
        flake_green = RedGreenVerdict(
            phase=RedGreenPhase.GREEN,
            status=RedGreenStatus.FLAKE_FLAG_REJECTED,
            passed=False,
            runner_kind=RunnerKind.BAZEL,
            original_argv=("bazel", "test", "--flaky_test_attempts=3",
                           "//t:x"),
            effective_argv=("bazel", "test", "//t:x"),
            rejected_flags=frozenset({"--flaky_test_attempts=3"}),
            violations=(FlagViolation(
                flag="--flaky_test_attempts=3",
                token_index=2,
                reason="flake masking",
                remediation="remove flag",
            ), ),
            commit_sha=c1,
        )
        flake_red = RedGreenVerdict(
            phase=RedGreenPhase.RED,
            status=RedGreenStatus.FLAKE_FLAG_REJECTED,
            passed=False,
            runner_kind=RunnerKind.BAZEL,
            original_argv=("bazel", "test", "--flaky_test_attempts=2",
                           "//t:x"),
            effective_argv=("bazel", "test", "//t:x"),
            rejected_flags=frozenset({"--flaky_test_attempts=2"}),
            violations=(FlagViolation(
                flag="--flaky_test_attempts=2",
                token_index=2,
                reason="flake masking",
                remediation="remove flag",
            ), ),
            commit_sha=p1,
        )
        fail_v = RedGreenVerdict(
            phase=RedGreenPhase.GREEN,
            status=RedGreenStatus.UNEXPECTED_FAIL,
            passed=False,
            runner_kind=RunnerKind.BAZEL,
            original_argv=("bazel", "test", "//t:x"),
            effective_argv=("bazel", "test", "//t:x"),
            returncode=1,
            failure_kind=FailureKind.ASSERTION_FAILURE,
            commit_sha=c1,
        )
        tampered_dict = RedGreenPairVerdict.from_verdicts(
            red_rg_verdict(p1), green_rg_verdict(c1)).to_dict()
        tampered_dict["green"]["timed_out"] = True

        bad_candidates = (
            red_rg_verdict(c1),
            green_rg_verdict(None),
            green_rg_verdict(other_sha),
            timeout_v,
            flake_green,
            fail_v,
            RedGreenPairVerdict.from_verdicts(red_rg_verdict(c1), fail_v),
            RedGreenPairVerdict.from_verdicts(flake_red, green_rg_verdict(c1)),
            RedGreenPairVerdict.from_verdicts(red_rg_verdict(p1), timeout_v),
            RedGreenPairVerdict.from_verdicts(red_rg_verdict(None),
                                              green_rg_verdict(None)),
            RedGreenPairVerdict.from_verdicts(red_rg_verdict(other_sha),
                                              green_rg_verdict(other_sha)),
            tampered_dict,
            {
                "phase": "bogus"
            },
            42,
        )
        ev_bad = bnd_mod.verify_commit_boundary_preconditions(
            prov, c1, red_green_verdicts=bad_candidates)
        self.assertFalse(ev_bad.red_green_verdict_bound)
        self.assertEqual(len(ev_bad.red_green_reject_reasons),
                         len(bad_candidates))


class B1ResolverTest(unittest.TestCase):
    """Covers `gate_v2_b1_resolver.py` including ordering, flags, and safety."""

    def setUp(self) -> None:
        super().setUp()
        self.prov = InMemoryCommitFileProvider()
        self.p_sha = self.prov.add_commit(
            make_oid("b1_p"),
            {"src/state.py": "def step(x):\n    return x\n"},
        )
        self.c_sha = self.prov.add_commit(
            make_oid("b1_c"),
            {"src/state.py": "def step(x):\n    return x + 1\n"},
            parents=(self.p_sha, ),
        )
        self.span = make_diff_span("src/state.py", post_added_lines=(2, ))
        self.dec = make_stateful_decision("src/state.py",
                                          post_added_lines=(2, ),
                                          enclosing_symbol="step")
        self.anchor = SymbolAnchor(
            file_path="src/state.py",
            symbol_name="step",
            start_line=1,
            end_line=2,
            image_role="post",
        )

    def test_empty_engines_and_missing_cache_return_miss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(
                b1_mod.resolve_b1_authoring_receipt(
                    root,
                    self.prov,
                    self.c_sha,
                    self.dec,
                    options=proto_mod.B1ProbeOptions(engines=()),
                ).hit)
            self.assertFalse(
                b1_mod.resolve_b1_authoring_receipt(root,
                                                    self.prov,
                                                    self.c_sha,
                                                    self.dec,
                                                    diff_span=self.span).hit)

    def test_clean_unrestricted_b1_hit_and_batch_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth_prov = compute_authoring_file_provenance(self.prov,
                                                          self.c_sha,
                                                          "src/state.py",
                                                          engine="smt")
            disp = FileCoverageDisposition(
                file_path="src/state.py",
                disposition_kind="anchored_proof",
                proof_mode="state_transition_proof",
                stateful_hunks=self.dec.stateful_hunks,
                anchors=(self.anchor, ),
            )
            save_authoring_receipt(
                root,
                AuthoringFileReceipt(provenance=auth_prov, disposition=disp),
            )
            hit = b1_mod.resolve_b1_authoring_receipt(root,
                                                      self.prov,
                                                      self.c_sha,
                                                      self.dec,
                                                      diff_span=self.span)
            self.assertTrue(hit.hit)
            self.assertFalse(hit.requires_stage2_scope_audit)

            skip_dec = StateSurfaceFileDecision(
                rel_path="docs/a.md",
                disposition="stateless_fast_skip",
                fast_skip_reason="non_code",
                diff_tier="tier_a",
            )
            batch = b1_mod.resolve_b1_batch(
                root,
                self.prov,
                self.c_sha,
                (self.dec, skip_dec),
                diffs_by_file={"src/state.py": self.span},
            )
            self.assertEqual(set(batch.keys()), {"src/state.py"})
            self.assertTrue(batch["src/state.py"].hit)

    def test_unrestricted_later_engine_preferred_over_scoped_earlier_engine(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Earlier engine ('tlc') has a scoped constant-reset receipt;
            # later engine ('smt') has a clean unrestricted receipt.
            tlc_scoped_prov = compute_authoring_file_provenance(
                self.prov,
                self.c_sha,
                "src/state.py",
                engine="tlc",
                is_constant_state_reset=True,
            )
            save_authoring_receipt(
                root,
                AuthoringFileReceipt(
                    provenance=tlc_scoped_prov,
                    disposition=FileCoverageDisposition(
                        file_path="src/state.py",
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        stateful_hunks=self.dec.stateful_hunks,
                        anchors=(self.anchor, ),
                        is_constant_state_reset=True,
                    ),
                ),
            )
            smt_clean_prov = compute_authoring_file_provenance(self.prov,
                                                               self.c_sha,
                                                               "src/state.py",
                                                               engine="smt")
            save_authoring_receipt(
                root,
                AuthoringFileReceipt(
                    provenance=smt_clean_prov,
                    disposition=FileCoverageDisposition(
                        file_path="src/state.py",
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        stateful_hunks=self.dec.stateful_hunks,
                        anchors=(self.anchor, ),
                    ),
                ),
            )
            hit = b1_mod.resolve_b1_authoring_receipt(
                root,
                self.prov,
                self.c_sha,
                self.dec,
                diff_span=self.span,
                options=proto_mod.B1ProbeOptions(engines=("tlc", "smt")),
            )
            self.assertTrue(hit.hit)
            self.assertIsNotNone(hit.provenance)
            assert hit.provenance is not None
            self.assertEqual(hit.provenance.engine, "smt")
            self.assertFalse(hit.requires_stage2_scope_audit)

    def test_scoped_b1_hit_requires_stage2_audit_unless_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scoped_prov = compute_authoring_file_provenance(
                self.prov,
                self.c_sha,
                "src/state.py",
                engine="smt",
                is_constant_state_reset=True,
            )
            scoped_disp = FileCoverageDisposition(
                file_path="src/state.py",
                disposition_kind="anchored_proof",
                proof_mode="state_transition_proof",
                stateful_hunks=self.dec.stateful_hunks,
                anchors=(self.anchor, ),
                is_constant_state_reset=True,
            )
            save_authoring_receipt(
                root,
                AuthoringFileReceipt(
                    provenance=scoped_prov,
                    disposition=scoped_disp,
                    stage2_scope_audit_verified=True,
                    stage2_scope_audit_reason="pure reset routine",
                ),
            )
            hit_default = b1_mod.resolve_b1_authoring_receipt(
                root, self.prov, self.c_sha, self.dec, diff_span=self.span)
            self.assertTrue(hit_default.hit)
            self.assertTrue(hit_default.requires_stage2_scope_audit)

            hit_trusted = b1_mod.resolve_b1_authoring_receipt(
                root,
                self.prov,
                self.c_sha,
                self.dec,
                diff_span=self.span,
                options=proto_mod.B1ProbeOptions(
                    trust_cached_scope_audit=True),
            )
            self.assertTrue(hit_trusted.hit)
            self.assertFalse(hit_trusted.requires_stage2_scope_audit)

    def test_hit_after_rejected_candidates_and_invalid_engines_fail_fast(
            self) -> None:
        # An unknown engine fails at construction instead of aborting a probe
        # midway and hiding receipts cached under later valid engines.
        with self.assertRaises(ValueError):
            proto_mod.B1ProbeOptions(engines=("tlc", "bogus", "smt"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tlc_prov = compute_authoring_file_provenance(self.prov,
                                                         self.c_sha,
                                                         "src/state.py",
                                                         engine="tlc")
            tlc_path = resolve_authoring_receipt_path(root, tlc_prov)
            tlc_path.parent.mkdir(parents=True, exist_ok=True)
            tlc_path.write_text("{corrupt", encoding="utf-8")
            smt_prov = compute_authoring_file_provenance(self.prov,
                                                         self.c_sha,
                                                         "src/state.py",
                                                         engine="smt")
            save_authoring_receipt(
                root,
                AuthoringFileReceipt(
                    provenance=smt_prov,
                    disposition=FileCoverageDisposition(
                        file_path="src/state.py",
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        stateful_hunks=self.dec.stateful_hunks,
                        anchors=(self.anchor, ),
                    ),
                ),
            )
            hit = b1_mod.resolve_b1_authoring_receipt(
                root,
                self.prov,
                self.c_sha,
                self.dec,
                diff_span=self.span,
                options=proto_mod.B1ProbeOptions(engines=("tlc", "smt")),
            )
            self.assertTrue(hit.hit)
            assert hit.provenance is not None
            self.assertEqual(hit.provenance.engine, "smt")
            # The corrupt earlier candidate is reported, not silently dropped.
            self.assertEqual(len(hit.reject_reasons), 1)
            self.assertTrue(
                hit.reject_reasons[0].startswith("tlc(False,False): "))

    def test_rejects_corrupt_non_anchored_bad_anchor_and_symlinks(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deg_prov = compute_authoring_file_provenance(self.prov,
                                                         self.c_sha,
                                                         "src/state.py",
                                                         engine="tlc")
            save_authoring_receipt(
                root,
                AuthoringFileReceipt(
                    provenance=deg_prov,
                    disposition=FileCoverageDisposition(
                        file_path="src/state.py",
                        disposition_kind="degraded_boundary",
                        proof_mode="inconclusive_boundary",
                        stateful_hunks=self.dec.stateful_hunks,
                        boundary_reason="exceeded bound on solver",
                    ),
                ),
            )
            smt_prov = compute_authoring_file_provenance(self.prov,
                                                         self.c_sha,
                                                         "src/state.py",
                                                         engine="smt")
            smt_path = resolve_authoring_receipt_path(root, smt_prov)
            smt_path.parent.mkdir(parents=True, exist_ok=True)
            smt_path.write_text("{corrupt", encoding="utf-8")

            lean_prov = compute_authoring_file_provenance(self.prov,
                                                          self.c_sha,
                                                          "src/state.py",
                                                          engine="lean")
            save_authoring_receipt(
                root,
                AuthoringFileReceipt(
                    provenance=lean_prov,
                    disposition=FileCoverageDisposition(
                        file_path="src/state.py",
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        stateful_hunks=self.dec.stateful_hunks,
                        anchors=(SymbolAnchor(
                            file_path="src/state.py",
                            symbol_name="missing_sym",
                            start_line=1,
                            end_line=2,
                            image_role="post",
                        ), ),
                    ),
                ),
            )
            miss = b1_mod.resolve_b1_authoring_receipt(root,
                                                       self.prov,
                                                       self.c_sha,
                                                       self.dec,
                                                       diff_span=self.span)
            self.assertFalse(miss.hit)
            self.assertGreaterEqual(len(miss.reject_reasons), 3)

            sym_root = root / "sym_cache"
            os.symlink(str(root), str(sym_root))
            with self.assertRaises(FormalGateError) as ctx_sym:
                b1_mod.resolve_b1_authoring_receipt(sym_root,
                                                    self.prov,
                                                    self.c_sha,
                                                    self.dec,
                                                    diff_span=self.span)
            self.assertEqual(ctx_sym.exception.error_code,
                             "RECEIPT_SYMLINK_REJECTED")
            miss_sym = b1_mod.resolve_b1_authoring_receipt(
                sym_root,
                self.prov,
                self.c_sha,
                self.dec,
                diff_span=self.span,
                options=proto_mod.B1ProbeOptions(
                    propagate_symlink_errors=False),
            )
            self.assertFalse(miss_sym.hit)

            miss_prov = b1_mod.resolve_b1_authoring_receipt(
                root, self.prov, make_oid("missing_c"), self.dec)
            self.assertFalse(miss_prov.hit)
            self.assertTrue(miss_prov.reject_reasons)

    def test_forwards_validator_hop_and_sibling_limits_consistently(
            self) -> None:
        recorded_calls: list[tuple[int, int]] = []

        class _SpyProvider(InMemoryCommitFileProvider):

            def dependency_tree_digest(
                self,
                commit_sha: str,
                seed_paths: object,
                *,
                max_hops: int = 2,
                max_package_siblings: int = 16,
                max_blob_bytes: int = 16 * 1024 * 1024,
            ) -> str:
                del commit_sha, seed_paths, max_blob_bytes
                recorded_calls.append((max_hops, max_package_siblings))
                return "0" * 64

        spy = _SpyProvider()
        p = spy.add_commit(make_oid("sp_p"), {"src/state.py": "x = 1\n"})
        c = spy.add_commit(make_oid("sp_c"), {"src/state.py": "x = 2\n"},
                           parents=(p, ))
        val = ReceiptSoundnessValidator(max_hops=4, max_package_siblings=9)
        with tempfile.TemporaryDirectory() as tmp:
            b1_mod.resolve_b1_authoring_receipt(
                Path(tmp),
                spy,
                c,
                self.dec,
                options=proto_mod.B1ProbeOptions(validator=val),
            )
        self.assertEqual(recorded_calls, [(4, 9)])


class LeanDispatchTest(unittest.TestCase):
    """Covers `gate_v2_lean_dispatch.dispatch_lean_proof`."""

    def test_rejects_sorry_and_scalar_pinning_ignoring_skip_flag(self) -> None:
        solver = FakeLeanSolver(
            art_mod.SolverDispatchResult(engine="lean",
                                         status="verified",
                                         passed=True))
        sorry_art = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source="abbrev P (x : Nat) : Prop := True\n"
            "def old_step (x : Nat) : Nat := x\n"
            "def new_step (x : Nat) : Nat := x + 0\n"
            "theorem t : True := by sorry\n",
            theorem_name="t",
            skip_syntax_precheck=True,
        )
        res_sorry = lean_mod.dispatch_lean_proof(solver, sorry_art)
        self.assertEqual(res_sorry.status, "rejected")
        self.assertFalse(res_sorry.passed)
        self.assertEqual(len(solver.received_artifacts), 0)

        pinned_eq = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source=PINNED_LEAN_EQUIV,
            theorem_name="step_equiv",
            skip_syntax_precheck=True,
        )
        res_pin_eq = lean_mod.dispatch_lean_proof(solver, pinned_eq)
        self.assertEqual(res_pin_eq.status, "rejected")
        self.assertEqual(len(solver.received_artifacts), 0)

        pinned_diff = art_mod.LeanProofArtifact(
            mode="state_transition_proof",
            source=PINNED_LEAN_DIFF,
            theorem_name="diff_ok",
            skip_syntax_precheck=True,
        )
        res_pin_diff = lean_mod.dispatch_lean_proof(solver, pinned_diff)
        self.assertEqual(res_pin_diff.status, "rejected")
        self.assertEqual(len(solver.received_artifacts), 0)

    def test_propagates_syntax_oracle_scope_flags_and_preserves_metadata(
            self) -> None:
        ok_out = art_mod.SolverDispatchResult(
            engine="lean",
            status="verified",
            passed=True,
            duration_sec=0.25,
            reason="ok",
            metadata={"lean_version": "4.12"},
        )
        # Clean equivalence passes unmodified.
        clean_eq = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source=CLEAN_LEAN_EQUIV,
            theorem_name="step_equiv",
        )
        res_clean = lean_mod.dispatch_lean_proof(FakeLeanSolver(ok_out),
                                                 clean_eq)
        self.assertTrue(res_clean.passed)
        self.assertFalse(res_clean.has_domain_restriction)
        self.assertFalse(res_clean.is_constant_state_reset)

        # Restricted equivalence propagates has_domain_restriction & metadata.
        rest_eq = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source=RESTRICTED_LEAN_EQUIV,
            theorem_name="step_equiv",
        )
        solver_rest = FakeLeanSolver(ok_out)
        res_rest = lean_mod.dispatch_lean_proof(solver_rest,
                                                rest_eq,
                                                scratch_dir="/tmp")
        self.assertTrue(res_rest.passed)
        self.assertTrue(res_rest.has_domain_restriction)
        self.assertTrue(res_rest.requires_stage2_scope_audit)
        self.assertEqual(res_rest.metadata["lean_version"], "4.12")
        self.assertTrue(
            solver_rest.received_artifacts[0].has_domain_restriction)

        # Constant-state-reset differential spec propagates reset flag.
        reset_diff = art_mod.LeanProofArtifact(
            mode="state_transition_proof",
            source=RESET_LEAN_DIFF,
            theorem_name="reset_ok",
        )
        res_reset = lean_mod.dispatch_lean_proof(FakeLeanSolver(ok_out),
                                                 reset_diff)
        self.assertTrue(res_reset.passed)
        self.assertTrue(res_reset.is_constant_state_reset)
        self.assertTrue(res_reset.requires_stage2_scope_audit)
        self.assertEqual(res_reset.duration_sec, 0.25)

        # Clean differential spec verifies without scope flags.
        clean_diff = art_mod.LeanProofArtifact(
            mode="state_transition_proof",
            source=CLEAN_LEAN_DIFF,
            theorem_name="diff_ok",
        )
        res_diff = lean_mod.dispatch_lean_proof(FakeLeanSolver(ok_out),
                                                clean_diff)
        self.assertTrue(res_diff.passed)
        self.assertFalse(res_diff.is_constant_state_reset)

    def test_unconfigured_solver_and_error_translation(self) -> None:
        good_art = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source=RESTRICTED_LEAN_EQUIV,
            theorem_name="step_equiv",
        )
        res_none = lean_mod.dispatch_lean_proof(None, good_art)
        self.assertEqual(res_none.status, "inconclusive_boundary")
        self.assertTrue(res_none.has_domain_restriction)

        res_to = lean_mod.dispatch_lean_proof(
            FakeLeanSolver(
                FormalGateError("Lean timed out", details={"timed_out":
                                                           True})),
            good_art,
        )
        self.assertEqual(res_to.status, "inconclusive_boundary")
        self.assertTrue(res_to.timed_out)

        res_ce = lean_mod.dispatch_lean_proof(
            FakeLeanSolver(
                FormalGateError("counterexample x=0",
                                details={"status": "failed_counterexample"})),
            good_art,
        )
        self.assertEqual(res_ce.status, "failed_counterexample")

        res_rej = lean_mod.dispatch_lean_proof(
            FakeLeanSolver(FormalGateError("type mismatch")),
            good_art,
        )
        self.assertEqual(res_rej.status, "rejected")

        with self.assertRaises(FormalGateError):
            lean_mod.dispatch_lean_proof(
                FakeLeanSolver(
                    FormalGateError("symlink",
                                    error_code="SCRATCH_SYMLINK_REJECTED")),
                good_art,
            )


class TlcDispatchTest(unittest.TestCase):
    """Covers `gate_v2_solver_dispatch.dispatch_tlc_proof`."""

    def test_unconfigured_runner_returns_inconclusive_boundary(self) -> None:
        res = sol_mod.dispatch_tlc_proof(None, _make_tlc_artifact())
        self.assertEqual(res.status, "inconclusive_boundary")
        self.assertFalse(res.passed)

    def test_rejects_soundness_overrides_unless_explicitly_allowed(
            self) -> None:
        ok_solver = FakeTlcProtocolSolver(
            art_mod.SolverDispatchResult(engine="tlc",
                                         status="verified",
                                         passed=True))
        for override in (
            {
                "enforce_env_parity": False
            },
            {
                "allow_init_diff": True
            },
            {
                "allow_deadlock": True
            },
            {
                "allowed_differing_ops": ("Step", )
            },
        ):
            with self.subTest(override=override):
                art = _make_tlc_artifact(**override)
                blocked = sol_mod.dispatch_tlc_proof(ok_solver, art)
                self.assertEqual(blocked.status, "rejected")
                self.assertFalse(blocked.passed)
                self.assertIn("soundness guard", blocked.reason)

                allowed = sol_mod.dispatch_tlc_proof(
                    ok_solver, art, allow_soundness_overrides=True)
                self.assertTrue(allowed.passed)

    def test_concrete_runner_verified_ce_timeout_syntax_and_symlink(
            self) -> None:
        art = _make_tlc_artifact()
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp) / "scratch"
            for mode, expect_status, expect_passed, expect_to in (
                ("ok", "verified", True, False),
                ("fixed_ce", "failed_counterexample", False, False),
                ("timeout", "inconclusive_boundary", False, True),
                ("rejected", "rejected", False, False),
            ):
                with self.subTest(mode=mode):
                    runner = TlcRunner(
                        java_bin="/usr/bin/java",
                        tla2tools_jar="/tmp/tla2tools.jar",
                        runner=make_fake_process_runner(
                            ["/usr/bin/java"], _make_tlc_handler(mode)),
                    )
                    res = sol_mod.dispatch_tlc_proof(runner,
                                                     art,
                                                     scratch_dir=scratch)
                    self.assertEqual(res.status, expect_status)
                    self.assertEqual(res.passed, expect_passed)
                    self.assertEqual(res.timed_out, expect_to)

            sym_scratch = Path(tmp) / "sym_scratch"
            os.symlink(str(scratch), str(sym_scratch))
            tlc_ok = TlcRunner(
                java_bin="/usr/bin/java",
                tla2tools_jar="/tmp/tla2tools.jar",
                runner=make_fake_process_runner(["/usr/bin/java"],
                                                _make_tlc_handler("ok")),
            )
            with self.assertRaises(FormalGateError) as ctx_sym:
                sol_mod.dispatch_tlc_proof(tlc_ok,
                                           art,
                                           scratch_dir=sym_scratch)
            self.assertEqual(ctx_sym.exception.error_code,
                             "SCRATCH_SYMLINK_REJECTED")

    def test_staging_failure_is_rejected_without_raising(self) -> None:
        # A valid identifier too long for any filesystem cannot be staged; the
        # failure must surface as a verdict instead of crashing the caller.
        art = _make_tlc_artifact(buggy_module_name="B" * 5000)
        runner = TlcRunner(
            java_bin="/usr/bin/java",
            tla2tools_jar="/tmp/tla2tools.jar",
            runner=make_fake_process_runner(["/usr/bin/java"],
                                            _make_tlc_handler("ok")),
        )
        with tempfile.TemporaryDirectory() as tmp:
            res = sol_mod.dispatch_tlc_proof(runner,
                                             art,
                                             scratch_dir=Path(tmp))
        self.assertEqual(res.engine, "tlc")
        self.assertEqual(res.status, "rejected")
        self.assertFalse(res.passed)
        self.assertIn("Failed staging solver artifact", res.reason)
        # The verdict never echoes the oversized untrusted module name.
        self.assertNotIn("BBBB", res.reason)

    def test_stages_every_module_with_lf_newlines(self) -> None:
        staged: dict[str, bytes] = {}

        class _CapturingTlcRunner(TlcRunner):

            def run_differential(self, **kwargs: object) -> object:
                stage_dir = Path(str(kwargs["buggy_tla"])).parent
                for path in stage_dir.iterdir():
                    staged[path.name] = path.read_bytes()
                return types.SimpleNamespace(passed=False, target="Safe")

        # Linux never translates '\n', so also spy on the write to pin the
        # explicit `newline` that keeps Windows from emitting '\r\n'.
        real_write_text = Path.write_text
        newline_by_name: dict[str, object] = {}

        def _spy_write_text(path: Path, data: str, *args: object,
                            **kwargs: object) -> int:
            newline_by_name[path.name] = kwargs.get("newline")
            return real_write_text(path, data, *args, **kwargs)

        runner = _CapturingTlcRunner(
            java_bin="/usr/bin/java",
            tla2tools_jar="/tmp/tla2tools.jar",
            runner=FakeProcessRunner(),
        )
        with mock.patch.object(Path, "write_text", _spy_write_text):
            sol_mod.dispatch_tlc_proof(runner, _make_tlc_artifact())

        expected_names = {
            "Buggy.tla", "Buggy.cfg", "Fixed.tla", "Fixed.cfg", "Helper.tla"
        }
        self.assertEqual(set(staged), expected_names)
        self.assertEqual(staged["Buggy.tla"], BUGGY_TLA.encode("utf-8"))
        self.assertEqual(staged["Fixed.cfg"], BASIC_CFG.encode("utf-8"))
        self.assertEqual(newline_by_name,
                         {name: "\n"
                          for name in expected_names})

    def test_fixed_sany_syntax_error_with_null_violated_kind_is_rejected(
            self) -> None:
        art = _make_tlc_artifact()
        # Structured `violated_kind=None` MUST NOT trigger substring CE fallback
        # even when the raw error text contains 'Fixed' and 'assertion'.
        sany_err = FormalGateError(
            "Fixed model SANY parse error near assertion keyword",
            details={
                "returncode": 2,
                "violated_kind": None
            },
        )
        res_sany = sol_mod.dispatch_tlc_proof(FakeTlcProtocolSolver(sany_err),
                                              art)
        self.assertEqual(res_sany.status, "rejected")

        # Structured `returncode` without `violated_kind` also stays rejected.
        rc_only = FormalGateError(
            "Fixed model failed with violated syntax token",
            details={"returncode": 2},
        )
        self.assertEqual(
            sol_mod.dispatch_tlc_proof(FakeTlcProtocolSolver(rc_only),
                                       art).status,
            "rejected",
        )

        # Structured `violated_kind='invariant'` classifies as counterexample.
        inv_err = FormalGateError(
            "Fixed failed",
            details={
                "returncode": 12,
                "violated_kind": "invariant"
            },
        )
        self.assertEqual(
            sol_mod.dispatch_tlc_proof(FakeTlcProtocolSolver(inv_err),
                                       art).status,
            "failed_counterexample",
        )

        # Unstructured fallback message still detects real Fixed CE.
        raw_ce = FormalGateError("Fixed model invariant violated")
        self.assertEqual(
            sol_mod.dispatch_tlc_proof(FakeTlcProtocolSolver(raw_ce),
                                       art).status,
            "failed_counterexample",
        )

    def test_protocol_errors_and_non_raising_failed_runner(self) -> None:
        art = _make_tlc_artifact()
        self.assertTrue(
            sol_mod.dispatch_tlc_proof(
                FakeTlcProtocolSolver(
                    FormalGateError("TLC timed out",
                                    details={"timed_out": True})),
                art,
            ).timed_out)
        self.assertEqual(
            sol_mod.dispatch_tlc_proof(
                FakeTlcProtocolSolver(
                    FormalGateError(
                        "ce", details={"status": "failed_counterexample"})),
                art,
            ).status,
            "failed_counterexample",
        )
        with self.assertRaises(FormalGateError):
            sol_mod.dispatch_tlc_proof(
                FakeTlcProtocolSolver(
                    FormalGateError("sym",
                                    error_code="SCRATCH_SYMLINK_REJECTED")),
                art,
            )

        class _FailNoRaiseTlcRunner(TlcRunner):

            def run_differential(self, **kwargs: object) -> object:
                del kwargs
                return types.SimpleNamespace(passed=False, target="Safe")

        res = sol_mod.dispatch_tlc_proof(
            _FailNoRaiseTlcRunner(
                java_bin="/usr/bin/java",
                tla2tools_jar="/tmp/tla2tools.jar",
                runner=FakeProcessRunner(),
            ),
            art,
            scratch_dir=None,
        )
        self.assertEqual(res.status, "failed_counterexample")


class SmtDispatchTest(unittest.TestCase):
    """Covers `gate_v2_smt_dispatch.dispatch_smt_proof`."""

    def setUp(self) -> None:
        super().setUp()
        self.smt_art = art_mod.SmtProofArtifact(
            mode="state_transition_proof",
            buggy_source=SMT_BUGGY,
            fixed_source=SMT_FIXED,
            post_state_var="s_next",
        )
        self.smt_reset_art = art_mod.SmtProofArtifact(
            mode="state_transition_proof",
            buggy_source=SMT_RESET_BUGGY,
            fixed_source=SMT_RESET_FIXED,
            step_fn="reset",
            post_state_var="st_next",
            allow_constant_state_reset=True,
        )
        self.smt_equiv_art = art_mod.SmtProofArtifact(
            mode="equivalence_proof",
            equiv_source=SMT_EQUIV,
        )

    def test_unconfigured_runner_returns_inconclusive_boundary(self) -> None:
        res = smt_mod.dispatch_smt_proof(None, self.smt_art)
        self.assertEqual(res.status, "inconclusive_boundary")
        self.assertFalse(res.passed)

    def test_concrete_runner_differential_reset_and_equivalence(self) -> None:
        r_ok = smt_mod.dispatch_smt_proof(
            _make_smt_runner([(0, "sat\nsat\n", False),
                              (0, "sat\nunsat\n", False)]),
            self.smt_art,
        )
        self.assertTrue(r_ok.passed)
        self.assertTrue(r_ok.has_domain_restriction)

        r_rst = smt_mod.dispatch_smt_proof(
            _make_smt_runner([(0, "sat\nsat\n", False),
                              (0, "sat\nunsat\n", False)]),
            self.smt_reset_art,
        )
        self.assertTrue(r_rst.passed)
        self.assertTrue(r_rst.is_constant_state_reset)
        self.assertTrue(r_rst.requires_stage2_scope_audit)

        r_eq = smt_mod.dispatch_smt_proof(
            _make_smt_runner([(0, "sat\nunsat\n", False)]),
            self.smt_equiv_art,
        )
        self.assertTrue(r_eq.passed)
        self.assertTrue(r_eq.has_domain_restriction)

    def test_concrete_runner_ce_timeout_rejection_and_protocol_errors(
            self) -> None:
        self.assertEqual(
            smt_mod.dispatch_smt_proof(
                _make_smt_runner([(0, "sat\nsat\n", False),
                                  (0, "sat\nsat\n", False)]),
                self.smt_art,
            ).status,
            "failed_counterexample",
        )
        r_to = smt_mod.dispatch_smt_proof(_make_smt_runner([(124, "", True)]),
                                          self.smt_art)
        self.assertEqual(r_to.status, "inconclusive_boundary")
        self.assertTrue(r_to.timed_out)

        self.assertEqual(
            smt_mod.dispatch_smt_proof(_make_smt_runner([(2, "", False)]),
                                       self.smt_art).status,
            "rejected",
        )
        self.assertEqual(
            smt_mod.dispatch_smt_proof(
                _make_smt_runner([(0, "unsat\nunsat\n", False)]),
                self.smt_art,
            ).status,
            "rejected",
        )

        for exc, expect_status in (
            (FormalGateError("SMT rejected"), "rejected"),
            (FormalGateError("ce", details={"status": "failed_counterexample"
                                            }), "failed_counterexample"),
            (FormalGateError("unk",
                             details={"status": "inconclusive_boundary"}),
             "inconclusive_boundary"),
        ):
            with self.subTest(expect_status=expect_status):
                self.assertEqual(
                    smt_mod.dispatch_smt_proof(FakeSmtProtocolSolver(exc),
                                               self.smt_art).status,
                    expect_status,
                )
        with self.assertRaises(FormalGateError):
            smt_mod.dispatch_smt_proof(
                FakeSmtProtocolSolver(
                    FormalGateError("sym",
                                    error_code="SCRATCH_SYMLINK_REJECTED")),
                self.smt_art,
            )


class UnifiedProofArtifactDispatchTest(unittest.TestCase):
    """Covers `gate_v2_solver_dispatch.dispatch_proof_artifact` routing."""

    def test_rejects_pre_verified_by_default_and_accepts_when_allowed(
            self) -> None:
        pre_res = art_mod.SolverDispatchResult(engine="smt",
                                               status="verified",
                                               passed=True)
        proposal = types_mod.SpecialistFileProposal(
            file_path="src/a.py",
            kind="anchored_proof",
            proof_mode="state_transition_proof",
            pre_verified_solver_result=pre_res,
        )
        rejected = sol_mod.dispatch_proof_artifact(proposal)
        self.assertEqual(rejected.status, "rejected")
        self.assertFalse(rejected.passed)
        self.assertIn("allow_pre_verified=False", rejected.reason)

        accepted = sol_mod.dispatch_proof_artifact(proposal,
                                                   allow_pre_verified=True)
        self.assertIs(accepted, pre_res)

    def test_routes_tlc_smt_lean_and_rejects_empty_artifact(self) -> None:
        tlc_prop = types_mod.SpecialistFileProposal(
            file_path="src/a.py",
            kind="anchored_proof",
            proof_mode="state_transition_proof",
            tlc_artifact=_make_tlc_artifact(),
        )
        self.assertEqual(
            sol_mod.dispatch_proof_artifact(tlc_prop).status,
            "inconclusive_boundary",
        )
        smt_prop = types_mod.SpecialistFileProposal(
            file_path="src/a.py",
            kind="anchored_proof",
            proof_mode="equivalence_proof",
            smt_artifact=art_mod.SmtProofArtifact(mode="equivalence_proof",
                                                  equiv_source=SMT_EQUIV),
        )
        self.assertEqual(
            sol_mod.dispatch_proof_artifact(smt_prop).status,
            "inconclusive_boundary",
        )
        lean_prop = types_mod.SpecialistFileProposal(
            file_path="src/a.py",
            kind="anchored_proof",
            proof_mode="equivalence_proof",
            lean_artifact=art_mod.LeanProofArtifact(
                mode="equivalence_proof",
                source=CLEAN_LEAN_EQUIV,
                theorem_name="step_equiv",
            ),
        )
        self.assertEqual(
            sol_mod.dispatch_proof_artifact(lean_prop).status,
            "inconclusive_boundary",
        )
        empty_prop = types_mod.SpecialistFileProposal(
            file_path="src/a.py",
            kind="anchored_proof",
            proof_mode="state_transition_proof",
        )
        self.assertEqual(
            sol_mod.dispatch_proof_artifact(empty_prop).status, "rejected")

    def test_rejects_artifact_contradicting_proof_mode_or_engine(self) -> None:

        def _verified(engine: str) -> art_mod.SolverDispatchResult:
            return art_mod.SolverDispatchResult(
                engine=engine,  # type: ignore[arg-type]
                status="verified",
                passed=True)

        tlc_solver = FakeTlcProtocolSolver(_verified("tlc"))
        smt_solver = FakeSmtProtocolSolver(_verified("smt"))
        lean_solver = FakeLeanSolver(_verified("lean"))
        lean_equiv = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source=CLEAN_LEAN_EQUIV,
            theorem_name="step_equiv",
        )
        smt_transition = art_mod.SmtProofArtifact(
            mode="state_transition_proof",
            buggy_source=SMT_BUGGY,
            fixed_source=SMT_FIXED,
            post_state_var="s_next",
        )
        contradictions = (
            ("state_transition_proof", "none", {
                "lean_artifact": lean_equiv
            }, "lean_artifact proves 'equivalence_proof'"),
            ("equivalence_proof", "none", {
                "smt_artifact": smt_transition
            }, "smt_artifact proves 'state_transition_proof'"),
            ("equivalence_proof", "none", {
                "tlc_artifact": _make_tlc_artifact()
            }, "tlc_artifact proves 'state_transition_proof'"),
            ("state_transition_proof", "none", {
                "tlc_artifact": _make_tlc_artifact(),
                "smt_artifact": smt_transition
            }, "attaches 2 proof artifacts"),
            ("state_transition_proof", "lean", {
                "smt_artifact": smt_transition
            }, "engine 'lean' does not match the attached smt_artifact"),
        )
        for proof_mode, engine, artifacts, fragment in contradictions:
            with self.subTest(fragment=fragment):
                proposal = types_mod.SpecialistFileProposal(
                    file_path="src/a.py",
                    kind="anchored_proof",
                    proof_mode=proof_mode,  # type: ignore[arg-type]
                    engine=engine,  # type: ignore[arg-type]
                    **artifacts,  # type: ignore[arg-type]
                )
                res = sol_mod.dispatch_proof_artifact(proposal,
                                                      tlc_runner=tlc_solver,
                                                      smt_runner=smt_solver,
                                                      lean_solver=lean_solver)
                self.assertEqual(res.status, "rejected")
                self.assertFalse(res.passed)
                self.assertIn(fragment, res.reason)
        # A contradictory proposal never reaches any solver backend.
        self.assertEqual(tlc_solver.received_artifacts, [])
        self.assertEqual(smt_solver.received_artifacts, [])
        self.assertEqual(lean_solver.received_artifacts, [])

        consistent = types_mod.SpecialistFileProposal(
            file_path="src/a.py",
            kind="anchored_proof",
            proof_mode="equivalence_proof",
            engine="lean",
            lean_artifact=lean_equiv,
        )
        self.assertTrue(
            sol_mod.dispatch_proof_artifact(consistent,
                                            lean_solver=lean_solver).passed)
        self.assertEqual(lean_solver.received_artifacts, [lean_equiv])


if __name__ == "__main__":
    unittest.main()
