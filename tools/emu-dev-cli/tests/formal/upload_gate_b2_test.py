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
"""Unit tests for two-tier `B2InterdiffGate`, partitions, and rebase checks."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from core.errors import FormalGateError
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
    TreeDiffEntry,
)
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal.anchors import ReceiptCoverageMap
from lib.formal.normalizer_types import NormalizationFallbackReason
from lib.formal.receipt_b1_b2 import build_carried_forward_receipt
from lib.formal.upload_gate_b2 import B2InterdiffGate
from lib.formal.upload_gate_b2_partitions import (
    evaluate_unchecked_candidate_partition,)
from lib.formal.upload_gate_b2_rebase import (
    B2EvalState,
    check_commit_reachability,
    check_origin_eligibility,
    check_upstream_rebase_equivalence,
)
from lib.formal.upload_gate_blobs import (
    has_mode_mismatch,
    read_blob_for_normalizer,
)
from lib.formal.upload_gate_types import AlphaRenameVerdict, UploadGatePolicy
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_file_disposition,
    make_formal_proof_receipt,
    make_oid,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.git_repo import TempGitRepo

_PY_STATE_BASE = ("import threading\n"
                  "\n"
                  "class Machine:\n"
                  "    def __init__(self):\n"
                  "        self._lock = threading.Lock()\n"
                  "        self.state = 'idle'\n"
                  "\n"
                  "    def transition(self, nxt):\n"
                  "        with self._lock:\n"
                  "            self.state = nxt\n"
                  "            return self.state\n")

_PY_STATE_PS1 = ("import threading\n"
                 "\n"
                 "class Machine:\n"
                 "    def __init__(self):\n"
                 "        self._lock = threading.Lock()\n"
                 "        self.state = 'idle'\n"
                 "\n"
                 "    def transition(self, nxt):\n"
                 "        with self._lock:\n"
                 "            if self.state != 'closed':\n"
                 "                self.state = nxt\n"
                 "            return self.state\n")


def _ps1_receipt(
    commit_sha: str,
    parent_sha: str,
    file_path: str = "src/state.py",
    *,
    patch_id: str = "",
) -> object:
    disp = make_file_disposition(
        file_path,
        stateful_hunks=(make_stateful_hunk(file_path,
                                           post_added_lines=(10, 11)),),
        anchors=(make_symbol_anchor(file_path, "transition", 8, 12),),
    )
    return make_formal_proof_receipt(
        commit_sha,
        parent_sha=parent_sha,
        coverage_map=ReceiptCoverageMap(dispositions={file_path: disp}),
        patch_id=patch_id,
    )


class UploadGateB2HelpersTest(unittest.TestCase):
    """Tests `upload_gate_b2_rebase` helper functions and error paths."""

    def test_read_blob_for_normalizer_and_mode_mismatch(self) -> None:
        prov = InMemoryCommitFileProvider()
        c1 = make_oid("c1")
        prov.add_commit(
            c1,
            {
                "ok.py": "x = 1\n",
                "big.py": "a" * 200,
                "utf8_big.py": "测" * 20,
                "nul.py": b"x = 1\x00\n",
            },
        )
        prov.mark_read_error(c1, "err.py")
        txt, fb, err = read_blob_for_normalizer(prov,
                                                c1,
                                                "ok.py",
                                                max_tokenize_bytes=100)
        self.assertEqual((txt, fb, err), ("x = 1\n", None, ""))
        _, fb_big, _ = read_blob_for_normalizer(prov,
                                                c1,
                                                "big.py",
                                                max_tokenize_bytes=100)
        self.assertEqual(fb_big, NormalizationFallbackReason.INPUT_TOO_LARGE)
        _, fb_u, _ = read_blob_for_normalizer(prov,
                                              c1,
                                              "utf8_big.py",
                                              max_tokenize_bytes=30)
        self.assertEqual(fb_u, NormalizationFallbackReason.INPUT_TOO_LARGE)
        _, fb_nul, _ = read_blob_for_normalizer(prov,
                                                c1,
                                                "nul.py",
                                                max_tokenize_bytes=100)
        self.assertEqual(fb_nul,
                         NormalizationFallbackReason.ENCODING_OR_NUL_ERROR)
        _, fb_miss, _ = read_blob_for_normalizer(prov,
                                                 c1,
                                                 "missing.py",
                                                 max_tokenize_bytes=100)
        self.assertEqual(fb_miss, NormalizationFallbackReason.INVALID_INPUT)
        _, fb_err, _ = read_blob_for_normalizer(prov,
                                                c1,
                                                "err.py",
                                                max_tokenize_bytes=100)
        self.assertEqual(fb_err, NormalizationFallbackReason.INVALID_INPUT)

        self.assertIsNone(has_mode_mismatch("100644", "100644"))
        self.assertIsNotNone(has_mode_mismatch("100644", "100755"))
        self.assertIsNotNone(has_mode_mismatch("100644", "120000"))

    def test_origin_eligibility_and_reachability_checks(self) -> None:
        c1, p0, c2 = make_oid("c1"), make_oid("p0"), make_oid("c2")
        self.assertEqual(
            check_origin_eligibility(
                make_formal_proof_receipt(
                    c1,
                    parent_sha=p0,
                    verified_mode="advisory_unverified",
                ))[0],
            "B2_ORIGIN_ADVISORY_UNVERIFIED",
        )
        self.assertEqual(
            check_origin_eligibility(
                make_formal_proof_receipt(
                    c1,
                    parent_sha=p0,
                    would_block_under_enforce=True,
                ))[0],
            "B2_ORIGIN_WOULD_BLOCK",
        )
        self.assertEqual(
            check_origin_eligibility(
                make_formal_proof_receipt(
                    c1,
                    parent_sha=p0,
                    blocking_finding_count=1,
                ))[0],
            "B2_ORIGIN_BLOCKING_FINDINGS",
        )
        reset_disp = make_file_disposition("src/state.py",
                                           is_constant_state_reset=True)
        self.assertEqual(
            check_origin_eligibility(
                make_formal_proof_receipt(
                    c1,
                    parent_sha=p0,
                    coverage_map=ReceiptCoverageMap(
                        dispositions={"src/state.py": reset_disp}),
                ))[0],
            "B2_ORIGIN_UNAUDITED_SCOPE",
        )
        prov = InMemoryCommitFileProvider()
        prov.add_commit(p0, {"a.py": "1\n"})
        prov.add_commit(c1, {"a.py": "2\n"}, parents=(p0,))
        prov.add_commit(c2, {"a.py": "2\n"}, parents=(p0,))
        self.assertIsNone(
            check_commit_reachability(prov, c1, p0, c2, p0,
                                      default_hint="hint"))
        prov.mark_missing(c1)
        self.assertEqual(
            check_commit_reachability(prov, c1, p0, c2, p0,
                                      default_hint="hint")[0],
            "B2_ORIGIN_COMMIT_UNREACHABLE",
        )

    def test_upstream_rebase_equivalence_matrix(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, p_benign, p_exec, p_add = (
            make_oid("p0"),
            make_oid("p_benign"),
            make_oid("p_exec"),
            make_oid("p_add"),
        )
        prov.add_commit(p0, {"src/state.py": _PY_STATE_BASE, "other.py": "1\n"})
        prov.add_commit(
            p_benign,
            {
                "src/state.py": "# upstream doc\n" + _PY_STATE_BASE,
                "other.py": "2\n",
            },
            parents=(p0,),
        )
        prov.add_commit(
            p_exec,
            {"src/state.py": _PY_STATE_BASE.replace("'idle'", "'boot'")},
            parents=(p0,),
        )
        prov.add_commit(p_add, {
            "src/state.py": _PY_STATE_BASE,
            "new.py": "1\n"
        },
                        parents=(p0,))

        def _state(orig_p: str, cand_p: str,
                   closure: frozenset[str]) -> B2EvalState:
            return B2EvalState(
                origin_commit_sha=make_oid("orig_c"),
                candidate_commit_sha=make_oid("cand_c"),
                origin_parent_sha=orig_p,
                candidate_parent_sha=cand_p,
                hop_count=1,
                closure=closure,
            )

        st_ok = _state(p0, p_benign, frozenset({"src/state.py"}))
        rej_ok = check_upstream_rebase_equivalence(
            st_ok,
            prov,
            p0,
            p_benign,
            max_tokenize_bytes=65536,
            detect_renames=True,
            normalizer=None,
        )
        self.assertIsNone(rej_ok)
        self.assertEqual(st_ok.evals[0].status, "normalized_equivalent")
        self.assertIn("src/state.py", st_ok.pre_pairs)

        st_ex = _state(p0, p_exec, frozenset({"src/state.py"}))
        rej_ex = check_upstream_rebase_equivalence(
            st_ex,
            prov,
            p0,
            p_exec,
            max_tokenize_bytes=65536,
            detect_renames=True,
            normalizer=None,
        )
        self.assertIsNotNone(rej_ex)
        self.assertEqual(rej_ex.error_code, "B2_UPSTREAM_EXECUTABLE_DELTA")
        self.assertEqual(rej_ex.decision.conflicting_dependency_paths,
                         ("src/state.py",))

        st_add = _state(p0, p_add, frozenset({"new.py"}))
        rej_st = check_upstream_rebase_equivalence(
            st_add,
            prov,
            p0,
            p_add,
            max_tokenize_bytes=65536,
            detect_renames=True,
            normalizer=None,
        )
        self.assertIsNotNone(rej_st)
        self.assertEqual(rej_st.error_code, "B2_UPSTREAM_STRUCTURE_CHANGED")
        self.assertEqual(rej_st.decision.conflicting_dependency_paths,
                         ("new.py",))

        # Upstream diff error, mode flip, identical OID, and blob read error.
        missing_p = make_oid("missing_parent")
        rej_err = check_upstream_rebase_equivalence(
            _state(p0, missing_p, frozenset({"src/state.py"})),
            prov,
            p0,
            missing_p,
            max_tokenize_bytes=65536,
            detect_renames=True,
            normalizer=None,
        )
        self.assertIsNotNone(rej_err)
        self.assertEqual(rej_err.error_code, "B2_UPSTREAM_DIFF_ERROR")

        class _SyntheticDiffProvider(InMemoryCommitFileProvider):

            def __init__(self, forced_entries: tuple[TreeDiffEntry, ...]):
                super().__init__()
                self._forced = forced_entries

            def diff_trees(self, tree_a: str, tree_b: str,
                           **_k: object) -> tuple[TreeDiffEntry, ...]:
                del tree_a, tree_b
                return self._forced

        p_mode = _SyntheticDiffProvider(
            (TreeDiffEntry("M", "src/state.py", "src/state.py", make_oid("o1"),
                           make_oid("o2"), "100644", "100755"),))
        rej_mode = check_upstream_rebase_equivalence(
            _state(p0, p_benign, frozenset({"src/state.py"})),
            p_mode,
            p0,
            p_benign,
            max_tokenize_bytes=65536,
            detect_renames=True,
            normalizer=None,
        )
        self.assertIsNotNone(rej_mode)
        self.assertEqual(rej_mode.error_code, "B2_UPSTREAM_MODE_CHANGED")

        same_oid = make_oid("same")
        p_same = _SyntheticDiffProvider(
            (TreeDiffEntry("M", "src/state.py", "src/state.py", same_oid,
                           same_oid, "100644", "100644"),))
        st_same = _state(p0, p_benign, frozenset({"src/state.py"}))
        rej_same = check_upstream_rebase_equivalence(
            st_same,
            p_same,
            p0,
            p_benign,
            max_tokenize_bytes=65536,
            detect_renames=True,
            normalizer=None,
        )
        self.assertIsNone(rej_same)
        self.assertEqual(st_same.evals[0].status, "identical_oid")

        prov.mark_read_error(p_benign, "src/state.py")
        rej_rd = check_upstream_rebase_equivalence(
            _state(p0, p_benign, frozenset({"src/state.py"})),
            prov,
            p0,
            p_benign,
            max_tokenize_bytes=65536,
            detect_renames=True,
            normalizer=None,
        )
        self.assertIsNotNone(rej_rd)
        self.assertEqual(rej_rd.error_code, "B2_UPSTREAM_BLOB_READ_ERROR")


class B2InterdiffGateTest(unittest.TestCase):
    """Comprehensive tests for two-tier `B2InterdiffGate`."""

    def test_same_parent_comment_amend_and_multi_hop_immutable_origin(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0 = make_oid("p0")
        ps1, ps2, ps3 = make_oid("ps1"), make_oid("ps2"), make_oid("ps3")
        prov.add_commit(p0, {"src/测试_🚀_é/state.py": _PY_STATE_BASE})
        prov.add_commit(ps1, {"src/测试_🚀_é/state.py": _PY_STATE_PS1},
                        parents=(p0,))
        prov.add_commit(
            ps2,
            {"src/测试_🚀_é/state.py": "# PS2 comment\n" + _PY_STATE_PS1},
            parents=(p0,),
        )
        prov.add_commit(
            ps3,
            {
                "src/测试_🚀_é/state.py":
                    "# PS2 comment\n# PS3 comment\n" + _PY_STATE_PS1
            },
            parents=(p0,),
        )
        origin_r = _ps1_receipt(ps1, p0, "src/测试_🚀_é/state.py")
        gate = B2InterdiffGate()
        ev2 = gate.evaluate(origin_r,
                            commit_provider=prov,
                            candidate_commit_sha=ps2)
        self.assertTrue(ev2.allowed)
        self.assertEqual(ev2.origin_commit_sha, ps1)
        self.assertEqual(ev2.decision.hop_count, 1)
        self.assertIn("src/测试_🚀_é/state.py", ev2.aligned_post_pairs_by_file)

        ps2_receipt = build_carried_forward_receipt(
            origin_r,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p0,
            remapped_coverage_map=origin_r.coverage_map,
            carry_decision=ev2.decision,
        )
        ev3 = gate.evaluate(ps2_receipt,
                            commit_provider=prov,
                            candidate_commit_sha=ps3)
        self.assertTrue(ev3.allowed)
        self.assertEqual(ev3.origin_commit_sha, ps1)
        self.assertEqual(ev3.decision.hop_count, 2)

    def test_zero_patch_id_bypass_on_indentation_and_string_changes(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1 = make_oid("p0"), make_oid("ps1")
        ps_indent, ps_str = make_oid("ps_indent"), make_oid("ps_str")
        same_patch_id = "d" * 40
        prov.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        # Dedenting `self.state = nxt` changes control flow despite matching
        # whitespace-blind `git patch-id`!
        prov.add_commit(
            ps_indent,
            {
                "src/state.py":
                    _PY_STATE_PS1.replace(
                        "                self.state = nxt\n",
                        "                pass\n            self.state = nxt\n",
                    )
            },
            parents=(p0,),
        )
        prov.add_commit(
            ps_str,
            {"src/state.py": _PY_STATE_PS1.replace("'closed'", "'stopped'")},
            parents=(p0,),
        )
        origin_r = _ps1_receipt(ps1, p0, patch_id=same_patch_id)
        gate = B2InterdiffGate()
        for cand in (ps_indent, ps_str):
            ev = gate.evaluate(
                origin_r,
                commit_provider=prov,
                candidate_commit_sha=cand,
                origin_patch_id=same_patch_id,
                candidate_patch_id=same_patch_id,
            )
            self.assertFalse(ev.allowed)
            self.assertEqual(ev.error_code, "B2_EXECUTABLE_DIFF_DETECTED")

    def test_dependency_set_parity_blocks_shadowing_header_and_sibling(
            self) -> None:
        # 1) C++ shadowing header added in same-parent amend.
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("cp0"), make_oid("cps1"), make_oid("cps2")
        cpp_src = '#include "state.h"\nint step(int s) { return s + 1; }\n'
        hdr_a = "constexpr int kInit = 0;\n"
        prov.add_commit(p0, {"src/state.cc": cpp_src, "include/state.h": hdr_a})
        prov.add_commit(ps1, {
            "src/state.cc": cpp_src + "// v1\n",
            "include/state.h": hdr_a,
        },
                        parents=(p0,))
        prov.add_commit(
            ps2,
            {
                "src/state.cc": cpp_src + "// v1\n",
                "include/state.h": hdr_a,
                "src/state.h": "constexpr int kInit = 99;\n",
            },
            parents=(p0,),
        )
        origin_cpp = _ps1_receipt(ps1, p0, "src/state.cc")
        ev_cpp = B2InterdiffGate().evaluate(origin_cpp,
                                            commit_provider=prov,
                                            candidate_commit_sha=ps2)
        self.assertFalse(ev_cpp.allowed)
        self.assertEqual(ev_cpp.error_code, "B2_DEPENDENCY_SET_CHANGED")
        self.assertIn("src/state.h",
                      ev_cpp.decision.conflicting_dependency_paths)

        # 2) Kotlin package sibling added in same-parent amend.
        kp0, kps1, kps2 = make_oid("kp0"), make_oid("kps1"), make_oid("kps2")
        kt_src = "package demo\nclass State { var x = 0 }\n"
        prov.add_commit(kp0, {"pkg/State.kt": kt_src})
        prov.add_commit(kps1, {"pkg/State.kt": kt_src + "// v1\n"},
                        parents=(kp0,))
        prov.add_commit(
            kps2,
            {
                "pkg/State.kt": kt_src + "// v1\n",
                "pkg/ShadowSibling.kt": "package demo\nfun hijack() {}\n",
            },
            parents=(kp0,),
        )
        origin_kt = _ps1_receipt(kps1, kp0, "pkg/State.kt")
        ev_kt = B2InterdiffGate().evaluate(origin_kt,
                                           commit_provider=prov,
                                           candidate_commit_sha=kps2)
        self.assertFalse(ev_kt.allowed)
        self.assertEqual(ev_kt.error_code, "B2_DEPENDENCY_SET_CHANGED")
        self.assertIn("pkg/ShadowSibling.kt",
                      ev_kt.decision.conflicting_dependency_paths)

    def test_single_file_revert_and_newly_stateful_file_rejected(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1 = make_oid("rp0"), make_oid("rps1")
        ps_rev, ps_new_state = make_oid("rps_rev"), make_oid("rps_new")
        prov.add_commit(
            p0, {
                "src/a.py": _PY_STATE_BASE,
                "src/b.py": _PY_STATE_BASE,
                "src/stateless.py": "def fmt(x):\n    return str(x)\n",
            })
        prov.add_commit(
            ps1,
            {
                "src/a.py": _PY_STATE_PS1,
                "src/b.py": _PY_STATE_PS1,
                "src/stateless.py": "def fmt(x):\n    return f'{x}'\n",
            },
            parents=(p0,),
        )
        # Revert src/b.py back to p0 while keeping src/a.py changed.
        prov.add_commit(
            ps_rev,
            {
                "src/a.py": _PY_STATE_PS1,
                "src/b.py": _PY_STATE_BASE,
                "src/stateless.py": "def fmt(x):\n    return f'{x}'\n",
            },
            parents=(p0,),
        )
        # Keep src/a.py and src/b.py identical, mutate stateless.py with Lock.
        prov.add_commit(
            ps_new_state,
            {
                "src/a.py": _PY_STATE_PS1,
                "src/b.py": _PY_STATE_PS1,
                "src/stateless.py": _PY_STATE_PS1,
            },
            parents=(p0,),
        )
        cov = ReceiptCoverageMap(
            dispositions={
                "src/a.py":
                    make_file_disposition(
                        "src/a.py",
                        stateful_hunks=(make_stateful_hunk("src/a.py"),),
                        anchors=(make_symbol_anchor("src/a.py", "transition", 8,
                                                    12),),
                    ),
                "src/b.py":
                    make_file_disposition(
                        "src/b.py",
                        stateful_hunks=(make_stateful_hunk("src/b.py"),),
                        anchors=(make_symbol_anchor("src/b.py", "transition", 8,
                                                    12),),
                    ),
            })
        origin_r = make_formal_proof_receipt(ps1,
                                             parent_sha=p0,
                                             coverage_map=cov)
        gate = B2InterdiffGate()
        ev_rev = gate.evaluate(origin_r,
                               commit_provider=prov,
                               candidate_commit_sha=ps_rev)
        self.assertFalse(ev_rev.allowed)
        self.assertEqual(ev_rev.error_code, "B2_ORIGIN_STATEFUL_FILE_REVERTED")

        ev_new = gate.evaluate(origin_r,
                               commit_provider=prov,
                               candidate_commit_sha=ps_new_state)
        self.assertFalse(ev_new.allowed)
        self.assertEqual(ev_new.error_code, "B2_NEW_STATEFUL_FILE_IN_CANDIDATE")

    def test_alpha_rename_verifier_and_partition_invariant(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("ap0"), make_oid("aps1"), make_oid("aps2")
        prov.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        prov.add_commit(
            ps2,
            {"src/state.py": _PY_STATE_PS1.replace("nxt", "next_state")},
            parents=(p0,),
        )
        origin_r = _ps1_receipt(ps1, p0)
        gate = B2InterdiffGate()
        ev_ok = gate.evaluate(
            origin_r,
            commit_provider=prov,
            candidate_commit_sha=ps2,
            alpha_rename_verifier=lambda **_k: AlphaRenameVerdict(
                True, "alpha renamed nxt -> next_state", ((8, 8), (11, 11))),
        )
        self.assertTrue(ev_ok.allowed)
        self.assertEqual(ev_ok.file_evaluations[0].status,
                         "alpha_rename_verified")

        ev_rej = gate.evaluate(
            origin_r,
            commit_provider=prov,
            candidate_commit_sha=ps2,
            alpha_rename_verifier=lambda **_k: AlphaRenameVerdict(
                False, "not equivalent"),
        )
        self.assertFalse(ev_rej.allowed)
        self.assertEqual(ev_rej.error_code, "B2_STAGE2_ALPHA_RENAME_REJECTED")

        with self.assertRaises(TypeError):
            gate.evaluate(
                origin_r,
                commit_provider=prov,
                candidate_commit_sha=ps2,
                alpha_rename_verifier=lambda **_k:
                "bad",  # type: ignore[return-value]
            )

        bad_state = B2EvalState(
            origin_commit_sha=ps1,
            candidate_commit_sha=ps2,
            origin_parent_sha=p0,
            candidate_parent_sha=p0,
            hop_count=1,
            cand_changed=frozenset({"src/missed.py"}),
        )
        with self.assertRaises(FormalGateError) as pinv:
            evaluate_unchecked_candidate_partition(
                bad_state,
                unchecked=bad_state.cand_changed,
                commit_provider=prov,
                entries=(),
                policy=UploadGatePolicy(),
            )
        self.assertEqual(pinv.exception.error_code, "B2_PARTITION_INCOMPLETE")

    def test_rebase_root_mismatch_dep_cap_and_same_commit_rejection(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, root_cand = make_oid("p0"), make_oid("ps1"), make_oid("rootc")
        prov.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        prov.add_commit(root_cand, {"src/state.py": _PY_STATE_PS1}, parents=())
        origin_r = _ps1_receipt(ps1, p0)
        gate = B2InterdiffGate()
        with self.assertRaises(ValueError):
            gate.evaluate(
                "bad",  # type: ignore[arg-type]
                commit_provider=prov,
                candidate_commit_sha=root_cand)
        self.assertEqual(
            gate.evaluate(origin_r,
                          commit_provider=prov,
                          candidate_commit_sha=ps1).error_code,
            "B2_SAME_COMMIT_AS_ORIGIN",
        )
        self.assertEqual(
            gate.evaluate(origin_r,
                          commit_provider=prov,
                          candidate_commit_sha=root_cand).error_code,
            "B2_ROOT_PARENT_MISMATCH",
        )
        self.assertEqual(
            gate.evaluate(
                origin_r,
                commit_provider=prov,
                candidate_commit_sha=root_cand,
                origin_stateful_deps=(DEP_CAP_EXCEEDED,),
            ).error_code,
            "B2_DEP_CAP_EXCEEDED",
        )

    def test_same_parent_reverted_non_stateful_and_deletion_metadata(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("dp0"), make_oid("dps1"), make_oid("dps2")
        prov.add_commit(p0, {
            "src/del.py": _PY_STATE_BASE,
            "README.md": "v0\n",
        })
        prov.add_commit(ps1, {"README.md": "v1\n"}, parents=(p0,))
        prov.add_commit(ps2, {"README.md": "v0\n"}, parents=(p0,))
        disp = make_file_disposition(
            "src/del.py",
            is_file_deletion=True,
            stateful_hunks=(make_stateful_hunk(
                "src/del.py",
                pre_removed_lines=(1,),
                post_added_lines=(),
                is_file_deletion=True,
            ),),
            anchors=(make_symbol_anchor("src/del.py",
                                        "transition",
                                        8,
                                        11,
                                        image_role="pre"),),
        )
        origin_r = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap(dispositions={"src/del.py": disp}),
        )
        ev = B2InterdiffGate().evaluate(origin_r,
                                        commit_provider=prov,
                                        candidate_commit_sha=ps2)
        self.assertTrue(ev.allowed)
        statuses = {fe.file_path: fe.status for fe in ev.file_evaluations}
        self.assertEqual(statuses["src/del.py"], "deleted_equivalent")
        self.assertEqual(statuses["README.md"], "reverted_non_stateful")

    def test_rename_status_drift_and_git_m_deletion_collapse_rejected(
            self) -> None:
        # 1) Real Git `-M` collapse of deleted stateful file with origin added
        #    stateful file must fail closed with B2_ORIGIN_METADATA_DRIFT.
        with tempfile.TemporaryDirectory() as tmp:
            with TempGitRepo(Path(tmp) / "repo") as repo:
                p0 = repo.commit_file("src/victim.py", _PY_STATE_PS1,
                                      "chore: base victim")
                ps1 = repo.commit_file("src/added.py", _PY_STATE_PS1,
                                       "feat: add copy")
                repo.create_branch("ps2", start_point=p0, checkout=True)
                repo.git.run_git(["rm", "src/victim.py"],
                                 cwd=repo.path,
                                 check=True)
                ps2 = repo.commit_file("src/added.py", _PY_STATE_PS1,
                                       "feat: delete victim keeping added")
                prov_git = GitBlobCommitFileProvider(repo.path)
                orig_add = _ps1_receipt(ps1, p0, "src/added.py")
                ev_m = B2InterdiffGate().evaluate(orig_add,
                                                  commit_provider=prov_git,
                                                  candidate_commit_sha=ps2)
                self.assertFalse(ev_m.allowed)
                self.assertEqual(ev_m.error_code, "B2_ORIGIN_METADATA_DRIFT")
                self.assertIn("src/victim.py",
                              ev_m.decision.conflicting_dependency_paths)

        # 2) Unattested `-M` rename targeting an origin_surface dependency fails
        #    closed with B2_ORIGIN_METADATA_DRIFT.
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("mp0"), make_oid("mps1"), make_oid("mps2")
        state_src = "from src import dep\n" + _PY_STATE_PS1
        dep_src = "K = 1\n"
        prov.add_commit(p0, {
            "src/state.py": "from src import dep\n" + _PY_STATE_BASE,
            "src/victim.py": dep_src,
        })
        prov.add_commit(
            ps1,
            {
                "src/state.py": state_src,
                "src/dep.py": dep_src,
                "src/victim.py": dep_src,
            },
            parents=(p0,),
        )
        prov.add_commit(
            ps2,
            {
                "src/state.py": state_src,
                "src/dep.py": dep_src,
            },
            parents=(p0,),
        )
        orig_dep = _ps1_receipt(ps1, p0, "src/state.py")
        ev_dep_ren = B2InterdiffGate().evaluate(
            orig_dep,
            commit_provider=prov,
            candidate_commit_sha=ps2,
            candidate_diff_entries=(
                TreeDiffEntry("M", "src/state.py", "src/state.py",
                              make_oid("s1"), make_oid("s2"), "100644",
                              "100644"),
                TreeDiffEntry("R", "src/victim.py", "src/dep.py",
                              make_oid("v1"), make_oid("d1"), "100644",
                              "100644", 100),
            ),
        )
        self.assertFalse(ev_dep_ren.allowed)
        self.assertEqual(ev_dep_ren.error_code, "B2_ORIGIN_METADATA_DRIFT")
        self.assertIn("src/victim.py",
                      ev_dep_ren.decision.conflicting_dependency_paths)

        # 3) Candidate rename outside origin_surface routes old_path into
        #    candidate_changed_files and Partition (ii) catches stateful move to
        #    non-code `.md`.
        prov_r = InMemoryCommitFileProvider()
        rp0, rps1, rps2 = make_oid("rrp0"), make_oid("rrps1"), make_oid("rrps2")
        prov_r.add_commit(rp0, {
            "src/state.py": _PY_STATE_BASE,
            "src/victim.py": _PY_STATE_PS1,
        })
        prov_r.add_commit(
            rps1,
            {
                "src/state.py": _PY_STATE_PS1,
                "src/victim.py": _PY_STATE_PS1,
            },
            parents=(rp0,),
        )
        prov_r.add_commit(
            rps2,
            {
                "src/state.py": _PY_STATE_PS1,
                "docs/notes.md": _PY_STATE_PS1,
            },
            parents=(rp0,),
        )
        orig_r = _ps1_receipt(rps1, rp0, "src/state.py")
        ev_out = B2InterdiffGate().evaluate(
            orig_r,
            commit_provider=prov_r,
            candidate_commit_sha=rps2,
            candidate_diff_entries=(
                TreeDiffEntry("M", "src/state.py", "src/state.py",
                              make_oid("s1"), make_oid("s2"), "100644",
                              "100644"),
                TreeDiffEntry("R", "src/victim.py", "docs/notes.md",
                              make_oid("v1"), make_oid("n1"), "100644",
                              "100644", 100),
            ),
        )
        self.assertFalse(ev_out.allowed)
        self.assertIn("src/victim.py", ev_out.candidate_changed_files)
        self.assertEqual(ev_out.error_code, "B2_NEW_STATEFUL_FILE_IN_CANDIDATE")

    def test_non_stateful_rename_in_candidate_allowed_without_partition_crash(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("nr_p0"), make_oid("nr_ps1"), make_oid("nr_ps2")
        prov.add_commit(p0, {"src/state.py": _PY_STATE_BASE,
                             "docs/old.md": "hello\n"})
        prov.add_commit(ps1, {"src/state.py": _PY_STATE_PS1,
                              "docs/old.md": "hello\n"}, parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": _PY_STATE_PS1,
                              "docs/new.md": "hello\n"}, parents=(p0,))
        orig_r = _ps1_receipt(ps1, p0, "src/state.py")
        ev = B2InterdiffGate().evaluate(
            orig_r, commit_provider=prov, candidate_commit_sha=ps2,
            candidate_parent_sha=p0,
            candidate_diff_entries=(
                TreeDiffEntry("M", "src/state.py", "src/state.py",
                              prov.get_blob_oid(p0, "src/state.py"),
                              prov.get_blob_oid(ps2, "src/state.py"),
                              "100644", "100644"),
                TreeDiffEntry("R", "docs/old.md", "docs/new.md",
                              prov.get_blob_oid(p0, "docs/old.md"),
                              prov.get_blob_oid(ps2, "docs/new.md"),
                              "100644", "100644", 100),
            ),
        )
        self.assertTrue(ev.allowed)

    def test_partition_error_branches_and_metadata_drift(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("ep0"), make_oid("eps1"), make_oid("eps2")
        prov.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": "# doc\n" + _PY_STATE_PS1},
                        parents=(p0,))

        # 1) Deletion status drift & rename old_path drift.
        orig_r = _ps1_receipt(ps1, p0)
        ev_del_drift = B2InterdiffGate().evaluate(
            orig_r,
            commit_provider=prov,
            candidate_commit_sha=ps2,
            candidate_diff_entries=(TreeDiffEntry("D", "src/state.py", None,
                                                  make_oid("a"), None, "100644",
                                                  "000000"),),
        )
        self.assertEqual(ev_del_drift.error_code, "B2_ORIGIN_METADATA_DRIFT")

        ren_disp = make_file_disposition(
            "src/state.py",
            old_path="src/old_state.py",
            stateful_hunks=(make_stateful_hunk("src/state.py",
                                               old_path="src/old_state.py"),),
            anchors=(make_symbol_anchor("src/state.py", "transition", 8, 12),),
        )
        ren_orig = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": ren_disp}),
        )
        ev_ren_drift = B2InterdiffGate().evaluate(ren_orig,
                                                  commit_provider=prov,
                                                  candidate_commit_sha=ps2)
        self.assertEqual(ev_ren_drift.error_code, "B2_ORIGIN_METADATA_DRIFT")

        # 2) Blob read error during partition (i) normalization.
        prov.mark_read_error(ps2, "src/state.py")
        ev_rd = B2InterdiffGate().evaluate(orig_r,
                                           commit_provider=prov,
                                           candidate_commit_sha=ps2)
        self.assertEqual(ev_rd.error_code, "B2_BLOB_READ_ERROR")

        # 3) Blob presence mismatch (missing in candidate) & missing in both.
        prov2 = InMemoryCommitFileProvider()
        prov2.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
        prov2.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        prov2.add_commit(ps2, {"src/other.py": "x = 1\n"}, parents=(p0,))
        ev_pres = B2InterdiffGate().evaluate(
            orig_r,
            commit_provider=prov2,
            candidate_commit_sha=ps2,
            origin_stateful_deps=(),
            candidate_diff_entries=(TreeDiffEntry("M", "src/state.py",
                                                  "src/state.py", make_oid("1"),
                                                  make_oid("2"), "100644",
                                                  "100644"),),
        )
        self.assertEqual(ev_pres.error_code, "B2_BLOB_PRESENCE_MISMATCH")

        prov2.add_commit(ps1, {"src/other.py": "x = 1\n"}, parents=(p0,))
        ev_miss = B2InterdiffGate().evaluate(
            orig_r,
            commit_provider=prov2,
            candidate_commit_sha=ps2,
            origin_stateful_deps=(),
            candidate_diff_entries=(TreeDiffEntry("M", "src/state.py",
                                                  "src/state.py", make_oid("1"),
                                                  make_oid("2"), "100644",
                                                  "100644"),),
        )
        self.assertEqual(ev_miss.error_code, "B2_MISSING_BLOB")

        # 4) Mode flip in interdiff triggers B2_MODE_CHANGED.
        class _ModeFlipProvider(InMemoryCommitFileProvider):

            def diff_trees(self, tree_a: str, tree_b: str,
                           **_k: object) -> tuple[TreeDiffEntry, ...]:
                if tree_a == ps1 and tree_b == ps2:
                    return (TreeDiffEntry("M", "src/state.py", "src/state.py",
                                          make_oid("1"), make_oid("2"),
                                          "100644", "100755"),)
                return super().diff_trees(tree_a, tree_b)

        pm = _ModeFlipProvider()
        pm.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
        pm.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        pm.add_commit(ps2, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        ev_mf = B2InterdiffGate().evaluate(orig_r,
                                           commit_provider=pm,
                                           candidate_commit_sha=ps2)
        self.assertEqual(ev_mf.error_code, "B2_MODE_CHANGED")

        # 5) Candidate DEP_CAP_EXCEEDED via sibling cap == 1 on Kotlin package.
        pk = InMemoryCommitFileProvider()
        kp0, kps1, kps2 = make_oid("ck0"), make_oid("ck1"), make_oid("ck2")
        pk.add_commit(kp0, {"pkg/A.kt": "package p\nclass A\n"})
        pk.add_commit(kps1, {"pkg/A.kt": "package p\nclass A { var x = 1 }\n"},
                      parents=(kp0,))
        pk.add_commit(
            kps2,
            {
                "pkg/A.kt": "package p\nclass A { var x = 1 }\n",
                "pkg/B.kt": "package p\nclass B\n",
                "pkg/C.kt": "package p\nclass C\n",
            },
            parents=(kp0,),
        )
        kt_orig = _ps1_receipt(kps1, kp0, "pkg/A.kt")
        ev_cap = B2InterdiffGate().evaluate(
            kt_orig,
            commit_provider=pk,
            candidate_commit_sha=kps2,
            origin_stateful_deps=(),
            policy=UploadGatePolicy(max_package_siblings=1),
        )
        self.assertEqual(ev_cap.error_code, "B2_DEP_CAP_EXCEEDED")

    def test_gate_provider_failure_and_eligibility_branches(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, p1, ps2 = (make_oid("fp0"), make_oid("fps1"), make_oid("fp1"),
                            make_oid("fps2"))
        prov.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
        prov.add_commit(p1, {"src/state.py": "# up\n" + _PY_STATE_BASE})
        prov.add_commit(ps2, {"src/state.py": "# up\n" + _PY_STATE_PS1},
                        parents=(p1,))
        orig_r = _ps1_receipt(ps1, p0)

        # Ineligible advisory origin receipt fails closed.
        adv_orig = make_formal_proof_receipt(
            ps1, parent_sha=p0, verified_mode="advisory_unverified")
        self.assertEqual(
            B2InterdiffGate().evaluate(adv_orig,
                                       commit_provider=prov,
                                       candidate_commit_sha=ps2).error_code,
            "B2_ORIGIN_ADVISORY_UNVERIFIED",
        )

        # Unreachable origin commit with check_origin_reachability=True.
        missing_orig = _ps1_receipt(make_oid("unreach"), p0)
        self.assertEqual(
            B2InterdiffGate().evaluate(
                missing_orig,
                commit_provider=prov,
                candidate_commit_sha=ps2,
                policy=UploadGatePolicy(check_origin_reachability=True),
            ).error_code,
            "B2_ORIGIN_COMMIT_UNREACHABLE",
        )

        # stateful_dependency_paths errors on origin, candidate, rebase closure.
        class _FailDepProvider(InMemoryCommitFileProvider):

            def __init__(self, fail_on: str) -> None:
                super().__init__()
                self._fail_on = fail_on
                self._calls = 0

            def stateful_dependency_paths(self, commit_sha: str,
                                          changed_paths: object,
                                          **kwargs: object) -> frozenset[str]:
                self._calls += 1
                if self._fail_on == "origin" and commit_sha == ps1:
                    raise CommitFileProviderError("origin dep err")
                if self._fail_on == "cand" and commit_sha == ps2:
                    raise CommitFileProviderError("cand dep err")
                if (self._fail_on == "rebase_err" and commit_sha == ps2 and
                        self._calls >= 2):
                    raise CommitFileProviderError("rebase closure err")
                if (self._fail_on == "rebase_cap" and commit_sha == ps2 and
                        self._calls >= 2):
                    return frozenset({DEP_CAP_EXCEEDED})
                return super().stateful_dependency_paths(
                    commit_sha, changed_paths, **kwargs)

            def diff_trees(self, tree_a: str, tree_b: str,
                           **kwargs: object) -> tuple[TreeDiffEntry, ...]:
                if (self._fail_on == "interdiff_err" and tree_a == ps1 and
                        tree_b == ps2):
                    raise CommitFileProviderError("interdiff fail")
                return super().diff_trees(tree_a, tree_b, **kwargs)

        for mode, use_rebase, expected_code in (
            ("origin", True, "B2_ORIGIN_DEP_ERROR"),
            ("cand", True, "B2_DEPENDENCY_CHECK_ERROR"),
            ("rebase_err", True, "B2_DEPENDENCY_CHECK_ERROR"),
            ("rebase_cap", True, "B2_DEP_CAP_EXCEEDED"),
            ("interdiff_err", True, "B2_INTERDIFF_ERROR"),
            ("interdiff_err", False, "B2_INTERDIFF_ERROR"),
        ):
            fp = _FailDepProvider(mode)
            fp.add_commit(p0, {"src/state.py": _PY_STATE_BASE})
            fp.add_commit(ps1, {"src/state.py": _PY_STATE_PS1}, parents=(p0,))
            if use_rebase:
                fp.add_commit(p1, {"src/state.py": "# up\n" + _PY_STATE_BASE})
                fp.add_commit(ps2, {"src/state.py": "# up\n" + _PY_STATE_PS1},
                              parents=(p1,))
            else:
                fp.add_commit(ps2, {"src/state.py": "# c\n" + _PY_STATE_PS1},
                              parents=(p0,))
            ev = B2InterdiffGate().evaluate(
                orig_r,
                commit_provider=fp,
                candidate_commit_sha=ps2,
                origin_stateful_deps=(None if mode == "origin" else ()),
            )
            self.assertEqual(ev.error_code, expected_code, mode)


if __name__ == "__main__":
    unittest.main()
