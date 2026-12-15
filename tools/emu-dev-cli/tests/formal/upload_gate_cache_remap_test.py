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
"""Unit tests for `upload_gate_{remap,cache,promote}`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from core.errors import FormalGateError
from lib.commit_file_provider import CommitFileProviderError, TreeDiffEntry
from lib.formal.anchors import ApprovedHunkExemption, ReceiptCoverageMap
from lib.formal.diff_spans import parse_unified_diff
from lib.formal.receipt_b1_b2 import build_carried_forward_receipt
from lib.formal.receipt_cache_io import (
    load_commit_receipt,
    resolve_commit_receipt_path,
    resolve_history_path,
    save_commit_receipt,
)
from lib.formal.receipt_history import (
    clear_last_verified_formal_receipt,
    load_last_verified_formal_receipt,
    record_direct_verified_receipt,
)
from lib.formal.receipt_schema import B2CarryForwardDecision
from lib.formal.red_green_types import RedGreenPhase, RedGreenStatus
from lib.formal.upload_gate_b2 import B2InterdiffGate
from lib.formal.upload_gate_blobs import is_b2_exemption_drift_token_equivalent
from lib.formal.upload_gate_cache import load_verified_upload_receipt
from lib.formal.upload_gate_chain import list_commit_diff_entries
from lib.formal.upload_gate_commit import verify_commit_upload_receipt
from lib.formal.upload_gate_diff import synthesize_unified_diff
from lib.formal.upload_gate_promote import (
    compute_origin_deps,
    persist_stateless_fast_skip_receipt,
    promote_and_cache_b2_receipt,
    resolve_b2_origin_receipt,
    run_commit_spec_hygiene,
)
from lib.formal.upload_gate_remap import remap_coverage_map_for_candidate
from lib.formal.upload_gate_results import (
    B2FileEvaluation,
    B2InterdiffEvaluation,
)
from lib.formal.upload_gate_types import UploadGatePolicy
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_file_disposition,
    make_formal_proof_receipt,
    make_oid,
    make_red_green_verdict,
    make_stateful_hunk,
    make_symbol_anchor,
)

_STATE_BASE = ("import threading\n"
               "from src import helper\n"
               "\n"
               "class Machine:\n"
               "    def __init__(self):\n"
               "        self._lock = threading.Lock()\n"
               "        self.state = 'idle'\n"
               "\n"
               "    def transition(self, nxt):\n"
               "        with self._lock:\n"
               "            self.state = nxt\n"
               "            return helper.tag(self.state)\n")

_STATE_PS1 = ("import threading\n"
              "from src import helper\n"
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
              "            return helper.tag(self.state)\n")

_HELPER_BASE = "def tag(v):\n    return f's:{v}'\n"


def _make_ps1_receipt(
    commit_sha: str,
    parent_sha: str,
    *,
    proof_mode: str = "state_transition_proof",
    include_pre: bool = False,
) -> object:
    anchors = [make_symbol_anchor("src/state.py", "transition", 9, 13)]
    if include_pre:
        anchors.append(
            make_symbol_anchor("src/state.py",
                               "transition",
                               9,
                               12,
                               image_role="pre"))
    disp = make_file_disposition(
        "src/state.py",
        proof_mode=proof_mode,  # type: ignore[arg-type]
        stateful_hunks=(make_stateful_hunk(
            "src/state.py",
            pre_removed_lines=(11,),
            post_added_lines=(11, 12),
            old_start=11,
            old_count=1,
            new_start=11,
            new_count=2,
        ),),
        anchors=tuple(anchors),
    )
    return make_formal_proof_receipt(
        commit_sha,
        parent_sha=parent_sha,
        verified_mode=proof_mode,  # type: ignore[arg-type]
        coverage_map=ReceiptCoverageMap(dispositions={"src/state.py": disp}),
    )


def _make_ring2_exempted_receipt(commit_sha: str, parent_sha: str) -> object:
    """Returns a PS1 receipt whose single `src/state.py` hunk is exempted."""
    disp = make_file_disposition(
        "src/state.py",
        disposition_kind="approved_ring2_exemption",
        proof_mode="not_state_mutating",
        anchors=(),
        stateful_hunks=(make_stateful_hunk(
            "src/state.py",
            hunk_index=0,
            ring="ring2",
            old_start=11,
            old_count=1,
            new_start=11,
            new_count=2,
            pre_removed_lines=(11,),
            post_added_lines=(11, 12),
        ),),
        exemptions=(ApprovedHunkExemption(
            file_path="src/state.py",
            hunk_index=0,
            reason="Approved",
            stage2_verified=True,
            exemption_id="ex-1",
            ring="ring2",
        ),),
    )
    return make_formal_proof_receipt(
        commit_sha,
        parent_sha=parent_sha,
        verified_mode="not_state_mutating",
        coverage_map=ReceiptCoverageMap(dispositions={"src/state.py": disp}),
    )


def _cand_spans(
    prov: InMemoryCommitFileProvider,
    parent_sha: str,
    commit_sha: str,
    only_paths: tuple[str, ...] | None = None,
):
    entries = list_commit_diff_entries(prov, commit_sha, parent_sha)
    raw = synthesize_unified_diff(prov,
                                  parent_sha,
                                  commit_sha,
                                  entries,
                                  only_paths=only_paths)
    return parse_unified_diff(raw) if raw.strip() else {}


class UploadGateRemapTest(unittest.TestCase):
    """Tests two-blob `remap_coverage_map_for_candidate` scenarios."""

    def _make_basic_comment_shift_repo(
            self) -> tuple[InMemoryCommitFileProvider, str, str, str]:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("gp0"), make_oid("gps1"), make_oid("gps2")
        prov.add_commit(p0, {"src/state.py": _STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _STATE_PS1}, parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": "# note\n" + _STATE_PS1},
                        parents=(p0,))
        return prov, p0, ps1, ps2

    def test_same_parent_top_and_inline_comment_shift_remaps_and_passes(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("p0"), make_oid("ps1"), make_oid("ps2")
        prov.add_commit(p0, {
            "src/state.py": _STATE_BASE,
            "src/helper.py": _HELPER_BASE,
        })
        prov.add_commit(ps1, {
            "src/state.py": _STATE_PS1,
            "src/helper.py": _HELPER_BASE,
        },
                        parents=(p0,))
        ps2_src = ("# header 1\n# header 2\n" + _STATE_PS1.replace(
            "self.state = 'idle'", "self.state = 'idle'  # default"))
        prov.add_commit(ps2, {
            "src/state.py": ps2_src,
            "src/helper.py": _HELPER_BASE,
        },
                        parents=(p0,))
        ps1_r = _make_ps1_receipt(ps1, p0)
        b2_eval = B2InterdiffGate().evaluate(ps1_r,
                                             commit_provider=prov,
                                             candidate_commit_sha=ps2)
        self.assertTrue(b2_eval.allowed)

        cand_spans = _cand_spans(prov, p0, ps2, only_paths=("src/state.py",))
        remap = remap_coverage_map_for_candidate(
            ps1_r,
            b2_eval,
            commit_provider=prov,
            candidate_diffs_by_file=cand_spans,
            max_blob_bytes=1024 * 1024,
        )
        self.assertIsNotNone(remap.coverage_map, remap.failure_reason)
        self.assertIsNotNone(remap.anchor_check)
        self.assertTrue(remap.anchor_check.passed)
        disp = remap.coverage_map.get("src/state.py")
        self.assertIsNotNone(disp)
        self.assertEqual(disp.post_anchors[0].start_line, 11)
        self.assertTrue(any(ex.ring == "auxiliary" for ex in disp.exemptions))

    def test_upstream_comment_rebase_remaps_pre_and_post_anchors(self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, p1 = make_oid("rp0"), make_oid("rp1")
        ps1, ps2 = make_oid("rps1"), make_oid("rps2")
        prov.add_commit(p0, {
            "src/state.py": _STATE_BASE,
            "src/helper.py": _HELPER_BASE,
        })
        prov.add_commit(ps1, {
            "src/state.py": _STATE_PS1,
            "src/helper.py": _HELPER_BASE,
        },
                        parents=(p0,))
        prov.add_commit(
            p1,
            {
                "src/state.py": "# up1\n# up2\n# up3\n" + _STATE_BASE,
                "src/helper.py": _HELPER_BASE,
            },
            parents=(p0,),
        )
        prov.add_commit(
            ps2,
            {
                "src/state.py": "# up1\n# up2\n# up3\n" + _STATE_PS1,
                "src/helper.py": _HELPER_BASE,
            },
            parents=(p1,),
        )
        ps1_r = _make_ps1_receipt(ps1,
                                  p0,
                                  proof_mode="equivalence_proof",
                                  include_pre=True)
        b2_eval = B2InterdiffGate().evaluate(ps1_r,
                                             commit_provider=prov,
                                             candidate_commit_sha=ps2)
        self.assertTrue(b2_eval.allowed)
        remap = remap_coverage_map_for_candidate(
            ps1_r,
            b2_eval,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(prov, p1, ps2),
            max_blob_bytes=1024 * 1024,
        )
        self.assertIsNotNone(remap.coverage_map, remap.failure_reason)
        disp = remap.coverage_map.get("src/state.py")
        self.assertEqual(disp.pre_anchors[0].start_line, 12)
        self.assertEqual(disp.post_anchors[0].start_line, 12)

    def test_remap_empty_coverage_map_succeeds(self) -> None:
        prov, p0, ps1, ps2 = self._make_basic_comment_shift_repo()
        empty_r = make_formal_proof_receipt(ps1,
                                            parent_sha=p0,
                                            verified_mode="stateless_fast_skip")
        ev_empty = B2InterdiffGate().evaluate(empty_r,
                                              commit_provider=prov,
                                              candidate_commit_sha=ps2)
        rem_empty = remap_coverage_map_for_candidate(
            empty_r,
            ev_empty,
            commit_provider=prov,
            candidate_diffs_by_file={},
            max_blob_bytes=65536,
        )
        self.assertIsNotNone(rem_empty.coverage_map)

    def test_remap_rejects_mismatched_origin_sha_and_carried_origin(
            self) -> None:
        prov, p0, ps1, ps2 = self._make_basic_comment_shift_repo()
        base_r = _make_ps1_receipt(ps1, p0)
        ev = B2InterdiffGate().evaluate(base_r,
                                        commit_provider=prov,
                                        candidate_commit_sha=ps2)
        wrong_r = make_formal_proof_receipt(make_oid("other"),
                                            parent_sha=p0,
                                            verified_mode="stateless_fast_skip")
        rem_bad_sha = remap_coverage_map_for_candidate(
            wrong_r,
            ev,
            commit_provider=prov,
            candidate_diffs_by_file={},
            max_blob_bytes=65536,
        )
        self.assertIsNone(rem_bad_sha.coverage_map)
        self.assertIn("!= baseline", rem_bad_sha.failure_reason)

        carried = build_carried_forward_receipt(
            base_r,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p0,
            remapped_coverage_map=base_r.coverage_map,
        )
        rem_carried = remap_coverage_map_for_candidate(
            carried,
            ev,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(prov, p0, ps2),
            max_blob_bytes=65536,
        )
        self.assertIsNone(rem_carried.coverage_map)
        self.assertIn("direct origin", rem_carried.failure_reason)

    def test_remap_degraded_boundary_rebuilds_ring2_hunks(self) -> None:
        prov, p0, ps1, ps2 = self._make_basic_comment_shift_repo()
        deg_disp = make_file_disposition(
            "src/state.py",
            disposition_kind="degraded_boundary",
            proof_mode="inconclusive_boundary",
            anchors=(),
            stateful_hunks=(make_stateful_hunk(
                "src/state.py",
                ring="ring2",
                pre_removed_lines=(11,),
                post_added_lines=(11, 12),
                old_start=11,
                old_count=1,
                new_start=11,
                new_count=2,
            ),),
            boundary_reason="native kernel mutex outside formal scope",
        )
        deg_rec = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            verified_mode="inconclusive_boundary",
            boundary_reason="native kernel mutex outside formal scope",
            has_commit_boundary_test_delta=True,
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": deg_disp}),
        )
        ev = B2InterdiffGate().evaluate(deg_rec,
                                        commit_provider=prov,
                                        candidate_commit_sha=ps2)
        self.assertTrue(ev.allowed)
        rem = remap_coverage_map_for_candidate(
            deg_rec,
            ev,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(prov, p0, ps2),
            max_blob_bytes=65536,
        )
        self.assertIsNotNone(rem.coverage_map, rem.failure_reason)
        disp = rem.coverage_map.get("src/state.py")
        self.assertIsNotNone(disp)
        self.assertEqual(disp.disposition_kind, "degraded_boundary")
        self.assertEqual(disp.exemptions, ())
        self.assertTrue(disp.stateful_hunks)
        self.assertTrue(all(h.ring == "ring2" for h in disp.stateful_hunks))

    def test_remap_reindexes_ring2_exemption_across_comment_shift(self) -> None:
        prov, p0, ps1, ps2 = self._make_basic_comment_shift_repo()
        r2_disp = make_file_disposition(
            "src/state.py",
            disposition_kind="approved_ring2_exemption",
            proof_mode="not_state_mutating",
            anchors=(),
            stateful_hunks=(make_stateful_hunk(
                "src/state.py",
                ring="ring2",
                pre_removed_lines=(11,),
                post_added_lines=(11, 12),
                old_start=11,
                old_count=1,
                new_start=11,
                new_count=2,
            ),),
            exemptions=(ApprovedHunkExemption(
                file_path="src/state.py",
                hunk_index=0,
                reason="ring2 wrapper only",
                stage2_verified=True,
                ring="ring2",
            ),),
        )
        r2_rec = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            verified_mode="not_state_mutating",
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": r2_disp}),
        )
        ev_r2 = B2InterdiffGate().evaluate(r2_rec,
                                           commit_provider=prov,
                                           candidate_commit_sha=ps2)
        self.assertTrue(ev_r2.allowed)
        rem_r2 = remap_coverage_map_for_candidate(
            r2_rec,
            ev_r2,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(prov, p0, ps2),
            max_blob_bytes=65536,
        )
        self.assertIsNotNone(rem_r2.coverage_map, rem_r2.failure_reason)

    def test_rebase_onto_unrelated_upstream_with_comment_on_exempted_file(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, p2, ps2 = (make_oid("ru_p0"), make_oid("ru_ps1"),
                            make_oid("ru_p2"), make_oid("ru_ps2"))
        prov.add_commit(p0, {"src/state.py": _STATE_BASE, "README.md": "v1\n"})
        prov.add_commit(ps1, {"src/state.py": _STATE_PS1, "README.md": "v1\n"},
                        parents=(p0,))
        # Upstream touches only README.md; src/state.py pre-image is unchanged.
        prov.add_commit(p2, {"src/state.py": _STATE_BASE, "README.md": "v2\n"},
                        parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": "# comment\n" + _STATE_PS1,
                              "README.md": "v2\n"}, parents=(p2,))
        orig_hunk = make_stateful_hunk(
            "src/state.py", hunk_index=0, ring="ring2",
            old_start=11, old_count=1, new_start=11, new_count=2,
            pre_removed_lines=(11,), post_added_lines=(11, 12))
        orig_disp = make_file_disposition(
            "src/state.py", disposition_kind="approved_ring2_exemption",
            proof_mode="not_state_mutating", anchors=(),
            stateful_hunks=(orig_hunk,),
            exemptions=(ApprovedHunkExemption(
                file_path="src/state.py", hunk_index=0, reason="Approved",
                stage2_verified=True, exemption_id="ex-1", ring="ring2"),))
        orig_r = make_formal_proof_receipt(
            ps1, parent_sha=p0, verified_mode="not_state_mutating",
            coverage_map=ReceiptCoverageMap({"src/state.py": orig_disp}))
        b2_eval = B2InterdiffGate().evaluate(
            orig_r, commit_provider=prov, candidate_commit_sha=ps2,
            candidate_parent_sha=p2)
        self.assertTrue(b2_eval.allowed)
        raw = synthesize_unified_diff(
            prov, p2, ps2, list_commit_diff_entries(prov, ps2, p2),
            only_paths=("src/state.py",))
        rem = remap_coverage_map_for_candidate(
            orig_r, b2_eval, commit_provider=prov,
            candidate_diffs_by_file=parse_unified_diff(raw),
            max_blob_bytes=65536)
        self.assertIsNotNone(rem.coverage_map, rem.failure_reason)

    def test_rebase_onto_upstream_comment_with_unchanged_exempted_post_image(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, p2, ps2 = (make_oid("rp_p0"), make_oid("rp_ps1"),
                            make_oid("rp_p2"), make_oid("rp_ps2"))
        prov.add_commit(p0, {"src/state.py": _STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _STATE_PS1}, parents=(p0,))
        # Upstream only adds a comment; the candidate keeps PS1's exact blob,
        # so only the pre-image has aligned line pairs.
        prov.add_commit(p2, {"src/state.py": "# upstream note\n" + _STATE_BASE},
                        parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": _STATE_PS1}, parents=(p2,))
        orig_r = _make_ring2_exempted_receipt(ps1, p0)
        b2_eval = B2InterdiffGate().evaluate(orig_r,
                                             commit_provider=prov,
                                             candidate_commit_sha=ps2,
                                             candidate_parent_sha=p2)
        self.assertTrue(b2_eval.allowed, b2_eval.decision.invalidation_reason)
        self.assertNotIn("src/state.py", b2_eval.aligned_post_pairs_by_file)
        self.assertIn("src/state.py", b2_eval.aligned_pre_pairs_by_file)

        rem = remap_coverage_map_for_candidate(
            orig_r,
            b2_eval,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(prov, p2, ps2),
            max_blob_bytes=65536,
        )

        self.assertIsNotNone(rem.coverage_map, rem.failure_reason)
        disp = rem.coverage_map.get("src/state.py")
        carried = [ex for ex in disp.exemptions if ex.exemption_id == "ex-1"]
        self.assertEqual(len(carried), 1)
        exempted_hunk = disp.stateful_hunks[carried[0].hunk_index]
        self.assertEqual(exempted_hunk.post_added_lines, (11, 12))
        self.assertEqual(exempted_hunk.ring, "ring2")

    def test_same_parent_amend_leaving_exempted_file_untouched_remaps(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("ut_p0"), make_oid("ut_ps1"), make_oid("ut_ps2")
        prov.add_commit(p0, {"src/state.py": _STATE_BASE, "README.md": "v1\n"})
        prov.add_commit(ps1, {"src/state.py": _STATE_PS1, "README.md": "v1\n"},
                        parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": _STATE_PS1, "README.md": "v2\n"},
                        parents=(p0,))
        orig_r = _make_ring2_exempted_receipt(ps1, p0)
        b2_eval = B2InterdiffGate().evaluate(orig_r,
                                             commit_provider=prov,
                                             candidate_commit_sha=ps2)
        self.assertTrue(b2_eval.allowed, b2_eval.decision.invalidation_reason)

        rem = remap_coverage_map_for_candidate(
            orig_r,
            b2_eval,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(
                prov, p0, ps2, only_paths=("src/state.py",)),
            max_blob_bytes=65536,
        )

        self.assertIsNotNone(rem.coverage_map, rem.failure_reason)
        self.assertEqual(
            rem.coverage_map.get("src/state.py").exemptions,
            orig_r.coverage_map.get("src/state.py").exemptions)

    def test_remap_failure_reason_names_file_rejected_for_exemptions(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("fr_p0"), make_oid("fr_ps1"), make_oid("fr_ps2")
        # A token-equivalent comment inside the exempted hunk changes its text.
        ps2_state = _STATE_PS1.replace("self.state = nxt\n",
                                       "self.state = nxt  # why\n")
        prov.add_commit(p0, {
            "src/state.py": _STATE_BASE,
            "src/limit.py": "LIMIT = 1\n",
        })
        prov.add_commit(ps1, {
            "src/state.py": _STATE_PS1,
            "src/limit.py": "LIMIT = 2\n",
        },
                        parents=(p0,))
        prov.add_commit(ps2, {
            "src/state.py": ps2_state,
            "src/limit.py": "LIMIT = 2\n",
        },
                        parents=(p0,))
        state_disp = _make_ring2_exempted_receipt(ps1, p0).coverage_map.get(
            "src/state.py")
        # `src/limit.py` has no anchors and carries over unchanged, so it must
        # not be blamed for the failure.
        limit_disp = make_file_disposition(
            "src/limit.py",
            disposition_kind="approved_ring2_exemption",
            proof_mode="not_state_mutating",
            anchors=(),
            stateful_hunks=(make_stateful_hunk(
                "src/limit.py",
                hunk_index=0,
                ring="ring2",
                old_start=1,
                old_count=1,
                new_start=1,
                new_count=1,
                pre_removed_lines=(1,),
                post_added_lines=(1,),
            ),),
            exemptions=(ApprovedHunkExemption(
                file_path="src/limit.py",
                hunk_index=0,
                reason="Constant only",
                stage2_verified=True,
                ring="ring2",
            ),),
        )
        orig_r = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            verified_mode="not_state_mutating",
            coverage_map=ReceiptCoverageMap(dispositions={
                "src/state.py": state_disp,
                "src/limit.py": limit_disp,
            }),
        )
        b2_eval = B2InterdiffGate().evaluate(orig_r,
                                             commit_provider=prov,
                                             candidate_commit_sha=ps2)
        self.assertTrue(b2_eval.allowed, b2_eval.decision.invalidation_reason)

        rem = remap_coverage_map_for_candidate(
            orig_r,
            b2_eval,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(prov, p0, ps2),
            max_blob_bytes=65536,
        )

        self.assertIsNone(rem.coverage_map)
        self.assertEqual(
            rem.failure_reason,
            "Anchor remap failed for: "
            "src/state.py(exemption_or_hunk_mismatch).")

    def test_remap_rejects_out_of_bounds_anchor_and_missing_symbol(
            self) -> None:
        prov, p0, ps1, ps2 = self._make_basic_comment_shift_repo()
        spans = _cand_spans(prov, p0, ps2)

        oob_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=(make_stateful_hunk("src/state.py"),),
            anchors=(make_symbol_anchor("src/state.py", "transition", 99,
                                        100),),
        )
        oob_r = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": oob_disp}),
        )
        ev_oob = B2InterdiffGate().evaluate(oob_r,
                                            commit_provider=prov,
                                            candidate_commit_sha=ps2)
        rem_oob = remap_coverage_map_for_candidate(
            oob_r,
            ev_oob,
            commit_provider=prov,
            candidate_diffs_by_file=spans,
            max_blob_bytes=65536,
        )
        self.assertIsNone(rem_oob.coverage_map)
        self.assertIn("Anchor remap failed", rem_oob.failure_reason)

        bad_sym_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=(make_stateful_hunk(
                "src/state.py",
                pre_removed_lines=(11,),
                post_added_lines=(11, 12),
                old_start=11,
                old_count=1,
                new_start=11,
                new_count=2,
            ),),
            anchors=(make_symbol_anchor("src/state.py", "nonexistent_sym", 9,
                                        13),),
        )
        bad_sym_r = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": bad_sym_disp}),
        )
        ev_bs = B2InterdiffGate().evaluate(bad_sym_r,
                                           commit_provider=prov,
                                           candidate_commit_sha=ps2)
        rem_bs = remap_coverage_map_for_candidate(
            bad_sym_r,
            ev_bs,
            commit_provider=prov,
            candidate_diffs_by_file=spans,
            max_blob_bytes=65536,
        )
        self.assertIsNone(rem_bs.coverage_map)
        self.assertIn("Remapped anchor check failed", rem_bs.failure_reason)

    def test_remap_merged_ring2_and_ring1_hunk_preserves_ring1_without_exemption(
            self) -> None:
        # Merging a preceding exempted ring2 hunk with a ring1 hunk via a
        # comment edit must keep the strictest ring (ring1) and drop exemption.
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("mp0"), make_oid("mps1"), make_oid("mps2")
        base_txt = ("import threading\n"
                    "class S:\n"
                    "    def f(self):\n"
                    "        a = 1\n"
                    "        b = 2\n"
                    "        self.state = 3\n")
        ps1_txt = ("import threading\n"
                   "class S:\n"
                   "    def f(self):\n"
                   "        a = 10\n"
                   "        b = 2\n"
                   "        self.state = 30\n")
        ps2_txt = ("import threading\n"
                   "class S:\n"
                   "    def f(self):\n"
                   "        a = 10\n"
                   "        b = 2  # merge comment\n"
                   "        self.state = 30\n")
        prov.add_commit(p0, {"src/state.py": base_txt})
        prov.add_commit(ps1, {"src/state.py": ps1_txt}, parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": ps2_txt}, parents=(p0,))

        orig_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=(
                make_stateful_hunk(
                    "src/state.py",
                    hunk_index=0,
                    ring="ring2",
                    pre_removed_lines=(4,),
                    post_added_lines=(4,),
                    old_start=4,
                    old_count=1,
                    new_start=4,
                    new_count=1,
                ),
                make_stateful_hunk(
                    "src/state.py",
                    hunk_index=1,
                    ring="ring1",
                    pre_removed_lines=(6,),
                    post_added_lines=(6,),
                    old_start=6,
                    old_count=1,
                    new_start=6,
                    new_count=1,
                ),
            ),
            anchors=(make_symbol_anchor("src/state.py", "f", 3, 6),),
            exemptions=(ApprovedHunkExemption(
                file_path="src/state.py",
                hunk_index=0,
                reason="ring2 local assignment",
                stage2_verified=True,
                ring="ring2",
            ),),
        )
        orig_r = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": orig_disp}),
        )
        ev = B2InterdiffGate().evaluate(orig_r,
                                        commit_provider=prov,
                                        candidate_commit_sha=ps2)
        self.assertTrue(ev.allowed)
        rem = remap_coverage_map_for_candidate(
            orig_r,
            ev,
            commit_provider=prov,
            candidate_diffs_by_file=_cand_spans(prov, p0, ps2),
            max_blob_bytes=65536,
        )
        self.assertIsNotNone(rem.coverage_map, rem.failure_reason)
        disp = rem.coverage_map.get("src/state.py")
        self.assertEqual(len(disp.stateful_hunks), 1)
        self.assertEqual(disp.stateful_hunks[0].ring, "ring1")
        self.assertEqual(disp.exemptions, ())

    def test_remap_wrapped_line_multimap_keeps_split_hunk_ring1(self) -> None:
        # When formatting wraps one origin line across two candidate lines
        # (1-to-many aligned pairs), earlier candidate lines must not be
        # dropped and downgraded to auxiliary.
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("wp0"), make_oid("wps1"), make_oid("wps2")
        base_txt = ("def step(a, b):\n"
                    "    x = a + b\n"
                    "    return x\n")
        ps1_txt = ("def step(a, b):\n"
                   "    x = (a + b)\n"
                   "    return x\n")
        # Candidate splits line 2 into lines 2 and 3; with a lossy dict map,
        # (2, 2) is overwritten by (2, 3), dropping hunk 0 to auxiliary, while
        # keeping only (2, 2) would truncate anchor (1, 2) before hunk 1.
        ps2_txt = ("def step(a, b):\n"
                   "    x = (\n"
                   "        a + b)\n"
                   "    return x\n")
        prov.add_commit(p0, {"src/state.py": base_txt})
        prov.add_commit(ps1, {"src/state.py": ps1_txt}, parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": ps2_txt}, parents=(p0,))
        orig_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=(make_stateful_hunk(
                "src/state.py",
                hunk_index=0,
                ring="ring1",
                pre_removed_lines=(2,),
                post_added_lines=(2,),
                old_start=2,
                old_count=1,
                new_start=2,
                new_count=1,
            ),),
            anchors=(make_symbol_anchor("src/state.py", "step", 1, 2),),
        )
        orig_r = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": orig_disp}),
        )
        cand_diff = ("diff --git a/src/state.py b/src/state.py\n"
                     "--- a/src/state.py\n"
                     "+++ b/src/state.py\n"
                     "@@ -1,0 +2,1 @@\n"
                     "+    x = (\n"
                     "@@ -2,1 +3,1 @@\n"
                     "-    x = a + b\n"
                     "+        a + b)\n")
        spans = parse_unified_diff(cand_diff)
        b2_eval = B2InterdiffEvaluation(
            decision=B2CarryForwardDecision(allowed=True,
                                            origin_parent_sha=p0,
                                            candidate_parent_sha=p0,
                                            hop_count=1),
            origin_commit_sha=ps1,
            candidate_commit_sha=ps2,
            origin_parent_sha=p0,
            candidate_parent_sha=p0,
            file_evaluations=(B2FileEvaluation(
                file_path="src/state.py",
                partition="origin_surface",
                status="normalized_equivalent",
            ),),
            aligned_post_pairs_by_file={"src/state.py": ((1, 1), (2, 2), (2, 3),
                                                         (3, 4))},
        )
        rem = remap_coverage_map_for_candidate(
            orig_r,
            b2_eval,
            commit_provider=prov,
            candidate_diffs_by_file=spans,
            max_blob_bytes=65536,
        )
        self.assertIsNotNone(rem.coverage_map, rem.failure_reason)
        disp = rem.coverage_map.get("src/state.py")
        self.assertEqual([h.ring for h in disp.stateful_hunks],
                         ["ring1", "ring1"])
        self.assertEqual((disp.anchors[0].start_line, disp.anchors[0].end_line),
                         (1, 3))
        self.assertEqual(disp.exemptions, ())


class UploadGateCacheAndPromoteTest(unittest.TestCase):
    """Tests `load_verified_upload_receipt` and `upload_gate_promote`."""

    def _build_b2_dep_drift_fixture(
        self,
        cache: Path,
        *,
        ps2_helper: str = "# benign helper doc\n" + _HELPER_BASE,
    ) -> tuple[InMemoryCommitFileProvider, str, str, str, str, object]:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("dp0"), make_oid("dps1"), make_oid("dps2")
        prov.add_commit(p0, {
            "src/state.py": _STATE_BASE,
            "src/helper.py": _HELPER_BASE,
        })
        prov.add_commit(ps1, {
            "src/state.py": _STATE_PS1,
            "src/helper.py": _HELPER_BASE,
        },
                        parents=(p0,))
        prov.add_commit(ps2, {
            "src/state.py": _STATE_PS1,
            "src/helper.py": ps2_helper,
        },
                        parents=(p0,))
        ps1_r = _make_ps1_receipt(ps1, p0)
        save_commit_receipt(cache, ps1_r)
        cid = "I" + "1" * 40
        origin_deps = compute_origin_deps(prov, ps1_r, UploadGatePolicy())
        record_direct_verified_receipt(cid, cache, ps1_r, origin_deps)
        b2_eval = B2InterdiffGate().evaluate(
            ps1_r,
            commit_provider=prov,
            candidate_commit_sha=ps2,
            origin_stateful_deps=origin_deps,
        )
        promo = promote_and_cache_b2_receipt(
            ps1_r,
            b2_eval,
            swarm_cache_root=cache,
            commit_provider=prov,
            candidate_entries=list_commit_diff_entries(prov, ps2, p0),
            origin_stateful_deps=origin_deps,
            prior_hop_count=0,
            policy=UploadGatePolicy(),
            change_key=cid,
            has_history_record=True,
        )
        carried, err = promo.carried_receipt, promo.failure_reason
        self.assertIsNotNone(carried, err)
        return prov, p0, ps1, ps2, cid, carried

    def test_cache_load_soundness_advisory_blocking_and_forged_stateless(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, c1 = make_oid("cp0"), make_oid("cc1")
            prov.add_commit(p0, {
                "src/state.py": _STATE_BASE,
                "src/helper.py": _HELPER_BASE,
            })
            prov.add_commit(c1, {
                "src/state.py": _STATE_PS1,
                "src/helper.py": _HELPER_BASE,
            },
                            parents=(p0,))

            self.assertEqual(load_verified_upload_receipt(cache, c1),
                             (None, None, None))

            rec = _make_ps1_receipt(c1, p0)
            save_commit_receipt(cache, rec)
            loaded, val, _ = load_verified_upload_receipt(cache,
                                                          c1,
                                                          commit_provider=prov)
            self.assertIsNotNone(loaded)
            self.assertTrue(val.enforce_allowed, val.issues)

            adv = make_formal_proof_receipt(c1,
                                            parent_sha=p0,
                                            verified_mode="advisory_unverified")
            save_commit_receipt(cache, adv)
            _, val_enf, _ = load_verified_upload_receipt(
                cache, c1, state_gate_mode="ENFORCE")
            self.assertFalse(val_enf.enforce_allowed)
            self.assertIn("ADVISORY_UNVERIFIED_REJECTED",
                          [i.code for i in val_enf.issues])
            _, val_adv, _ = load_verified_upload_receipt(
                cache, c1, state_gate_mode="ADVISORY")
            self.assertTrue(val_adv.valid)
            self.assertFalse(val_adv.enforce_allowed)

            blk = make_formal_proof_receipt(
                c1,
                parent_sha=p0,
                coverage_map=rec.coverage_map,
                blocking_finding_count=2,
            )
            save_commit_receipt(cache, blk)
            _, val_blk, _ = load_verified_upload_receipt(
                cache, c1, state_gate_mode="ENFORCE")
            self.assertFalse(val_blk.enforce_allowed)
            self.assertIn("BLOCKING_FINDINGS_PRESENT",
                          [i.code for i in val_blk.issues])

            rpath = resolve_commit_receipt_path(cache, c1)
            raw_obj = json.loads(rpath.read_text(encoding="utf-8"))
            raw_obj["commit_sha"] = make_oid("other_sha")
            rpath.write_text(json.dumps(raw_obj), encoding="utf-8")
            _, val_tamper, _ = load_verified_upload_receipt(cache, c1)
            self.assertFalse(val_tamper.valid)
            self.assertIn("COMMIT_SHA_MISMATCH",
                          [i.code for i in val_tamper.issues])

            # Forged stateless_fast_skip caught by default policy under ENFORCE.
            forged = make_formal_proof_receipt(
                c1, parent_sha=p0, verified_mode="stateless_fast_skip")
            save_commit_receipt(cache, forged)
            _, val_forged, _ = load_verified_upload_receipt(
                cache,
                c1,
                commit_provider=prov,
                expected_parent_sha=p0,
            )
            self.assertFalse(val_forged.enforce_allowed)
            self.assertIn("FAST_SKIP_WITH_STATEFUL_FILES",
                          [i.code for i in val_forged.issues])

    def test_cache_load_screens_uncovered_stateful_files_in_commit_diff(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, c1 = make_oid("up0"), make_oid("uc1")
            prov.add_commit(p0, {
                "src/state.py": _STATE_BASE,
                "src/extra_state.py": _STATE_BASE,
            })
            prov.add_commit(
                c1,
                {
                    "src/state.py": _STATE_PS1,
                    "src/extra_state.py": _STATE_PS1,
                },
                parents=(p0,),
            )
            # Receipt covers only src/state.py, omitting src/extra_state.py!
            save_commit_receipt(cache, _make_ps1_receipt(c1, p0))
            _, val, _ = load_verified_upload_receipt(
                cache, c1, commit_provider=prov, expected_parent_sha=p0)
            self.assertFalse(val.valid)
            self.assertFalse(val.enforce_allowed)
            self.assertIn("ANCHOR_MISSING_FILE_DISPOSITION",
                          [i.code for i in val.issues])

    def test_cache_load_fails_closed_when_b2_origin_missing_or_corrupted(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov, p0, ps1, ps2, _, _ = self._build_b2_dep_drift_fixture(cache)
            ps1_path = resolve_commit_receipt_path(cache, ps1)

            # 1) Corrupted PS1 JSON on disk fails closed with INVALID code.
            ps1_path.write_text("{corrupt", encoding="utf-8")
            _, val_corrupt, _ = load_verified_upload_receipt(
                cache, ps2, commit_provider=prov, expected_parent_sha=p0)
            self.assertFalse(val_corrupt.valid)
            self.assertFalse(val_corrupt.enforce_allowed)
            self.assertIn("B2_ORIGIN_RECEIPT_INVALID",
                          [i.code for i in val_corrupt.issues])

            # 2) Missing PS1 file on disk fails closed with MISSING code.
            ps1_path.unlink()
            _, val_missing, _ = load_verified_upload_receipt(
                cache, ps2, commit_provider=prov, expected_parent_sha=p0)
            self.assertFalse(val_missing.valid)
            self.assertFalse(val_missing.enforce_allowed)
            self.assertIn("B2_ORIGIN_RECEIPT_MISSING",
                          [i.code for i in val_missing.issues])

    def test_b2_cached_receipt_reconciles_comment_only_dep_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov, p0, ps1, ps2, cid, carried = (
                self._build_b2_dep_drift_fixture(cache))
            hist = load_last_verified_formal_receipt(cid, cache)
            self.assertEqual(hist.origin_baseline.origin_commit_sha, ps1)
            self.assertEqual(hist.latest_carried_commit_sha, ps2)
            self.assertEqual(hist.carry_hop_count, 1)

            _, val_hit, _ = load_verified_upload_receipt(
                cache,
                ps2,
                commit_provider=prov,
                expected_parent_sha=p0,
                diff_entries=list_commit_diff_entries(prov, ps2, p0),
            )
            self.assertTrue(val_hit.enforce_allowed, val_hit.issues)

            # Resolve explicit carried origin verifies PS1 hash from cache.
            orig_res = resolve_b2_origin_receipt(
                cache, explicit_origin=carried, max_receipt_bytes=1024 * 1024)
            self.assertEqual(orig_res.direct_origin.commit_sha, ps1)
            self.assertIn(
                "src/helper.py",
                compute_origin_deps(prov, orig_res.direct_origin,
                                    UploadGatePolicy()))
            self.assertEqual(orig_res.prior_hop_count, 1)

            # Tampering PS1 on disk invalidates resolve_b2_origin_receipt.
            ps1_path = resolve_commit_receipt_path(cache, ps1)
            tampered = json.loads(ps1_path.read_text(encoding="utf-8"))
            tampered["formal_scratch_dir"] = "/tampered"
            ps1_path.write_text(json.dumps(tampered), encoding="utf-8")
            self.assertIsNone(
                resolve_b2_origin_receipt(
                    cache,
                    explicit_origin=carried,
                    max_receipt_bytes=1024 * 1024,
                ).direct_origin)
            self.assertIsNone(
                resolve_b2_origin_receipt(
                    cache, change_key=cid,
                    max_receipt_bytes=1024 * 1024).direct_origin)

    def test_b2_cached_dep_drift_rejects_exec_mode_unreadable_and_closure(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov, p0, ps1, ps2, _, _ = self._build_b2_dep_drift_fixture(cache)

            # 1) Executable dependency delta is NOT relaxed.
            prov_exec = InMemoryCommitFileProvider()
            prov_exec.add_commit(p0, {
                "src/state.py": _STATE_BASE,
                "src/helper.py": _HELPER_BASE,
            })
            prov_exec.add_commit(ps1, {
                "src/state.py": _STATE_PS1,
                "src/helper.py": _HELPER_BASE,
            },
                                 parents=(p0,))
            prov_exec.add_commit(
                ps2,
                {
                    "src/state.py": _STATE_PS1,
                    "src/helper.py": "def tag(v):\n    return f'X:{v}'\n",
                },
                parents=(p0,),
            )
            _, val_exec, _ = load_verified_upload_receipt(
                cache,
                ps2,
                commit_provider=prov_exec,
                expected_parent_sha=p0,
                diff_entries=list_commit_diff_entries(prov_exec, ps2, p0),
            )
            self.assertFalse(val_exec.enforce_allowed)
            self.assertIn("B2_DEPENDENCY_DRIFT",
                          [i.code for i in val_exec.issues])

            # 2) Unreadable dependency blob is NOT relaxed.
            prov.mark_read_error(ps2, "src/helper.py")
            _, val_unreadable, _ = load_verified_upload_receipt(
                cache,
                ps2,
                commit_provider=prov,
                expected_parent_sha=p0,
                diff_entries=list_commit_diff_entries(prov, ps2, p0),
            )
            self.assertFalse(val_unreadable.enforce_allowed)
            self.assertIn("B2_DEPENDENCY_DRIFT",
                          [i.code for i in val_unreadable.issues])

            # 3) Mode flip on dependency is NOT relaxed.
            class _ModeFlipDepProvider(InMemoryCommitFileProvider):

                def diff_trees(self, tree_a: str, tree_b: str,
                               **_k: object) -> tuple[TreeDiffEntry, ...]:
                    if tree_a == ps1 and tree_b == ps2:
                        return (TreeDiffEntry("M", "src/helper.py",
                                              "src/helper.py", make_oid("h1"),
                                              make_oid("h2"), "100644",
                                              "100755"),)
                    return super().diff_trees(tree_a, tree_b)

            prov_mode = _ModeFlipDepProvider()
            prov_mode.add_commit(p0, {
                "src/state.py": _STATE_BASE,
                "src/helper.py": _HELPER_BASE,
            })
            prov_mode.add_commit(ps1, {
                "src/state.py": _STATE_PS1,
                "src/helper.py": _HELPER_BASE,
            },
                                 parents=(p0,))
            prov_mode.add_commit(
                ps2,
                {
                    "src/state.py": _STATE_PS1,
                    "src/helper.py": "# benign\n" + _HELPER_BASE,
                },
                parents=(p0,),
            )
            _, val_mode, _ = load_verified_upload_receipt(
                cache,
                ps2,
                commit_provider=prov_mode,
                expected_parent_sha=p0,
                diff_entries=list_commit_diff_entries(prov_mode, ps2, p0),
            )
            self.assertFalse(val_mode.enforce_allowed)
            self.assertIn("B2_DEPENDENCY_DRIFT",
                          [i.code for i in val_mode.issues])

            # 4) Closure drift (new dep added) emits drift_kind="closure" and
            #    is NEVER relaxed.
            prov_closure = InMemoryCommitFileProvider()
            prov_closure.add_commit(p0, {
                "src/state.py": _STATE_BASE,
                "src/helper.py": _HELPER_BASE,
            })
            prov_closure.add_commit(ps1, {
                "src/state.py": _STATE_PS1,
                "src/helper.py": _HELPER_BASE,
            },
                                    parents=(p0,))
            prov_closure.add_commit(
                ps2,
                {
                    "src/state.py": _STATE_PS1,
                    "src/helper.py": "from src import extra\n" + _HELPER_BASE,
                    "src/extra.py": "Z = 1\n",
                },
                parents=(p0,),
            )
            _, val_closure, _ = load_verified_upload_receipt(
                cache,
                ps2,
                commit_provider=prov_closure,
                expected_parent_sha=p0,
                diff_entries=list_commit_diff_entries(prov_closure, ps2, p0),
            )
            self.assertFalse(val_closure.enforce_allowed)
            drift_issues = [
                i for i in val_closure.issues if i.code == "B2_DEPENDENCY_DRIFT"
            ]
            self.assertEqual(len(drift_issues), 1)
            self.assertEqual(drift_issues[0].details.get("drift_kind"),
                             "closure")

    def test_degraded_boundary_cache_and_b2_promotion_preconditions(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, ps1, ps2_notest, ps2_test = (
                make_oid("bp0"),
                make_oid("bps1"),
                make_oid("bps2n"),
                make_oid("bps2t"),
            )
            prov.add_commit(
                p0, {
                    "src/state.py": _STATE_BASE,
                    "tests/state_test.py": "def test_a(): pass\n",
                })
            prov.add_commit(
                ps1,
                {
                    "src/state.py": _STATE_PS1,
                    "tests/state_test.py": "def test_a(): assert 1\n",
                },
                parents=(p0,),
            )
            prov.add_commit(
                ps2_notest,
                {
                    "src/state.py": "# comment\n" + _STATE_PS1,
                    "tests/state_test.py": "def test_a(): pass\n",
                },
                parents=(p0,),
            )
            prov.add_commit(
                ps2_test,
                {
                    "src/state.py": "# comment\n" + _STATE_PS1,
                    "tests/state_test.py": "def test_a(): assert 1\n",
                },
                parents=(p0,),
            )
            deg_rec = make_formal_proof_receipt(
                ps1,
                parent_sha=p0,
                verified_mode="inconclusive_boundary",
                boundary_reason="native kernel mutex outside TLC scope",
                has_commit_boundary_test_delta=True,
            )
            forged_deg = make_formal_proof_receipt(
                ps2_notest,
                parent_sha=p0,
                verified_mode="inconclusive_boundary",
                boundary_reason="native kernel mutex outside TLC scope",
                has_commit_boundary_test_delta=True,
            )
            save_commit_receipt(cache, forged_deg)
            _, val_bad, bcheck_bad = load_verified_upload_receipt(
                cache,
                ps2_notest,
                commit_provider=prov,
                expected_parent_sha=p0,
            )
            self.assertFalse(val_bad.enforce_allowed)
            self.assertFalse(bcheck_bad.passed)
            self.assertIn("MISSING_BOUNDARY_EVIDENCE",
                          [i.code for i in val_bad.issues])

            ev_n = B2InterdiffGate().evaluate(deg_rec,
                                              commit_provider=prov,
                                              candidate_commit_sha=ps2_notest)
            self.assertTrue(ev_n.allowed)
            res_fail = promote_and_cache_b2_receipt(
                deg_rec,
                ev_n,
                swarm_cache_root=cache,
                commit_provider=prov,
                candidate_entries=list_commit_diff_entries(
                    prov, ps2_notest, p0),
                origin_stateful_deps=frozenset(),
                prior_hop_count=0,
                policy=UploadGatePolicy(),
            )
            self.assertIsNone(res_fail.carried_receipt)
            self.assertFalse(res_fail.boundary_check.passed)
            self.assertIn("no test-file delta", res_fail.failure_reason)

            # Passing GREEN RedGreenVerdict bound to exact SHA succeeds; with
            # allow_write_through=False written_path must be None.
            res_rg = promote_and_cache_b2_receipt(
                deg_rec,
                ev_n,
                swarm_cache_root=cache,
                commit_provider=prov,
                candidate_entries=list_commit_diff_entries(
                    prov, ps2_notest, p0),
                origin_stateful_deps=frozenset(),
                prior_hop_count=0,
                policy=UploadGatePolicy(allow_write_through=False),
                red_green_verdict=make_red_green_verdict(ps2_notest),
            )
            self.assertIsNotNone(res_rg.carried_receipt, res_rg.failure_reason)
            self.assertIsNone(res_rg.written_path)
            self.assertTrue(res_rg.boundary_check.red_green_verdict_bound)
            self.assertEqual(
                res_rg.carried_receipt.boundary_evidence_commit_sha, ps2_notest)

            # Non-evidence boundary errors (short reason, wrong SHA, RED
            # verdict) are rejected even when
            # require_boundary_evidence_under_enforce=False.
            relaxed = UploadGatePolicy(
                require_boundary_evidence_under_enforce=False)
            empty_reason_rec = make_formal_proof_receipt(
                ps1,
                parent_sha=p0,
                verified_mode="inconclusive_boundary",
                boundary_reason="",
                has_commit_boundary_test_delta=True,
            )
            ev_t = B2InterdiffGate().evaluate(empty_reason_rec,
                                              commit_provider=prov,
                                              candidate_commit_sha=ps2_test)
            res_empty = promote_and_cache_b2_receipt(
                empty_reason_rec,
                ev_t,
                swarm_cache_root=cache,
                commit_provider=prov,
                candidate_entries=list_commit_diff_entries(prov, ps2_test, p0),
                origin_stateful_deps=frozenset(),
                prior_hop_count=0,
                policy=relaxed,
            )
            self.assertIsNone(res_empty.carried_receipt)
            self.assertIn("BOUNDARY_REASON_TOO_SHORT",
                          [i.code for i in res_empty.boundary_check.issues])

            res_bad_rg = promote_and_cache_b2_receipt(
                deg_rec,
                ev_n,
                swarm_cache_root=cache,
                commit_provider=prov,
                candidate_entries=list_commit_diff_entries(
                    prov, ps2_notest, p0),
                origin_stateful_deps=frozenset(),
                prior_hop_count=0,
                policy=relaxed,
                red_green_verdict=make_red_green_verdict(
                    ps2_notest,
                    phase=RedGreenPhase.RED,
                    status=RedGreenStatus.RED_CONFIRMED,
                    passed=True,
                ),
            )
            c_bad_rg = res_bad_rg.carried_receipt
            bc_bad_rg = res_bad_rg.boundary_check
            self.assertIsNone(c_bad_rg)
            self.assertIn("BOUNDARY_VERDICT_NOT_GREEN",
                          [i.code for i in bc_bad_rg.issues])

    def test_persist_stateless_fast_skip_respects_policy_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            c1, p0 = make_oid("s1"), make_oid("s0")
            m1, p1 = persist_stateless_fast_skip_receipt(
                cache,
                c1,
                p0,
                policy=UploadGatePolicy(write_stateless_markers=False),
            )
            self.assertEqual(m1.verified_mode, "stateless_fast_skip")
            self.assertIsNone(p1)
            _, p2 = persist_stateless_fast_skip_receipt(
                cache, c1, p0, policy=UploadGatePolicy())
            self.assertTrue(p2.is_file())
            self.assertEqual(load_commit_receipt(cache, c1).commit_sha, c1)

    def test_run_commit_spec_hygiene_blocks_empty_spec_and_provider_error(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        root_sha = make_oid("root_stray")
        prov.add_commit(root_sha, {"specs/Empty.tla": ""})
        hyg_out = run_commit_spec_hygiene(prov, root_sha, None)
        self.assertIsNotNone(hyg_out)
        self.assertFalse(hyg_out.passed)
        self.assertFalse(hyg_out.hygiene_ok)
        self.assertIn("specs/Empty.tla", hyg_out.stray_spec_paths)

        class _BoomProvider(InMemoryCommitFileProvider):

            def diff_trees(self, *_a: object, **_k: object) -> tuple:
                raise CommitFileProviderError("git diff-tree crashed")

        hyg_err = run_commit_spec_hygiene(_BoomProvider(), make_oid("boom"),
                                          make_oid("p0"))
        self.assertIsNotNone(hyg_err)
        self.assertFalse(hyg_err.passed)
        self.assertEqual(hyg_err.error_code, "FORMAL_SPEC_HYGIENE_ERROR")

    def test_compute_origin_deps_and_missing_b2_origin_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            c1, p0 = make_oid("c_emp"), make_oid("p_emp")
            empty_rec = make_formal_proof_receipt(
                c1,
                parent_sha=p0,
                verified_mode="stateless_fast_skip",
                coverage_map=ReceiptCoverageMap(),
            )
            self.assertEqual(
                compute_origin_deps(prov, empty_rec, UploadGatePolicy()),
                frozenset(),
            )
            orig_gone = make_formal_proof_receipt(make_oid("gone_ps1"),
                                                  parent_sha=p0)
            missing_carried = build_carried_forward_receipt(
                orig_gone,
                candidate_commit_sha=make_oid("gone_ps2"),
                candidate_parent_sha=p0,
                remapped_coverage_map=orig_gone.coverage_map,
                origin_stateful_deps=(),
            )
            self.assertIsNone(
                resolve_b2_origin_receipt(
                    cache,
                    explicit_origin=missing_carried,
                    max_receipt_bytes=1024 * 1024,
                ).direct_origin)

    def test_load_verified_upload_receipt_fails_closed_on_diff_error(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            p0, boom_sha = make_oid("dp_boom0"), make_oid("dp_boom1")

            class _BoomProvider(InMemoryCommitFileProvider):

                def diff_trees(self, *_a: object, **_k: object) -> tuple:
                    raise CommitFileProviderError("git diff-tree crashed")

            st_rec = make_formal_proof_receipt(
                boom_sha, parent_sha=p0, verified_mode="stateless_fast_skip")
            save_commit_receipt(cache, st_rec)
            r_boom, v_boom, _ = load_verified_upload_receipt(
                cache,
                boom_sha,
                commit_provider=_BoomProvider(),
                expected_parent_sha=p0,
            )
            self.assertIsNotNone(r_boom)
            self.assertFalse(v_boom.valid)
            self.assertFalse(v_boom.enforce_allowed)
            self.assertIn("DIFF_VERIFICATION_ERROR",
                          [i.code for i in v_boom.issues])

    def test_load_verified_upload_receipt_passes_valid_degraded_boundary(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov_b = InMemoryCommitFileProvider()
            bp0, bc1 = make_oid("okbp0"), make_oid("okbc1")
            prov_b.add_commit(bp0, {
                "src/s.py": "x = 1\n",
                "tests/s_test.py": "def test_x(): pass\n",
            })
            prov_b.add_commit(
                bc1,
                {
                    "src/s.py": "x = 2\n",
                    "tests/s_test.py": "def test_x(): assert 1\n",
                },
                parents=(bp0,),
            )
            ok_deg = make_formal_proof_receipt(
                bc1,
                parent_sha=bp0,
                verified_mode="inconclusive_boundary",
                boundary_reason="native syscall boundary covered by unit test",
                has_commit_boundary_test_delta=True,
            )
            save_commit_receipt(cache, ok_deg)
            _, val_ok_deg, bcheck_ok_deg = load_verified_upload_receipt(
                cache, bc1, commit_provider=prov_b, expected_parent_sha=bp0)
            self.assertTrue(val_ok_deg.enforce_allowed, val_ok_deg.issues)
            self.assertTrue(bcheck_ok_deg.passed)

    def test_promote_and_cache_b2_receipt_returns_none_on_remap_failure(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov_b = InMemoryCommitFileProvider()
            bp0 = make_oid("r_bp0")
            prov_b.add_commit(bp0, {"src/s.py": "x = 1\n"})
            bad_origin = make_formal_proof_receipt(
                make_oid("r_ps1"),
                parent_sha=bp0,
                coverage_map=ReceiptCoverageMap(
                    dispositions={
                        "src/s.py":
                            make_file_disposition(
                                "src/s.py",
                                stateful_hunks=(
                                    make_stateful_hunk("src/s.py"),),
                                anchors=(make_symbol_anchor(
                                    "src/s.py", "missing_fn", 1, 2),),
                            )
                    }),
            )
            prov_b.add_commit(bad_origin.commit_sha, {"src/s.py": "x = 2\n"},
                              parents=(bp0,))
            bc2 = make_oid("r_ps2")
            prov_b.add_commit(bc2, {"src/s.py": "# c\nx = 2\n"}, parents=(bp0,))
            ev_bad = B2InterdiffGate().evaluate(bad_origin,
                                                commit_provider=prov_b,
                                                candidate_commit_sha=bc2)
            self.assertTrue(ev_bad.allowed)
            res_none = promote_and_cache_b2_receipt(
                bad_origin,
                ev_bad,
                swarm_cache_root=cache,
                commit_provider=prov_b,
                candidate_entries=list_commit_diff_entries(prov_b, bc2, bp0),
                origin_stateful_deps=frozenset(),
                prior_hop_count=0,
                policy=UploadGatePolicy(),
            )
            self.assertIsNone(res_none.carried_receipt)
            self.assertTrue(res_none.failure_reason)

    def test_exemption_drift_reconciler_rejects_forged_and_exec_tampering(
            self) -> None:
        from dataclasses import replace
        from lib.formal.upload_gate_blobs import (
            is_b2_exemption_drift_token_equivalent,)

        prov = InMemoryCommitFileProvider()
        p0, ps1 = make_oid("ex_p0"), make_oid("ex_ps1")
        ps2_tok, ps2_exec = make_oid("ex_ps2t"), make_oid("ex_ps2e")
        prov.add_commit(p0, {"src/state.py": _STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _STATE_PS1}, parents=(p0,))
        prov.add_commit(ps2_tok, {"src/state.py": "# doc\n" + _STATE_PS1},
                        parents=(p0,))
        prov.add_commit(
            ps2_exec,
            {"src/state.py": _STATE_PS1.replace("closed", "tampered")},
            parents=(p0,),
        )
        orig_hunk = make_stateful_hunk(
            "src/state.py",
            hunk_index=0,
            ring="ring1",
            pre_removed_lines=(11,),
            post_added_lines=(11, 12),
        )
        orig_disp = make_file_disposition(
            "src/state.py",
            stateful_hunks=(orig_hunk,),
            anchors=(make_symbol_anchor("src/state.py", "transition", 9, 13),),
        )
        orig_rec = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": orig_disp}),
        )

        # Forged b2-norm-0 overlapping the shifted origin hunk (lines 12-13)
        # must be rejected even though candidate is token-equivalent.
        forged_overlap = replace(
            orig_disp,
            stateful_hunks=(make_stateful_hunk(
                "src/state.py",
                hunk_index=0,
                ring="auxiliary",
                post_added_lines=(12, 13),
            ),),
            exemptions=(ApprovedHunkExemption(
                file_path="src/state.py",
                hunk_index=0,
                reason="forged",
                stage2_verified=True,
                exemption_id="b2-norm-0",
                ring="auxiliary",
            ),),
        )
        carried_overlap = build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2_tok,
            candidate_parent_sha=p0,
            remapped_coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": forged_overlap}),
        )
        self.assertFalse(
            is_b2_exemption_drift_token_equivalent(
                carried_overlap,
                orig_rec,
                "src/state.py",
                prov,
                max_tokenize_bytes=65536,
            ))

        # Forged non-auxiliary ring2 exemption added without origin match rejected.
        forged_r2 = replace(
            orig_disp,
            stateful_hunks=(make_stateful_hunk(
                "src/state.py",
                hunk_index=0,
                ring="ring2",
                post_added_lines=(1,),
            ),),
            exemptions=(ApprovedHunkExemption(
                file_path="src/state.py",
                hunk_index=0,
                reason="unapproved ring2",
                stage2_verified=True,
                exemption_id="forged-r2",
                ring="ring2",
            ),),
        )
        carried_r2 = build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2_tok,
            candidate_parent_sha=p0,
            remapped_coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": forged_r2}),
        )
        self.assertFalse(
            is_b2_exemption_drift_token_equivalent(
                carried_r2,
                orig_rec,
                "src/state.py",
                prov,
                max_tokenize_bytes=65536,
            ))

        # Legitimate disjoint comment-only b2-norm-0 accepted on token-equiv blob,
        # but rejected on an executable edit commit.
        legit_disp = replace(
            orig_disp,
            stateful_hunks=(
                make_stateful_hunk(
                    "src/state.py",
                    hunk_index=0,
                    ring="auxiliary",
                    post_added_lines=(1,),
                ),
                make_stateful_hunk(
                    "src/state.py",
                    hunk_index=1,
                    ring="ring1",
                    pre_removed_lines=(11,),
                    post_added_lines=(12, 13),
                ),
            ),
            exemptions=(ApprovedHunkExemption(
                file_path="src/state.py",
                hunk_index=0,
                reason="comment only",
                stage2_verified=True,
                exemption_id="b2-norm-0",
                ring="auxiliary",
            ),),
        )
        carried_ok = build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2_tok,
            candidate_parent_sha=p0,
            remapped_coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": legit_disp}),
        )
        self.assertTrue(
            is_b2_exemption_drift_token_equivalent(
                carried_ok,
                orig_rec,
                "src/state.py",
                prov,
                max_tokenize_bytes=65536,
            ))
        carried_exec = build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2_exec,
            candidate_parent_sha=p0,
            remapped_coverage_map=ReceiptCoverageMap(
                dispositions={"src/state.py": legit_disp}),
        )
        self.assertFalse(
            is_b2_exemption_drift_token_equivalent(
                carried_exec,
                orig_rec,
                "src/state.py",
                prov,
                max_tokenize_bytes=65536,
            ))

    def test_exemption_drift_reconciler_rejects_reassigned_origin_exemption_on_ring1(
            self) -> None:
        from dataclasses import replace
        from lib.formal.anchor_text_verifier import build_stateful_hunk_spans

        p1 = ("class Controller:\n"
              "    def update_state(self, x):\n"
              "        self.state = x\n"
              "        return self.state\n"
              "\n"
              "    def format_banner(self, tag):\n"
              "        msg = f'tag={tag}'\n"
              "        return msg\n")
        c1 = p1.replace("self.state = x", "self.state = x + 1").replace(
            "tag={tag}'", "tag={tag}!'")
        c2 = "# harmless comment\n" + c1
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("re_p0"), make_oid("re_ps1"), make_oid("re_ps2")
        prov.add_commit(p0, {"src/ctrl.py": p1})
        prov.add_commit(ps1, {"src/ctrl.py": c1}, parents=(p0,))
        prov.add_commit(ps2, {"src/ctrl.py": c2}, parents=(p0,))

        c1_raw = synthesize_unified_diff(
            prov, p0, ps1, list_commit_diff_entries(prov, ps1, p0))
        c1_hunks = build_stateful_hunk_spans(
            parse_unified_diff(c1_raw)["src/ctrl.py"], default_ring="ring1")
        orig_disp = make_file_disposition(
            "src/ctrl.py",
            stateful_hunks=(c1_hunks[0], replace(c1_hunks[1], ring="ring2")),
            anchors=(make_symbol_anchor("src/ctrl.py", "update_state", 2, 4),),
            exemptions=(ApprovedHunkExemption(
                file_path="src/ctrl.py", hunk_index=1,
                reason="Pure banner text edit", stage2_verified=True,
                exemption_id="ex-log", ring="ring2"),),
        )
        orig_rec = make_formal_proof_receipt(
            ps1, parent_sha=p0,
            coverage_map=ReceiptCoverageMap({"src/ctrl.py": orig_disp}),
        )

        # Forged B2 receipt downgrades origin ring1 hunk (update_state) to ring2,
        # reassigns ex-log onto it, and moves the anchor to format_banner.
        c2_raw = synthesize_unified_diff(
            prov, p0, ps2, list_commit_diff_entries(prov, ps2, p0))
        c2_hunks = build_stateful_hunk_spans(
            parse_unified_diff(c2_raw)["src/ctrl.py"], default_ring="ring1")
        forged_disp = make_file_disposition(
            "src/ctrl.py",
            stateful_hunks=(
                replace(c2_hunks[0], ring="auxiliary"),
                replace(c2_hunks[1], ring="ring2"),
                replace(c2_hunks[2], ring="ring1"),
            ),
            anchors=(make_symbol_anchor("src/ctrl.py", "format_banner", 7, 9),),
            exemptions=(
                ApprovedHunkExemption(
                    file_path="src/ctrl.py", hunk_index=0, reason="B2 comment",
                    stage2_verified=True, exemption_id="b2-norm-0",
                    ring="auxiliary"),
                ApprovedHunkExemption(
                    file_path="src/ctrl.py", hunk_index=1,
                    reason="Pure banner text edit", stage2_verified=True,
                    exemption_id="ex-log", ring="ring2"),
            ),
        )
        forged_b2 = build_carried_forward_receipt(
            orig_rec, candidate_commit_sha=ps2, candidate_parent_sha=p0,
            remapped_coverage_map=ReceiptCoverageMap({"src/ctrl.py": forged_disp}),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            save_commit_receipt(cache, orig_rec)
            save_commit_receipt(cache, forged_b2)
            _, val_res, _ = load_verified_upload_receipt(
                cache, ps2, commit_provider=prov, expected_parent_sha=p0,
                state_gate_mode="ENFORCE")
            self.assertIsNotNone(val_res)
            self.assertFalse(val_res.enforce_allowed)

    def test_exemption_drift_reconciler_rejects_reassigned_exemption_on_identical_blob(
            self) -> None:
        from dataclasses import replace
        from lib.formal.anchor_text_verifier import build_stateful_hunk_spans

        base = ("class Controller:\n"
                "    def update_state(self, x):\n"
                "        self.state = x\n"
                "        return self.state\n"
                "\n"
                "    def format_banner(self, tag):\n"
                "        msg = f'tag={tag}'\n"
                "        return msg\n")
        changed = base.replace("self.state = x", "self.state = x + 1").replace(
            "tag={tag}'", "tag={tag}!'")
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("ri_p0"), make_oid("ri_ps1"), make_oid("ri_ps2")
        prov.add_commit(p0, {"src/ctrl.py": base, "README.md": "v1\n"})
        prov.add_commit(ps1, {"src/ctrl.py": changed, "README.md": "v1\n"},
                        parents=(p0,))
        # PS2 keeps the exact `src/ctrl.py` blob and only edits the README.
        prov.add_commit(ps2, {"src/ctrl.py": changed, "README.md": "v2\n"},
                        parents=(p0,))
        hunks = build_stateful_hunk_spans(
            _cand_spans(prov, p0, ps1)["src/ctrl.py"], default_ring="ring1")
        banner_exemption = ApprovedHunkExemption(
            file_path="src/ctrl.py", hunk_index=1,
            reason="Pure banner text edit", stage2_verified=True,
            exemption_id="ex-log", ring="ring2")
        orig_rec = make_formal_proof_receipt(
            ps1,
            parent_sha=p0,
            coverage_map=ReceiptCoverageMap({
                "src/ctrl.py": make_file_disposition(
                    "src/ctrl.py",
                    stateful_hunks=(hunks[0], replace(hunks[1], ring="ring2")),
                    anchors=(make_symbol_anchor("src/ctrl.py", "update_state",
                                                2, 4),),
                    exemptions=(banner_exemption,),
                )
            }),
        )
        # Forged receipt swaps the rings and moves `ex-log` onto the ring1
        # `update_state` hunk.
        forged_b2 = build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p0,
            remapped_coverage_map=ReceiptCoverageMap({
                "src/ctrl.py": make_file_disposition(
                    "src/ctrl.py",
                    stateful_hunks=(replace(hunks[0], ring="ring2"), hunks[1]),
                    anchors=(make_symbol_anchor("src/ctrl.py", "format_banner",
                                                6, 8),),
                    exemptions=(replace(banner_exemption, hunk_index=0),),
                )
            }),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            save_commit_receipt(cache, orig_rec)
            save_commit_receipt(cache, forged_b2)

            _, val_res, _ = load_verified_upload_receipt(
                cache, ps2, commit_provider=prov, expected_parent_sha=p0,
                state_gate_mode="ENFORCE")

            self.assertFalse(val_res.enforce_allowed)
            self.assertIn("B2_ORIGIN_EXEMPTIONS_MISMATCH",
                          [i.code for i in val_res.issues])

    def test_exemption_drift_reconciler_accepts_unchanged_blob_over_tokenize_cap(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = make_oid("oc_p0"), make_oid("oc_ps1"), make_oid("oc_ps2")
        prov.add_commit(p0, {"src/state.py": _STATE_BASE, "README.md": "v1\n"})
        prov.add_commit(ps1, {"src/state.py": _STATE_PS1, "README.md": "v1\n"},
                        parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": _STATE_PS1, "README.md": "v2\n"},
                        parents=(p0,))
        orig_rec = _make_ring2_exempted_receipt(ps1, p0)
        carried = build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p0,
            remapped_coverage_map=orig_rec.coverage_map,
        )
        tokenize_cap = 16
        self.assertGreater(len(_STATE_PS1.encode("utf-8")), tokenize_cap)

        # The unchanged blob is identified by OID instead of being re-read
        # under the tokenizer cap.
        self.assertTrue(
            is_b2_exemption_drift_token_equivalent(
                carried,
                orig_rec,
                "src/state.py",
                prov,
                max_tokenize_bytes=tokenize_cap,
            ))

    def test_cached_b2_receipt_with_shifted_exemption_passes_stage1(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, ps1, ps2 = (make_oid("se_p0"), make_oid("se_ps1"),
                            make_oid("se_ps2"))
            prov.add_commit(p0, {"src/state.py": _STATE_BASE})
            prov.add_commit(ps1, {"src/state.py": _STATE_PS1}, parents=(p0,))
            prov.add_commit(ps2, {"src/state.py": "# note\n" + _STATE_PS1},
                            parents=(p0,))
            orig_rec = _make_ring2_exempted_receipt(ps1, p0)
            save_commit_receipt(cache, orig_rec)
            promoted = verify_commit_upload_receipt(
                prov, ps2, swarm_cache_root=cache, origin_receipt=orig_rec,
                state_gate_mode="ENFORCE", enforce_hygiene=False)
            self.assertEqual(promoted.status, "b2_carried_forward",
                             promoted.message)
            self.assertTrue(promoted.wrote_through_receipt)

            cached = verify_commit_upload_receipt(
                prov, ps2, swarm_cache_root=cache,
                state_gate_mode="ENFORCE", enforce_hygiene=False)

            self.assertEqual(cached.status, "cached_verified", cached.message)

    def test_reconciled_dep_and_exemption_drift_restores_b2_decision(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, ps1, ps2 = (make_oid("rd_p0"), make_oid("rd_ps1"),
                            make_oid("rd_ps2"))
            prov.add_commit(p0, {
                "src/state.py": _STATE_BASE,
                "src/helper.py": _HELPER_BASE,
            })
            prov.add_commit(ps1, {
                "src/state.py": _STATE_PS1,
                "src/helper.py": _HELPER_BASE,
            },
                            parents=(p0,))
            # PS2 only adds comments: one shifts the exempted hunk, the other
            # changes the dependency blob.
            prov.add_commit(ps2, {
                "src/state.py": "# note\n" + _STATE_PS1,
                "src/helper.py": "# helper doc\n" + _HELPER_BASE,
            },
                            parents=(p0,))
            orig_rec = _make_ring2_exempted_receipt(ps1, p0)
            save_commit_receipt(cache, orig_rec)
            promoted = verify_commit_upload_receipt(
                prov, ps2, swarm_cache_root=cache, origin_receipt=orig_rec,
                state_gate_mode="ENFORCE", enforce_hygiene=False)
            self.assertEqual(promoted.status, "b2_carried_forward",
                             promoted.message)

            _, val_res, _ = load_verified_upload_receipt(
                cache, ps2, commit_provider=prov, expected_parent_sha=p0,
                state_gate_mode="ENFORCE")

            self.assertTrue(val_res.enforce_allowed, val_res.issues)
            self.assertEqual(val_res.issues, ())
            self.assertTrue(val_res.b2_decision.allowed,
                            val_res.b2_decision.invalidation_reason)

    def test_forged_empty_baseline_deps_rejected_by_cached_receipt_validation(
            self) -> None:
        base = "import dep\nclass C:\n    def upd(self, x):\n        self.state = x\n"
        changed = base.replace("self.state = x", "self.state = x + 1")
        prov = InMemoryCommitFileProvider()
        p0, ps1, p2, ps2 = (make_oid("fb_p0"), make_oid("fb_ps1"),
                            make_oid("fb_p2"), make_oid("fb_ps2"))
        prov.add_commit(p0, {"src/ctrl.py": base, "src/dep.py": "VALUE = 1\n"})
        prov.add_commit(ps1, {"src/ctrl.py": changed,
                              "src/dep.py": "VALUE = 1\n"}, parents=(p0,))
        # Upstream deletes the dependency PS1 imported.
        prov.add_commit(p2, {"src/ctrl.py": base}, parents=(p0,))
        prov.add_commit(ps2, {"src/ctrl.py": changed}, parents=(p2,))
        disp = make_file_disposition(
            "src/ctrl.py",
            stateful_hunks=(make_stateful_hunk(
                "src/ctrl.py", old_start=4, old_count=1, new_start=4,
                new_count=1, pre_removed_lines=(4,), post_added_lines=(4,)),),
            anchors=(make_symbol_anchor("src/ctrl.py", "upd", 3, 4),))
        orig_rec = make_formal_proof_receipt(
            ps1, parent_sha=p0,
            coverage_map=ReceiptCoverageMap({"src/ctrl.py": disp}))
        # The forged baseline claims PS1 had no dependencies at all.
        forged_b2 = build_carried_forward_receipt(
            orig_rec,
            candidate_commit_sha=ps2,
            candidate_parent_sha=p2,
            remapped_coverage_map=orig_rec.coverage_map,
            origin_stateful_deps=(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            save_commit_receipt(cache, orig_rec)
            save_commit_receipt(cache, forged_b2)

            _, val_res, _ = load_verified_upload_receipt(
                cache, ps2, commit_provider=prov, expected_parent_sha=p2,
                state_gate_mode="ENFORCE")

            self.assertFalse(val_res.enforce_allowed)
            drift = [i for i in val_res.issues
                     if i.code == "B2_DEPENDENCY_DRIFT"]
            self.assertEqual(len(drift), 1, val_res.issues)
            self.assertEqual(drift[0].details["drift_kind"], "origin_closure")
            self.assertEqual(list(drift[0].details["conflicting_paths"]),
                             ["src/dep.py"])
            self.assertFalse(val_res.b2_decision.allowed)

    def _promote_comment_amend(
        self,
        cache: Path,
        change_key: str,
        *,
        prepare_history: object,
    ) -> object:
        """Promotes a comment-only PS2 after `prepare_history(cache)` ran."""
        prov = InMemoryCommitFileProvider()
        p0, ps1, ps2 = (make_oid("ha_p0"), make_oid("ha_ps1"),
                        make_oid("ha_ps2"))
        prov.add_commit(p0, {"src/state.py": _STATE_BASE})
        prov.add_commit(ps1, {"src/state.py": _STATE_PS1}, parents=(p0,))
        prov.add_commit(ps2, {"src/state.py": "# note\n" + _STATE_PS1},
                        parents=(p0,))
        ps1_r = _make_ps1_receipt(ps1, p0)
        save_commit_receipt(cache, ps1_r)
        origin_deps = compute_origin_deps(prov, ps1_r, UploadGatePolicy())
        record_direct_verified_receipt(change_key, cache, ps1_r, origin_deps)
        b2_eval = B2InterdiffGate().evaluate(ps1_r,
                                             commit_provider=prov,
                                             candidate_commit_sha=ps2,
                                             origin_stateful_deps=origin_deps)
        prepare_history(cache)
        return promote_and_cache_b2_receipt(
            ps1_r,
            b2_eval,
            swarm_cache_root=cache,
            commit_provider=prov,
            candidate_entries=list_commit_diff_entries(prov, ps2, p0),
            origin_stateful_deps=origin_deps,
            prior_hop_count=0,
            policy=UploadGatePolicy(),
            change_key=change_key,
            has_history_record=True,
        )

    def test_promote_propagates_history_security_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            cid = "I" + "2" * 40

            def _swap_history_for_symlink(root: Path) -> None:
                history = resolve_history_path(root, cid)
                decoy = Path(tmp) / "decoy.json"
                decoy.write_text(history.read_text(encoding="utf-8"),
                                 encoding="utf-8")
                history.unlink()
                os.symlink(decoy, history)

            with self.assertRaises(FormalGateError) as err:
                self._promote_comment_amend(
                    cache, cid, prepare_history=_swap_history_for_symlink)

            self.assertEqual(err.exception.error_code,
                             "RECEIPT_SYMLINK_REJECTED")

    def test_promote_tolerates_cleared_history_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            cid = "I" + "3" * 40

            def _clear_history(root: Path) -> None:
                self.assertTrue(clear_last_verified_formal_receipt(cid, root))

            with self.assertLogs("lib.formal.upload_gate_promote",
                                 level="WARNING") as logs:
                promo = self._promote_comment_amend(
                    cache, cid, prepare_history=_clear_history)

            self.assertIsNotNone(promo.carried_receipt, promo.failure_reason)
            self.assertIsNotNone(promo.written_path)
            self.assertEqual(len(logs.output), 1)
            self.assertIn(cid, logs.output[0])
            self.assertIn("MISSING_ORIGIN_HISTORY", logs.output[0])

    def test_promote_logs_history_write_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            cid = "I" + "4" * 40

            with mock.patch(
                    "lib.formal.upload_gate_promote."
                    "advance_carried_forward_receipt",
                    side_effect=OSError("history disk full"),
            ), self.assertLogs("lib.formal.upload_gate_promote",
                               level="WARNING") as logs:
                promo = self._promote_comment_amend(
                    cache, cid, prepare_history=lambda _root: None)

            self.assertIsNotNone(promo.carried_receipt, promo.failure_reason)
            self.assertEqual(len(logs.output), 1)
            self.assertIn(cid, logs.output[0])
            self.assertIn("history disk full", logs.output[0])

    def test_cached_b2_receipt_passes_stage1_for_rebased_added_and_deleted_exempted_files(
            self) -> None:
        from lib.formal.anchor_text_verifier import build_stateful_hunk_spans

        # Case 1: rebased added file with ring2 exemption + comment shift.
        prov_add = InMemoryCommitFileProvider()
        p0, ps1, p2, ps2 = (make_oid("ra_p0"), make_oid("ra_ps1"),
                            make_oid("ra_p2"), make_oid("ra_ps2"))
        new_src = ("class Helper:\n"
                   "    def tag(self, x):\n"
                   "        return f't={x}'\n")
        prov_add.add_commit(p0, {"README.md": "v1\n"})
        prov_add.add_commit(ps1, {"README.md": "v1\n", "src/new_mod.py": new_src},
                            parents=(p0,))
        prov_add.add_commit(p2, {"README.md": "v2\n"}, parents=(p0,))
        prov_add.add_commit(
            ps2, {"README.md": "v2\n", "src/new_mod.py": "# note\n" + new_src},
            parents=(p2,))
        h_add = build_stateful_hunk_spans(
            _cand_spans(prov_add, p0, ps1)["src/new_mod.py"],
            default_ring="ring2")
        orig_add = make_formal_proof_receipt(
            ps1, parent_sha=p0, verified_mode="not_state_mutating",
            coverage_map=ReceiptCoverageMap({
                "src/new_mod.py": make_file_disposition(
                    "src/new_mod.py",
                    disposition_kind="approved_ring2_exemption",
                    proof_mode="not_state_mutating",
                    anchors=(),
                    stateful_hunks=h_add,
                    exemptions=(ApprovedHunkExemption(
                        file_path="src/new_mod.py", hunk_index=0,
                        reason="Pure helper", stage2_verified=True,
                        exemption_id="ex-add", ring="ring2"),),
                )
            }))
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            save_commit_receipt(cache, orig_add)
            promo = verify_commit_upload_receipt(
                prov_add, ps2, swarm_cache_root=cache, origin_receipt=orig_add,
                state_gate_mode="ENFORCE", enforce_hygiene=False)
            self.assertEqual(promo.status, "b2_carried_forward", promo.message)
            cached = verify_commit_upload_receipt(
                prov_add, ps2, swarm_cache_root=cache,
                state_gate_mode="ENFORCE", enforce_hygiene=False)
            self.assertEqual(cached.status, "cached_verified", cached.message)

        # Case 2: rebased deleted file with ring2 exemption + upstream comment shift.
        prov_del = InMemoryCommitFileProvider()
        d_p0, d_ps1, d_p2, d_ps2 = (make_oid("rdl_p0"), make_oid("rdl_ps1"),
                                    make_oid("rdl_p2"), make_oid("rdl_ps2"))
        old_src = "class Old:\n    def f(self):\n        self.x = 1\n"
        prov_del.add_commit(d_p0, {"src/old_mod.py": old_src, "README.md": "v1\n"})
        prov_del.add_commit(d_ps1, {"README.md": "v1\n"}, parents=(d_p0,))
        prov_del.add_commit(
            d_p2,
            {"src/old_mod.py": "# upstream\n" + old_src, "README.md": "v2\n"},
            parents=(d_p0,))
        prov_del.add_commit(d_ps2, {"README.md": "v2\n"}, parents=(d_p2,))
        h_del = build_stateful_hunk_spans(
            _cand_spans(prov_del, d_p0, d_ps1)["src/old_mod.py"],
            default_ring="ring2")
        orig_del = make_formal_proof_receipt(
            d_ps1, parent_sha=d_p0, verified_mode="not_state_mutating",
            coverage_map=ReceiptCoverageMap({
                "src/old_mod.py": make_file_disposition(
                    "src/old_mod.py",
                    disposition_kind="approved_ring2_exemption",
                    proof_mode="not_state_mutating",
                    is_file_deletion=True,
                    anchors=(),
                    stateful_hunks=h_del,
                    exemptions=(ApprovedHunkExemption(
                        file_path="src/old_mod.py", hunk_index=0,
                        reason="Dead code deletion", stage2_verified=True,
                        exemption_id="ex-del", ring="ring2"),),
                )
            }))
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            save_commit_receipt(cache, orig_del)
            promo_del = verify_commit_upload_receipt(
                prov_del, d_ps2, swarm_cache_root=cache, origin_receipt=orig_del,
                state_gate_mode="ENFORCE", enforce_hygiene=False)
            self.assertEqual(promo_del.status, "b2_carried_forward",
                             promo_del.message)
            cached_del = verify_commit_upload_receipt(
                prov_del, d_ps2, swarm_cache_root=cache,
                state_gate_mode="ENFORCE", enforce_hygiene=False)
            self.assertEqual(cached_del.status, "cached_verified",
                             cached_del.message)


if __name__ == "__main__":
    unittest.main()
