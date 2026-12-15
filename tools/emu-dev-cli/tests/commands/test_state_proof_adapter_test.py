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
"""Unit tests for `StateProofReceiptCheck` and `pre_upload_checks` wiring."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.gerrit.stack.pre_upload import StackPreUploadCommand
from commands.gerrit.stack.pre_upload_checks import (
    CHECK_NAMES,
    CHECK_STATE_PROOF_RECEIPT,
    StateProofReceiptCheck,
    default_pre_upload_checks,
)
from commands.gerrit.stack.pre_upload_types import (
    CHECK_FORMAL_SPEC_HYGIENE,
    PreUploadArgs,
    PreUploadTarget,
    Severity,
)
from commands.gerrit.stack.state_proof_adapter import default_swarm_cache_root
from core.actor_policy import ActorKind, ActorPolicy, StateGateMode
from core.context import ExecutionContext
from core.errors import ExitCode
from core.git import ProdGitService
from lib.formal.anchors import ReceiptCoverageMap
from lib.formal.manifest import VERIFICATION_MANIFEST_PATH
from lib.formal.receipt_cache_io import save_commit_receipt
from lib.formal.receipt_schema import REVIEW_SWARM_SUBDIR
from lib.formal.upload_gate import (
    SWARM_REMEDIATION,
    UploadGateCollaborators,
    UploadGatePolicy,
)
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    isolate_state_proof_check,
    make_file_disposition,
    make_formal_proof_receipt,
    make_oid,
    make_red_green_verdict,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.git_repo import TempGitRepo

_STATE_BASE = ("import threading\n"
               "class S:\n"
               "    def __init__(self):\n"
               "        self._lock = threading.Lock()\n"
               "        self.v = 0\n"
               "    def inc(self):\n"
               "        with self._lock:\n"
               "            self.v += 1\n")

_STATE_MOD = ("import threading\n"
              "class S:\n"
              "    def __init__(self):\n"
              "        self._lock = threading.Lock()\n"
              "        self.v = 0\n"
              "    def inc(self):\n"
              "        with self._lock:\n"
              "            self.v += 2\n")

_BASE_MANIFEST = (
    '{"obligations":[{"obligation_id":"a1",'
    '"spec_path":"docs/verification/A.tla"}]}')
_BASE_SPEC = "---- MODULE A ----\n====\n"


def _target(
    commit: str,
    *,
    repo_root: Path | None = None,
    message: str = "feat: ok\n\nBody.\n\nBug: 1\nTest: unit\n",
) -> PreUploadTarget:
    return PreUploadTarget(
        label=commit[:7] if commit else "working tree",
        commit=commit,
        commit_message=message,
        files=(),
        is_goldfish=False,
        repo_root=repo_root,
    )


def _base_files(state_src: str = _STATE_BASE, **extra: str) -> dict[str, str]:
    files = {
        "src/s.py": state_src,
        "docs/verification/A.tla": _BASE_SPEC,
        VERIFICATION_MANIFEST_PATH: _BASE_MANIFEST,
    }
    files.update(extra)
    return files


class StateProofAdapterTest(unittest.TestCase):
    """Covers `StateProofReceiptCheck` and `pre_upload_checks` registration."""

    def setUp(self) -> None:
        self.resolve_actor_policy = isolate_state_proof_check(self)

    def _stateful_repo(self) -> tuple[InMemoryCommitFileProvider, str]:
        """Returns a provider and a stateful commit that has no receipt."""
        prov = InMemoryCommitFileProvider()
        p0, c_state = make_oid("p0"), make_oid("c_state")
        prov.add_commit(p0, _base_files())
        prov.add_commit(c_state, _base_files(_STATE_MOD), parents=(p0,))
        return prov, c_state

    def test_registered_in_default_checks_and_default_cache_root(self) -> None:
        self.assertIn(CHECK_STATE_PROOF_RECEIPT, CHECK_NAMES)
        self.assertTrue(
            any(isinstance(c, StateProofReceiptCheck)
                for c in default_pre_upload_checks()))
        self.assertEqual(default_swarm_cache_root().name, REVIEW_SWARM_SUBDIR)

    def test_skip_reason_for_working_tree_and_missing_git_checkout(
            self) -> None:
        chk = StateProofReceiptCheck()
        self.assertIn("working-tree", chk.skip_reason(_target("")))
        self.assertEqual(chk.run(_target("")), [])
        self.assertIn(
            "no on-disk git repository",
            chk.skip_reason(
                _target(make_oid("c"), repo_root=Path("/nonexistent/repo"))),
        )
        self.assertIn("no on-disk git repository",
                      chk.skip_reason(_target(make_oid("c"), repo_root=None)))
        prov = InMemoryCommitFileProvider()
        chk_inj = StateProofReceiptCheck(commit_provider=prov)
        self.assertEqual(chk_inj.skip_reason(_target(make_oid("c"))), "")

    def test_stateless_commit_emits_no_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prov = InMemoryCommitFileProvider()
            p0, c_doc = make_oid("p0"), make_oid("c_doc")
            prov.add_commit(p0, _base_files())
            prov.add_commit(
                c_doc,
                _base_files(**{"docs/readme.md": "hello 测试 🚀\n"}),
                parents=(p0,),
            )
            enf = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=Path(tmp) / "swarm",
                state_gate_mode="ENFORCE",
            )
            self.assertEqual(enf.run(_target(c_doc)), [])

    def test_stateful_commit_without_receipt_blocks_enforce_and_warns_advisory(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, c_state = make_oid("p0"), make_oid("c_state")
            prov.add_commit(p0, _base_files())
            prov.add_commit(c_state, _base_files(_STATE_MOD), parents=(p0,))

            enf = StateProofReceiptCheck(commit_provider=prov,
                                         swarm_cache_root=cache,
                                         state_gate_mode="ENFORCE")
            adv = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=cache,
                actor_policy=ActorPolicy.for_testing(
                    actor_kind=ActorKind.HUMAN, state_gate_mode="ADVISORY"),
            )

            enf_f = enf.run(_target(c_state))
            self.assertEqual(len(enf_f), 1)
            self.assertEqual(enf_f[0].severity, Severity.ERROR)
            self.assertEqual(enf_f[0].path, "src/s.py")
            self.assertEqual(enf_f[0].remediation, SWARM_REMEDIATION)
            self.assertIn("MISSING_FORMAL_PROOF_RECEIPT", enf_f[0].message)

            adv_f = adv.run(_target(c_state))
            self.assertEqual(len(adv_f), 1)
            self.assertEqual(adv_f[0].severity, Severity.WARNING)
            self.assertEqual(adv_f[0].path, "src/s.py")
            self.assertEqual(adv_f[0].remediation, SWARM_REMEDIATION)

    def test_stray_spec_and_weakened_manifest_emit_error_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prov = InMemoryCommitFileProvider()
            p0, c_stray, c_weak = (make_oid("p0"), make_oid("c_stray"),
                                   make_oid("c_weak"))
            prov.add_commit(p0, _base_files())
            prov.add_commit(
                c_stray,
                _base_files(
                    **{"stray/Bad.tla": "---- MODULE Bad ----\n====\n"}),
                parents=(p0,),
            )
            prov.add_commit(
                c_weak,
                _base_files(**{VERIFICATION_MANIFEST_PATH: '{"obligations":[]}'}),
                parents=(p0,),
            )
            enf = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=Path(tmp) / "swarm",
                state_gate_mode="ENFORCE",
            )
            stray_f = enf.run(_target(c_stray))
            self.assertEqual(len(stray_f), 1)
            self.assertEqual(stray_f[0].severity, Severity.ERROR)
            self.assertEqual(stray_f[0].path, "stray/Bad.tla")

            weak_f = enf.run(_target(c_weak))
            self.assertEqual(len(weak_f), 1)
            self.assertEqual(weak_f[0].severity, Severity.ERROR)

    def _unverifiable_history_repo(
            self) -> tuple[InMemoryCommitFileProvider, str, str]:
        """Returns a provider with a merge commit and a shallow-graft commit."""
        prov = InMemoryCommitFileProvider()
        p0, c_side = make_oid("p0"), make_oid("c_side")
        c_merge, c_shallow = make_oid("c_merge"), make_oid("c_shallow")
        prov.add_commit(p0, _base_files())
        prov.add_commit(c_side, _base_files(), parents=(p0,))
        prov.add_commit(c_merge, _base_files(), parents=(p0, c_side))
        prov.add_commit(c_shallow,
                        _base_files(),
                        parents=(),
                        shallow_graft=True)
        return prov, c_merge, c_shallow

    def test_merge_and_shallow_graft_emit_error_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prov, c_merge, c_shallow = self._unverifiable_history_repo()
            enf = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=Path(tmp) / "swarm",
                state_gate_mode="ENFORCE",
            )
            mg_f = enf.run(_target(c_merge))
            self.assertEqual(len(mg_f), 1)
            self.assertEqual(mg_f[0].severity, Severity.ERROR)
            self.assertIn("MERGE_COMMIT_IN_CHAIN", mg_f[0].message)
            sh_f = enf.run(_target(c_shallow))
            self.assertEqual(len(sh_f), 1)
            self.assertEqual(sh_f[0].severity, Severity.ERROR)
            self.assertIn("SHALLOW_HISTORY_BOUNDARY", sh_f[0].message)
            self.assertIn("git fetch --unshallow", sh_f[0].remediation)

    def test_merge_and_shallow_graft_warn_under_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prov, c_merge, c_shallow = self._unverifiable_history_repo()
            adv = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=Path(tmp) / "swarm",
                state_gate_mode="ADVISORY",
            )
            mg_f = adv.run(_target(c_merge))
            self.assertEqual(len(mg_f), 1)
            self.assertEqual(mg_f[0].severity, Severity.WARNING)
            self.assertIn("MERGE_COMMIT_IN_CHAIN", mg_f[0].message)
            sh_f = adv.run(_target(c_shallow))
            self.assertEqual(len(sh_f), 1)
            self.assertEqual(sh_f[0].severity, Severity.WARNING)
            self.assertIn("SHALLOW_HISTORY_BOUNDARY", sh_f[0].message)
            self.assertIn("git fetch --unshallow", sh_f[0].remediation)

    def test_security_gate_error_blocks_under_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prov = InMemoryCommitFileProvider()
            p0, c_doc = make_oid("sec_p0"), make_oid("sec_doc")
            prov.add_commit(p0, _base_files())
            prov.add_commit(c_doc,
                            _base_files(**{"docs/readme.md": "ok\n"}),
                            parents=(p0,))
            real_cache = Path(tmp) / "real"
            real_cache.mkdir()
            linked_cache = Path(tmp) / "link"
            os.symlink(real_cache, linked_cache)
            adv = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=linked_cache,
                state_gate_mode="ADVISORY",
            )
            findings = adv.run(_target(c_doc))
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertIn("RECEIPT_SYMLINK_REJECTED", findings[0].message)

    def test_security_gate_error_blocks_stateful_commit_under_advisory(
            self) -> None:
        prov, c_state = self._stateful_repo()
        with tempfile.TemporaryDirectory() as tmp:
            real_cache = Path(tmp) / "real"
            real_cache.mkdir()
            linked_cache = Path(tmp) / "link"
            os.symlink(real_cache, linked_cache)
            adv = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=linked_cache,
                state_gate_mode="ADVISORY",
            )
            findings = adv.run(_target(c_state))
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertIn("RECEIPT_SYMLINK_REJECTED", findings[0].message)

            # Stateless commit with write_stateless_markers=False still blocks.
            p0, c_doc = make_oid("sec_st_p0"), make_oid("sec_st_doc")
            prov_st = InMemoryCommitFileProvider()
            prov_st.add_commit(p0, _base_files())
            prov_st.add_commit(c_doc,
                               _base_files(**{"docs/readme.md": "ok\n"}),
                               parents=(p0,))
            adv_no_marker = StateProofReceiptCheck(
                commit_provider=prov_st,
                swarm_cache_root=linked_cache,
                policy=UploadGatePolicy(state_gate_mode="ADVISORY",
                                        write_stateless_markers=False),
            )
            st_findings = adv_no_marker.run(_target(c_doc))
            self.assertEqual(len(st_findings), 1)
            self.assertEqual(st_findings[0].severity, Severity.ERROR)
            self.assertIn("RECEIPT_SYMLINK_REJECTED", st_findings[0].message)

    def test_supplied_gate_mode_or_policy_never_downgrades_enforce_actor(
            self) -> None:
        agent_enf = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        prov, c_state = self._stateful_repo()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            # A resolved ENFORCE actor wins over a weaker supplied mode/policy.
            self.resolve_actor_policy.return_value = agent_enf
            weaker_requests = (
                {"state_gate_mode": "ADVISORY"},
                {"policy": UploadGatePolicy(state_gate_mode="ADVISORY")},
            )
            for request in weaker_requests:
                self.resolve_actor_policy.reset_mock()
                chk = StateProofReceiptCheck(commit_provider=prov,
                                             swarm_cache_root=cache,
                                             **request)
                findings = chk.run(_target(c_state))
                self.resolve_actor_policy.assert_called_once_with()
                self.assertEqual([f.severity for f in findings],
                                 [Severity.ERROR], request)

            # An injected ENFORCE actor needs no host resolution.
            self.resolve_actor_policy.reset_mock()
            injected = StateProofReceiptCheck(commit_provider=prov,
                                              swarm_cache_root=cache,
                                              actor_policy=agent_enf,
                                              state_gate_mode="ADVISORY")
            self.assertEqual(
                [f.severity for f in injected.run(_target(c_state))],
                [Severity.ERROR])
            self.resolve_actor_policy.assert_not_called()

    def test_supplied_enforce_mode_or_policy_narrows_advisory_actor(
            self) -> None:
        human_adv = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                            state_gate_mode="ADVISORY")
        prov, c_state = self._stateful_repo()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            expected = (
                ({"state_gate_mode": "ADVISORY"}, Severity.WARNING),
                ({"policy": UploadGatePolicy(state_gate_mode="ADVISORY")},
                 Severity.WARNING),
                ({"state_gate_mode": "ENFORCE"}, Severity.ERROR),
                # A supplied policy keeps its own (default ENFORCE) mode.
                ({"policy": UploadGatePolicy()}, Severity.ERROR),
            )
            for request, severity in expected:
                chk = StateProofReceiptCheck(commit_provider=prov,
                                             swarm_cache_root=cache,
                                             actor_policy=human_adv,
                                             **request)
                self.assertEqual(
                    [f.severity for f in chk.run(_target(c_state))],
                    [severity], request)

    def test_default_checks_report_stray_spec_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with TempGitRepo(Path(tmp) / "repo") as repo:
                repo.commit_file(
                    "stray/Bad.tla",
                    "---- MODULE Bad ----\n====\n",
                    "fix: Add spec\n\nBody.\n\nBug: 1\nTest: unit\n"
                    f"Change-Id: I{'1' * 40}\n",
                )
                ctx = ExecutionContext.for_testing(
                    str(repo.path),
                    services={"git_service": ProdGitService()},
                )
                res = StackPreUploadCommand().execute(
                    PreUploadArgs(repo=str(repo.path),
                                  commit="HEAD",
                                  checks=(CHECK_FORMAL_SPEC_HYGIENE,
                                          CHECK_STATE_PROOF_RECEIPT)),
                    ctx,
                )
                findings = res.data.targets[0].findings
                # `FormalSpecSyncCheck` owns spec hygiene; the default
                # `StateProofReceiptCheck` must not report it a second time.
                self.assertEqual([f.check for f in findings],
                                 [CHECK_FORMAL_SPEC_HYGIENE])
                self.assertEqual(findings[0].path, "stray/Bad.tla")

    def test_cached_verified_receipt_passes_and_bad_anchor_attributes_path(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, c_state = make_oid("p0"), make_oid("c_state")
            prov.add_commit(p0, _base_files())
            prov.add_commit(c_state, _base_files(_STATE_MOD), parents=(p0,))
            enf = StateProofReceiptCheck(commit_provider=prov,
                                         swarm_cache_root=cache,
                                         state_gate_mode="ENFORCE")

            hunk = make_stateful_hunk(
                "src/s.py",
                pre_removed_lines=(8,),
                post_added_lines=(8,),
                old_start=8,
                old_count=1,
                new_start=8,
                new_count=1,
            )
            good_disp = make_file_disposition(
                "src/s.py",
                stateful_hunks=(hunk,),
                anchors=(make_symbol_anchor("src/s.py", "inc", 6, 8),),
            )
            save_commit_receipt(
                cache,
                make_formal_proof_receipt(
                    c_state,
                    parent_sha=p0,
                    coverage_map=ReceiptCoverageMap(
                        dispositions={"src/s.py": good_disp}),
                ),
            )
            self.assertEqual(enf.run(_target(c_state)), [])

            bad_disp = make_file_disposition(
                "src/s.py",
                stateful_hunks=(hunk,),
                anchors=(make_symbol_anchor("src/s.py", "missing_fn", 6, 8),),
            )
            save_commit_receipt(
                cache,
                make_formal_proof_receipt(
                    c_state,
                    parent_sha=p0,
                    coverage_map=ReceiptCoverageMap(
                        dispositions={"src/s.py": bad_disp}),
                ),
            )
            bad_f = enf.run(_target(c_state))
            self.assertEqual(len(bad_f), 1)
            self.assertEqual(bad_f[0].severity, Severity.ERROR)
            self.assertEqual(bad_f[0].path, "src/s.py")

    def test_default_actor_policy_and_collaborators_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, c1, c2 = make_oid("p0"), make_oid("c1"), make_oid("c2")
            prov.add_commit(p0, _base_files())
            prov.add_commit(c1, _base_files(_STATE_MOD), parents=(p0,))
            prov.add_commit(c2,
                            _base_files("# comment\n" + _STATE_MOD),
                            parents=(p0,))

            default_chk = StateProofReceiptCheck(commit_provider=prov,
                                                 swarm_cache_root=cache)
            human_pol = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN,
                                                state_gate_mode="ADVISORY")
            with mock.patch(
                    "commands.gerrit.stack.state_proof_adapter."
                    "resolve_actor_policy",
                    return_value=human_pol,
            ) as mock_res:
                f_hum = default_chk.run(_target(c1))
            mock_res.assert_called_once_with()
            self.assertEqual(f_hum[0].severity, Severity.WARNING)

            # Collaborators (red_green_provider) forward into upload_gate.
            deg_origin = make_formal_proof_receipt(
                c1,
                parent_sha=p0,
                verified_mode="inconclusive_boundary",
                boundary_reason="external native mutex outside solver",
                has_commit_boundary_test_delta=True,
                coverage_map=ReceiptCoverageMap(
                    dispositions={
                        "src/s.py":
                            make_file_disposition(
                                "src/s.py",
                                disposition_kind="degraded_boundary",
                                proof_mode="inconclusive_boundary",
                                anchors=(),
                                boundary_reason="external native mutex",
                            )
                    }),
            )
            b2_chk = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=cache,
                state_gate_mode="ENFORCE",
                origin_receipt=deg_origin,
                collaborators=UploadGateCollaborators(
                    red_green_provider=make_red_green_verdict),
            )
            self.assertEqual(b2_chk.run(_target(c2)), [])

    def test_preserves_caller_injected_commit_message_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, c1, c2 = make_oid("p0"), make_oid("c1"), make_oid("c2")
            prov.add_commit(p0, _base_files())
            prov.add_commit(c1, _base_files(_STATE_MOD), parents=(p0,))
            prov.add_commit(c2,
                            _base_files("# doc\n" + _STATE_MOD),
                            parents=(p0,))
            called_shas: list[str] = []

            def _custom_msg_provider(sha: str) -> str:
                called_shas.append(sha)
                return f"fix: custom\n\nChange-Id: I{'9' * 40}\n"

            chk = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=cache,
                state_gate_mode="ENFORCE",
                collaborators=UploadGateCollaborators(
                    commit_message_provider=_custom_msg_provider),
            )
            # Target message has no Change-Id, so upload_gate falls back to
            # collaborators.commit_message_provider (which must not be clobbered).
            chk.run(_target(c2, message="fix: no change id\n"))
            self.assertEqual(called_shas, [c2])

    def test_unwritable_cache_stateless_ok_and_uncontained_oserror_structured(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "swarm"
            prov = InMemoryCommitFileProvider()
            p0, c_doc = make_oid("io_p0"), make_oid("io_doc")
            prov.add_commit(p0, _base_files())
            prov.add_commit(
                c_doc,
                _base_files(**{"docs/readme.md": "ok\n"}),
                parents=(p0,),
            )
            chk = StateProofReceiptCheck(
                commit_provider=prov,
                swarm_cache_root=cache,
                state_gate_mode="ENFORCE",
            )
            # Best-effort write-through OSError must not fail a stateless commit.
            with mock.patch(
                    "lib.formal.upload_gate_promote.save_commit_receipt",
                    side_effect=PermissionError("read-only cache"),
            ):
                self.assertEqual(chk.run(_target(c_doc)), [])

            # Any uncontained OSError inside run() becomes a structured ERROR.
            with mock.patch(
                    "commands.gerrit.stack.state_proof_adapter."
                    "verify_commit_upload_receipt",
                    side_effect=OSError("disk I/O error"),
            ):
                findings = chk.run(_target(c_doc))
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].severity, Severity.ERROR)
            self.assertIn("CACHE_IO_ERROR", findings[0].message)

    def test_broken_git_dir_and_real_repo_stack_pre_upload_integration(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_repo = Path(tmp) / "bad_repo"
            bad_repo.mkdir()
            (bad_repo / ".git").write_text("not a gitdir pointer\n",
                                           encoding="utf-8")
            bad_chk = StateProofReceiptCheck(
                swarm_cache_root=Path(tmp) / "cache",
                state_gate_mode="ENFORCE",
            )
            bad_f = bad_chk.run(_target(make_oid("x"), repo_root=bad_repo))
            self.assertEqual(len(bad_f), 1)
            self.assertEqual(bad_f[0].severity, Severity.ERROR)

            repo_dir = Path(tmp) / "real_repo"
            cache_dir = Path(tmp) / "swarm"
            with TempGitRepo(repo_dir) as repo:
                repo.commit_file("src/s.py", _STATE_BASE, "chore: base")
                repo.commit_file(
                    "src/s.py",
                    _STATE_MOD,
                    "fix: Update state\n\nBody.\n\nBug: 1\nTest: unit\n"
                    f"Change-Id: I{'0' * 40}\n",
                )
                cmd = StackPreUploadCommand(checks=(StateProofReceiptCheck(
                    swarm_cache_root=cache_dir,
                    state_gate_mode="ENFORCE",
                ),))
                ctx = ExecutionContext.for_testing(
                    str(repo.path),
                    services={"git_service": ProdGitService()},
                )
                res = cmd.execute(
                    PreUploadArgs(repo=str(repo.path),
                                  commit="HEAD",
                                  checks=(CHECK_STATE_PROOF_RECEIPT,)),
                    ctx,
                )
                self.assertEqual(int(res), int(ExitCode.FAILURE))
                self.assertEqual(res.data.errors, 1)


if __name__ == "__main__":
    unittest.main()
