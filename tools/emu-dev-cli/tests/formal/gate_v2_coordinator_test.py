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
"""End-to-end & unit tests for `GateV2FormalCoordinator` and async runners."""

from __future__ import annotations

import ast
import asyncio
import inspect
from pathlib import Path
import tempfile
import threading
from typing import Any
import unittest

from core import architecture_policies as ap
from core.process import FakeProcessRunner
from lib.commit_file_provider import (
    CommitFileProviderError,
    GitBlobCommitFileProvider,
)
from lib.formal import (
    gate_v2_aggregate_codec,
    gate_v2_artifact_types,
    gate_v2_b1_resolver,
    gate_v2_b3_handlers,
    gate_v2_b3_runner,
    gate_v2_boundary,
    gate_v2_context_and_audit,
    gate_v2_coordinator,
    gate_v2_coordinator_primitives,
    gate_v2_coordinator_types,
    gate_v2_disposition_builders,
    gate_v2_hygiene,
    gate_v2_lean_dispatch,
    gate_v2_proposal_parser,
    gate_v2_receipt_builder,
    gate_v2_receipt_telemetry,
    gate_v2_request_types,
    gate_v2_result_types,
    gate_v2_smt_dispatch,
    gate_v2_solver_dispatch,
    gate_v2_solver_protocols,
    gate_v2_stage2_runner,
)
from lib.formal.anchor_primitives import FormalGateError
from lib.formal.anchors import (
    ApprovedHunkExemption,
    FileCoverageDisposition,
    StateAnchorChecker,
    StatefulHunkSpan,
    SymbolAnchor,
)
from lib.formal.diff_token_normalizer import (
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
)
from lib.formal.gate_v2_coordinator import (
    AggregatePayloadsRequest,
    CommitBoundaryEvidence,
    CoordinateCommitRequest,
    FormalCoordinatorConfig,
    GateV2FormalCoordinator,
    LeanProofArtifact,
    MAX_FORMAL_ATTEMPTS,
    SmtProofArtifact,
    SolverDispatchResult,
    SolverTimeoutPolicy,
    SpecialistFileProposal,
    SpecialistFileRequest,
    Stage2AuditRequest,
)
from lib.formal.receipt_b1_b2 import compute_authoring_file_provenance
from lib.formal.receipt_cache_io import (
    load_commit_receipt,
    save_authoring_receipt,
)
from lib.formal.receipt_history import load_last_verified_formal_receipt
from lib.formal.receipt_types import AuthoringFileReceipt
from lib.formal.receipt_validator import ReceiptSoundnessValidator
from lib.formal.state_surface_types import (
    StateSurfaceFileDecision,
    StateSurfaceVerdict,
)
from lib.formal.tlc_runner import TlcRunner
from testlib.commit_provider_stub import StubCommitFileProvider
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_diff_span,
    make_oid,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.gate_v2_fakes import (
    BASIC_CFG,
    BUGGY_TLA,
    CLEAN_LEAN_EQUIV,
    CallbackSpecialist,
    CallbackVerifier,
    FIXED_TLA,
    FakeLeanSolver,
    ThreadCheckingSmtSolver,
    UNICODE_TAG,
    git_diff,
    git_root_diff,
    green_rg_verdict,
    make_stateful_decision,
)
from testlib.git_repo import TempGitRepo

REPO_ROOT: Path = Path(__file__).absolute().parents[2]
_PROD_MAX_LOC = 435

_ALL_GATE_V2_MODULES = (
    (gate_v2_coordinator_primitives, "gate_v2_coordinator_primitives.py",
     True),
    (gate_v2_artifact_types, "gate_v2_artifact_types.py", True),
    (gate_v2_solver_protocols, "gate_v2_solver_protocols.py", True),
    (gate_v2_coordinator_types, "gate_v2_coordinator_types.py", True),
    (gate_v2_result_types, "gate_v2_result_types.py", True),
    (gate_v2_proposal_parser, "gate_v2_proposal_parser.py", True),
    (gate_v2_disposition_builders, "gate_v2_disposition_builders.py", True),
    (gate_v2_context_and_audit, "gate_v2_context_and_audit.py", True),
    (gate_v2_boundary, "gate_v2_boundary.py", True),
    (gate_v2_hygiene, "gate_v2_hygiene.py", True),
    (gate_v2_receipt_telemetry, "gate_v2_receipt_telemetry.py", True),
    (gate_v2_receipt_builder, "gate_v2_receipt_builder.py", True),
    (gate_v2_aggregate_codec, "gate_v2_aggregate_codec.py", True),
    (gate_v2_lean_dispatch, "gate_v2_lean_dispatch.py", False),
    (gate_v2_smt_dispatch, "gate_v2_smt_dispatch.py", False),
    (gate_v2_solver_dispatch, "gate_v2_solver_dispatch.py", False),
    (gate_v2_b1_resolver, "gate_v2_b1_resolver.py", False),
    (gate_v2_request_types, "gate_v2_request_types.py", False),
    (gate_v2_stage2_runner, "gate_v2_stage2_runner.py", False),
    (gate_v2_b3_handlers, "gate_v2_b3_handlers.py", False),
    (gate_v2_b3_runner, "gate_v2_b3_runner.py", False),
    (gate_v2_coordinator, "gate_v2_coordinator.py", False),
)


def _dummy_smt_artifact() -> SmtProofArtifact:
    return SmtProofArtifact(
        mode="state_transition_proof",
        buggy_source="(check-sat)",
        fixed_source="(check-sat)",
    )


class ModuleHygieneAndDagTest(unittest.TestCase):
    """Verifies architecture ratchets, LOC <= 435, exports, and acyclic DAG."""

    def test_all_22_gate_v2_modules_hygiene_markers_loc_and_acyclic_dag(
            self) -> None:
        on_disk = sorted(p.name
                         for p in (REPO_ROOT /
                                   "src/lib/formal").glob("gate_v2_*.py"))
        listed = sorted(fn for _, fn, _ in _ALL_GATE_V2_MODULES)
        self.assertEqual(len(_ALL_GATE_V2_MODULES), 22)
        self.assertEqual(listed, on_disk)

        edges: dict[str, list[str]] = {}
        for mod, filename, expect_pure in _ALL_GATE_V2_MODULES:
            rel = f"src/lib/formal/{filename}"
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(module=filename):
                ast.parse(src, filename=rel, feature_version=(3, 10))
                self.assertLessEqual(len(src.splitlines()), _PROD_MAX_LOC)
                self.assertLessEqual(len(src.splitlines()),
                                     ap.DEFAULT_MAX_FILE_LOC)
                for sym in mod.__all__:
                    self.assertTrue(hasattr(mod, sym), f"{filename}:{sym}")
                rep = ap.analyze_python_source(src, rel_path=rel)
                self.assertEqual(rep.subprocess_lines, ())
                self.assertEqual(rep.dynamic_import_lines, ())
                self.assertEqual(rep.exit_lines, ())
                self.assertEqual(rep.markers.pure_zero_io, expect_pure)
                if expect_pure:
                    self.assertEqual(ap.validate_pure_zero_io_module(src, rel),
                                     [])
                if filename == "gate_v2_coordinator.py":
                    self.assertTrue(rep.markers.gate_closure_entrypoint)
                bad_top = rep.imported_modules & {"commands", "workflows"}
                self.assertEqual(bad_top, frozenset())
                edges[Path(filename).stem] = sorted({
                    e.base_module.split(".")[-1]
                    for e in rep.import_edges
                    if e.base_module.startswith("lib.formal.gate_v2_")
                })

        color: dict[str, int] = {k: 0 for k in edges}

        def _dfs(node: str) -> None:
            color[node] = 1
            for nxt in edges.get(node, ()):
                if nxt not in color:
                    continue
                self.assertNotEqual(color[nxt], 1, f"Cycle at {node}->{nxt}")
                if color[nxt] == 0:
                    _dfs(nxt)
            color[node] = 2

        for k in sorted(edges):
            if color[k] == 0:
                _dfs(k)

    def test_coordinate_and_coordinate_sync_share_identical_typed_signature(
            self) -> None:
        sig_async = inspect.signature(GateV2FormalCoordinator.coordinate)
        sig_sync = inspect.signature(GateV2FormalCoordinator.coordinate_sync)
        self.assertEqual(list(sig_async.parameters.keys()),
                         list(sig_sync.parameters.keys()))
        for param in sig_sync.parameters.values():
            self.assertNotEqual(param.kind, inspect.Parameter.VAR_KEYWORD)


class AsyncStage2AndB3RunnersTest(unittest.IsolatedAsyncioTestCase):
    """Native async tests for `stage2_runner`, `b3_handlers`, `b3_runner`."""

    def setUp(self) -> None:
        super().setUp()
        self.prov = InMemoryCommitFileProvider()
        self.p_sha = self.prov.add_commit(
            make_oid("b3p"), {"src/a.py": "def step(x):\n    return x\n"})
        self.c_sha = self.prov.add_commit(
            make_oid("b3c"),
            {"src/a.py": "def step(x):\n    return x + 1\n"},
            parents=(self.p_sha, ),
        )
        self.span = make_diff_span("src/a.py", post_added_lines=(2, ))
        self.dec_r1 = make_stateful_decision("src/a.py",
                                             ring="ring1",
                                             post_added_lines=(2, ),
                                             enclosing_symbol="step")
        self.dec_r2 = make_stateful_decision("src/a.py",
                                             ring="ring2",
                                             post_added_lines=(2, ),
                                             enclosing_symbol="step")
        self.enclosing = gate_v2_context_and_audit.build_enclosing_file_context(
            self.prov, self.c_sha, self.span)
        self.anchor = SymbolAnchor(
            file_path="src/a.py",
            symbol_name="step",
            start_line=1,
            end_line=2,
            image_role="post",
        )

    async def test_stage2_omission_timeout_error_and_cancellation(
            self) -> None:
        v_none = await gate_v2_stage2_runner.run_stage2_audit(
            None,
            timeout_sec=1.0,
            commit_sha=self.c_sha,
            dec=self.dec_r2,
            diff_span=self.span,
            enclosing=self.enclosing,
            audit_kind="ring2_exemption",
            source_path="B3",
            proof_mode="not_state_mutating",
        )
        self.assertFalse(v_none.approved)
        self.assertEqual(v_none.fail_closed_reason,
                         "EXEMPTION_VERIFIER_MISSING")

        async def _hang(req: Stage2AuditRequest) -> dict[str, Any]:
            del req
            await asyncio.Event().wait()
            return {"exemption_decisions": []}

        v_to = await gate_v2_stage2_runner.run_stage2_audit(
            CallbackVerifier(_hang),
            timeout_sec=0.01,
            commit_sha=self.c_sha,
            dec=self.dec_r2,
            diff_span=self.span,
            enclosing=self.enclosing,
            audit_kind="scope_audit",
            source_path="B1",
            proof_mode="state_transition_proof",
        )
        self.assertFalse(v_to.approved)
        self.assertEqual(v_to.fail_closed_reason, "STAGE2_TIMEOUT")

        async def _boom(req: Stage2AuditRequest) -> dict[str, Any]:
            del req
            raise RuntimeError("verifier crashed")

        v_err = await gate_v2_stage2_runner.run_stage2_audit(
            CallbackVerifier(_boom),
            timeout_sec=1.0,
            commit_sha=self.c_sha,
            dec=self.dec_r2,
            diff_span=self.span,
            enclosing=self.enclosing,
            audit_kind="scope_audit",
            source_path="B3",
            proof_mode="state_transition_proof",
        )
        self.assertFalse(v_err.approved)
        self.assertEqual(v_err.fail_closed_reason, "STAGE2_ERROR")

        async def _cancel(req: Stage2AuditRequest) -> dict[str, Any]:
            del req
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await gate_v2_stage2_runner.run_stage2_audit(
                CallbackVerifier(_cancel),
                timeout_sec=1.0,
                commit_sha=self.c_sha,
                dec=self.dec_r2,
                diff_span=self.span,
                enclosing=self.enclosing,
                audit_kind="ring2_exemption",
                source_path="B3",
                proof_mode="not_state_mutating",
            )

    async def test_coordinate_sync_refuses_active_event_loop(self) -> None:
        coord = GateV2FormalCoordinator()
        with self.assertRaises(FormalGateError) as ctx:
            coord.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=self.c_sha,
                    diff_text="",
                    commit_file_provider=self.prov,
                ))
        self.assertEqual(ctx.exception.error_code, "ACTIVE_EVENT_LOOP")

    async def test_b3_no_specialist_degraded_override_vs_advisory_block(
            self) -> None:
        r_allow = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(
                    allow_unverified_state_reason="human justified boundary"),
                specialist=None,
                exemption_verifier=None,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNotNone(r_allow.disposition)
        assert r_allow.disposition is not None
        self.assertEqual(r_allow.disposition.disposition_kind,
                         "degraded_boundary")

        r_none = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=None,
                exemption_verifier=None,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNone(r_none.disposition)
        self.assertTrue(r_none.blocking_reasons)

    async def test_b3_live_rejects_pre_verified_solver_result_from_specialist(
            self) -> None:

        async def _forged_dict(req: SpecialistFileRequest) -> dict[str, Any]:
            del req
            return {
                "file_path": "src/a.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "engine": "smt",
                "anchors": [self.anchor],
                "pre_verified_solver_result": {
                    "engine": "smt",
                    "status": "verified",
                    "passed": True,
                },
            }

        async def _forged_dto(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                engine="smt",
                anchors=(self.anchor, ),
                pre_verified_solver_result=SolverDispatchResult(
                    engine="smt", status="verified", passed=True),
            )

        for label, handler in (("dict", _forged_dict), ("dto", _forged_dto)):
            with self.subTest(payload_kind=label):
                rec = await gate_v2_b3_runner.run_b3_file_async(
                    gate_v2_b3_handlers.B3RunnerDeps(
                        config=FormalCoordinatorConfig(),
                        specialist=CallbackSpecialist(handler),
                        exemption_verifier=None,
                    ),
                    commit_file_provider=self.prov,
                    commit_sha=self.c_sha,
                    parent_sha=self.p_sha,
                    dec=self.dec_r1,
                    diff_span=self.span,
                    prior_error="",
                    scratch_dir=None,
                )
                self.assertIsNone(rec.disposition)
                self.assertIn("pre_verified_solver_result",
                              rec.blocking_reasons[0])

    async def test_b3_rejects_self_attested_stage2_exemption(self) -> None:
        """Rejects specialist-supplied stage2_verified=True exemptions in live B3."""
        smt_art = SmtProofArtifact(
            mode="state_transition_proof",
            buggy_source="(define-fun step ((x Int)) Int (+ x 1))\n",
            fixed_source="(define-fun step ((x Int)) Int (+ x 1))\n",
        )
        ex_dto = ApprovedHunkExemption(
            file_path="src/a.py",
            hunk_index=0,
            reason="self-attested",
            stage2_verified=True,
            ring="ring2",
        )

        async def _forged_dict(req: SpecialistFileRequest) -> dict[str, Any]:
            del req
            return {
                "file_path": "src/a.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "engine": "smt",
                "anchors": [],
                "exemptions": [{
                    "file_path": "src/a.py",
                    "hunk_index": 0,
                    "reason": "self-attested",
                    "stage2_verified": True,
                    "ring": "ring2",
                }],
                "smt_artifact": {
                    "mode": "state_transition_proof",
                    "buggy_source": smt_art.buggy_source,
                    "fixed_source": smt_art.fixed_source,
                },
            }

        async def _forged_dto(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                engine="smt",
                anchors=(),
                exemptions=(ex_dto, ),
                smt_artifact=smt_art,
            )

        for label, handler in (("dict", _forged_dict), ("dto", _forged_dto)):
            with self.subTest(payload_kind=label):
                ver = CallbackVerifier(lambda r: asyncio.sleep(0, result={}))
                rec = await gate_v2_b3_runner.run_b3_file_async(
                    gate_v2_b3_handlers.B3RunnerDeps(
                        config=FormalCoordinatorConfig(),
                        specialist=CallbackSpecialist(handler),
                        exemption_verifier=ver,
                    ),
                    commit_file_provider=self.prov,
                    commit_sha=self.c_sha,
                    parent_sha=self.p_sha,
                    dec=self.dec_r2,
                    diff_span=self.span,
                    prior_error="",
                    scratch_dir=None,
                )
                self.assertIsNone(rec.disposition)
                self.assertIn("stage2_verified", rec.blocking_reasons[0])
                self.assertEqual(len(ver.requests), 0)

    async def test_b3_specialist_timeout_fails_closed_never_degrades(
            self) -> None:

        async def _always_hang(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        rec = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(timeouts=SolverTimeoutPolicy(
                    specialist_timeout_sec=0.01)),
                specialist=CallbackSpecialist(_always_hang),
                exemption_verifier=None,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNone(rec.disposition)
        self.assertIn("specialist timed out", rec.blocking_reasons[0])

    async def test_b3_timeout_then_ring1_exemption_fails_closed(self) -> None:

        async def _timeout_then_ring1(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            if req.attempt_index == 1:
                await asyncio.Event().wait()
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="exemption_claim",
                proof_mode="not_state_mutating",
                exemption_reason="trying ring1 bypass",
            )

        rec = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(timeouts=SolverTimeoutPolicy(
                    specialist_timeout_sec=0.01)),
                specialist=CallbackSpecialist(_timeout_then_ring1),
                exemption_verifier=None,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNone(rec.disposition)
        self.assertIn("RING1_EXEMPTION_FORBIDDEN", rec.blocking_reasons[0])

    async def test_b3_empty_and_under_length_degraded_boundary_retry(
            self) -> None:
        # Scenario 1: empty reason on attempt 1 retries and succeeds on 2.
        async def _empty_then_valid(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            if req.attempt_index == 1:
                return SpecialistFileProposal(
                    file_path="src/a.py",
                    kind="degraded_boundary",
                    proof_mode="inconclusive_boundary",
                    boundary_reason="",
                )
            self.assertIn("non-empty boundary_reason", req.previous_error)
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="degraded_boundary",
                proof_mode="inconclusive_boundary",
                boundary_reason="floating point FPU rounding boundary",
            )

        r_empty = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=CallbackSpecialist(_empty_then_valid),
                exemption_verifier=None,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNotNone(r_empty.disposition)
        assert r_empty.disposition is not None
        self.assertEqual(r_empty.disposition.disposition_kind,
                         "degraded_boundary")
        self.assertEqual(r_empty.attempts_used, 2)

        # Scenario 2: under-length (< min_boundary_reason_len) retries with
        # actionable previous_error on attempt 2.
        async def _short_then_valid(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            if req.attempt_index == 1:
                return SpecialistFileProposal(
                    file_path="src/a.py",
                    kind="degraded_boundary",
                    proof_mode="inconclusive_boundary",
                    boundary_reason="too short",
                )
            self.assertIn("< minimum", req.previous_error)
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="degraded_boundary",
                proof_mode="inconclusive_boundary",
                boundary_reason="nonlinear IEEE-754 floating point boundary",
            )

        r_short = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=CallbackSpecialist(_short_then_valid),
                exemption_verifier=None,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNotNone(r_short.disposition)
        assert r_short.disposition is not None
        self.assertEqual(r_short.disposition.disposition_kind,
                         "degraded_boundary")
        self.assertEqual(r_short.attempts_used, 2)

    async def test_b3_preserves_blocking_findings_and_resets_last_solver(
            self) -> None:
        timeout_solver = ThreadCheckingSmtSolver(
            SolverDispatchResult(
                engine="smt",
                status="inconclusive_boundary",
                passed=False,
                timed_out=True,
                reason="Z3 nonlinear arithmetic timed out after 8.0s",
            ))

        async def _findings_with_solver(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            finding = (f"missing lock release on error path (attempt "
                       f"{req.attempt_index})")
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                engine="smt",
                anchors=(self.anchor, ),
                smt_artifact=_dummy_smt_artifact(),
                blocking_findings=(finding, ),
            )

        r_to = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=CallbackSpecialist(_findings_with_solver),
                exemption_verifier=None,
                smt_runner=timeout_solver,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNotNone(r_to.disposition)
        assert r_to.disposition is not None
        self.assertEqual(r_to.disposition.disposition_kind,
                         "degraded_boundary")
        self.assertEqual(
            r_to.blocking_reasons,
            (
                "missing lock release on error path (attempt 1)",
                "missing lock release on error path (attempt 2)",
            ),
        )

        # If attempt 1 runs solver (rejected) and attempt 2 fails before solver,
        # stale attempt-1 last_solver MUST NOT leak into terminal record.
        rej_solver = ThreadCheckingSmtSolver(
            SolverDispatchResult(
                engine="smt",
                status="rejected",
                passed=False,
                reason="syntax error",
            ))

        async def _solver_then_exception(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            if req.attempt_index == 1:
                return SpecialistFileProposal(
                    file_path="src/a.py",
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    engine="smt",
                    anchors=(self.anchor, ),
                    smt_artifact=_dummy_smt_artifact(),
                    blocking_findings=("attempt 1 finding", ),
                )
            raise ValueError("attempt 2 parse error")

        r_reset = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=CallbackSpecialist(_solver_then_exception),
                exemption_verifier=None,
                smt_runner=rej_solver,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertIsNone(r_reset.disposition)
        self.assertIsNone(r_reset.solver_result)
        self.assertIn("attempt 1 finding", r_reset.blocking_reasons)

    async def test_b3_cancellation_and_counterexample_short_circuit(
            self) -> None:

        async def _spec_cancel(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await gate_v2_b3_runner.run_b3_file_async(
                gate_v2_b3_handlers.B3RunnerDeps(
                    config=FormalCoordinatorConfig(),
                    specialist=CallbackSpecialist(_spec_cancel),
                    exemption_verifier=None,
                ),
                commit_file_provider=self.prov,
                commit_sha=self.c_sha,
                parent_sha=self.p_sha,
                dec=self.dec_r1,
                diff_span=self.span,
                prior_error="",
                scratch_dir=None,
            )

        async def _spec_ce(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="failed_counterexample",
                proof_mode="state_transition_proof",
                engine="tlc",
                counterexample_summary="mutex re-entry deadlock",
            )

        sp_ce = CallbackSpecialist(_spec_ce)
        r_ce = await gate_v2_b3_runner.run_b3_file_async(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=sp_ce,
                exemption_verifier=None,
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )
        self.assertTrue(r_ce.has_counterexample)
        self.assertEqual(len(sp_ce.requests), 1)

    async def test_b3_handlers_return_immutable_outcome_dtos(self) -> None:
        deps_plain = gate_v2_b3_handlers.B3RunnerDeps(
            config=FormalCoordinatorConfig(),
            specialist=None,
            exemption_verifier=None,
        )
        out_r2_rej = await gate_v2_b3_handlers.handle_b3_exemption_claim(
            deps_plain,
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            dec=self.dec_r2,
            diff_span=self.span,
            enclosing=self.enclosing,
            prop=SpecialistFileProposal(
                file_path="src/a.py",
                kind="exemption_claim",
                proof_mode="not_state_mutating",
            ),
            attempt=1,
        )
        self.assertIsInstance(out_r2_rej, gate_v2_b3_handlers.B3AttemptOutcome)
        self.assertIsNone(out_r2_rej.record)
        self.assertIn("rejected", out_r2_rej.error)

        async def _ok_s2(req: Stage2AuditRequest) -> dict[str, Any]:
            return {
                "exemption_decisions": [{
                    "file": req.file_path,
                    "verdict": "approve_exemption",
                    "reason": "verified",
                }]
            }

        bad_span = make_diff_span("src/a.py", post_added_lines=(99, ))
        out_ex_anc = await gate_v2_b3_handlers.handle_b3_exemption_claim(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=None,
                exemption_verifier=CallbackVerifier(_ok_s2),
            ),
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            dec=self.dec_r2,
            diff_span=bad_span,
            enclosing=self.enclosing,
            prop=SpecialistFileProposal(
                file_path="src/a.py",
                kind="exemption_claim",
                proof_mode="not_state_mutating",
            ),
            attempt=1,
        )
        self.assertIsNone(out_ex_anc.record)
        self.assertIn("exemption anchor check failed", out_ex_anc.error)

        ok_solver = ThreadCheckingSmtSolver(
            SolverDispatchResult(engine="smt", status="verified", passed=True))
        rej_solver = ThreadCheckingSmtSolver(
            SolverDispatchResult(
                engine="smt",
                status="rejected",
                passed=False,
                reason="bad script",
            ))
        deps_ok = gate_v2_b3_handlers.B3RunnerDeps(
            config=FormalCoordinatorConfig(),
            specialist=None,
            exemption_verifier=None,
            smt_runner=ok_solver,
        )
        deps_rej = gate_v2_b3_handlers.B3RunnerDeps(
            config=FormalCoordinatorConfig(),
            specialist=None,
            exemption_verifier=None,
            smt_runner=rej_solver,
        )
        out_rej = await gate_v2_b3_handlers.handle_b3_anchored_proof(
            deps_rej,
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            enclosing=self.enclosing,
            prop=SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                smt_artifact=_dummy_smt_artifact(),
            ),
            attempt=1,
            max_att=2,
            scratch_dir=None,
        )
        self.assertIsNone(out_rej.record)
        self.assertIn("solver rejected proof", out_rej.error)

        out_bad_mode = await gate_v2_b3_handlers.handle_b3_anchored_proof(
            deps_ok,
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            enclosing=self.enclosing,
            prop=SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="not_state_mutating",
                smt_artifact=_dummy_smt_artifact(),
            ),
            attempt=1,
            max_att=2,
            scratch_dir=None,
        )
        self.assertIsNone(out_bad_mode.record)
        self.assertIn("invalid anchored proof_mode", out_bad_mode.error)

        out_clean = await gate_v2_b3_handlers.handle_b3_anchored_proof(
            deps_ok,
            commit_file_provider=self.prov,
            commit_sha=self.c_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            enclosing=self.enclosing,
            prop=SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                engine="smt",
                anchors=(self.anchor, ),
                smt_artifact=_dummy_smt_artifact(),
            ),
            attempt=1,
            max_att=2,
            scratch_dir=None,
        )
        self.assertIsNotNone(out_clean.record)
        assert out_clean.record is not None
        self.assertEqual(out_clean.record.resolution_path, "B3")
        self.assertFalse(out_clean.record.stage2_audited)

    async def _run_b3(
        self,
        deps: gate_v2_b3_handlers.B3RunnerDeps,
        *,
        provider: InMemoryCommitFileProvider | None = None,
        commit_sha: str | None = None,
        parent_sha: str | None = None,
    ) -> gate_v2_result_types.FileCoordinationRecord:
        return await gate_v2_b3_runner.run_b3_file_async(
            deps,
            commit_file_provider=provider or self.prov,
            commit_sha=commit_sha or self.c_sha,
            parent_sha=parent_sha or self.p_sha,
            dec=self.dec_r1,
            diff_span=self.span,
            prior_error="",
            scratch_dir=None,
        )

    async def test_b3_degraded_paths_honor_strict_anchor_checker(self) -> None:
        strict = StateAnchorChecker(allow_degraded_boundary=False)
        disallowed = ("src/a.py: degraded_boundary anchor check failed "
                      "[DEGRADED_BOUNDARY_DISALLOWED].")

        # Operator override without a specialist.
        r_override = await self._run_b3(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(
                    allow_unverified_state_reason="human justified boundary",
                    anchor_checker=strict),
                specialist=None,
                exemption_verifier=None,
            ))
        self.assertIsNone(r_override.disposition)
        self.assertEqual(r_override.blocking_reasons, (disallowed, ))

        # A specialist `degraded_boundary` claim is retried, then blocked.
        async def _claim_degraded(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="degraded_boundary",
                proof_mode="inconclusive_boundary",
                boundary_reason="nonlinear IEEE-754 floating point boundary",
            )

        sp_claim = CallbackSpecialist(_claim_degraded)
        r_claim = await self._run_b3(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(anchor_checker=strict),
                specialist=sp_claim,
                exemption_verifier=None,
            ))
        self.assertIsNone(r_claim.disposition)
        self.assertEqual(len(sp_claim.requests), MAX_FORMAL_ATTEMPTS)
        self.assertEqual(sp_claim.requests[1].previous_error, disallowed)
        self.assertEqual(r_claim.blocking_reasons, (disallowed, ))

        # A solver boundary on the last attempt no longer degrades silently.
        timeout_solver = ThreadCheckingSmtSolver(
            SolverDispatchResult(
                engine="smt",
                status="inconclusive_boundary",
                passed=False,
                timed_out=True,
                reason="Z3 nonlinear arithmetic timed out after 8.0s",
            ))

        async def _propose_smt(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                engine="smt",
                anchors=(self.anchor, ),
                smt_artifact=_dummy_smt_artifact(),
            )

        r_timeout = await self._run_b3(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(anchor_checker=strict),
                specialist=CallbackSpecialist(_propose_smt),
                exemption_verifier=None,
                smt_runner=timeout_solver,
            ))
        self.assertIsNone(r_timeout.disposition)
        self.assertEqual(r_timeout.blocking_reasons, (disallowed, ))
        self.assertEqual(r_timeout.attempts_used, MAX_FORMAL_ATTEMPTS)
        self.assertIsNotNone(r_timeout.solver_result)

    async def test_b3_rejects_proof_artifact_contradicting_proof_mode(
            self) -> None:
        lean_solver = FakeLeanSolver(
            SolverDispatchResult(engine="lean", status="verified",
                                 passed=True))

        async def _mislabeled(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            # A post-only anchor cannot back an equivalence proof, so the
            # specialist relabels its Lean equivalence artifact instead.
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                anchors=(self.anchor, ),
                lean_artifact=LeanProofArtifact(
                    mode="equivalence_proof",
                    source=CLEAN_LEAN_EQUIV,
                    theorem_name="step_equiv",
                ),
            )

        specialist = CallbackSpecialist(_mislabeled)
        rec = await self._run_b3(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=specialist,
                exemption_verifier=None,
                lean_solver=lean_solver,
            ))
        mismatch = ("lean_artifact proves 'equivalence_proof' but proof_mode "
                    "is 'state_transition_proof'.")
        self.assertIsNone(rec.disposition)
        self.assertEqual(lean_solver.received_artifacts, [])
        self.assertEqual(len(specialist.requests), MAX_FORMAL_ATTEMPTS)
        self.assertIn(mismatch, specialist.requests[1].previous_error)
        self.assertIn(mismatch, rec.blocking_reasons[0])

    async def test_b3_blocks_unsafe_tlc_module_name_without_crashing(
            self) -> None:

        async def _unsafe_tlc(req: SpecialistFileRequest) -> dict[str, Any]:
            del req
            return {
                "file_path": "src/a.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "engine": "tlc",
                "anchors": [self.anchor],
                "tlc_artifact": {
                    "buggy_tla_source": BUGGY_TLA,
                    "buggy_cfg_source": BASIC_CFG,
                    "fixed_tla_source": FIXED_TLA,
                    "fixed_cfg_source": BASIC_CFG,
                    "target": "Safe",
                    # Would stage as '..tla' and abort the whole coordinator.
                    "buggy_module_name": ".",
                },
            }

        rec = await self._run_b3(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=CallbackSpecialist(_unsafe_tlc),
                exemption_verifier=None,
                tlc_runner=TlcRunner(
                    java_bin="/usr/bin/java",
                    tla2tools_jar="/tmp/tla2tools.jar",
                    runner=FakeProcessRunner(),
                ),
            ))
        self.assertIsNone(rec.disposition)
        self.assertIn("Invalid buggy_module_name='.'", rec.blocking_reasons[0])

    async def test_b3_hydrates_context_for_blob_containing_nul_bytes(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p_sha = prov.add_commit(make_oid("nul_b3p"),
                                {"src/a.py": "def step(x):\n    return x\n"})
        c_sha = prov.add_commit(
            make_oid("nul_b3c"),
            {"src/a.py": "def step(x):\n    return x + 1  # \x00\n"},
            parents=(p_sha, ),
        )

        async def _claim_degraded(
                req: SpecialistFileRequest) -> SpecialistFileProposal:
            self.assertNotIn("\x00", req.enclosing_context.excerpt)
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="degraded_boundary",
                proof_mode="inconclusive_boundary",
                boundary_reason="opaque binary payload embedded in source",
            )

        rec = await self._run_b3(
            gate_v2_b3_handlers.B3RunnerDeps(
                config=FormalCoordinatorConfig(),
                specialist=CallbackSpecialist(_claim_degraded),
                exemption_verifier=None,
            ),
            provider=prov,
            commit_sha=c_sha,
            parent_sha=p_sha,
        )
        self.assertIsNotNone(rec.disposition)
        self.assertIn(
            "src/a.py: replaced 1 NUL byte(s) with U+FFFD in context.",
            rec.warnings)


class GateV2CoordinatorIntegrationTest(unittest.TestCase):
    """End-to-end tests for `GateV2FormalCoordinator` on real Git repos."""

    def _setup_counter_repo(
        self, repo: TempGitRepo
    ) -> tuple[str, str, str, str, GitBlobCommitFileProvider, SymbolAnchor,
               StatefulHunkSpan]:
        rel = f"src/{UNICODE_TAG}/counter.py"
        base = repo.commit_file(
            rel,
            "import threading\nmu = threading.Lock()\n"
            "def reset_state(s):\n    return s\n",
            "init counter",
        )
        tip = repo.commit_file(
            rel,
            "import threading\nmu = threading.Lock()\n"
            "def reset_state(s):\n    with mu:\n        return 0\n",
            "fix: reset state under lock",
        )
        diff = git_diff(repo, base, tip)
        provider = GitBlobCommitFileProvider(repo.path)
        anchor = SymbolAnchor(
            file_path=rel,
            symbol_name="reset_state",
            start_line=3,
            end_line=5,
            image_role="post",
        )
        hunk = StatefulHunkSpan(
            file_path=rel,
            hunk_index=0,
            ring="ring1",
            old_start=4,
            old_count=1,
            new_start=4,
            new_count=2,
            pre_removed_lines=(4, ),
            post_added_lines=(4, 5),
        )
        return base, tip, rel, diff, provider, anchor, hunk

    def test_b1_clean_receipt_promotes_silently_and_persists_valid_receipt(
            self) -> None:
        with TempGitRepo() as repo, tempfile.TemporaryDirectory() as cache_tmp:
            base, tip, rel, diff, provider, anchor, hunk = (
                self._setup_counter_repo(repo))
            formal_cache = Path(cache_tmp) / "formal"
            swarm_cache = Path(cache_tmp) / "swarm"
            clean_prov = compute_authoring_file_provenance(provider,
                                                           tip,
                                                           rel,
                                                           engine="smt")
            save_authoring_receipt(
                formal_cache,
                AuthoringFileReceipt(
                    provenance=clean_prov,
                    disposition=FileCoverageDisposition(
                        file_path=rel,
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        stateful_hunks=(hunk, ),
                        anchors=(anchor, ),
                    ),
                ),
            )
            called_s2 = CallbackVerifier(
                lambda r: asyncio.sleep(0, result={"exemption_decisions": []}))
            called_sp = CallbackSpecialist(
                lambda r: asyncio.sleep(0, result={}))
            coord = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                specialist_runner=called_sp,
                exemption_verifier=called_s2,
            )
            res = coord.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=tip,
                    diff_text=diff,
                    commit_file_provider=provider,
                    formal_cache_root=formal_cache,
                    swarm_cache_root=swarm_cache,
                    change_key="I1111111111111111111111111111111111111111",
                    recorded_at="2026-11-22T18:00:00Z",
                ))
            self.assertTrue(res.passed)
            self.assertFalse(res.blocked)
            self.assertEqual(res.verified_mode, "state_transition_proof")
            self.assertEqual(len(called_s2.requests), 0)
            self.assertEqual(len(called_sp.requests), 0)
            self.assertIsNotNone(res.receipt_path)
            self.assertIsNotNone(res.history_record)

            reloaded = load_commit_receipt(swarm_cache, tip)
            self.assertIsNotNone(reloaded)
            assert reloaded is not None
            val = ReceiptSoundnessValidator().validate_receipt(
                reloaded,
                expected_commit_sha=tip,
                expected_parent_sha=base,
                state_gate_mode="ENFORCE",
                required_stateful_files=(rel, ),
                commit_provider=provider,
                verify_authoring_provenance=True,
            )
            self.assertTrue(val.valid, val.issues)
            hist = load_last_verified_formal_receipt(
                "I1111111111111111111111111111111111111111", swarm_cache)
            self.assertIsNotNone(hist)
            assert hist is not None
            self.assertEqual(hist.origin_baseline.origin_commit_sha, tip)

    def test_b1_scoped_receipt_requires_stage2_audit_fail_closed_vs_approved(
            self) -> None:
        with TempGitRepo() as repo, tempfile.TemporaryDirectory() as cache_tmp:
            _, tip, rel, diff, provider, anchor, hunk = (
                self._setup_counter_repo(repo))
            formal_scoped = Path(cache_tmp) / "formal_scoped"
            scoped_prov = compute_authoring_file_provenance(
                provider, tip, rel, engine="smt", is_constant_state_reset=True)
            save_authoring_receipt(
                formal_scoped,
                AuthoringFileReceipt(
                    provenance=scoped_prov,
                    disposition=FileCoverageDisposition(
                        file_path=rel,
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        stateful_hunks=(hunk, ),
                        anchors=(anchor, ),
                        is_constant_state_reset=True,
                    ),
                ),
            )
            req = CoordinateCommitRequest(
                commit_sha=tip,
                diff_text=diff,
                commit_file_provider=provider,
                formal_cache_root=formal_scoped,
            )
            res_omit = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                exemption_verifier=None,
            ).coordinate_sync(req)
            self.assertTrue(res_omit.blocked)

            async def _approve(
                    audit_req: Stage2AuditRequest) -> dict[str, Any]:
                self.assertEqual(audit_req.audit_kind, "scope_audit")
                self.assertIn("reset_state",
                              audit_req.enclosing_context.excerpt)
                return {
                    "exemption_decisions": [{
                        "file":
                        audit_req.file_path,
                        "verdict":
                        "approve_exemption",
                        "reason":
                        "verified unconditional state reset",
                    }]
                }

            ver_b1 = CallbackVerifier(_approve)
            res_ok = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                exemption_verifier=ver_b1,
            ).coordinate_sync(req)
            self.assertTrue(res_ok.passed)
            self.assertEqual(len(ver_b1.requests), 1)
            self.assertEqual(ver_b1.requests[0].source_path, "B1")
            self.assertIn(rel, res_ok.receipt.stage2_scope_audited_files)

    def test_b3_scoped_solver_offloads_to_thread_and_requires_stage2_audit(
            self) -> None:
        with TempGitRepo() as repo:
            _, tip, rel, diff, provider, anchor, _ = (
                self._setup_counter_repo(repo))
            main_tid = threading.get_ident()
            smt_solver = ThreadCheckingSmtSolver(
                SolverDispatchResult(
                    engine="smt",
                    status="verified",
                    passed=True,
                    has_domain_restriction=True,
                    reason="verified under non-negative precondition",
                ))

            async def _b3_proposal(
                    req: SpecialistFileRequest) -> SpecialistFileProposal:
                return SpecialistFileProposal(
                    file_path=req.file_decision.rel_path,
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    engine="smt",
                    anchors=(anchor, ),
                    smt_artifact=_dummy_smt_artifact(),
                )

            coord_req = CoordinateCommitRequest(commit_sha=tip,
                                                diff_text=diff,
                                                commit_file_provider=provider)
            res_omit = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                specialist_runner=CallbackSpecialist(_b3_proposal),
                exemption_verifier=None,
                smt_runner=smt_solver,
            ).coordinate_sync(coord_req)
            self.assertTrue(res_omit.blocked)
            self.assertTrue(smt_solver.thread_ids)
            self.assertTrue(all(t != main_tid for t in smt_solver.thread_ids))

            async def _approve(
                    audit_req: Stage2AuditRequest) -> dict[str, Any]:
                return {
                    "exemption_decisions": [{
                        "file": audit_req.file_path,
                        "verdict": "approve_exemption",
                        "reason": "verified domain guard",
                    }]
                }

            ver_b3 = CallbackVerifier(_approve)
            res_ok = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                specialist_runner=CallbackSpecialist(_b3_proposal),
                exemption_verifier=ver_b3,
                smt_runner=smt_solver,
            ).coordinate_sync(coord_req)
            self.assertTrue(res_ok.passed)
            self.assertEqual(len(ver_b3.requests), 1)
            self.assertEqual(ver_b3.requests[0].source_path, "B3")
            self.assertIn(rel, res_ok.receipt.stage2_scope_audited_files)

    def test_b1_scoped_rejection_falls_back_to_b3_with_real_solver(
            self) -> None:
        with TempGitRepo() as repo, tempfile.TemporaryDirectory() as tmp:
            _, tip, rel, diff, provider, anchor, hunk = (
                self._setup_counter_repo(repo))
            fb_cache = Path(tmp) / "fb_b1"
            scoped_p = compute_authoring_file_provenance(
                provider, tip, rel, engine="smt", has_domain_restriction=True)
            save_authoring_receipt(
                fb_cache,
                AuthoringFileReceipt(
                    provenance=scoped_p,
                    disposition=FileCoverageDisposition(
                        file_path=rel,
                        disposition_kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        stateful_hunks=(hunk, ),
                        anchors=(anchor, ),
                        has_domain_restriction=True,
                    ),
                ),
            )
            ok_solver = ThreadCheckingSmtSolver(
                SolverDispatchResult(engine="smt",
                                     status="verified",
                                     passed=True))

            async def _unrestricted_b3(
                    req: SpecialistFileRequest) -> SpecialistFileProposal:
                self.assertIn("B1 Stage-2 scope audit rejected",
                              req.previous_error)
                return SpecialistFileProposal(
                    file_path=rel,
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    engine="smt",
                    anchors=(anchor, ),
                    smt_artifact=_dummy_smt_artifact(),
                )

            res = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                specialist_runner=CallbackSpecialist(_unrestricted_b3),
                exemption_verifier=None,
                smt_runner=ok_solver,
            ).coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=tip,
                    diff_text=diff,
                    commit_file_provider=provider,
                    formal_cache_root=fb_cache,
                    swarm_cache_root=Path(tmp) / "swarm_fb",
                    change_key="I3333333333333333333333333333333333333333",
                ))
            self.assertTrue(res.passed)
            self.assertIsNotNone(res.history_record)
            self.assertEqual(len(ok_solver.artifacts), 1)

    def test_ring2_verifier_self_modification_approved_with_banner(
            self) -> None:
        with TempGitRepo() as repo:
            base = repo.commit_file(
                "harness/plugin/hooks.json",
                '{"hooks": {"PreToolUse": []}}\n',
                "init hooks",
            )
            tip_vsm = repo.commit_file(
                "harness/plugin/hooks.json",
                '{"hooks": {"PreToolUse": [{"matcher": "Bash"}]}}\n',
                "chore: tweak hooks config",
            )
            diff_vsm = git_diff(repo, base, tip_vsm)
            provider = GitBlobCommitFileProvider(repo.path)

            async def _claim_ex(
                    req: SpecialistFileRequest) -> SpecialistFileProposal:
                return SpecialistFileProposal(
                    file_path=req.file_decision.rel_path,
                    kind="exemption_claim",
                    proof_mode="not_state_mutating",
                    exemption_reason="declarative hook matcher metadata only",
                )

            async def _approve_r2(req: Stage2AuditRequest) -> dict[str, Any]:
                self.assertTrue(req.verifier_self_modification)
                self.assertEqual(req.audit_kind, "ring2_exemption")
                return {
                    "exemption_decisions": [{
                        "file":
                        req.file_path,
                        "verdict":
                        "approve_exemption",
                        "reason":
                        "verified config-only hook metadata edit",
                    }]
                }

            res = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                specialist_runner=CallbackSpecialist(_claim_ex),
                exemption_verifier=CallbackVerifier(_approve_r2),
            ).coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=tip_vsm,
                    diff_text=diff_vsm,
                    commit_file_provider=provider,
                ))
            self.assertTrue(res.passed)
            self.assertEqual(res.verified_mode, "not_state_mutating")
            self.assertEqual(
                res.receipt.verifier_self_modified_files,
                frozenset({"harness/plugin/hooks.json"}),
            )
            self.assertIn(
                "[Verifier Surface Modified: harness/plugin/hooks.json]",
                res.banners,
            )

    def test_b3_timeouts_require_boundary_evidence_and_ce_blocks_advisory(
            self) -> None:
        with TempGitRepo() as repo:
            base = repo.head_sha()
            c_state = repo.commit_file(
                "src/engine.py",
                "import threading\nmu = threading.Lock()\n"
                "def run():\n    with mu:\n        return 1\n",
                "feat: add engine lock without test",
            )
            diff_state = git_diff(repo, base, c_state)
            provider = GitBlobCommitFileProvider(repo.path)
            timeout_solver = ThreadCheckingSmtSolver(
                SolverDispatchResult(
                    engine="smt",
                    status="inconclusive_boundary",
                    passed=False,
                    timed_out=True,
                    reason="Z3 timed out at 8.0s on nonlinear arithmetic",
                ))

            async def _propose_smt(
                    req: SpecialistFileRequest) -> SpecialistFileProposal:
                return SpecialistFileProposal(
                    file_path=req.file_decision.rel_path,
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    engine="smt",
                    anchors=(SymbolAnchor(
                        file_path="src/engine.py",
                        symbol_name="run",
                        start_line=3,
                        end_line=5,
                        image_role="post",
                    ), ),
                    smt_artifact=_dummy_smt_artifact(),
                )

            sp_to = CallbackSpecialist(_propose_smt)
            coord_deg = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                specialist_runner=sp_to,
                smt_runner=timeout_solver,
            )
            res_no_ev = coord_deg.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=c_state,
                    diff_text=diff_state,
                    commit_file_provider=provider,
                ))
            self.assertEqual(len(sp_to.requests), MAX_FORMAL_ATTEMPTS)
            self.assertEqual(res_no_ev.verified_mode, "inconclusive_boundary")
            self.assertTrue(res_no_ev.blocked)
            self.assertTrue(
                any(
                    b.startswith("[Formal State Gate: DEGRADED")
                    for b in res_no_ev.banners))

            res_ok = coord_deg.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=c_state,
                    diff_text=diff_state,
                    commit_file_provider=provider,
                    red_green_verdict=green_rg_verdict(c_state),
                ))
            self.assertTrue(res_ok.passed)
            self.assertEqual(res_ok.verified_mode, "inconclusive_boundary")
            self.assertEqual(res_ok.receipt.boundary_evidence_commit_sha,
                             c_state)

            ce_solver = ThreadCheckingSmtSolver(
                SolverDispatchResult(
                    engine="smt",
                    status="failed_counterexample",
                    passed=False,
                    reason="sat counterexample found",
                    counterexample_summary="state x=-1 violates >= 0",
                ))
            res_ce = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ADVISORY"),
                specialist_runner=CallbackSpecialist(_propose_smt),
                smt_runner=ce_solver,
            ).coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=c_state,
                    diff_text=diff_state,
                    commit_file_provider=provider,
                ))
            self.assertTrue(res_ce.blocked)
            self.assertFalse(res_ce.passed)
            self.assertEqual(res_ce.escalation_state, "WAITING_HUMAN")

    def test_incomplete_diff_mismatched_verdict_and_1mib_tokenize_cap(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p_sha = prov.add_commit(
            make_oid("inc_p"),
            {
                "src/state.py": "import threading\nx = 1\n",
                "docs/note.md": "a\n",
            },
        )
        c_sha = prov.add_commit(
            make_oid("inc_c"),
            {
                "src/state.py": "import threading\nmu = threading.Lock()\n",
                "docs/note.md": "b\n",
            },
            parents=(p_sha, ),
        )
        coord = GateV2FormalCoordinator(config=FormalCoordinatorConfig(
            state_gate_mode="ENFORCE"))

        # Empty diff_text on non-empty commit MUST fail closed.
        with self.assertRaises(FormalGateError) as ctx_empty:
            coord.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=c_sha,
                    diff_text="",
                    commit_file_provider=prov,
                ))
        self.assertEqual(ctx_empty.exception.error_code,
                         "INCOMPLETE_DIFF_COVERAGE")

        # Partial diff omitting src/state.py MUST fail closed.
        partial_diff = ("diff --git a/docs/note.md b/docs/note.md\n"
                        "--- a/docs/note.md\n+++ b/docs/note.md\n"
                        "@@ -1 +1 @@\n-a\n+b\n")
        with self.assertRaises(FormalGateError) as ctx_partial:
            coord.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=c_sha,
                    diff_text=partial_diff,
                    commit_file_provider=prov,
                ))
        self.assertEqual(ctx_partial.exception.error_code,
                         "INCOMPLETE_DIFF_COVERAGE")

        # Cross-commit precomputed StateSurfaceVerdict MUST fail closed.
        wrong_verdict = StateSurfaceVerdict(
            commit_sha=make_oid("other_commit"),
            file_decisions=(make_stateful_decision("src/state.py"), ),
        )
        with self.assertRaises(FormalGateError) as ctx_mismatch:
            coord.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=c_sha,
                    diff_text="",
                    commit_file_provider=prov,
                    state_surface_verdict=wrong_verdict,
                ))
        self.assertEqual(ctx_mismatch.exception.error_code,
                         "STATE_SURFACE_COMMIT_MISMATCH")

        # >1 MiB comment-only blob triggers INPUT_TOO_LARGE fallback even when
        # max_blob_bytes is 16 MiB (proving MAX_FULL_TOKENIZE_BYTES cap).
        pad = "x = 1\n" * ((MAX_FULL_TOKENIZE_BYTES // 6) + 256)
        big_prov = InMemoryCommitFileProvider()
        bp = big_prov.add_commit(
            make_oid("big_p"),
            {"src/big.py": f"# old comment\n{pad}"},
        )
        bc = big_prov.add_commit(
            make_oid("big_c"),
            {"src/big.py": f"# threading.Lock()\n{pad}"},
            parents=(bp, ),
        )
        big_diff = ("diff --git a/src/big.py b/src/big.py\n"
                    "--- a/src/big.py\n+++ b/src/big.py\n"
                    "@@ -1 +1 @@\n-# old comment\n+# threading.Lock()\n")
        res_big = coord.coordinate_sync(
            CoordinateCommitRequest(
                commit_sha=bc,
                diff_text=big_diff,
                commit_file_provider=big_prov,
            ))
        self.assertEqual(
            res_big.state_surface_verdict.file_decisions[0].
            normalization_fallback_reason,
            NormalizationFallbackReason.INPUT_TOO_LARGE,
        )
        self.assertTrue(res_big.blocked)

    def test_root_commit_clean_stray_spec_and_unverifiable_hygiene(
            self) -> None:
        with TempGitRepo() as repo:
            root_sha = repo.head_sha()
            provider = GitBlobCommitFileProvider(repo.path)
            coord = GateV2FormalCoordinator(config=FormalCoordinatorConfig(
                state_gate_mode="ENFORCE"))
            res_root = coord.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=root_sha,
                    diff_text=git_root_diff(repo, root_sha),
                    commit_file_provider=provider,
                ))
            self.assertTrue(res_root.passed)
            self.assertEqual(res_root.verified_mode, "stateless_fast_skip")
            self.assertIsNotNone(res_root.spec_hygiene_result)
            assert res_root.spec_hygiene_result is not None
            self.assertTrue(res_root.spec_hygiene_result.ok)

            # Stray `.tla` file on a normal commit blocks under ENFORCE.
            stray_sha = repo.commit_file(
                "stray/Bad.tla",
                "---- MODULE Bad ----\n====",
                "add stray spec",
            )
            res_stray = coord.coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=stray_sha,
                    diff_text=git_diff(repo, root_sha, stray_sha),
                    commit_file_provider=provider,
                ))
            self.assertTrue(res_stray.blocked)
            self.assertEqual(res_stray.verified_mode, "advisory_unverified")

        # Stray `.tla` in a root commit fails closed via snapshot fallback.
        mem_prov = InMemoryCommitFileProvider()
        mem_root = mem_prov.add_commit(
            make_oid("stray_root"),
            {"stray/RootBad.tla": "---- MODULE RootBad ----\n===="},
        )
        root_stray_diff = (
            "diff --git a/stray/RootBad.tla b/stray/RootBad.tla\n"
            "new file mode 100644\n"
            "--- /dev/null\n+++ b/stray/RootBad.tla\n"
            "@@ -0,0 +1,2 @@\n+---- MODULE RootBad ----\n+====\n")
        res_mem_root = coord.coordinate_sync(
            CoordinateCommitRequest(
                commit_sha=mem_root,
                diff_text=root_stray_diff,
                commit_file_provider=mem_prov,
            ))
        self.assertTrue(res_mem_root.blocked)
        self.assertIsNotNone(res_mem_root.spec_hygiene_result)
        assert res_mem_root.spec_hygiene_result is not None
        self.assertFalse(res_mem_root.spec_hygiene_result.ok)

        # Unverifiable hygiene (stub provider without parent & not root) fails
        # closed under ENFORCE instead of silently returning None.
        res_stub = coord.coordinate_sync(
            CoordinateCommitRequest(
                commit_sha=make_oid("stub_c"),
                diff_text="",
                commit_file_provider=StubCommitFileProvider(),
            ))
        self.assertTrue(res_stub.blocked)
        self.assertIsNotNone(res_stub.spec_hygiene_result)
        assert res_stub.spec_hygiene_result is not None
        self.assertFalse(res_stub.spec_hygiene_result.ok)

    def test_dep_error_skips_history_with_warning_and_forwards_validator_limits(
            self) -> None:
        recorded_limits: list[tuple[int, int]] = []

        class _DepErrProvider(InMemoryCommitFileProvider):

            def stateful_dependency_paths(
                self,
                commit_sha: str,
                seed_paths: object,
                *,
                max_hops: int = 2,
                max_package_siblings: int = 16,
                max_blob_bytes: int = 16 * 1024 * 1024,
            ) -> frozenset[str]:
                del commit_sha, seed_paths, max_blob_bytes
                recorded_limits.append((max_hops, max_package_siblings))
                raise CommitFileProviderError("dep err", error_code="DEP_ERR")

        dep_prov = _DepErrProvider()
        dp0 = dep_prov.add_commit(make_oid("dp0"),
                                  {"src/a.py": "def step(x):\n    return x\n"})
        dp1 = dep_prov.add_commit(
            make_oid("dp1"),
            {"src/a.py": "def step(x):\n    return x + 1\n"},
            parents=(dp0, ),
        )
        dec_a = make_stateful_decision("src/a.py",
                                       post_added_lines=(2, ),
                                       enclosing_symbol="step")
        span_a = make_diff_span("src/a.py", post_added_lines=(2, ))
        ok_solver = ThreadCheckingSmtSolver(
            SolverDispatchResult(engine="smt", status="verified", passed=True))

        async def _ok_b3(req: SpecialistFileRequest) -> SpecialistFileProposal:
            del req
            return SpecialistFileProposal(
                file_path="src/a.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                engine="smt",
                anchors=(SymbolAnchor(
                    file_path="src/a.py",
                    symbol_name="step",
                    start_line=1,
                    end_line=2,
                    image_role="post",
                ), ),
                smt_artifact=_dummy_smt_artifact(),
            )

        custom_val = ReceiptSoundnessValidator(max_hops=3,
                                               max_package_siblings=7)
        with tempfile.TemporaryDirectory() as tmp:
            res = GateV2FormalCoordinator(
                config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
                specialist_runner=CallbackSpecialist(_ok_b3),
                smt_runner=ok_solver,
                validator=custom_val,
            ).coordinate_sync(
                CoordinateCommitRequest(
                    commit_sha=dp1,
                    diff_text="",
                    diffs_by_file={"./src/a.py": span_a},
                    commit_file_provider=dep_prov,
                    swarm_cache_root=Path(tmp) / "swarm",
                    change_key="I4444444444444444444444444444444444444444",
                    state_surface_verdict=StateSurfaceVerdict(
                        commit_sha=dp1, file_decisions=(dec_a, )),
                ))
            self.assertTrue(res.passed)
            self.assertIsNotNone(res.receipt_path)
            self.assertIsNone(res.history_record)
            self.assertEqual(recorded_limits, [(3, 7)])
            self.assertTrue(
                any("Skipped last_verified_formal_receipt anchoring" in w
                    for w in res.warnings))
            self.assertIsNone(
                load_last_verified_formal_receipt(
                    "I4444444444444444444444444444444444444444",
                    Path(tmp) / "swarm",
                ))

    def test_aggregate_from_payloads_persists_and_enforces_soundness(
            self) -> None:
        c_sha = make_oid("agg_int_c")
        p_sha = make_oid("agg_int_p")
        dec = make_stateful_decision("src/state.py", ring="ring2")
        verdict = StateSurfaceVerdict(commit_sha=c_sha, file_decisions=(dec, ))
        coord = GateV2FormalCoordinator(config=FormalCoordinatorConfig(
            state_gate_mode="ENFORCE"))
        self.assertEqual(coord.config.state_gate_mode, "ENFORCE")

        with tempfile.TemporaryDirectory() as tmp:
            swarm_root = Path(tmp) / "swarm"
            agg_res = coord.aggregate_from_payloads(
                AggregatePayloadsRequest(
                    commit_sha=c_sha,
                    parent_sha=p_sha,
                    state_surface_verdict=verdict,
                    proposals=(SpecialistFileProposal(
                        file_path="src/state.py",
                        kind="exemption_claim",
                        proof_mode="not_state_mutating",
                        exemption_reason="read-only diagnostic",
                    ), ),
                    exemption_payload={
                        "exemption_decisions": [{
                            "file": "src/state.py",
                            "verdict": "approve_exemption",
                            "reason": "verified read-only",
                        }]
                    },
                    swarm_cache_root=swarm_root,
                    change_key="I2222222222222222222222222222222222222222",
                    recorded_at="2026-11-22T18:05:00Z",
                ))
            self.assertTrue(agg_res.passed)
            self.assertEqual(agg_res.verified_mode, "not_state_mutating")
            self.assertIsNotNone(agg_res.receipt_path)
            self.assertIsNotNone(agg_res.history_record)
            self.assertIsNotNone(load_commit_receipt(swarm_root, c_sha))

        # Unpersisted mode returns receipt_path=None.
        agg_mem = coord.aggregate_from_payloads(
            AggregatePayloadsRequest(
                commit_sha=c_sha,
                parent_sha=p_sha,
                state_surface_verdict=verdict,
                proposals=(SpecialistFileProposal(
                    file_path="src/state.py",
                    kind="exemption_claim",
                    proof_mode="not_state_mutating",
                ), ),
                exemption_payload={
                    "exemption_decisions": [{
                        "file": "src/state.py",
                        "verdict": "approve_exemption",
                        "reason": "verified",
                    }]
                },
                swarm_cache_root=None,
            ))
        self.assertIsNone(agg_mem.receipt_path)

        # Unverified anchored_proof (pre_verified_solver_result=None) blocks.
        agg_unverified = coord.aggregate_from_payloads(
            AggregatePayloadsRequest(
                commit_sha=c_sha,
                parent_sha=p_sha,
                state_surface_verdict=verdict,
                proposals=(SpecialistFileProposal(
                    file_path="src/state.py",
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    anchors=(make_symbol_anchor("src/state.py"), ),
                    pre_verified_solver_result=None,
                ), ),
            ))
        self.assertTrue(agg_unverified.blocked)

    def test_aggregate_from_payloads_validates_state_surface_coverage(
            self) -> None:
        c_sha = make_oid("agg_cov_c")
        p_sha = make_oid("agg_cov_p")
        coord = GateV2FormalCoordinator(config=FormalCoordinatorConfig(
            state_gate_mode="ENFORCE"))
        docs_only = (StateSurfaceFileDecision(
            rel_path="docs/note.md",
            disposition="stateless_fast_skip",
            fast_skip_reason="non_code",
            diff_tier="tier_a",
        ), )

        def _aggregate(
            verdict_sha: str,
            changed_files: tuple[str, ...] | None,
        ) -> gate_v2_result_types.FormalCoordinatorResult:
            evidence = None if changed_files is None else (
                CommitBoundaryEvidence(
                    commit_sha=c_sha,
                    parent_sha=p_sha,
                    has_test_delta=False,
                    single_commit_changed_files=changed_files,
                ))
            return coord.aggregate_from_payloads(
                AggregatePayloadsRequest(
                    commit_sha=c_sha,
                    parent_sha=p_sha,
                    state_surface_verdict=StateSurfaceVerdict(
                        commit_sha=verdict_sha, file_decisions=docs_only),
                    boundary_evidence=evidence,
                ))

        # A verdict omitting a changed stateful file must not fast-skip.
        with self.assertRaises(FormalGateError) as ctx_omit:
            _aggregate(c_sha, ("docs/note.md", "src/state.py"))
        self.assertEqual(ctx_omit.exception.error_code,
                         "INCOMPLETE_DIFF_COVERAGE")

        # A verdict computed for another commit fails closed as well.
        with self.assertRaises(FormalGateError) as ctx_sha:
            _aggregate(make_oid("agg_cov_other"), ("docs/note.md", ))
        self.assertEqual(ctx_sha.exception.error_code,
                         "STATE_SURFACE_COMMIT_MISMATCH")

        # Complete coverage aggregates; boundary evidence stays optional.
        for changed_files in (("docs/note.md", ), None):
            with self.subTest(changed_files=changed_files):
                res = _aggregate(c_sha, changed_files)
                self.assertTrue(res.passed)
                self.assertEqual(res.verified_mode, "stateless_fast_skip")

    def test_strict_anchor_checker_blocks_degraded_boundary_end_to_end(
            self) -> None:
        with TempGitRepo() as repo:
            base = repo.head_sha()
            c_state = repo.commit_file(
                "src/engine.py",
                "import threading\nmu = threading.Lock()\n"
                "def run():\n    with mu:\n        return 1\n",
                "feat: add engine lock without test",
            )
            provider = GitBlobCommitFileProvider(repo.path)
            timeout_solver = ThreadCheckingSmtSolver(
                SolverDispatchResult(
                    engine="smt",
                    status="inconclusive_boundary",
                    passed=False,
                    timed_out=True,
                    reason="Z3 timed out at 8.0s on nonlinear arithmetic",
                ))

            async def _propose_smt(
                    req: SpecialistFileRequest) -> SpecialistFileProposal:
                return SpecialistFileProposal(
                    file_path=req.file_decision.rel_path,
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    engine="smt",
                    anchors=(SymbolAnchor(
                        file_path="src/engine.py",
                        symbol_name="run",
                        start_line=3,
                        end_line=5,
                        image_role="post",
                    ), ),
                    smt_artifact=_dummy_smt_artifact(),
                )

            request = CoordinateCommitRequest(
                commit_sha=c_state,
                diff_text=git_diff(repo, base, c_state),
                commit_file_provider=provider,
                red_green_verdict=green_rg_verdict(c_state),
            )
            disallowed = ("src/engine.py: degraded_boundary anchor check "
                          "failed [DEGRADED_BOUNDARY_DISALLOWED].")
            for allow_degraded, expected_mode, expected_blocks in (
                (True, "inconclusive_boundary", ()),
                (False, "advisory_unverified", (disallowed, )),
            ):
                with self.subTest(allow_degraded_boundary=allow_degraded):
                    cfg = FormalCoordinatorConfig(
                        state_gate_mode="ENFORCE",
                        anchor_checker=StateAnchorChecker(
                            allow_degraded_boundary=allow_degraded),
                    )
                    res = GateV2FormalCoordinator(
                        config=cfg,
                        specialist_runner=CallbackSpecialist(_propose_smt),
                        smt_runner=timeout_solver,
                    ).coordinate_sync(request)
                    self.assertEqual(res.passed, allow_degraded)
                    self.assertEqual(res.verified_mode, expected_mode)
                    self.assertEqual(res.blocking_reasons, expected_blocks)
                    # The coordinator verdict must agree with the validator
                    # sharing its checker instead of passing a receipt the
                    # validator immediately rejects.
                    validation = ReceiptSoundnessValidator(
                        anchor_checker=cfg.anchor_checker).validate_receipt(
                            res.receipt,
                            expected_commit_sha=c_state,
                            expected_parent_sha=base,
                            state_gate_mode="ENFORCE",
                            required_stateful_files=("src/engine.py", ),
                            commit_provider=provider,
                        )
                    self.assertEqual(validation.valid, allow_degraded,
                                     validation.issues)


class PairedStageRecallCorporaTest(unittest.TestCase):
    """Paired `HISTORICAL_BUG_CORPUS` vs `CLEAN_CONTROL_CORPUS` stage recall."""

    HISTORICAL_BUG_CORPUS: tuple[tuple[str, str, str, str, str], ...] = (
        (
            "Base128Stream_bitshift",
            "ts/Base128Stream.ts",
            "function readVarint(b: number) { return b & 0x7f; }\n",
            "function readVarint(b: number) { return (b & 0x7f) << 7; }\n",
            "@@ -1 +1 @@\n"
            "-function readVarint(b: number) { return b & 0x7f; }\n"
            "+function readVarint(b: number) { return (b & 0x7f) << 7; }\n",
        ),
        (
            "ChunkQueue_consume",
            "ts/ChunkQueue.ts",
            "class ChunkQueue { consume(n: number) "
            "{ this.bufferedBytes -= n; } }\n",
            "class ChunkQueue { consume(n: number) "
            "{ if (n <= 0) return; this.bufferedBytes -= n; } }\n",
            "@@ -1 +1 @@\n"
            "-class ChunkQueue { consume(n: number) "
            "{ this.bufferedBytes -= n; } }\n"
            "+class ChunkQueue { consume(n: number) "
            "{ if (n <= 0) return; this.bufferedBytes -= n; } }\n",
        ),
        (
            "ControlPacketParser_resetGeneration",
            "ts/ControlPacketParser.ts",
            "class ControlPacketParser { reset() "
            "{ this.resetGeneration += 1; } }\n",
            "class ControlPacketParser { reset() "
            "{ this.resetGeneration = 0; } }\n",
            "@@ -1 +1 @@\n"
            "-class ControlPacketParser { reset() "
            "{ this.resetGeneration += 1; } }\n"
            "+class ControlPacketParser { reset() "
            "{ this.resetGeneration = 0; } }\n",
        ),
        (
            "MiroClient_epoch",
            "ts/MiroClient.ts",
            "class MiroClient { start() { this.sessionEpoch++; } }\n",
            "class MiroClient { start() { this.sessionEpoch = 1; } }\n",
            "@@ -1 +1 @@\n"
            "-class MiroClient { start() { this.sessionEpoch++; } }\n"
            "+class MiroClient { start() { this.sessionEpoch = 1; } }\n",
        ),
        (
            "CachingAllowList_absl_mutex",
            "cpp/CachingAllowList.cc",
            "void CachingAllowList::Update() { items_.clear(); }\n",
            "void CachingAllowList::Update() "
            "{ absl::MutexLock l(&mu_); items_.clear(); }\n",
            "@@ -1 +1 @@\n"
            "-void CachingAllowList::Update() { items_.clear(); }\n"
            "+void CachingAllowList::Update() "
            "{ absl::MutexLock l(&mu_); items_.clear(); }\n",
        ),
        (
            "WorkflowYaml_transition_indent",
            "workflows/custom/workflow.yaml",
            "steps:\n  - step: 0\n    on_failure: stop\n",
            "steps:\n  - step: 0\n  on_failure: retry\n",
            "@@ -3 +3 @@\n-    on_failure: stop\n+  on_failure: retry\n",
        ),
        (
            "PythonAst_dedent_shift_in_lock",
            "src/lib/lease.py",
            "import fcntl\ndef run(fd):\n    if ok:\n"
            "        fcntl.flock(fd, 2)\n        work()\n",
            "import fcntl\ndef run(fd):\n    if ok:\n"
            "        fcntl.flock(fd, 2)\n    work()\n",
            "@@ -5 +5 @@\n-        work()\n+    work()\n",
        ),
        (
            "Kotlin_Disposer_UiThread",
            "src/Dialog.kt",
            "@UiThread fun close() { Disposer.dispose(d) }\n",
            "@UiThread fun close() { }\n",
            "@@ -1 +1 @@\n"
            "-@UiThread fun close() { Disposer.dispose(d) }\n"
            "+@UiThread fun close() { }\n",
        ),
        (
            "Go_SyncMutex_goroutine",
            "cmd/srv.go",
            "package main\nfunc f(mu *sync.Mutex) { mu.Lock() }\n",
            "package main\nfunc f(mu *sync.Mutex) { go work() }\n",
            "@@ -2 +2 @@\n"
            "-func f(mu *sync.Mutex) { mu.Lock() }\n"
            "+func f(mu *sync.Mutex) { go work() }\n",
        ),
        (
            "GrpcReactor_OnCancel",
            "cpp/GrpcStream.cc",
            "void Stream::OnCancel() { Finish(Status::CANCELLED); }\n",
            "void Stream::OnCancel() { }\n",
            "@@ -1 +1 @@\n"
            "-void Stream::OnCancel() { Finish(Status::CANCELLED); }\n"
            "+void Stream::OnCancel() { }\n",
        ),
    )

    CLEAN_CONTROL_CORPUS: tuple[tuple[str, str, str, str, str], ...] = (
        (
            "Docs_typo",
            "docs/guide.md",
            "Helo absl::Mutex\n",
            "Hello absl::Mutex\n",
            "@@ -1 +1 @@\n-Helo absl::Mutex\n+Hello absl::Mutex\n",
        ),
        (
            "Python_docstring_and_import_order",
            "src/commands/sbom.py",
            '"""Old absl::Mutex."""\nimport sys\nimport os\n'
            "def f():\n    return sys.platform\n",
            '"""New StateFlow."""\nimport sys\n'
            "def f():\n    return sys.platform\n",
            '@@ -1,3 +1,2 @@\n-"""Old absl::Mutex."""\n'
            '-import sys\n-import os\n+"""New StateFlow."""\n'
            "+import sys\n",
        ),
        (
            "Workflow_yaml_comment",
            "workflows/triage_crashes/workflow.yaml",
            "steps:\n  - step: 0\n    next: 1\n",
            "# comment on next: 2\nsteps:\n  - step: 0\n    next: 1\n",
            "@@ -0,0 +1 @@\n+# comment on next: 2\n",
        ),
        (
            "Cpp17_digit_sep_and_raw_string_comment",
            "emulator/const.cc",
            '#include "a.h"\nconst int K = 1\'000\'000;\n'
            'auto s = R"d(C:\\dir\\)d";\n',
            '#include "a.h"\n// doc: absl::Mutex\n'
            'const int K = 1\'000\'000;\nauto s = R"d(C:\\dir\\)d";\n',
            "@@ -1,0 +2 @@\n+// doc: absl::Mutex\n",
        ),
        (
            "Kotlin_nested_comment_and_fluent_wrap",
            "kt/Fmt.kt",
            "/* outer /* absl::Mutex */ */\n"
            "fun f() = builder.build().normalize()\n",
            "fun f() = builder.build()\n  .normalize()\n",
            "@@ -1,2 +1,2 @@\n"
            "-/* outer /* absl::Mutex */ */\n"
            "-fun f() = builder.build().normalize()\n"
            "+fun f() = builder.build()\n+  .normalize()\n",
        ),
        (
            "TS_import_reorder_and_template",
            "ts/Helper.ts",
            "import './init';\nimport { a, b } from './m';\n"
            "const s = `v=${a}`;\n",
            "import './init';\nimport { b, a } from './m';\n"
            "const s = `v=${a}`;\n",
            "@@ -2 +2 @@\n"
            "-import { a, b } from './m';\n"
            "+import { b, a } from './m';\n",
        ),
        (
            "Go_import_group_format",
            "cmd/fmt.go",
            'package main\nimport "fmt"\n'
            "func f() { fmt.Println(`C:\\dir\\`) }\n",
            'package main\nimport (\n  "fmt"\n)\n'
            "func f() { fmt.Println(`C:\\dir\\`) }\n",
            '@@ -2 +2,3 @@\n-import "fmt"\n'
            '+import (\n+  "fmt"\n+)\n',
        ),
        (
            "Log_wording_in_stateful_file",
            "emulator/worker.cc",
            'class W { absl::Mutex mu_; void f() {\n'
            '  LOG(INFO) << "old msg";\n}};\n',
            'class W { absl::Mutex mu_; void f() {\n'
            '  LOG(INFO) << "new msg";\n}};\n',
            '@@ -2 +2 @@\n'
            '-  LOG(INFO) << "old msg";\n'
            '+  LOG(INFO) << "new msg";\n',
        ),
        (
            "Stateless_CLI_flag",
            "src/commands/launch.py",
            "def add_args(p):\n    p.add_argument('--port')\n",
            "def add_args(p):\n    p.add_argument('--port')\n"
            "    p.add_argument('--host')\n",
            "@@ -2,0 +3 @@\n+    p.add_argument('--host')\n",
        ),
        (
            "Stateless_DTO_and_multiline_block_comment",
            "emulator/dto.cc",
            "/*\n * std::mutex note\n */\nstruct Dto { int a; };\n",
            "/*\n * std::atomic note\n */\nstruct Dto { int a; };\n",
            "@@ -2 +2 @@\n- * std::mutex note\n+ * std::atomic note\n",
        ),
    )

    def test_historical_bug_corpus_100_percent_coordinator_recall(
            self) -> None:
        self.assertEqual(len(self.HISTORICAL_BUG_CORPUS),
                         len(self.CLEAN_CONTROL_CORPUS))
        coord = GateV2FormalCoordinator(config=FormalCoordinatorConfig(
            state_gate_mode="ENFORCE"))
        for name, path, pre, post, hunk in self.HISTORICAL_BUG_CORPUS:
            with self.subTest(bug=name):
                prov = InMemoryCommitFileProvider()
                p_sha = prov.add_commit(make_oid(f"p:{name}"), {path: pre})
                c_sha = prov.add_commit(make_oid(f"c:{name}"), {path: post},
                                        parents=(p_sha, ))
                diff = (f"diff --git a/{path} b/{path}\n"
                        f"--- a/{path}\n+++ b/{path}\n{hunk}")
                res = coord.coordinate_sync(
                    CoordinateCommitRequest(
                        commit_sha=c_sha,
                        diff_text=diff,
                        commit_file_provider=prov,
                    ))
                self.assertTrue(
                    res.state_surface_verdict.requires_formal_receipt, name)
                self.assertTrue(res.blocked, name)
                self.assertTrue(res.would_block_under_enforce, name)
                self.assertEqual(res.stage_funnel["stateful_files"], 1, name)

    def test_clean_control_corpus_zero_over_flagging_zero_invocations(
            self) -> None:
        sp = CallbackSpecialist(lambda r: asyncio.sleep(0, result={}))
        ver = CallbackVerifier(lambda r: asyncio.sleep(0, result={}))
        coord = GateV2FormalCoordinator(
            config=FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
            specialist_runner=sp,
            exemption_verifier=ver,
        )
        for name, path, pre, post, hunk in self.CLEAN_CONTROL_CORPUS:
            with self.subTest(clean=name):
                prov = InMemoryCommitFileProvider()
                p_sha = prov.add_commit(make_oid(f"cp:{name}"), {path: pre})
                c_sha = prov.add_commit(make_oid(f"cc:{name}"), {path: post},
                                        parents=(p_sha, ))
                diff = (f"diff --git a/{path} b/{path}\n"
                        f"--- a/{path}\n+++ b/{path}\n{hunk}")
                res = coord.coordinate_sync(
                    CoordinateCommitRequest(
                        commit_sha=c_sha,
                        diff_text=diff,
                        commit_file_provider=prov,
                    ))
                self.assertFalse(
                    res.state_surface_verdict.requires_formal_receipt, name)
                self.assertTrue(res.passed, name)
                self.assertFalse(res.blocked, name)
                self.assertEqual(res.verified_mode, "stateless_fast_skip",
                                 name)
                self.assertEqual(res.stage_funnel["stateful_files"], 0, name)
        self.assertEqual(len(sp.requests), 0)
        self.assertEqual(len(ver.requests), 0)


if __name__ == "__main__":
    unittest.main()
