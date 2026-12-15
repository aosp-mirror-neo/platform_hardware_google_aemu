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
"""Unit tests for upload_gate_{types,results,chain,diff,blobs}."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import unittest

from core.errors import FormalGateError
from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    CommitParentsInfo,
    GitBlobCommitFileProvider,
    MergeCommitInChainError,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import UNSET
from lib.formal.diff_spans import parse_unified_diff_with_lines
from lib.formal.manifest import default_protected_boundary
from lib.formal.normalizer_types import NormalizationFallbackReason
from lib.formal.receipt_b2_validator import is_commit_reachable
from lib.formal.receipt_schema import (
    B2CarryForwardDecision,
    ReceiptValidationIssue,
)
from lib.formal.red_green_types import RedGreenPhase, RedGreenStatus
from lib.formal.upload_gate_blobs import (
    are_commit_blobs_mode_and_token_equivalent,
    compare_commit_blobs_for_fast_skip,
    has_mode_mismatch,
    read_blob_for_normalizer,
    resolve_stateful_deps,
)
from lib.formal.upload_gate_chain import (
    LINEARIZE_HINT,
    UNSHALLOW_HINT,
    assert_linear_chain,
    extract_change_key_from_message,
    get_blob_oid_at,
    get_commit_parents_info,
    is_regular_blob_mode,
    list_commit_diff_entries,
    map_provider_error_to_gate_error,
    object_format_for_provider,
    resolve_commit_oid,
    resolve_expected_parent,
    resolve_single_parent_oid,
)
from lib.formal.upload_gate_diff import (
    RootHygieneProviderAdapter,
    make_hygiene_target,
    quote_git_diff_path,
    synthesize_unified_diff,
    verify_commit_boundary_preconditions,
)
from lib.formal.upload_gate_results import (
    B2FileEvaluation,
    B2InterdiffEvaluation,
    CommitBoundaryCheckResult,
    CommitUploadCheckOutcome,
    StackUploadVerificationResult,
)
from lib.formal.upload_gate_types import (
    AlphaRenameVerdict,
    UploadGatePolicy,
    freeze_line_pairs,
    freeze_line_pairs_map,
)
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_oid,
    make_red_green_verdict,
)
from testlib.git_repo import TempGitRepo


class _MinimalProvider(CommitFileProvider):
    """Minimal provider without optional get_commit_parents / object_exists."""

    def __init__(self, trees: dict[str, dict[str, str]]) -> None:
        self._trees = trees

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        return rel_path in self._trees.get(commit_sha, {})

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        del commit_sha, pattern
        return ()

    def read_blob_text(self, commit_sha: str, rel_path: str,
                       **_kwargs: object) -> str | None:
        return self._trees.get(commit_sha, {}).get(rel_path)

    def read_pre_image(self, commit_sha: str, old_path: str,
                       **_kwargs: object) -> str | None:
        del commit_sha, old_path
        return None

    def read_post_image(self, commit_sha: str, new_path: str,
                        **_kwargs: object) -> str | None:
        return self.read_blob_text(commit_sha, new_path)

    def read_file_pair(self, commit_sha: str, **_kwargs: object) -> object:
        raise CommitFileProviderError(f"pair unavailable for {commit_sha}")

    def diff_trees(self, tree_a: str, tree_b: str,
                   **_kwargs: object) -> tuple[TreeDiffEntry, ...]:
        del tree_a, tree_b
        return ()

    def build_tree_snapshot_view(self, commit_sha: str,
                                 **_kwargs: object) -> TreeSnapshotView:
        if commit_sha not in self._trees:
            raise CommitFileProviderError(f"missing {commit_sha}")
        files = self._trees[commit_sha]
        oids = {p: make_oid(f"{commit_sha}:{p}") for p in files}
        return TreeSnapshotView(frozenset(files), oids, files.get)


class UploadGateTypesAndResultsTest(unittest.TestCase):
    """Tests pure zero-I/O schemas in `upload_gate_types` and `results`."""

    def test_freeze_line_pairs_and_map(self) -> None:
        self.assertEqual(freeze_line_pairs([(1, 2), [3, 4]]), ((1, 2), (3, 4)))
        for bad in ([(1,)], [(0, 1)], [(1, 0)], [(True, 2)]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    freeze_line_pairs(bad)  # type: ignore[arg-type]
        self.assertEqual(dict(freeze_line_pairs_map({})), {})
        frozen = freeze_line_pairs_map({"./src/a.py": [(2, 5)]})
        self.assertEqual(frozen["src/a.py"], ((2, 5),))
        with self.assertRaises(TypeError):
            frozen["src/b.py"] = ()  # type: ignore[index]

    def test_alpha_rename_verdict_and_policy_validation(self) -> None:
        ok = AlphaRenameVerdict(True, "  renamed local  ", ((1, 1),))
        self.assertEqual(ok.reason, "renamed local")
        with self.assertRaises(ValueError):
            AlphaRenameVerdict(False, "   ")
        self.assertTrue(UploadGatePolicy().verify_cached_stateless_against_diff)
        pol = UploadGatePolicy(
            state_gate_mode="ADVISORY",
            boundary=default_protected_boundary(),
            anchor_checker=StateAnchorChecker(),
            verify_cached_stateless_against_diff=False,
        )
        self.assertEqual(pol.state_gate_mode, "ADVISORY")
        self.assertFalse(pol.verify_cached_stateless_against_diff)
        with self.assertRaises(FrozenInstanceError):
            pol.fsync = True  # type: ignore[misc]
        with self.assertRaises(ValueError):
            UploadGatePolicy(anchor_checker="bad")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            UploadGatePolicy(boundary="bad")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            UploadGatePolicy(max_blob_bytes=0)

    def test_b2_evaluation_and_outcome_records(self) -> None:
        fe = B2FileEvaluation(
            file_path="./src/测试_🚀_é.py",
            partition="origin_surface",
            status="normalized_equivalent",
            detail="  comments only  ",
            origin_blob_oid=make_oid("o"),
            candidate_blob_oid=make_oid("c"),
            fallback_reason=NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
            aligned_line_pairs_count=3,
        )
        self.assertEqual(fe.to_dict()["file_path"], "src/测试_🚀_é.py")
        self.assertEqual(fe.to_dict()["fallback_reason"],
                         "token_sequence_changed")
        with self.assertRaises(ValueError):
            B2FileEvaluation("a.py", "bad",
                             "rejected")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            B2FileEvaluation("a.py", "origin_surface",
                             "bad")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            B2FileEvaluation(
                "a.py",
                "origin_surface",
                "rejected",
                fallback_reason="bad",  # type: ignore[arg-type]
            )

        orig, cand = make_oid("orig"), make_oid("cand")
        p0, p1 = make_oid("p0"), make_oid("p1")
        ev = B2InterdiffEvaluation(
            decision=B2CarryForwardDecision(
                allowed=True,
                origin_parent_sha=p0,
                candidate_parent_sha=p1,
                hop_count=2,
            ),
            origin_commit_sha=orig,
            candidate_commit_sha=cand,
            origin_parent_sha=p0,
            candidate_parent_sha=p1,
            origin_aggregate_mode="inconclusive_boundary",
            file_evaluations=(fe,),
            aligned_post_pairs_by_file={"src/a.py": ((1, 2),)},
        )
        self.assertTrue(ev.allowed)
        self.assertTrue(ev.is_rebase)
        self.assertTrue(ev.requires_boundary_precondition)
        with self.assertRaises(ValueError):
            B2InterdiffEvaluation(
                decision="bad",  # type: ignore[arg-type]
                origin_commit_sha=orig,
                candidate_commit_sha=cand,
            )

    def test_boundary_result_blocking_issues_filters_evidence_only(self) -> None:
        c1, c2 = make_oid("c1"), make_oid("c2")
        ev_issue = ReceiptValidationIssue(
            code="MISSING_BOUNDARY_EVIDENCE",
            message="missing evidence",
            remediation="add test",
        )
        reason_issue = ReceiptValidationIssue(
            code="BOUNDARY_REASON_TOO_SHORT",
            message="reason too short",
            remediation="lengthen reason",
        )
        bcr = CommitBoundaryCheckResult(
            commit_sha=c1,
            parent_sha=None,
            passed=False,
            has_test_delta=False,
            test_delta_files=("./tests/b_test.py", "tests/a_test.py"),
            issues=(reason_issue, ev_issue),
        )
        self.assertEqual(bcr.test_delta_files,
                         ("tests/a_test.py", "tests/b_test.py"))
        self.assertEqual(bcr.blocking_issues(True), (reason_issue, ev_issue))
        self.assertEqual(bcr.blocking_issues(False), (reason_issue,))
        with self.assertRaises(ValueError):
            CommitBoundaryCheckResult(
                commit_sha=c1,
                parent_sha=None,
                passed=True,
                has_test_delta=False,
                boundary_evidence_commit_sha=c2,
            )

    def test_outcome_and_stack_result_records(self) -> None:
        c1, c2 = make_oid("c1"), make_oid("c2")
        ok_out = CommitUploadCheckOutcome(
            commit_sha=c1,
            parent_sha=None,
            passed=True,
            status="stateless_fast_skip",
            verified_mode="stateless_fast_skip",
            wrote_through_receipt=True,
            details={"k": [1, 2]},
        )
        self.assertEqual(ok_out.to_dict()["status"], "stateless_fast_skip")
        bad_out = CommitUploadCheckOutcome(
            commit_sha=c2,
            parent_sha=c1,
            passed=False,
            status="blocked",
            error_code="MISSING_FORMAL_PROOF_RECEIPT",
            message="missing receipt",
        )
        with self.assertRaises(ValueError):
            CommitUploadCheckOutcome(
                commit_sha=c1,
                parent_sha=None,
                passed=False,
                status="unknown",  # type: ignore[arg-type]
            )
        stack_ok = StackUploadVerificationResult(
            base_sha="  ",
            tip_sha=c1,
            state_gate_mode="ENFORCE",
            passed=True,
            commit_shas=(c1,),
            commit_outcomes=(ok_out,),
        )
        self.assertIsNone(stack_ok.base_sha)
        stack_ok.raise_for_failures()
        self.assertEqual(stack_ok.wrote_through_commits, (c1,))
        stack_bad = StackUploadVerificationResult(
            base_sha=c1,
            tip_sha=c2,
            state_gate_mode="ENFORCE",
            passed=False,
            commit_shas=(c1, c2),
            commit_outcomes=(ok_out, bad_out),
            error_code="MISSING_FORMAL_PROOF_RECEIPT",
            summary="1/2 failed",
        )
        self.assertEqual(stack_bad.blocked_commits, (c2,))
        self.assertEqual(stack_bad.to_dict()["blocked_commits"], [c2])
        with self.assertRaises(FormalGateError) as ctx:
            stack_bad.raise_for_failures()
        self.assertEqual(ctx.exception.error_code,
                         "MISSING_FORMAL_PROOF_RECEIPT")


class UploadGateChainTest(unittest.TestCase):
    """Tests linear chain, merge, shallow-graft, and OID helpers."""

    def test_change_key_modes_format_and_error_mapping(self) -> None:
        self.assertIsNone(extract_change_key_from_message(None))
        self.assertIsNone(extract_change_key_from_message("no change id"))
        cid1, cid2 = "I" + "a" * 40, "I" + "b" * 40
        msg = f"feat: 测试 🚀\n\nChange-Id: {cid1}\nChange-Id: {cid2}\n"
        self.assertEqual(extract_change_key_from_message(msg), cid2)
        self.assertTrue(is_regular_blob_mode(""))
        self.assertTrue(is_regular_blob_mode("100644"))
        self.assertTrue(is_regular_blob_mode("100755"))
        self.assertFalse(is_regular_blob_mode("120000"))

        p = InMemoryCommitFileProvider(object_format="sha256")
        self.assertEqual(object_format_for_provider(p, "a" * 40), "sha256")
        mp = _MinimalProvider({})
        self.assertEqual(object_format_for_provider(mp, "a" * 64), "sha256")
        self.assertEqual(object_format_for_provider(mp, "a" * 40), "sha1")

        e_sh = map_provider_error_to_gate_error(
            ShallowHistoryBoundaryError("shallow", commit_sha=make_oid("c")))
        self.assertEqual(e_sh.error_code, "SHALLOW_HISTORY_BOUNDARY")
        self.assertIn("git fetch --unshallow", e_sh.remediation)
        e_mg = map_provider_error_to_gate_error(
            MergeCommitInChainError("merge",
                                    commit_sha=make_oid("m"),
                                    parents=(make_oid("p1"), make_oid("p2"))))
        self.assertEqual(e_mg.error_code, "MERGE_COMMIT_IN_CHAIN")
        self.assertEqual(e_mg.remediation, LINEARIZE_HINT)
        e_gen = map_provider_error_to_gate_error(
            CommitFileProviderError("boom", error_code="X_ERR"),
            commit_sha=make_oid("x"),
        )
        self.assertEqual(e_gen.error_code, "X_ERR")
        self.assertEqual(e_gen.remediation, UNSHALLOW_HINT)

    def test_in_memory_linear_chain_and_parent_resolution(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, c1, c2 = make_oid("p0"), make_oid("c1"), make_oid("c2")
        prov.add_commit(p0, {"a.py": "x = 1\n"})
        prov.add_commit(c1, {"a.py": "x = 2\n"}, parents=(p0,))
        prov.add_commit(c2, {"a.py": "x = 3\n"}, parents=(c1,))

        self.assertEqual(assert_linear_chain(prov, p0, c2), (c1, c2))
        self.assertEqual(assert_linear_chain(prov, None, c2), (c2,))
        self.assertEqual(assert_linear_chain(prov, c2, c2), ())
        self.assertIsNone(resolve_single_parent_oid(prov, p0))
        self.assertEqual(resolve_commit_oid(prov, c1.upper()), c1)
        self.assertEqual(get_blob_oid_at(prov, c1, "a.py"),
                         prov.get_blob_oid(c1, "a.py"))
        self.assertEqual(resolve_expected_parent(c1, UNSET, prov), (p0, None))
        self.assertEqual(resolve_expected_parent(c1, p0.upper(), prov),
                         (p0, None))
        self.assertEqual(resolve_expected_parent(c1, UNSET, None),
                         (UNSET, None))

    def test_in_memory_merge_shallow_orphan_and_cycle_rejected(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, c1, side = make_oid("p0"), make_oid("c1"), make_oid("side")
        merge, graft, orphan = (make_oid("merge"), make_oid("graft"),
                                make_oid("orphan"))
        missing_par = make_oid("missing_par")
        cyc_a, cyc_b = make_oid("cyc_a"), make_oid("cyc_b")
        prov.add_commit(p0, {"a.py": "x = 1\n"})
        prov.add_commit(c1, {"a.py": "x = 2\n"}, parents=(p0,))
        prov.add_commit(side, {"b.py": "y = 1\n"}, parents=(p0,))
        prov.add_commit(merge, {"a.py": "x = 2\n"}, parents=(c1, side))
        prov.add_commit(graft, {"a.py": "z = 1\n"},
                        parents=(),
                        shallow_graft=True)
        prov.add_commit(orphan, {"a.py": "w = 1\n"}, parents=(missing_par,))
        prov.add_commit(cyc_a, {"a.py": "1\n"}, parents=(cyc_b,))
        prov.add_commit(cyc_b, {"a.py": "2\n"}, parents=(cyc_a,))

        cases = (
            ("merge", lambda: assert_linear_chain(prov, p0, merge),
             "MERGE_COMMIT_IN_CHAIN"),
            ("shallow_graft", lambda: assert_linear_chain(prov, None, graft),
             "SHALLOW_HISTORY_BOUNDARY"),
            ("orphan", lambda: resolve_single_parent_oid(prov, orphan),
             "SHALLOW_HISTORY_BOUNDARY"),
            ("not_ancestor", lambda: assert_linear_chain(prov, side, c1),
             "BASE_NOT_ANCESTOR"),
            ("missing_base", lambda: assert_linear_chain(prov, missing_par, c1),
             "SHALLOW_HISTORY_BOUNDARY"),
            ("missing_tip",
             lambda: assert_linear_chain(prov, missing_par, missing_par),
             "COMMIT_NOT_FOUND"),
            ("cycle", lambda: assert_linear_chain(prov, p0, cyc_a),
             "INVALID_COMMIT_CHAIN"),
        )
        for label, fn, expected_code in cases:
            with self.subTest(case=label):
                with self.assertRaises(FormalGateError) as err:
                    fn()
                self.assertEqual(err.exception.error_code, expected_code)

        par_val, par_issue = resolve_expected_parent(merge, UNSET, prov)
        self.assertIs(par_val, UNSET)
        self.assertIsNotNone(par_issue)
        self.assertEqual(par_issue.code, "PARENT_RESOLUTION_ERROR")

    def test_minimal_provider_fallbacks(self) -> None:
        c1 = make_oid("m1")
        mp = _MinimalProvider({c1: {"src/a.py": "x = 1\n"}})
        self.assertTrue(is_commit_reachable(mp, c1))
        self.assertFalse(is_commit_reachable(mp, make_oid("absent")))
        self.assertIsNotNone(get_blob_oid_at(mp, c1, "src/a.py"))
        self.assertEqual(resolve_expected_parent(c1, UNSET, mp), (UNSET, None))
        entries = list_commit_diff_entries(mp, c1, None)
        self.assertEqual([e.new_path for e in entries], ["src/a.py"])
        with self.assertRaises(FormalGateError) as ctx:
            get_commit_parents_info(mp, c1)
        self.assertEqual(ctx.exception.error_code,
                         "UNSUPPORTED_COMMIT_PROVIDER")

        class _FailingProvider(_MinimalProvider):

            def resolve_commit_oid(self, ref: str) -> str:
                raise CommitFileProviderError(f"bad ref {ref}")

            def get_commit_parents(self, commit_sha: str) -> CommitParentsInfo:
                raise ShallowHistoryBoundaryError("shallow",
                                                  commit_sha=commit_sha)

            def diff_commit(self, commit_sha: str,
                            **_kwargs: object) -> tuple[TreeDiffEntry, ...]:
                if commit_sha == c1:
                    return (TreeDiffEntry("A", None, "src/a.py", None,
                                          make_oid("b"), "000000", "100644"),)
                raise CommitFileProviderError("diff_commit failed")

        fp = _FailingProvider({})
        with self.assertRaises(FormalGateError):
            resolve_commit_oid(fp, "HEAD")
        with self.assertRaises(FormalGateError) as sh_p:
            get_commit_parents_info(fp, c1)
        self.assertEqual(sh_p.exception.error_code, "SHALLOW_HISTORY_BOUNDARY")
        self.assertEqual(len(list_commit_diff_entries(fp, c1, None)), 1)
        with self.assertRaises(FormalGateError):
            list_commit_diff_entries(fp, make_oid("other"), None)

    def test_real_git_repo_linear_merge_and_shallow_graft(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TempGitRepo(Path(tmp) / "repo") as repo:
                base = repo.head_sha()
                c1 = repo.commit_file("src/a.py", "x = 1\n", "feat: c1")
                c2 = repo.commit_file("src/a.py", "x = 2\n", "feat: c2")
                prov = GitBlobCommitFileProvider(repo.path)
                self.assertEqual(assert_linear_chain(prov, base, c2), (c1, c2))
                self.assertEqual(assert_linear_chain(prov, c2, c2), ())
                self.assertEqual(resolve_commit_oid(prov, "HEAD"), c2)
                self.assertEqual(
                    get_blob_oid_at(prov, c1, "src/a.py"),
                    prov.lookup_single_blob_oid(c1, "src/a.py"),
                )

                # Reversed range must reject with BASE_NOT_ANCESTOR, not ().
                with self.assertRaises(FormalGateError) as rev_err:
                    assert_linear_chain(prov, c2, base)
                self.assertEqual(rev_err.exception.error_code,
                                 "BASE_NOT_ANCESTOR")

                # Diverged branch must reject with BASE_NOT_ANCESTOR.
                repo.create_branch("side", start_point=base, checkout=True)
                side_sha = repo.commit_file("src/side.py", "s = 1\n",
                                            "feat: side")
                prov.clear_caches()
                with self.assertRaises(FormalGateError) as div_err:
                    assert_linear_chain(prov, side_sha, c2)
                self.assertEqual(div_err.exception.error_code,
                                 "BASE_NOT_ANCESTOR")

                # Merge commit with 2 parents rejected.
                repo.git.run_git(["checkout", "-"], cwd=repo.path, check=True)
                repo.git.run_git(
                    ["merge", "--no-ff", "-m", "merge side", "side"],
                    cwd=repo.path,
                    check=True,
                )
                merge_sha = repo.head_sha()
                prov.clear_caches()
                with self.assertRaises(FormalGateError) as mg:
                    assert_linear_chain(prov, base, merge_sha)
                self.assertEqual(mg.exception.error_code,
                                 "MERGE_COMMIT_IN_CHAIN")

                # Shallow-clone graft on c2 via `.git/shallow`.
                (repo.resolve_common_dir() / "shallow").write_text(
                    f"{c2}\n", encoding="utf-8")
                prov.clear_caches()
                with self.assertRaises(FormalGateError) as sh:
                    assert_linear_chain(prov, None, c2)
                self.assertEqual(sh.exception.error_code,
                                 "SHALLOW_HISTORY_BOUNDARY")
                self.assertIn("git fetch --unshallow", sh.exception.remediation)


class UploadGateDiffAndBoundaryTest(unittest.TestCase):
    """Tests `upload_gate_diff` quoting, hygiene adapter, diff & boundary."""

    def _boundary_repo(
            self) -> tuple[InMemoryCommitFileProvider, str, str, str, str]:
        prov = InMemoryCommitFileProvider()
        p0, c_test, c_prod, c_del_test = (
            make_oid("p0"),
            make_oid("c_test"),
            make_oid("c_prod"),
            make_oid("c_del_test"),
        )
        prov.add_commit(
            p0, {
                "src/state.py": "x = 1\n",
                "tests/state_test.py": "def test_ok(): pass\n",
            })
        prov.add_commit(
            c_test,
            {
                "src/state.py": "x = 2\n",
                "tests/state_test.py": "def test_ok(): assert True\n",
            },
            parents=(p0,),
        )
        prov.add_commit(
            c_prod,
            {
                "src/state.py": "x = 3\n",
                "tests/state_test.py": "def test_ok(): pass\n",
            },
            parents=(p0,),
        )
        prov.add_commit(c_del_test, {"src/state.py": "x = 4\n"}, parents=(p0,))
        return prov, p0, c_test, c_prod, c_del_test

    def test_quote_git_diff_path_and_root_hygiene_adapter(self) -> None:
        self.assertEqual(quote_git_diff_path("a/src/测试_🚀_é.py"),
                         "a/src/测试_🚀_é.py")
        self.assertEqual(quote_git_diff_path('a/dir/a"b\t\\c.py'),
                         '"a/dir/a\\"b\\t\\\\c.py"')
        self.assertEqual(quote_git_diff_path("a/dir b/file.py"),
                         '"a/dir b/file.py"')
        self.assertEqual(quote_git_diff_path("a/foo and bar.py"),
                         '"a/foo and bar.py"')
        self.assertIn("\\001", quote_git_diff_path("a/x\x01y.py"))

        prov = InMemoryCommitFileProvider()
        c1 = make_oid("root1")
        prov.add_commit(c1, {"src/a.py": "x = 1\n"})
        p_nonroot, b_nonroot = make_hygiene_target(prov, c1, make_oid("p0"))
        self.assertIs(p_nonroot, prov)
        self.assertEqual(b_nonroot, make_oid("p0"))
        adapter, empty_oid = make_hygiene_target(prov, c1, None)
        self.assertIsInstance(adapter, RootHygieneProviderAdapter)
        self.assertFalse(adapter.file_exists(empty_oid, "src/a.py"))
        self.assertTrue(adapter.file_exists(c1, "src/a.py"))
        self.assertEqual(adapter.glob_nonempty_files(empty_oid, "*.py"), ())
        self.assertEqual(adapter.glob_nonempty_files(c1, "**/*.py"),
                         ("src/a.py",))
        self.assertIsNone(adapter.read_blob_text(empty_oid, "src/a.py"))
        self.assertEqual(adapter.read_blob_text(c1, "src/a.py"), "x = 1\n")
        self.assertEqual(adapter.read_pre_image(c1, "src/a.py"), "")
        self.assertEqual(adapter.read_post_image(c1, "src/a.py"), "x = 1\n")
        self.assertEqual(
            adapter.read_file_pair(c1, old_path="src/a.py",
                                   new_path="src/a.py").post_text, "x = 1\n")
        self.assertEqual(len(adapter.diff_trees(empty_oid, c1)), 1)
        self.assertEqual(adapter.diff_trees(c1, c1), ())
        self.assertEqual(
            adapter.build_tree_snapshot_view(empty_oid).paths, frozenset())
        self.assertIn("src/a.py", adapter.build_tree_snapshot_view(c1).paths)

    def test_synthesize_unified_diff_variants_round_trip(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, c1 = make_oid("p0"), make_oid("c1")
        prov.add_commit(
            p0,
            {
                "src/测试_🚀_é.py": "a = 1\nb = 2\n",
                "src/old.py": "old = 1\n",
                "src/del.py": "gone = 1\n",
                "src/bin.dat": b"\x00\x01\x02",
                "src/mode.sh": "echo hi\n",
            },
        )
        prov.add_commit(
            c1,
            {
                "src/测试_🚀_é.py": "a = 1\nb = 3\n",
                "src/new.py": "old = 1\nextra = 2\n",
                "src/added.py": "fresh = 1\n",
                "src/empty.py": "",
                "src/bin.dat": b"\x00\x02\x03",
                "src/mode.sh": "echo hi\n",
            },
            parents=(p0,),
        )
        entries = (
            TreeDiffEntry("M", "src/测试_🚀_é.py", "src/测试_🚀_é.py", "1" * 40,
                          "2" * 40, "100644", "100644"),
            TreeDiffEntry("R", "src/old.py", "src/new.py", "1" * 40, "2" * 40,
                          "100644", "100644", 90),
            TreeDiffEntry("A", None, "src/added.py", None, "2" * 40, "000000",
                          "100644"),
            TreeDiffEntry("A", None, "src/empty.py", None, "2" * 40, "000000",
                          "100644"),
            TreeDiffEntry("D", "src/del.py", None, "1" * 40, None, "100644",
                          "000000"),
            TreeDiffEntry("M", "src/bin.dat", "src/bin.dat", "1" * 40, "2" * 40,
                          "100644", "100644"),
            TreeDiffEntry("M", "src/mode.sh", "src/mode.sh", "1" * 40, "1" * 40,
                          "100644", "100755"),
            TreeDiffEntry("C", "src/old.py", "src/copy.py", "1" * 40, "2" * 40,
                          "100644", "100644", 100),
        )
        diff_txt = synthesize_unified_diff(prov, p0, c1, entries)
        spans, _ = parse_unified_diff_with_lines(diff_txt, strict=True)
        by_path = {s.canonical_path: s for s in spans}
        self.assertEqual(by_path["src/测试_🚀_é.py"].post_added_lines,
                         frozenset({2}))
        self.assertTrue(by_path["src/new.py"].is_rename)
        self.assertTrue(by_path["src/added.py"].is_addition)
        self.assertFalse(by_path["src/added.py"].is_binary)
        self.assertTrue(by_path["src/empty.py"].is_addition)
        self.assertTrue(by_path["src/del.py"].is_deletion)
        self.assertFalse(by_path["src/del.py"].is_binary)
        self.assertTrue(by_path["src/bin.dat"].is_binary)
        self.assertIn("old mode 100644", diff_txt)
        filtered = synthesize_unified_diff(prov,
                                           p0,
                                           c1,
                                           entries,
                                           only_paths=("src/added.py",))
        self.assertIn("src/added.py", filtered)
        self.assertNotIn("src/del.py", filtered)
        prov.mark_read_error(c1, "src/added.py")
        err_diff = synthesize_unified_diff(prov, p0, c1, (entries[2],))
        self.assertIn("Binary files /dev/null and b/src/added.py differ",
                      err_diff)

    def test_boundary_preconditions_accept_added_test_and_green_verdict(
            self) -> None:
        prov, p0, c_test, c_prod, _ = self._boundary_repo()
        res_ok = verify_commit_boundary_preconditions(
            prov,
            c_test,
            boundary_reason="native syscall boundary covered by regression test",
        )
        self.assertTrue(res_ok.passed)
        self.assertTrue(res_ok.has_test_delta)
        self.assertEqual(res_ok.parent_sha, p0)
        self.assertEqual(res_ok.test_delta_files, ("tests/state_test.py",))

        res_rg = verify_commit_boundary_preconditions(
            prov,
            c_prod,
            parent_sha=p0,
            red_green_verdict=make_red_green_verdict(c_prod),
        )
        self.assertTrue(res_rg.passed)
        self.assertTrue(res_rg.red_green_verdict_bound)
        self.assertEqual(res_rg.boundary_evidence_commit_sha, c_prod)

        # Explicit root commit (parent_sha=None) skips parent resolution.
        res_root = verify_commit_boundary_preconditions(
            prov,
            p0,
            parent_sha=None,
            boundary_reason="root commit includes initial unit tests here",
        )
        self.assertTrue(res_root.passed)
        self.assertIsNone(res_root.parent_sha)

    def test_boundary_preconditions_reject_deleted_test_and_short_reason(
            self) -> None:
        prov, _, c_test, _, c_del_test = self._boundary_repo()
        res_del = verify_commit_boundary_preconditions(
            prov,
            c_del_test,
            boundary_reason="native syscall boundary covered by regression test",
        )
        self.assertFalse(res_del.passed)
        self.assertFalse(res_del.has_test_delta)
        self.assertEqual(res_del.issues[0].code, "MISSING_BOUNDARY_EVIDENCE")

        res_short = verify_commit_boundary_preconditions(prov,
                                                         c_test,
                                                         boundary_reason="")
        self.assertFalse(res_short.passed)
        self.assertEqual(res_short.issues[0].code, "BOUNDARY_REASON_TOO_SHORT")

    def test_boundary_preconditions_reject_invalid_red_green_verdicts(
            self) -> None:
        prov, _, c_test, c_prod, _ = self._boundary_repo()
        cases = (
            ("sha_mismatch", make_red_green_verdict(c_test),
             "BOUNDARY_VERDICT_SHA_MISMATCH"),
            ("not_green",
             make_red_green_verdict(
                 c_prod,
                 phase=RedGreenPhase.RED,
                 status=RedGreenStatus.RED_CONFIRMED,
                 passed=True,
             ), "BOUNDARY_VERDICT_NOT_GREEN"),
            ("wrong_type", "not-a-verdict", "INVALID_RED_GREEN_VERDICT"),
        )
        for label, verdict, expected_code in cases:
            with self.subTest(case=label):
                res = verify_commit_boundary_preconditions(
                    prov,
                    c_prod,
                    red_green_verdict=verdict,  # type: ignore[arg-type]
                )
                self.assertIn(expected_code, [i.code for i in res.issues])

    def test_boundary_preconditions_reject_test_line_deletion_chmod_and_pure_rename(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0 = make_oid("bp0")
        c_del_lines = make_oid("c_del_lines")
        c_chmod = make_oid("c_chmod")
        c_rename = make_oid("c_rename")
        prov.add_commit(
            p0, {
                "src/state.py": "x = 1\n",
                "tests/state_test.py": "def test_a(): assert 1\n",
            })
        prov.add_commit(
            c_del_lines,
            {
                "src/state.py": "x = 2\n",
                "tests/state_test.py": "",
            },
            parents=(p0,),
        )
        prov.add_commit(
            c_chmod,
            {
                "src/state.py": "x = 3\n",
                "tests/state_test.py": "def test_a(): assert 1\n",
            },
            parents=(p0,),
        )
        prov.add_commit(
            c_rename,
            {
                "src/state.py": "x = 4\n",
                "tests/renamed_test.py": "def test_a(): assert 1\n",
            },
            parents=(p0,),
        )

        res_del = verify_commit_boundary_preconditions(prov, c_del_lines)
        self.assertFalse(res_del.passed)
        self.assertFalse(res_del.has_test_delta)

        res_chmod = verify_commit_boundary_preconditions(
            prov,
            c_chmod,
            diff_entries=(TreeDiffEntry("M", "tests/state_test.py",
                                        "tests/state_test.py", make_oid("1"),
                                        make_oid("1"), "100644", "100755"),),
        )
        self.assertFalse(res_chmod.passed)
        self.assertFalse(res_chmod.has_test_delta)

        res_ren = verify_commit_boundary_preconditions(
            prov,
            c_rename,
            diff_entries=(TreeDiffEntry("R", "tests/state_test.py",
                                        "tests/renamed_test.py", make_oid("1"),
                                        make_oid("1"), "100644", "100644",
                                        100),),
        )
        self.assertFalse(res_ren.passed)
        self.assertFalse(res_ren.has_test_delta)

    def test_upload_gate_blobs_shared_normalizer_and_dep_helpers(self) -> None:
        prov = InMemoryCommitFileProvider()
        c1, c2 = make_oid("bl1"), make_oid("bl2")
        prov.add_commit(c1, {"src/a.py": "x = 1\n"})
        prov.add_commit(c2, {"src/a.py": "# doc\nx = 1\n"}, parents=(c1,))
        self.assertIsNone(has_mode_mismatch("100644", "100644"))
        self.assertIsNotNone(has_mode_mismatch("100644", "100755"))
        txt, fb, err = read_blob_for_normalizer(prov,
                                                c1,
                                                "src/a.py",
                                                max_tokenize_bytes=1024)
        self.assertEqual((txt, fb, err), ("x = 1\n", None, ""))
        cmp = compare_commit_blobs_for_fast_skip(
            prov, c1, c2, "src/a.py", max_tokenize_bytes=1024)
        self.assertTrue(cmp.equivalent)
        self.assertTrue(
            are_commit_blobs_mode_and_token_equivalent(
                prov, c1, c2, ("src/a.py",), max_tokenize_bytes=1024))
        self.assertFalse(
            are_commit_blobs_mode_and_token_equivalent(
                prov, c1, c2, (), max_tokenize_bytes=1024))
        self.assertEqual(
            resolve_stateful_deps(prov, c1, (), UploadGatePolicy()),
            frozenset(),
        )


if __name__ == "__main__":
    unittest.main()
