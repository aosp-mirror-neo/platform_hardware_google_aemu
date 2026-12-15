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
"""End-to-end and unit tests for `lib.formal.upload_gate` and `commit`."""

from __future__ import annotations

import ast
from pathlib import Path
import tempfile
import unittest

from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from core.architecture_eval import extract_module_policy_markers
from core.architecture_validators import validate_pure_zero_io_module
from core.errors import FormalGateError
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
)
from lib.formal import upload_gate as ug
from lib.formal.anchors import ReceiptCoverageMap
from lib.formal.manifest import VERIFICATION_MANIFEST_PATH
from lib.formal.receipt_cache_io import (
    load_commit_receipt,
    resolve_commit_receipt_path,
    save_commit_receipt,
)
from lib.formal.receipt_history import (
    load_last_verified_formal_receipt,
    record_direct_verified_receipt,
)
from lib.formal.upload_gate import (
    UploadGateCollaborators,
    UploadGatePolicy,
    resolve_effective_policy,
    verify_commit_upload_receipt,
    verify_stack_upload_receipts,
)
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_file_disposition,
    make_formal_proof_receipt,
    make_oid,
    make_red_green_verdict,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.git_repo import TempGitRepo

REPO_ROOT: Path = Path(__file__).absolute().parents[2]

_STATE_V0 = ("import threading\n"
             "\n"
             "class Controller:\n"
             "    def __init__(self):\n"
             "        self._lock = threading.Lock()\n"
             "        self.state = 'idle'\n"
             "\n"
             "    def step(self, nxt):\n"
             "        with self._lock:\n"
             "            self.state = nxt\n"
             "            return self.state\n")

_STATE_V1 = ("import threading\n"
             "\n"
             "class Controller:\n"
             "    def __init__(self):\n"
             "        self._lock = threading.Lock()\n"
             "        self.state = 'idle'\n"
             "\n"
             "    def step(self, nxt):\n"
             "        with self._lock:\n"
             "            if self.state != 'stopped':\n"
             "                self.state = nxt\n"
             "            return self.state\n")


def _commit_msg(subject: str, change_id: str) -> str:
    return (f"{subject}\n\n"
            "Explains the verified change.\n\n"
            "Bug: 580991599\n"
            "Test: bazel test //...\n"
            f"Change-Id: {change_id}\n")


class UploadGateModuleContractTest(unittest.TestCase):
    """Verifies entrypoint markers, pure zero-I/O modules, and exports."""

    def test_entrypoint_marker_exports_and_pure_zero_io_modules(self) -> None:
        self.assertTrue(ug.__GATE_CLOSURE_ENTRYPOINT__)
        for name in ug.__all__:
            self.assertTrue(hasattr(ug, name), f"Missing export {name}")
        for internal in (
                "quote_git_diff_path",
                "RootHygieneProviderAdapter",
                "map_provider_error_to_gate_error",
        ):
            self.assertNotIn(internal, ug.__all__)
        ug_path = REPO_ROOT / "src/lib/formal/upload_gate.py"
        ug_src = ug_path.read_text(encoding="utf-8")
        markers = extract_module_policy_markers(
            ast.parse(ug_src), "src/lib/formal/upload_gate.py")
        self.assertTrue(markers.gate_closure_entrypoint)

        pure_mods = (
            "src/lib/formal/upload_gate_types.py",
            "src/lib/formal/upload_gate_results.py",
            "src/lib/formal/upload_gate_chain.py",
            "src/lib/formal/upload_gate_blobs.py",
            "src/lib/formal/upload_gate_diff.py",
            "src/lib/formal/upload_gate_b2_rebase.py",
            "src/lib/formal/upload_gate_b2_partitions.py",
            "src/lib/formal/upload_gate_b2.py",
            "src/lib/formal/upload_gate_remap.py",
        )
        for rel in pure_mods:
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            mod_markers = extract_module_policy_markers(ast.parse(src), rel)
            self.assertTrue(mod_markers.pure_zero_io, rel)
            self.assertEqual(validate_pure_zero_io_module(src, rel), [], rel)

    def test_resolve_effective_policy_precedence(self) -> None:
        human_adv = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                            state_gate_mode="ADVISORY")
        human_enf = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN,
            can_mutate_remote=False,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        self.assertEqual(
            resolve_effective_policy(None,
                                     actor_policy=None,
                                     state_gate_mode=None).state_gate_mode,
            "ENFORCE",
        )
        self.assertEqual(
            resolve_effective_policy(None,
                                     actor_policy=human_adv,
                                     state_gate_mode=None).state_gate_mode,
            "ADVISORY",
        )
        self.assertEqual(
            resolve_effective_policy(None,
                                     actor_policy=human_enf,
                                     state_gate_mode=None).state_gate_mode,
            "ENFORCE",
        )
        self.assertEqual(
            resolve_effective_policy(None,
                                     actor_policy=human_adv,
                                     state_gate_mode="ENFORCE").state_gate_mode,
            "ENFORCE",
        )
        with self.assertRaises(TypeError):
            resolve_effective_policy(
                None,
                actor_policy="bad",  # type: ignore[arg-type]
                state_gate_mode=None,
            )

    def test_resolve_effective_policy_never_downgrades_enforce_actor_policy(
            self) -> None:
        agent_enf = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        eff = resolve_effective_policy(
            None, actor_policy=agent_enf, state_gate_mode="ADVISORY")
        self.assertEqual(eff.state_gate_mode, "ENFORCE")


class UploadGateRealGitEndToEndTest(unittest.TestCase):
    """End-to-end tests over real `TempGitRepo` + `GitBlobCommitFileProvider`."""

    def test_ps1_ps2_amend_ps3_rebase_write_through_and_exec_rejection(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            cache = Path(tmp) / "swarm"
            cid = "I" + "a" * 40
            rel = "src/测试_🚀_é/controller.py"
            with TempGitRepo(repo_dir) as repo:
                p0 = repo.commit_file(rel, _STATE_V0, "chore: base")
                ps1 = repo.commit_file(rel, _STATE_V1,
                                       _commit_msg("fix: 状态机保护 🚀", cid))

                disp = make_file_disposition(
                    rel,
                    stateful_hunks=(make_stateful_hunk(
                        rel,
                        pre_removed_lines=(10,),
                        post_added_lines=(10, 11),
                        old_start=10,
                        old_count=1,
                        new_start=10,
                        new_count=2,
                    ),),
                    anchors=(make_symbol_anchor(rel, "step", 8, 12),),
                )
                ps1_r = make_formal_proof_receipt(
                    ps1,
                    parent_sha=p0,
                    coverage_map=ReceiptCoverageMap(dispositions={rel: disp}),
                    change_key=cid,
                )
                save_commit_receipt(cache, ps1_r)
                record_direct_verified_receipt(cid, cache, ps1_r, ())

                collab = UploadGateCollaborators(
                    commit_message_provider=lambda sha: repo.git.commit_message(
                        sha, cwd=repo.path))

                # PS2: same-parent amend inserting top comments + inline note.
                repo.create_branch("ps2", start_point=p0, checkout=True)
                ps2_txt = ("# PS2 doc 1\n# PS2 doc 2\n" + _STATE_V1.replace(
                    "self.state = 'idle'", "self.state = 'idle'  # init"))
                ps2 = repo.commit_file(rel, ps2_txt,
                                       _commit_msg("fix: 状态机保护 PS2", cid))
                prov = GitBlobCommitFileProvider(repo.path)
                out_ps2 = verify_commit_upload_receipt(
                    prov,
                    ps2,
                    swarm_cache_root=cache,
                    collaborators=collab,
                )
                self.assertTrue(out_ps2.passed, out_ps2.message)
                self.assertEqual(out_ps2.status, "b2_carried_forward")
                self.assertTrue(out_ps2.wrote_through_receipt)
                self.assertEqual(out_ps2.receipt.origin_commit_sha, ps1)
                self.assertEqual(
                    out_ps2.receipt.b2_carry_forward.carry_decision.hop_count,
                    1,
                )
                self.assertIsNotNone(load_commit_receipt(cache, ps2))

                # Second pass hits the written-through 40-char cache directly!
                out_ps2_hit = verify_commit_upload_receipt(
                    prov, ps2, swarm_cache_root=cache)
                self.assertTrue(out_ps2_hit.passed, out_ps2_hit.message)
                self.assertEqual(out_ps2_hit.status, "cached_verified")
                self.assertFalse(out_ps2_hit.wrote_through_receipt)

                # PS3: rebased onto benign upstream comment commit (p1).
                repo.create_branch("up_benign", start_point=p0, checkout=True)
                repo.commit_file(rel, "# upstream comment\n" + _STATE_V0,
                                 "docs: upstream comment")
                ps3 = repo.commit_file(rel, "# upstream comment\n" + _STATE_V1,
                                       _commit_msg("fix: 状态机保护 PS3", cid))
                prov.clear_caches()
                out_ps3 = verify_commit_upload_receipt(
                    prov,
                    ps3,
                    swarm_cache_root=cache,
                    collaborators=collab,
                )
                self.assertTrue(out_ps3.passed, out_ps3.message)
                self.assertEqual(out_ps3.status, "b2_carried_forward")
                self.assertEqual(out_ps3.receipt.origin_commit_sha, ps1)
                self.assertEqual(
                    out_ps3.receipt.b2_carry_forward.carry_decision.hop_count,
                    2,
                )
                hist = load_last_verified_formal_receipt(cid, cache)
                self.assertEqual(hist.origin_baseline.origin_commit_sha, ps1)
                self.assertEqual(hist.latest_carried_commit_sha, ps3)
                self.assertEqual(hist.carry_hop_count, 2)

                out_ps3_hit = verify_commit_upload_receipt(
                    prov, ps3, swarm_cache_root=cache)
                self.assertTrue(out_ps3_hit.passed, out_ps3_hit.message)
                self.assertEqual(out_ps3_hit.status, "cached_verified")

                # PS4: rebased onto executable upstream edit in stateful file.
                repo.create_branch("up_exec", start_point=p0, checkout=True)
                repo.commit_file(
                    rel,
                    _STATE_V0.replace("'idle'", "'booting'"),
                    "feat: upstream exec change",
                )
                ps4 = repo.commit_file(
                    rel,
                    _STATE_V1.replace("'idle'", "'booting'"),
                    _commit_msg("fix: 状态机保护 PS4", cid),
                )
                prov.clear_caches()
                out_ps4 = verify_commit_upload_receipt(
                    prov,
                    ps4,
                    swarm_cache_root=cache,
                    collaborators=collab,
                )
                self.assertFalse(out_ps4.passed)
                self.assertEqual(out_ps4.status, "blocked")
                self.assertEqual(out_ps4.error_code,
                                 "B2_UPSTREAM_EXECUTABLE_DELTA")

    def test_stack_verification_stateless_write_through_merge_and_shallow(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            cache = Path(tmp) / "swarm"
            with TempGitRepo(repo_dir) as repo:
                base = repo.head_sha()
                c1 = repo.commit_file("docs/notes.md", "# Hello\n",
                                      "docs: add notes")
                c2 = repo.commit_file("src/controller.py", _STATE_V1,
                                      "feat: add controller")
                prov = GitBlobCommitFileProvider(repo.path)

                res_fail = verify_stack_upload_receipts(prov,
                                                        base,
                                                        c2,
                                                        swarm_cache_root=cache)
                self.assertFalse(res_fail.passed)
                self.assertEqual(res_fail.commit_shas, (c1, c2))
                self.assertEqual(res_fail.blocked_commits, (c2,))
                self.assertEqual(res_fail.wrote_through_commits, (c1,))
                self.assertEqual(res_fail.commit_outcomes[0].status,
                                 "stateless_fast_skip")
                self.assertTrue(
                    resolve_commit_receipt_path(cache, c1).is_file())
                with self.assertRaises(FormalGateError):
                    verify_stack_upload_receipts(prov,
                                                 base,
                                                 c2,
                                                 swarm_cache_root=cache,
                                                 raise_on_error=True)

                disp = make_file_disposition(
                    "src/controller.py",
                    stateful_hunks=(make_stateful_hunk(
                        "src/controller.py",
                        pre_removed_lines=(),
                        post_added_lines=tuple(range(1, 13)),
                        old_start=0,
                        old_count=0,
                        new_start=1,
                        new_count=12,
                    ),),
                    anchors=(make_symbol_anchor("src/controller.py", "step", 8,
                                                12),),
                )
                save_commit_receipt(
                    cache,
                    make_formal_proof_receipt(
                        c2,
                        parent_sha=c1,
                        coverage_map=ReceiptCoverageMap(
                            dispositions={"src/controller.py": disp}),
                    ),
                )
                res_ok = verify_stack_upload_receipts(prov,
                                                      base,
                                                      c2,
                                                      swarm_cache_root=cache)
                self.assertTrue(res_ok.passed, res_ok.summary)
                self.assertEqual([o.status for o in res_ok.commit_outcomes],
                                 ["cached_verified", "cached_verified"])

                repo.create_branch("side", start_point=base, checkout=True)
                repo.commit_file("docs/side.md", "side\n", "docs: side")
                repo.git.run_git(["checkout", "-"], cwd=repo.path, check=True)
                repo.git.run_git(
                    ["merge", "--no-ff", "-m", "merge side", "side"],
                    cwd=repo.path,
                    check=True,
                )
                merge_sha = repo.head_sha()
                prov.clear_caches()
                res_mg = verify_stack_upload_receipts(prov,
                                                      base,
                                                      merge_sha,
                                                      swarm_cache_root=cache)
                self.assertFalse(res_mg.passed)
                self.assertEqual(res_mg.error_code, "MERGE_COMMIT_IN_CHAIN")
                with self.assertRaises(FormalGateError) as mg_exc:
                    verify_stack_upload_receipts(prov,
                                                 base,
                                                 merge_sha,
                                                 swarm_cache_root=cache,
                                                 raise_on_error=True)
                self.assertEqual(mg_exc.exception.error_code,
                                 "MERGE_COMMIT_IN_CHAIN")

                (repo.resolve_common_dir() / "shallow").write_text(
                    f"{c2}\n", encoding="utf-8")
                prov.clear_caches()
                res_sh = verify_stack_upload_receipts(prov,
                                                      None,
                                                      c2,
                                                      swarm_cache_root=cache)
                self.assertFalse(res_sh.passed)
                self.assertEqual(res_sh.error_code, "SHALLOW_HISTORY_BOUNDARY")
                self.assertIn("git fetch --unshallow", res_sh.remediation)

    def test_spec_hygiene_blocks_all_stray_extensions_0byte_and_weakened_manifest(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            stray_cases = (
                ("specs/Model.tla", "---- MODULE Model ----\n====\n"),
                ("docs/verification/Model.cfg", "INIT Init\n"),
                ("specs/Proof.lean", "theorem t : True := trivial\n"),
                ("specs/check.smt2", "(check-sat)\n"),
                ("specs/lakefile.toml", 'name = "demo"\n'),
                ("specs/ZeroByte.tla", ""),
            )
            for idx, (path, content) in enumerate(stray_cases):
                with self.subTest(path=path):
                    prov = InMemoryCommitFileProvider()
                    p0 = make_oid(f"hp0_{idx}")
                    c1 = make_oid(f"hc1_{idx}")
                    prov.add_commit(p0, {"README.md": "hi\n"})
                    prov.add_commit(c1, {
                        "README.md": "hi\n",
                        path: content,
                    },
                                    parents=(p0,))
                    out = verify_commit_upload_receipt(
                        prov,
                        c1,
                        swarm_cache_root=cache,
                        state_gate_mode="ADVISORY",
                    )
                    self.assertFalse(out.passed)
                    self.assertFalse(out.hygiene_ok)
                    self.assertEqual(out.error_code,
                                     "FORMAL_SPEC_HYGIENE_ERROR")
                    self.assertIn(path, out.stray_spec_paths)

            prov_m = InMemoryCommitFileProvider()
            mp0, mc1 = make_oid("mp0"), make_oid("mc1")
            prov_m.add_commit(
                mp0,
                {
                    "docs/verification/Spec.tla":
                        "---- MODULE Spec ----\n====\n",
                    VERIFICATION_MANIFEST_PATH:
                        '{"obligations":[{"obligation_id":"s1",'
                        '"spec_path":"docs/verification/Spec.tla"}]}',
                },
            )
            prov_m.add_commit(
                mc1,
                {
                    "docs/verification/Spec.tla":
                        "---- MODULE Spec ----\n====\n",
                    VERIFICATION_MANIFEST_PATH:
                        '{"obligations":[]}',
                },
                parents=(mp0,),
            )
            out_weak = verify_commit_upload_receipt(prov_m,
                                                    mc1,
                                                    swarm_cache_root=cache)
            self.assertFalse(out_weak.passed)
            self.assertFalse(out_weak.hygiene_ok)
            self.assertEqual(out_weak.error_code, "FORMAL_SPEC_HYGIENE_ERROR")


class UploadGateCommitStagesTest(unittest.TestCase):
    """Focused AAA tests for `verify_commit_upload_receipt` stages."""

    def _state_repo(self) -> tuple[InMemoryCommitFileProvider, str, str, str]:
        prov = InMemoryCommitFileProvider()
        p0, c1, c2 = make_oid("ap0"), make_oid("ac1"), make_oid("ac2")
        prov.add_commit(p0, {"src/state.py": _STATE_V0})
        prov.add_commit(c1, {"src/state.py": _STATE_V1}, parents=(p0,))
        prov.add_commit(c2, {"src/state.py": "# note\n" + _STATE_V1},
                        parents=(p0,))
        return prov, p0, c1, c2

    def test_corrupt_receipt_json_blocks_enforce_and_skips_advisory(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov, _, c1, _ = self._state_repo()
            rpath = resolve_commit_receipt_path(cache, c1)
            rpath.parent.mkdir(parents=True, exist_ok=True)
            rpath.write_text("{corrupt", encoding="utf-8")

            out_enf = verify_commit_upload_receipt(prov,
                                                   c1,
                                                   swarm_cache_root=cache,
                                                   state_gate_mode="ENFORCE")
            self.assertFalse(out_enf.passed)
            self.assertEqual(out_enf.error_code, "INVALID_RECEIPT_JSON")

            out_adv = verify_commit_upload_receipt(prov,
                                                   c1,
                                                   swarm_cache_root=cache,
                                                   state_gate_mode="ADVISORY")
            self.assertTrue(out_adv.passed)
            self.assertEqual(out_adv.status, "advisory_skipped")
            self.assertEqual(out_adv.verified_mode, "advisory_unverified")

    def test_degraded_boundary_b2_requires_evidence_or_green_verdict(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov, p0, c1, c2 = self._state_repo()
            deg_origin = make_formal_proof_receipt(
                c1,
                parent_sha=p0,
                verified_mode="inconclusive_boundary",
                boundary_reason="external native FFI lock outside solver",
                has_commit_boundary_test_delta=True,
            )
            out_blk = verify_commit_upload_receipt(
                prov, c2, swarm_cache_root=cache, origin_receipt=deg_origin)
            self.assertFalse(out_blk.passed)
            self.assertEqual(out_blk.error_code, "MISSING_BOUNDARY_EVIDENCE")

            out_ok = verify_commit_upload_receipt(
                prov,
                c2,
                swarm_cache_root=cache,
                origin_receipt=deg_origin,
                policy=UploadGatePolicy(allow_write_through=False),
                collaborators=UploadGateCollaborators(
                    red_green_provider=make_red_green_verdict),
            )
            self.assertTrue(out_ok.passed, out_ok.message)
            self.assertEqual(out_ok.status, "b2_carried_forward")
            self.assertEqual(out_ok.verified_mode, "inconclusive_boundary")
            self.assertFalse(out_ok.wrote_through_receipt)

    def test_cached_advisory_receipt_blocks_enforce_and_passes_advisory(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov, p0, _, _ = self._state_repo()
            c3 = make_oid("ac3")
            prov.add_commit(c3, {"src/state.py": _STATE_V1}, parents=(p0,))
            save_commit_receipt(
                cache,
                make_formal_proof_receipt(c3,
                                          parent_sha=p0,
                                          verified_mode="advisory_unverified"),
            )
            out_enf = verify_commit_upload_receipt(prov,
                                                   c3,
                                                   swarm_cache_root=cache,
                                                   state_gate_mode="ENFORCE")
            self.assertFalse(out_enf.passed)
            self.assertEqual(out_enf.error_code, "ADVISORY_UNVERIFIED_REJECTED")
            out_adv = verify_commit_upload_receipt(prov,
                                                   c3,
                                                   swarm_cache_root=cache,
                                                   state_gate_mode="ADVISORY")
            self.assertTrue(out_adv.passed)
            self.assertEqual(out_adv.status, "advisory_skipped")

    def test_b2_origin_dependency_error_blocks_with_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"

            class _FailDepProvider(InMemoryCommitFileProvider):

                def stateful_dependency_paths(self, commit_sha: str,
                                              changed_paths: object,
                                              **kwargs: object):
                    del commit_sha, changed_paths, kwargs
                    raise CommitFileProviderError("origin dep failed")

            prov = _FailDepProvider()
            mp0, mps1, mps2 = (make_oid("mp0"), make_oid("mps1"),
                               make_oid("mps2"))
            prov.add_commit(mp0, {"src/state.py": _STATE_V0})
            prov.add_commit(mps1, {"src/state.py": _STATE_V1}, parents=(mp0,))
            prov.add_commit(mps2, {"src/state.py": "# c\n" + _STATE_V1},
                            parents=(mp0,))
            orig_m = make_formal_proof_receipt(
                mps1,
                parent_sha=mp0,
                coverage_map=ReceiptCoverageMap(
                    dispositions={
                        "src/state.py":
                            make_file_disposition(
                                "src/state.py",
                                stateful_hunks=(make_stateful_hunk(
                                    "src/state.py",
                                    pre_removed_lines=(),
                                    post_added_lines=(9, 10),
                                ),),
                                anchors=(make_symbol_anchor(
                                    "src/state.py", "step", 8, 12),),
                            )
                    }),
            )
            out_err = verify_commit_upload_receipt(
                prov,
                mps2,
                swarm_cache_root=cache,
                origin_receipt=orig_m,
                state_gate_mode="ENFORCE",
            )
            self.assertFalse(out_err.passed)
            self.assertIn("origin dep failed", out_err.message)

    def test_forged_empty_history_origin_deps_cannot_bypass_deleted_dep(
            self) -> None:
        p1 = "import dep\nclass C:\n    def upd(self, x):\n        self.state = x\n"
        c1 = "import dep\nclass C:\n    def upd(self, x):\n        self.state = x + 1\n"
        prov = InMemoryCommitFileProvider()
        p0, ps1, p2, ps2 = (make_oid("fd_p0"), make_oid("fd_ps1"),
                            make_oid("fd_p2"), make_oid("fd_ps2"))
        prov.add_commit(p0, {"src/ctrl.py": p1, "src/dep.py": "VALUE = 1\n"})
        prov.add_commit(ps1, {"src/ctrl.py": c1, "src/dep.py": "VALUE = 1\n"},
                        parents=(p0,))
        prov.add_commit(p2, {"src/ctrl.py": p1}, parents=(p0,))
        prov.add_commit(ps2, {"src/ctrl.py": c1}, parents=(p2,))

        hunk = make_stateful_hunk(
            "src/ctrl.py", old_start=4, old_count=1, new_start=4, new_count=1,
            pre_removed_lines=(4,), post_added_lines=(4,))
        disp = make_file_disposition(
            "src/ctrl.py", stateful_hunks=(hunk,),
            anchors=(make_symbol_anchor("src/ctrl.py", "upd", 3, 4),))
        orig = make_formal_proof_receipt(
            ps1, parent_sha=p0,
            coverage_map=ReceiptCoverageMap({"src/ctrl.py": disp}))
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            cid = "I" + "a" * 40
            save_commit_receipt(cache, orig)
            # Tampered history omits real PS1 dependency src/dep.py.
            record_direct_verified_receipt(cid, cache, orig, stateful_deps=())
            out = verify_commit_upload_receipt(
                prov, ps2, swarm_cache_root=cache, change_key=cid,
                state_gate_mode="ENFORCE", enforce_hygiene=False)
            self.assertFalse(out.passed)


if __name__ == "__main__":
    unittest.main()
