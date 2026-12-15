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
"""Unit tests for Gate v2 pure zero-I/O types, context, receipt, and codecs."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import math
import unittest

from core.actor_policy import StateGateMode as ActorStateGateMode
from lib.formal import (
    gate_v2_aggregate_codec as agg_mod,
    gate_v2_artifact_types as art_mod,
    gate_v2_context_and_audit as ctx_mod,
    gate_v2_coordinator_primitives as prim_mod,
    gate_v2_coordinator_types as types_mod,
    gate_v2_disposition_builders as disp_mod,
    gate_v2_proposal_parser as parse_mod,
    gate_v2_receipt_builder as rec_mod,
    gate_v2_result_types as res_mod,
    gate_v2_solver_protocols as proto_mod,
)
from lib.formal.anchor_primitives import FormalGateError
from lib.formal.anchors import (
    ApprovedHunkExemption,
    FileCoverageDisposition,
    StateAnchorChecker,
)
from lib.formal.receipt_validator import ReceiptSoundnessValidator
from lib.formal.spec_hygiene import (
    FormalHygieneViolation,
    FormalSpecHygieneResult,
)
from lib.formal.state_surface_types import (
    StateSurfaceFileDecision,
    StateSurfaceVerdict,
)
from testlib.formal_fakes import (
    InMemoryCommitFileProvider,
    make_authoring_provenance,
    make_authoring_receipt,
    make_diff_span,
    make_file_disposition,
    make_oid,
    make_stateful_hunk,
    make_symbol_anchor,
)
from testlib.gate_v2_fakes import (
    UNICODE_TAG,
    make_stateful_decision,
)


class PrimitivesTest(unittest.TestCase):
    """Covers `gate_v2_coordinator_primitives.py` validators and formatters."""

    def test_timeout_and_duration_validators(self) -> None:
        self.assertEqual(prim_mod.validate_positive_timeout(5, label="t"), 5.0)
        for bad in (True, False, "5", 0, -1.0, math.inf, math.nan):
            with self.subTest(bad_timeout=bad):
                with self.assertRaises(ValueError):
                    prim_mod.validate_positive_timeout(bad, label="t")

        self.assertEqual(prim_mod.validate_non_negative_duration(0, label="d"),
                         0.0)
        for bad in (True, "0", -0.1, math.inf, math.nan):
            with self.subTest(bad_duration=bad):
                with self.assertRaises(ValueError):
                    prim_mod.validate_non_negative_duration(bad, label="d")

    def test_text_enum_mode_and_verdict_filename_validators(self) -> None:
        self.assertEqual(
            prim_mod.validate_text_no_nul(f"ok_{UNICODE_TAG}", label="s"),
            f"ok_{UNICODE_TAG}",
        )
        with self.assertRaises(ValueError):
            prim_mod.validate_text_no_nul("a\x00b", label="s")
        with self.assertRaises(ValueError):
            prim_mod.validate_text_no_nul("bad\ud800", label="s")

        self.assertEqual(prim_mod.normalize_proof_path_kind("B1"), "B1")
        self.assertEqual(prim_mod.normalize_audit_kind("scope_audit"),
                         "scope_audit")
        self.assertEqual(
            prim_mod.normalize_stage2_verdict("approve_exemption"),
            "approve_exemption",
        )
        self.assertEqual(
            prim_mod.normalize_proposal_kind("anchored_proof"),
            "anchored_proof",
        )
        self.assertEqual(prim_mod.normalize_solver_status("verified"),
                         "verified")
        self.assertEqual(
            prim_mod.normalize_escalation_state("WAITING_HUMAN"),
            "WAITING_HUMAN",
        )
        for fn in (
                prim_mod.normalize_proof_path_kind,
                prim_mod.normalize_audit_kind,
                prim_mod.normalize_stage2_verdict,
                prim_mod.normalize_proposal_kind,
                prim_mod.normalize_solver_status,
                prim_mod.normalize_escalation_state,
        ):
            with self.assertRaises(ValueError):
                fn("invalid_value")  # type: ignore[operator]

        self.assertEqual(
            prim_mod.coerce_state_gate_mode(ActorStateGateMode.ENFORCE),
            "ENFORCE",
        )
        self.assertEqual(
            prim_mod.coerce_state_gate_mode(ActorStateGateMode.ADVISORY),
            "ADVISORY",
        )
        self.assertEqual(prim_mod.coerce_state_gate_mode("ENFORCE"), "ENFORCE")
        with self.assertRaises(ValueError):
            prim_mod.coerce_state_gate_mode("UNKNOWN")

        self.assertEqual(
            prim_mod.resolve_expected_review_verdict_filename(False),
            prim_mod.LOCAL_REVIEW_VERDICT_FILENAME,
        )
        self.assertEqual(
            prim_mod.resolve_expected_review_verdict_filename(True),
            prim_mod.GERRIT_REVIEW_VERDICT_FILENAME,
        )
        with self.assertRaises(ValueError):
            prim_mod.resolve_expected_review_verdict_filename(
                1)  # type: ignore[arg-type]

    def test_freeze_string_tuple_rejects_non_iterables_and_mappings(
            self) -> None:
        self.assertEqual(
            prim_mod.freeze_string_tuple(["a", UNICODE_TAG], label="xs"),
            ("a", UNICODE_TAG),
        )
        for bad_seq in (123, None, "str", b"bytes", {"k": "v"}):
            with self.subTest(bad_seq=bad_seq):
                with self.assertRaises(ValueError):
                    prim_mod.freeze_string_tuple(bad_seq, label="xs")

    def test_stage2_schema_and_banner_formatting(self) -> None:
        for kind in ("ring2_exemption", "scope_audit"):
            schema = prim_mod.build_stage2_exemption_schema(
                audit_kind=kind)  # type: ignore[arg-type]
            self.assertEqual(schema["$schema"],
                             prim_mod.JSON_SCHEMA_DRAFT_2020_12)
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            item = schema["properties"]["exemption_decisions"]["items"]
            self.assertEqual(item["type"], "object")
            self.assertEqual(
                item["properties"]["verdict"]["enum"],
                ["approve_exemption", "reject_exemption"],
            )
        banners = prim_mod.format_coordinator_banners(
            verifier_self_modified_files=("src/b.py", "src/a.py"),
            is_degraded=True,
            boundary_reason="nonlinear bitvector timeout",
        )
        self.assertEqual(len(banners), 2)
        self.assertEqual(banners[0],
                         "[Verifier Surface Modified: src/a.py, src/b.py]")
        self.assertIn("[Formal State Gate: DEGRADED", banners[1])
        self.assertIn("nonlinear bitvector timeout", banners[1])
        self.assertIn(
            "unspecified boundary",
            prim_mod.format_coordinator_banners(is_degraded=True)[0],
        )
        self.assertEqual(prim_mod.format_coordinator_banners(), ())


class ArtifactAndProtocolTypesTest(unittest.TestCase):
    """Covers `gate_v2_artifact_types.py` and `gate_v2_solver_protocols.py`."""

    def test_solver_timeout_policy_engine_lookup_and_validation(self) -> None:
        pol = art_mod.SolverTimeoutPolicy.capsule_max()
        self.assertEqual(pol.timeout_for_engine("tlc"),
                         prim_mod.CAPSULE_TLC_TIMEOUT_SEC)
        self.assertEqual(pol.timeout_for_engine("lean"),
                         prim_mod.CAPSULE_LEAN_TIMEOUT_SEC)
        self.assertEqual(pol.timeout_for_engine("smt"),
                         prim_mod.CAPSULE_Z3_TIMEOUT_SEC)
        self.assertEqual(pol.timeout_for_engine("none"),
                         prim_mod.DEFAULT_PROVIDER_TIMEOUT_SEC)
        with self.assertRaises(ValueError):
            art_mod.SolverTimeoutPolicy(z3_timeout_sec=0.0)

    def test_tlc_proof_artifact_validation(self) -> None:
        tlc = art_mod.TlcProofArtifact(
            buggy_tla_source="---- MODULE Buggy ----\n====",
            buggy_cfg_source="INIT Init",
            fixed_tla_source="---- MODULE Fixed ----\n====",
            fixed_cfg_source="INIT Init",
            target="Safe",
            module_sources={"Helper.tla": "---- MODULE Helper ----\n===="},
            allowed_differing_ops=("Step", ),
        )
        self.assertEqual(tlc.target, "Safe")
        self.assertIn("Helper.tla", tlc.module_sources)
        bad_cases = (
            dict(buggy_tla_source=" ",
                 buggy_cfg_source="INIT",
                 fixed_tla_source="x",
                 fixed_cfg_source="INIT",
                 target="Safe"),
            dict(buggy_tla_source="x",
                 buggy_cfg_source="y",
                 fixed_tla_source="z",
                 fixed_cfg_source="w",
                 target=None,
                 expect_deadlock=False),
            dict(buggy_tla_source="x",
                 buggy_cfg_source="y",
                 fixed_tla_source="z",
                 fixed_cfg_source="w",
                 target="Safe",
                 module_sources={"../escape.tla": "x"}),
            dict(buggy_tla_source="x",
                 buggy_cfg_source="y",
                 fixed_tla_source="z",
                 fixed_cfg_source="w",
                 target="Safe",
                 module_sources="bad"),
            dict(buggy_tla_source="x",
                 buggy_cfg_source="y",
                 fixed_tla_source="z",
                 fixed_cfg_source="w",
                 target="Safe",
                 buggy_module_name="../Bad"),
        )
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    art_mod.TlcProofArtifact(**
                                             kwargs)  # type: ignore[arg-type]

    def test_tlc_proof_artifact_requires_distinct_tla_module_identifiers(
            self) -> None:
        base = dict(buggy_tla_source="x",
                    buggy_cfg_source="y",
                    fixed_tla_source="z",
                    fixed_cfg_source="w",
                    target="Safe")
        tlc = art_mod.TlcProofArtifact(
            **base,  # type: ignore[arg-type]
            buggy_module_name=" Buggy_v2 ",
            fixed_module_name="_Fixed2",
            module_sources={
                "Helper.tla": "h",
                "Util_2": "u"
            },
        )
        self.assertEqual(tlc.buggy_module_name, "Buggy_v2")
        self.assertEqual(tlc.fixed_module_name, "_Fixed2")
        self.assertEqual(set(tlc.module_sources), {"Helper.tla", "Util_2"})
        self.assertEqual(tlc.mode, "state_transition_proof")

        bad_overrides = (
            # Not TLA+ module identifiers ('.' would stage as '..tla').
            dict(buggy_module_name="."),
            dict(fixed_module_name="Fixed."),
            dict(buggy_module_name="Buggy.tla"),
            dict(buggy_module_name="Bug gy"),
            dict(fixed_module_name="1Fixed"),
            dict(module_sources={".tla": "h"}),
            dict(module_sources={"Helper.TLA": "h"}),
            dict(module_sources={"dir/Helper": "h"}),
            # Colliding names would overwrite each other's staged file.
            dict(buggy_module_name="Same", fixed_module_name="Same"),
            dict(buggy_module_name="Spec", fixed_module_name="SPEC"),
            dict(module_sources={"Buggy": "h"}),
            dict(module_sources={"fixed.tla": "h"}),
            dict(module_sources={
                "Helper": "h",
                "Helper.tla": "h2"
            }),
            dict(module_sources={
                "Helper": "h",
                "helper": "h2"
            }),
        )
        for override in bad_overrides:
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    art_mod.TlcProofArtifact(
                        **base, **override)  # type: ignore[arg-type]

    def test_smt_proof_artifact_validation(self) -> None:
        smt_t = art_mod.SmtProofArtifact(
            mode="state_transition_proof",
            buggy_source="(check-sat)",
            fixed_source="(check-sat)",
        )
        self.assertEqual(smt_t.step_fn, "step")
        smt_e = art_mod.SmtProofArtifact(
            mode="equivalence_proof",
            equiv_source="(check-sat)",
        )
        self.assertEqual(smt_e.old_step_fn, "old_step")
        with self.assertRaises(ValueError):
            art_mod.SmtProofArtifact(
                mode="not_state_mutating",  # type: ignore[arg-type]
                equiv_source="x",
            )
        with self.assertRaises(ValueError):
            art_mod.SmtProofArtifact(
                mode="state_transition_proof",
                buggy_source="",
                fixed_source="x",
            )
        with self.assertRaises(ValueError):
            art_mod.SmtProofArtifact(mode="equivalence_proof",
                                     equiv_source=" ")

    def test_lean_proof_artifact_validates_symbol_names_and_mode(self) -> None:
        lean = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source="theorem t : True := trivial",
            theorem_name="t",
            has_domain_restriction=True,
        )
        self.assertTrue(lean.has_domain_restriction)
        self.assertEqual(lean.precond_name, "P")
        with self.assertRaises(ValueError):
            art_mod.LeanProofArtifact(
                mode="bad",  # type: ignore[arg-type]
                source="x",
                theorem_name="t",
            )
        with self.assertRaises(ValueError):
            art_mod.LeanProofArtifact(
                mode="equivalence_proof",
                source="  ",
                theorem_name="t",
            )
        for attr in (
                "precond_name",
                "postcond_name",
                "buggy_step_name",
                "fixed_step_name",
                "old_step_name",
                "new_step_name",
        ):
            with self.subTest(empty_attr=attr):
                with self.assertRaises(ValueError):
                    art_mod.LeanProofArtifact(
                        mode="state_transition_proof",
                        source="theorem t : True := trivial",
                        theorem_name="t",
                        **{attr: "   "},
                    )
            with self.subTest(nul_attr=attr):
                with self.assertRaises(ValueError):
                    art_mod.LeanProofArtifact(
                        mode="state_transition_proof",
                        source="theorem t : True := trivial",
                        theorem_name="t",
                        **{attr: "bad\x00name"},
                    )

    def test_solver_dispatch_result_invariants(self) -> None:
        sres = art_mod.SolverDispatchResult(
            engine="smt",
            status="verified",
            passed=True,
            is_constant_state_reset=True,
            metadata={"solver": "z3"},
        )
        self.assertTrue(sres.requires_stage2_scope_audit)
        with self.assertRaises(ValueError):
            art_mod.SolverDispatchResult(engine="smt",
                                         status="rejected",
                                         passed=True)
        with self.assertRaises(ValueError):
            art_mod.SolverDispatchResult(engine="smt",
                                         status="verified",
                                         passed=False)
        with self.assertRaises(ValueError):
            art_mod.SolverDispatchResult(
                engine="smt",
                status="rejected",
                passed=False,
                metadata="bad",  # type: ignore[arg-type]
            )

    def test_enclosing_context_validates_line_windows_and_blob_types(
            self) -> None:
        ctx = proto_mod.EnclosingFileContext(
            file_path=f"src/{UNICODE_TAG}/s.cc",
            old_path=f"src/{UNICODE_TAG}/old.cc",
            line_windows=((1, 10), (20, 25)),
            companion_headers={f"src/{UNICODE_TAG}/s.h": "struct S {};"},
        )
        self.assertEqual(ctx.file_path, f"src/{UNICODE_TAG}/s.cc")
        with self.assertRaises(FrozenInstanceError):
            ctx.truncated = True  # type: ignore[misc]
        for bad_windows in (
            ((10, 5), ),
            ((1, ), ),
            ((1, 2, 3), ),
            ("12", ),
            (123, ),
        ):
            with self.subTest(bad_windows=bad_windows):
                with self.assertRaises(ValueError):
                    proto_mod.EnclosingFileContext(
                        file_path="a.cc",
                        line_windows=bad_windows,  # type: ignore[arg-type]
                    )
        with self.assertRaises(ValueError):
            proto_mod.EnclosingFileContext(
                file_path="a.cc",
                pre_blob_text=123,  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            proto_mod.EnclosingFileContext(
                file_path="a.cc",
                companion_headers="bad",  # type: ignore[arg-type]
            )

    def test_b1_lookup_and_probe_options_invariants(self) -> None:
        auth = make_authoring_receipt("src/state.py")
        hit = proto_mod.B1LookupResult(
            file_path="src/state.py",
            hit=True,
            authoring_receipt=auth,
            provenance=auth.provenance,
            requires_stage2_scope_audit=False,
        )
        self.assertTrue(hit.hit)
        with self.assertRaises(ValueError):
            proto_mod.B1LookupResult(file_path="src/state.py", hit=True)

        custom_val = ReceiptSoundnessValidator(
            max_hops=4,
            max_package_siblings=9,
            max_blob_bytes=4096,
        )
        opts = proto_mod.B1ProbeOptions(validator=custom_val)
        self.assertEqual(opts.effective_max_hops, 4)
        self.assertEqual(opts.effective_max_package_siblings, 9)
        self.assertEqual(opts.effective_max_blob_bytes, 4096)
        self.assertIs(opts.resolve_validator(), custom_val)
        with self.assertRaises(ValueError):
            proto_mod.B1ProbeOptions(max_hops=-1)
        with self.assertRaises(ValueError):
            proto_mod.B1ProbeOptions(validator="bad")  # type: ignore[arg-type]

    def test_b1_probe_options_reject_unknown_engines_fail_fast(self) -> None:
        opts = proto_mod.B1ProbeOptions(engines=["smt", "tlc"])
        self.assertEqual(opts.engines, ("smt", "tlc"))
        for bad_engines in (("tlc", "bogus", "smt"), ("TLC", ), (None, ),
                            "tlc", 42):
            with self.subTest(bad_engines=bad_engines):
                with self.assertRaises(ValueError):
                    proto_mod.B1ProbeOptions(
                        engines=bad_engines)  # type: ignore[arg-type]

    def test_shared_timeout_classifier_and_security_codes(self) -> None:
        self.assertIn("SCRATCH_SYMLINK_REJECTED",
                      proto_mod.SECURITY_SOLVER_CODES)
        self.assertTrue(
            proto_mod.is_timeout_error(
                FormalGateError("t", details={"timed_out": True})))
        self.assertTrue(
            proto_mod.is_timeout_error(
                FormalGateError("t", error_code="SOLVER_TIMEOUT")))
        self.assertTrue(
            proto_mod.is_timeout_error(FormalGateError("solver timed out")))
        self.assertFalse(
            proto_mod.is_timeout_error(FormalGateError("syntax error")))


class CoordinatorDtosAndProposalParserTest(unittest.TestCase):
    """Covers `gate_v2_coordinator_types`, `proposal_parser`, `result_types`."""

    def test_specialist_request_proposal_and_stage2_dtos(self) -> None:
        sha = make_oid("c1")
        parent = make_oid("p1")
        dec = make_stateful_decision("src/state.py")
        ctx = proto_mod.EnclosingFileContext(file_path="src/state.py")
        req = types_mod.SpecialistFileRequest(
            commit_sha=sha,
            parent_sha=parent,
            file_decision=dec,
            diff_span=None,
            enclosing_context=ctx,
            attempt_index=1,
            max_attempts=2,
            previous_error="first err",
        )
        self.assertEqual(req.attempt_index, 1)
        with self.assertRaises(ValueError):
            types_mod.SpecialistFileRequest(
                commit_sha=sha,
                parent_sha=parent,
                file_decision=dec,
                diff_span=None,
                enclosing_context=ctx,
                attempt_index=3,
                max_attempts=2,
            )

        anchor = make_symbol_anchor("src/state.py")
        prop = types_mod.SpecialistFileProposal(
            file_path="src/state.py",
            kind="anchored_proof",
            proof_mode="state_transition_proof",
            engine="smt",
            anchors=(anchor, ),
            has_domain_restriction=True,
        )
        self.assertTrue(prop.requires_stage2_scope_audit)
        with self.assertRaises(ValueError):
            types_mod.SpecialistFileProposal(
                file_path="src/state.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                anchors=("bad", ),  # type: ignore[arg-type]
            )

        s2_req = types_mod.Stage2AuditRequest(
            file_path="src/state.py",
            commit_sha=sha,
            audit_kind="scope_audit",
            source_path="B1",
            file_decision=dec,
            diff_span=None,
            enclosing_context=ctx,
            proof_mode="state_transition_proof",
            is_constant_state_reset=True,
            anchors=(anchor, ),
        )
        self.assertEqual(s2_req.output_schema["$schema"],
                         prim_mod.JSON_SCHEMA_DRAFT_2020_12)

        v_ok = types_mod.Stage2AuditVerdict(
            file_path="src/state.py",
            verdict="approve_exemption",
            reason="pure reset routine",
            approved=True,
            audit_kind="scope_audit",
        )
        self.assertTrue(v_ok.approved)
        for bad_kwargs in (
                dict(file_path="a.py",
                     verdict="approve_exemption",
                     reason="ok",
                     approved=False),
                dict(file_path="a.py",
                     verdict="approve_exemption",
                     reason="  ",
                     approved=True),
                dict(file_path="a.py",
                     verdict="approve_exemption",
                     reason="ok",
                     approved=True,
                     schema_valid=False),
        ):
            with self.assertRaises(ValueError):
                types_mod.Stage2AuditVerdict(
                    **bad_kwargs)  # type: ignore[arg-type]

    def test_coordinator_config_record_and_result_consistency_invariants(
            self) -> None:
        sha = make_oid("res_c")
        parent = make_oid("res_p")
        ev = res_mod.CommitBoundaryEvidence(
            commit_sha=sha,
            parent_sha=parent,
            has_test_delta=False,
            red_green_verdict_bound=True,
            changed_test_files=("tests/a_test.py", ),
            single_commit_changed_files=("src/state.py", "tests/a_test.py"),
        )
        self.assertTrue(ev.satisfies_boundary)
        cfg = res_mod.FormalCoordinatorConfig(can_mutate_remote=True)
        self.assertEqual(cfg.expected_review_verdict_filename,
                         prim_mod.GERRIT_REVIEW_VERDICT_FILENAME)
        with self.assertRaises(ValueError):
            res_mod.FormalCoordinatorConfig(
                timeouts="bad")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            res_mod.FormalCoordinatorConfig(
                anchor_checker="bad")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            res_mod.FormalCoordinatorConfig(engines_search_order=())
        with self.assertRaises(ValueError):
            res_mod.FileCoordinationRecord(
                file_path="src/state.py",
                resolution_path="B3",
                disposition="bad",  # type: ignore[arg-type]
            )

        # FormalCoordinatorResult enforces passed != blocked & element types.
        verdict = StateSurfaceVerdict(commit_sha=sha, file_decisions=())
        base_res = rec_mod.build_commit_receipt_and_result(
            commit_sha=sha,
            parent_sha=parent,
            config=res_mod.FormalCoordinatorConfig(),
            state_surface_verdict=verdict,
            file_records=(),
        )
        with self.assertRaises(ValueError):
            res_mod.FormalCoordinatorResult(
                commit_sha=sha,
                parent_sha=parent,
                state_gate_mode="ENFORCE",
                can_mutate_remote=False,
                expected_review_verdict_filename=prim_mod.
                LOCAL_REVIEW_VERDICT_FILENAME,
                receipt=base_res.receipt,
                passed=True,
                blocked=True,
                escalation_state="NONE",
                verified_mode="stateless_fast_skip",
                would_block_under_enforce=False,
                state_surface_verdict=verdict,
            )
        with self.assertRaises(ValueError):
            res_mod.FormalCoordinatorResult(
                commit_sha=sha,
                parent_sha=parent,
                state_gate_mode="ENFORCE",
                can_mutate_remote=False,
                expected_review_verdict_filename=prim_mod.
                LOCAL_REVIEW_VERDICT_FILENAME,
                receipt="bad",  # type: ignore[arg-type]
                passed=True,
                blocked=False,
                escalation_state="NONE",
                verified_mode="stateless_fast_skip",
                would_block_under_enforce=False,
                state_surface_verdict=verdict,
            )
        with self.assertRaises(ValueError):
            res_mod.FormalCoordinatorResult(
                commit_sha=sha,
                parent_sha=parent,
                state_gate_mode="ENFORCE",
                can_mutate_remote=False,
                expected_review_verdict_filename=prim_mod.
                LOCAL_REVIEW_VERDICT_FILENAME,
                receipt=base_res.receipt,
                passed=True,
                blocked=False,
                escalation_state="NONE",
                verified_mode="stateless_fast_skip",
                would_block_under_enforce=False,
                state_surface_verdict=verdict,
                file_records=("not_a_record", ),  # type: ignore[arg-type]
            )

    def test_parse_specialist_proposal_rejects_pre_verified_by_default(
            self) -> None:
        pre_res = art_mod.SolverDispatchResult(engine="smt",
                                               status="verified",
                                               passed=True)
        prop_obj = types_mod.SpecialistFileProposal(
            file_path="src/state.py",
            kind="anchored_proof",
            proof_mode="state_transition_proof",
            pre_verified_solver_result=pre_res,
        )
        mapping_payload = {
            "file_path": "src/state.py",
            "kind": "anchored_proof",
            "proof_mode": "state_transition_proof",
            "pre_verified_solver_result": {
                "engine": "smt",
                "status": "verified",
                "passed": True,
            },
        }
        with self.assertRaises(ValueError):
            parse_mod.parse_specialist_proposal(
                prop_obj, expected_file_path="src/state.py")
        with self.assertRaises(ValueError):
            parse_mod.parse_specialist_proposal(
                mapping_payload, expected_file_path="src/state.py")
        self.assertIs(
            parse_mod.parse_specialist_proposal(
                prop_obj,
                expected_file_path="src/state.py",
                allow_pre_verified=True,
            ),
            prop_obj,
        )
        parsed = parse_mod.parse_specialist_proposal(
            mapping_payload,
            expected_file_path="src/state.py",
            allow_pre_verified=True,
        )
        self.assertIsNotNone(parsed.pre_verified_solver_result)

    def test_parse_specialist_proposal_rejects_lean_skip_syntax_precheck(
            self) -> None:
        lean_bad = art_mod.LeanProofArtifact(
            mode="equivalence_proof",
            source="theorem t : True := trivial",
            theorem_name="t",
            skip_syntax_precheck=True,
        )
        prop_obj = types_mod.SpecialistFileProposal(
            file_path="src/state.py",
            kind="anchored_proof",
            proof_mode="equivalence_proof",
            lean_artifact=lean_bad,
        )
        with self.assertRaises(ValueError):
            parse_mod.parse_specialist_proposal(
                prop_obj, expected_file_path="src/state.py")
        with self.assertRaises(ValueError):
            parse_mod.parse_specialist_proposal(
                {
                    "file_path": "src/state.py",
                    "kind": "anchored_proof",
                    "proof_mode": "equivalence_proof",
                    "lean_artifact": {
                        "mode": "equivalence_proof",
                        "source": "theorem t : True := trivial",
                        "theorem_name": "t",
                        "skip_syntax_precheck": True,
                    },
                },
                expected_file_path="src/state.py",
            )

    def test_parse_specialist_proposal_rejects_tlc_soundness_override_flags(
            self) -> None:
        base_tlc = {
            "buggy_tla_source": "b",
            "buggy_cfg_source": "bc",
            "fixed_tla_source": "f",
            "fixed_cfg_source": "fc",
            "target": "Inv",
        }
        for bad_override in (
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
            with self.subTest(bad_override=bad_override):
                tlc_dict = {**base_tlc, **bad_override}
                with self.assertRaises(ValueError):
                    parse_mod.parse_specialist_proposal(
                        {
                            "file_path": "src/state.py",
                            "kind": "anchored_proof",
                            "proof_mode": "state_transition_proof",
                            "tlc_artifact": tlc_dict,
                        },
                        expected_file_path="src/state.py",
                    )
                prop = types_mod.SpecialistFileProposal(
                    file_path="src/state.py",
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    tlc_artifact=art_mod.TlcProofArtifact(
                        **tlc_dict),  # type: ignore[arg-type]
                )
                with self.assertRaises(ValueError):
                    parse_mod.parse_specialist_proposal(
                        prop, expected_file_path="src/state.py")

    def test_parse_specialist_proposal_valid_mapping_with_allow_pre_verified(
            self) -> None:
        anchor = make_symbol_anchor("src/state.py")
        ex = ApprovedHunkExemption(
            file_path="src/state.py",
            hunk_index=0,
            reason="ok",
            stage2_verified=True,
            ring="ring2",
        )
        base_payload = {
            "file_path":
            "src/state.py",
            "kind":
            "anchored_proof",
            "anchors": [
                anchor,
                {
                    "file_path": "src/state.py",
                    "symbol_name": "step",
                    "start_line": 1,
                    "end_line": 2,
                    "image_role": "post",
                },
            ],
            "exemptions": [
                ex,
                {
                    "file_path": "src/state.py",
                    "hunk_index": 1,
                    "reason": "safe",
                    "stage2_verified": True,
                    "ring": "ring2",
                },
            ],
            "boundary_reason":
            None,
            "exemption_reason":
            None,
            "counterexample_summary":
            None,
            "notes":
            None,
            "blocking_findings": ["finding 1"],
        }
        # A proposal carries one artifact matching its proof_mode and engine.
        artifact_cases = (
            ("tlc", "state_transition_proof", "tlc_artifact", {
                "buggy_tla_source": "b",
                "buggy_cfg_source": "bc",
                "fixed_tla_source": "f",
                "fixed_cfg_source": "fc",
                "target": "Inv",
            }),
            ("smt", "equivalence_proof", "smt_artifact", {
                "mode": "equivalence_proof",
                "equiv_source": "(check-sat)",
            }),
            ("lean", "equivalence_proof", "lean_artifact", {
                "mode": "equivalence_proof",
                "source": "theorem t : True := trivial",
                "theorem_name": "t",
            }),
        )
        for engine, proof_mode, artifact_key, artifact in artifact_cases:
            with self.subTest(artifact=artifact_key):
                parsed = parse_mod.parse_specialist_proposal(
                    {
                        **base_payload,
                        "proof_mode": proof_mode,
                        "engine": engine,
                        artifact_key: artifact,
                        "pre_verified_solver_result": {
                            "engine": engine,
                            "status": "verified",
                            "passed": True,
                        },
                    },
                    expected_file_path="src/state.py",
                    allow_pre_verified=True,
                )
                self.assertEqual(len(parsed.anchors), 2)
                self.assertEqual(len(parsed.exemptions), 2)
                self.assertEqual(parsed.boundary_reason, "")
                self.assertIsNotNone(getattr(parsed, artifact_key))
                self.assertIsNotNone(parsed.pre_verified_solver_result)
                self.assertEqual(parsed.proof_artifact_mismatch, "")

    def test_parse_specialist_proposal_rejects_artifact_claim_mismatch(
            self) -> None:
        artifact_types = {
            "tlc_artifact": art_mod.TlcProofArtifact,
            "smt_artifact": art_mod.SmtProofArtifact,
            "lean_artifact": art_mod.LeanProofArtifact,
        }
        tlc = {
            "buggy_tla_source": "b",
            "buggy_cfg_source": "bc",
            "fixed_tla_source": "f",
            "fixed_cfg_source": "fc",
            "target": "Inv",
        }
        smt_transition = {
            "mode": "state_transition_proof",
            "buggy_source": "(check-sat)",
            "fixed_source": "(check-sat)",
        }
        lean_equiv = {
            "mode": "equivalence_proof",
            "source": "theorem t : True := trivial",
            "theorem_name": "t",
        }
        mismatches = (
            ("state_transition_proof", "none", {
                "lean_artifact": lean_equiv
            }, "lean_artifact proves 'equivalence_proof'"),
            ("equivalence_proof", "none", {
                "smt_artifact": smt_transition
            }, "smt_artifact proves 'state_transition_proof'"),
            ("equivalence_proof", "none", {
                "tlc_artifact": tlc
            }, "tlc_artifact proves 'state_transition_proof'"),
            ("state_transition_proof", "none", {
                "tlc_artifact": tlc,
                "smt_artifact": smt_transition
            }, "attaches 2 proof artifacts (tlc_artifact, smt_artifact)"),
            ("state_transition_proof", "tlc", {
                "smt_artifact": smt_transition
            }, "engine 'tlc' does not match the attached smt_artifact"),
        )
        for proof_mode, engine, artifacts, fragment in mismatches:
            claim = {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": proof_mode,
                "engine": engine,
            }
            with self.subTest(fragment=fragment, payload="mapping"):
                with self.assertRaises(ValueError) as ctx_map:
                    parse_mod.parse_specialist_proposal(
                        {
                            **claim,
                            **artifacts
                        },
                        expected_file_path="src/state.py",
                    )
                self.assertIn(fragment, str(ctx_map.exception))
            with self.subTest(fragment=fragment, payload="dto"):
                dto = types_mod.SpecialistFileProposal(
                    **claim,  # type: ignore[arg-type]
                    **{
                        key: artifact_types[key](**fields)
                        for key, fields in artifacts.items()
                    },
                )
                self.assertIn(fragment, dto.proof_artifact_mismatch)
                with self.assertRaises(ValueError) as ctx_dto:
                    parse_mod.parse_specialist_proposal(
                        dto, expected_file_path="src/state.py")
                self.assertIn(fragment, str(ctx_dto.exception))

        # An undeclared engine matches any single artifact proving proof_mode.
        consistent = parse_mod.parse_specialist_proposal(
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "smt_artifact": smt_transition,
            },
            expected_file_path="src/state.py",
        )
        self.assertEqual(consistent.proof_artifact_mismatch, "")

        # Artifacts on non-proof claims are never dispatched, so a degraded
        # boundary may still attach the artifact whose solver timed out.
        degraded = parse_mod.parse_specialist_proposal(
            {
                "file_path": "src/state.py",
                "kind": "degraded_boundary",
                "proof_mode": "inconclusive_boundary",
                "boundary_reason": "Z3 timed out on nonlinear arithmetic",
                "smt_artifact": smt_transition,
            },
            expected_file_path="src/state.py",
        )
        self.assertIsNotNone(degraded.smt_artifact)

    def test_parse_specialist_proposal_normalizes_malformed_mappings(
            self) -> None:
        bad_payloads: tuple[object, ...] = (
            123,
            {
                "file_path": "src/wrong.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "anchors": "not_a_list",
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "anchors": [42],
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "exemptions": [42],
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "blocking_findings": "string_not_list",
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "smt_artifact": {
                    "unknown_field": 1
                },
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "smt_artifact": {},
            },
            {
                "file_path": "src/state.py",
                "kind": "anchored_proof",
                "proof_mode": "state_transition_proof",
                "tlc_artifact": {
                    1: "non_str_key"
                },
            },
        )
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_mod.parse_specialist_proposal(
                        bad,
                        expected_file_path="src/state.py",
                        allow_pre_verified=True,
                    )


class DispositionBuildersTest(unittest.TestCase):
    """Covers pure zero-I/O `gate_v2_disposition_builders.py` helpers."""

    def test_is_ring1_decision_checks_file_and_hunk_rings(self) -> None:
        r1 = make_stateful_decision("src/a.py", ring="ring1")
        r2 = make_stateful_decision("src/b.py", ring="ring2")
        mixed = StateSurfaceFileDecision(
            rel_path="src/c.py",
            disposition="stateful",
            matched_ring="ring2",
            matched_tokens=("control_flow", ),
            stateful_hunks=(make_stateful_hunk("src/c.py", ring="ring1"), ),
            old_path="src/c.py",
            diff_tier="tier_d",
        )
        self.assertTrue(disp_mod.is_ring1_decision(r1))
        self.assertFalse(disp_mod.is_ring1_decision(r2))
        self.assertTrue(disp_mod.is_ring1_decision(mixed))

    def test_build_degraded_ring2_anchored_and_counterexample_helpers(
            self) -> None:
        dec = make_stateful_decision("src/b.py",
                                     ring="ring2",
                                     old_path="src/old_b.py")
        deg = disp_mod.build_degraded_disposition(dec, "  solver timeout  ")
        self.assertEqual(deg.disposition_kind, "degraded_boundary")
        self.assertEqual(deg.old_path, "src/old_b.py")
        self.assertEqual(deg.boundary_reason, "solver timeout")

        r2 = disp_mod.build_ring2_exemption_disposition(dec, "read-only")
        self.assertEqual(r2.disposition_kind, "approved_ring2_exemption")
        self.assertEqual(len(r2.exemptions), 1)
        self.assertTrue(r2.exemptions[0].stage2_verified)

        prop = types_mod.SpecialistFileProposal(
            file_path="src/b.py",
            kind="anchored_proof",
            proof_mode="state_transition_proof",
            engine="smt",
            anchors=(make_symbol_anchor("src/b.py"), ),
        )
        solver_res = art_mod.SolverDispatchResult(
            engine="smt",
            status="verified",
            passed=True,
            has_domain_restriction=True,
        )
        anc = disp_mod.build_anchored_disposition(dec, prop, solver_res)
        self.assertTrue(anc.has_domain_restriction)
        self.assertTrue(anc.requires_stage2_scope_audit)

        ce = disp_mod.build_counterexample_record(
            dec=dec,
            engine="tlc",
            summary="deadlock at state 2",
            extra_blocking_findings=("extra finding", ),
        )
        self.assertTrue(ce.has_counterexample)
        self.assertEqual(len(ce.blocking_reasons), 2)
        self.assertIn("extra finding", ce.blocking_reasons)


class ContextAndStage2ParserTest(unittest.TestCase):
    """Covers `gate_v2_context_and_audit.py` hydration and parser."""

    def test_enclosing_context_hydration_with_paired_header(self) -> None:
        prov = InMemoryCommitFileProvider()
        p_sha = prov.add_commit(
            make_oid("p_ctx"),
            {
                f"src/{UNICODE_TAG}/bus.cc":
                "\n".join(f"int old_{i} = {i};" for i in range(1, 20)),
                f"src/{UNICODE_TAG}/bus.hpp":
                "class Bus { int mu_; };\n",
            },
        )
        c_sha = prov.add_commit(
            make_oid("c_ctx"),
            {
                f"src/{UNICODE_TAG}/bus.cc":
                "\n".join(f"int new_{i} = {i};" for i in range(1, 20)),
                f"src/{UNICODE_TAG}/bus.hpp":
                "class Bus { int mu_; };\n",
            },
            parents=(p_sha, ),
        )
        span = make_diff_span(
            f"src/{UNICODE_TAG}/bus.cc",
            post_added_lines=(2, 15),
            old_count=2,
            new_count=2,
        )
        ctx = ctx_mod.build_enclosing_file_context(prov,
                                                   c_sha,
                                                   span,
                                                   radius=2,
                                                   max_chars=12_000)
        self.assertEqual(ctx.line_windows, ((1, 4), (13, 17)))
        self.assertIn(f"src/{UNICODE_TAG}/bus.hpp", ctx.companion_headers)
        self.assertIn("Paired Header", ctx.excerpt)
        self.assertFalse(ctx.truncated)

    def test_enclosing_context_truncation_deletion_empty_and_top_level(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p_sha = prov.add_commit(
            make_oid("p_ctx2"),
            {
                "src/bus.cc": "\n".join(f"int a_{i} = {i};"
                                        for i in range(20)),
                "src/deleted.py": "line1\nline2\nline3\n",
            },
        )
        c_sha = prov.add_commit(
            make_oid("c_ctx2"),
            {
                "src/bus.cc": "\n".join(f"int b_{i} = {i};"
                                        for i in range(20)),
                "top.cc": "void f() {}\n",
                "top.h": "struct Top {};\n",
                "src/empty.py": "",
            },
            parents=(p_sha, ),
        )
        span = make_diff_span("src/bus.cc", post_added_lines=(2, 15))
        tiny = ctx_mod.build_enclosing_file_context(prov,
                                                    c_sha,
                                                    span,
                                                    radius=2,
                                                    max_chars=80)
        self.assertTrue(tiny.truncated)
        self.assertTrue(tiny.excerpt.endswith("... [truncated]"))

        del_span = make_diff_span(
            "src/deleted.py",
            pre_removed_lines=(1, 2),
            post_added_lines=(),
            is_deletion=True,
        )
        del_ctx = ctx_mod.build_enclosing_file_context(prov,
                                                       c_sha,
                                                       del_span,
                                                       radius=5)
        self.assertTrue(del_ctx.is_file_deletion)
        self.assertIn("pre-image", del_ctx.excerpt)

        top_ctx = ctx_mod.build_enclosing_file_context(prov,
                                                       c_sha,
                                                       None,
                                                       file_path="top.cc")
        self.assertIn("top.h", top_ctx.companion_headers)

        empty_ctx = ctx_mod.build_enclosing_file_context(
            prov, c_sha, None, file_path="src/empty.py")
        self.assertEqual(empty_ctx.line_windows, ())

    def test_enclosing_context_provider_read_errors_record_warnings(
            self) -> None:
        prov = InMemoryCommitFileProvider()
        p_sha = prov.add_commit(make_oid("p_err"), {"src/bus.cc": "x\n"})
        c_sha = prov.add_commit(
            make_oid("c_err"),
            {
                "src/bus.cc": "y\n",
                "src/bus.hpp": "struct B {};\n"
            },
            parents=(p_sha, ),
        )
        prov.mark_read_error(c_sha, "src/bus.cc")
        prov.mark_read_error(c_sha, "src/bus.hpp")
        err_ctx = ctx_mod.build_enclosing_file_context(prov,
                                                       c_sha,
                                                       None,
                                                       file_path="src/bus.cc",
                                                       radius=3)
        self.assertTrue(
            any("read_file_pair failed" in w
                for w in err_ctx.hydration_warnings))
        self.assertTrue(
            any("companion read failed" in w
                for w in err_ctx.hydration_warnings))

    def test_enclosing_context_replaces_nul_bytes_with_warning(self) -> None:
        prov = InMemoryCommitFileProvider()
        p_sha = prov.add_commit(
            make_oid("p_nul"),
            {
                "src/bus.cc": "int a;\n",
                "src/gone.py": "x = 1\x00\n",
            },
        )
        c_sha = prov.add_commit(
            make_oid("c_nul"),
            {
                "src/bus.cc": "int a;\nint b\x00;\n",
                "src/bus.h": "struct B {\x00\x00};\n",
            },
            parents=(p_sha, ),
        )
        ctx = ctx_mod.build_enclosing_file_context(prov,
                                                   c_sha,
                                                   None,
                                                   file_path="src/bus.cc")
        self.assertNotIn("\x00", ctx.excerpt)
        self.assertIn("int b\ufffd;", ctx.excerpt)
        self.assertEqual(ctx.companion_headers["src/bus.h"],
                         "struct B {\ufffd\ufffd};")
        # Raw blob snapshots stay byte-faithful for the specialist.
        self.assertEqual(ctx.post_blob_text, "int a;\nint b\x00;\n")
        self.assertEqual(
            ctx.hydration_warnings,
            (
                "src/bus.cc: replaced 1 NUL byte(s) with U+FFFD in context.",
                "src/bus.h: replaced 2 NUL byte(s) with U+FFFD in context.",
            ),
        )

        del_ctx = ctx_mod.build_enclosing_file_context(
            prov,
            c_sha,
            make_diff_span("src/gone.py",
                           pre_removed_lines=(1, ),
                           post_added_lines=(),
                           is_deletion=True),
        )
        self.assertIn("x = 1\ufffd", del_ctx.excerpt)
        self.assertEqual(len(del_ctx.hydration_warnings), 1)

    def test_parse_stage2_audit_response_valid_variants(self) -> None:
        fp = f"src/{UNICODE_TAG}/a.py"
        v_ok = types_mod.Stage2AuditVerdict(
            file_path=fp,
            verdict="approve_exemption",
            reason="verified read-only helper",
            approved=True,
            audit_kind="ring2_exemption",
        )
        self.assertEqual(
            ctx_mod.parse_stage2_audit_response(fp,
                                                v_ok,
                                                audit_kind="ring2_exemption"),
            v_ok,
        )
        env_ok = ctx_mod.parse_stage2_audit_response(
            fp,
            {
                "exemption_decisions": [
                    {
                        "file": "src/other.py",
                        "verdict": "reject_exemption",
                        "reason": "other",
                    },
                    {
                        "file": fp,
                        "verdict": "approve_exemption",
                        "reason": "pure telemetry log",
                    },
                ]
            },
            audit_kind="ring2_exemption",
        )
        self.assertTrue(env_ok.approved)
        self.assertTrue(env_ok.schema_valid)

        bare_ok = ctx_mod.parse_stage2_audit_response(
            fp,
            {
                "file": fp,
                "verdict": "approve_exemption",
                "reason": "reset ok",
            },
            audit_kind="scope_audit",
        )
        self.assertTrue(bare_ok.approved)

        mixed_rej = ctx_mod.parse_stage2_audit_response(
            fp,
            {
                "exemption_decisions": [
                    {
                        "file": fp,
                        "verdict": "approve_exemption",
                        "reason": "ok",
                    },
                    {
                        "file": fp,
                        "verdict": "reject_exemption",
                        "reason": "mutates lock",
                    },
                ]
            },
        )
        self.assertFalse(mixed_rej.approved)
        self.assertEqual(mixed_rej.reason, "mutates lock")

    def test_parse_stage2_audit_response_fail_closed_matrix(self) -> None:
        fp = f"src/{UNICODE_TAG}/a.py"
        v_ok = types_mod.Stage2AuditVerdict(
            file_path=fp,
            verdict="approve_exemption",
            reason="verified",
            approved=True,
            audit_kind="ring2_exemption",
        )
        self.assertEqual(
            ctx_mod.parse_stage2_audit_response(
                "src/other.py", v_ok,
                audit_kind="ring2_exemption").fail_closed_reason,
            "STAGE2_FILE_MISMATCH",
        )
        self.assertEqual(
            ctx_mod.parse_stage2_audit_response(
                fp, v_ok, audit_kind="scope_audit").fail_closed_reason,
            "STAGE2_AUDIT_KIND_MISMATCH",
        )
        fail_cases = (
            (None, "STAGE2_RESPONSE_MISSING"),
            ("bad_str", "STAGE2_RESPONSE_INVALID_TYPE"),
            ({
                "exemption_decisions": [],
                "extra": 1
            }, "STAGE2_SCHEMA_EXTRA_KEYS"),
            ({
                "exemption_decisions": "not_list"
            }, "STAGE2_MALFORMED_DECISIONS"),
            ({}, "STAGE2_MISSING_DECISIONS"),
            ({
                "exemption_decisions": ["not_dict"]
            }, "STAGE2_MALFORMED_ITEM"),
            (
                {
                    "exemption_decisions": [{
                        "file": fp,
                        "verdict": "approve_exemption",
                        "reason": "ok",
                        "rogue": 1,
                    }]
                },
                "STAGE2_ITEM_EXTRA_KEYS",
            ),
            (
                {
                    "exemption_decisions": [{
                        "file": "",
                        "verdict": "approve_exemption",
                        "reason": "ok",
                    }]
                },
                "STAGE2_ENTRY_OMITTED",
            ),
            (
                {
                    "exemption_decisions": [{
                        "file": "../escape.py",
                        "verdict": "approve_exemption",
                        "reason": "ok",
                    }]
                },
                "STAGE2_ENTRY_OMITTED",
            ),
            (
                {
                    "exemption_decisions": [{
                        "file": fp,
                        "verdict": "maybe",
                        "reason": "ok",
                    }]
                },
                "STAGE2_INVALID_VERDICT",
            ),
            (
                {
                    "exemption_decisions": [{
                        "file": fp,
                        "verdict": "approve_exemption",
                        "reason": "   ",
                    }]
                },
                "STAGE2_EMPTY_REASON",
            ),
            (
                {
                    "exemption_decisions": [{
                        "file": fp,
                        "verdict": "approve_exemption",
                        "reason": "bad\x00nul",
                    }]
                },
                "STAGE2_INVALID_REASON",
            ),
            (
                {
                    "exemption_decisions": [{
                        "file": fp,
                        "verdict": "approve_exemption",
                        "reason": "bad\ud800surr",
                    }]
                },
                "STAGE2_INVALID_REASON",
            ),
        )
        for payload, expected_code in fail_cases:
            with self.subTest(expected_code=expected_code):
                out = ctx_mod.parse_stage2_audit_response(fp, payload)
                self.assertFalse(out.approved)
                self.assertEqual(out.verdict, "reject_exemption")
                self.assertEqual(out.fail_closed_reason, expected_code)


class ReceiptBuilderTest(unittest.TestCase):
    """Covers `gate_v2_receipt_builder` and `gate_v2_receipt_telemetry`."""

    def setUp(self) -> None:
        super().setUp()
        self.c_sha = make_oid("rc_commit")
        self.p_sha = make_oid("rc_parent")
        self.dec_a = make_stateful_decision("src/a.py")
        self.dec_b = make_stateful_decision(
            "src/b.py",
            ring="ring2",
            disposition="verifier_self_modification",
            verifier_self_modification=True,
        )
        self.verdict = StateSurfaceVerdict(commit_sha=self.c_sha,
                                           file_decisions=(self.dec_a,
                                                           self.dec_b))

    def test_missing_required_stateful_file_fails_closed(self) -> None:
        res = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
            state_surface_verdict=self.verdict,
            file_records=(),
        )
        self.assertEqual(res.verified_mode, "advisory_unverified")
        self.assertTrue(res.blocked)
        self.assertFalse(res.passed)
        self.assertEqual(res.escalation_state, "STUCK")
        self.assertEqual(res.receipt.metadata["state_gate_mode"], "ENFORCE")
        self.assertEqual(len(res.blocking_reasons), 2)

    def test_lattice_meet_degraded_boundary_passes_with_evidence(self) -> None:
        rec_a = res_mod.FileCoordinationRecord(
            file_path="src/a.py",
            resolution_path="B1",
            disposition=make_file_disposition(
                "src/a.py", proof_mode="state_transition_proof"),
            engine="smt",
            authoring_provenance=make_authoring_provenance("src/a.py",
                                                           engine="smt"),
        )
        rec_b = res_mod.FileCoordinationRecord(
            file_path="src/b.py",
            resolution_path="B3",
            disposition=FileCoverageDisposition(
                file_path="src/b.py",
                disposition_kind="degraded_boundary",
                proof_mode="inconclusive_boundary",
                stateful_hunks=self.dec_b.stateful_hunks,
                boundary_reason="Z3 nonlinear bitvector arithmetic timed out",
            ),
            engine="boundary",
            verifier_self_modification=True,
        )
        ev_ok = res_mod.CommitBoundaryEvidence(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            has_test_delta=True,
            changed_test_files=("tests/b_test.py", ),
        )
        res = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(state_gate_mode="ENFORCE",
                                                   can_mutate_remote=False),
            state_surface_verdict=self.verdict,
            file_records=(rec_a, rec_b),
            boundary_evidence=ev_ok,
        )
        self.assertEqual(res.verified_mode, "inconclusive_boundary")
        self.assertTrue(res.passed)
        self.assertFalse(res.blocked)
        self.assertEqual(res.expected_review_verdict_filename,
                         prim_mod.LOCAL_REVIEW_VERDICT_FILENAME)
        self.assertTrue(
            any(
                b.startswith("[Verifier Surface Modified:")
                for b in res.banners))
        self.assertTrue(
            any(
                b.startswith("[Formal State Gate: DEGRADED")
                for b in res.banners))

    def test_short_degraded_reason_warns_advisory_and_sets_would_block(
            self) -> None:
        rec_a = res_mod.FileCoordinationRecord(
            file_path="src/a.py",
            resolution_path="B1",
            disposition=make_file_disposition("src/a.py"),
            engine="smt",
        )
        rec_short = res_mod.FileCoordinationRecord(
            file_path="src/b.py",
            resolution_path="B3",
            disposition=FileCoverageDisposition(
                file_path="src/b.py",
                disposition_kind="degraded_boundary",
                proof_mode="inconclusive_boundary",
                stateful_hunks=self.dec_b.stateful_hunks,
                boundary_reason="short",
            ),
            engine="boundary",
        )
        res = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(state_gate_mode="ADVISORY",
                                                   can_mutate_remote=True),
            state_surface_verdict=self.verdict,
            file_records=(rec_a, rec_short),
            boundary_evidence=res_mod.CommitBoundaryEvidence(
                commit_sha=self.c_sha,
                parent_sha=self.p_sha,
                has_test_delta=False,
                missing_reason="no single-commit test edit",
            ),
        )
        self.assertTrue(res.passed)
        self.assertFalse(res.blocked)
        self.assertTrue(res.would_block_under_enforce)
        self.assertEqual(res.expected_review_verdict_filename,
                         prim_mod.GERRIT_REVIEW_VERDICT_FILENAME)

    def test_counterexample_blocks_unconditionally_in_advisory_mode(
            self) -> None:
        ce_rec = res_mod.FileCoordinationRecord(
            file_path="src/a.py",
            resolution_path="B3",
            disposition=None,
            engine="smt",
            has_counterexample=True,
            counterexample_summary="counterexample state x=5",
            blocking_reasons=("src/a.py: counterexample", ),
        )
        rec_b = res_mod.FileCoordinationRecord(
            file_path="src/b.py",
            resolution_path="B3",
            disposition=make_file_disposition("src/b.py"),
            engine="smt",
        )
        res = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(state_gate_mode="ADVISORY"),
            state_surface_verdict=self.verdict,
            file_records=(ce_rec, rec_b),
        )
        self.assertTrue(res.blocked)
        self.assertFalse(res.passed)
        self.assertEqual(res.escalation_state, "WAITING_HUMAN")

    def test_unaudited_scope_audit_and_spec_hygiene_failure_block(
            self) -> None:
        hygiene_fail = FormalSpecHygieneResult(
            ok=False,
            stray_spec_paths=("stray.tla", ),
            violation_details=(
                FormalHygieneViolation(
                    path="stray.tla",
                    message="stray spec stray.tla",
                ),
            ),
        )
        res = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(state_gate_mode="ENFORCE"),
            state_surface_verdict=StateSurfaceVerdict(
                commit_sha=self.c_sha, file_decisions=(self.dec_a, )),
            file_records=(res_mod.FileCoordinationRecord(
                file_path="src/a.py",
                resolution_path="B3",
                disposition=make_file_disposition(
                    "src/a.py", is_constant_state_reset=True),
                engine="smt",
                stage2_audited=False,
            ), ),
            spec_hygiene_result=hygiene_fail,
        )
        self.assertTrue(res.blocked)
        self.assertEqual(res.verified_mode, "advisory_unverified")
        self.assertTrue(
            any("requires Stage-2 ExemptionVerifier scope audit" in r
                for r in res.blocking_reasons))
        self.assertEqual(res.stage_funnel["spec_hygiene_violations"], 1)

    def test_stateless_fast_skip_clean_vs_failing_hygiene(self) -> None:
        empty_v = StateSurfaceVerdict(commit_sha=self.c_sha, file_decisions=())
        skip_ok = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(),
            state_surface_verdict=empty_v,
            file_records=(),
        )
        self.assertEqual(skip_ok.verified_mode, "stateless_fast_skip")
        self.assertTrue(skip_ok.passed)

        hygiene_fail = FormalSpecHygieneResult(
            ok=False,
            stray_spec_paths=("stray.tla", ),
            violation_details=(
                FormalHygieneViolation(
                    path="stray.tla",
                    message="stray spec stray.tla",
                ),
            ),
        )
        skip_bad = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(),
            state_surface_verdict=empty_v,
            file_records=(),
            spec_hygiene_result=hygiene_fail,
        )
        self.assertEqual(skip_bad.verified_mode, "advisory_unverified")
        self.assertTrue(skip_bad.blocked)

    def test_degraded_empty_reason_uses_config_fallback(self) -> None:
        ev_ok = res_mod.CommitBoundaryEvidence(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            has_test_delta=True,
            changed_test_files=("tests/b_test.py", ),
        )
        empty_disp = FileCoverageDisposition(
            file_path="src/b.py",
            disposition_kind="degraded_boundary",
            proof_mode="inconclusive_boundary",
            stateful_hunks=self.dec_b.stateful_hunks,
            boundary_reason="",
        )
        res = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(
                state_gate_mode="ENFORCE",
                allow_unverified_state_reason="fallback boundary justification",
            ),
            state_surface_verdict=StateSurfaceVerdict(
                commit_sha=self.c_sha, file_decisions=(self.dec_b, )),
            file_records=(res_mod.FileCoordinationRecord(
                file_path="src/b.py",
                resolution_path="B3",
                disposition=empty_disp,
                engine="boundary",
            ), ),
            boundary_evidence=ev_ok,
        )
        self.assertTrue(res.passed)
        self.assertEqual(res.receipt.boundary_reason,
                         "fallback boundary justification")

    def test_rejects_cross_commit_boundary_and_state_surface_mismatch(
            self) -> None:
        other_sha = make_oid("other_commit")
        other_parent = make_oid("other_parent")
        empty_v = StateSurfaceVerdict(commit_sha=self.c_sha, file_decisions=())
        with self.assertRaises(ValueError):
            rec_mod.build_commit_receipt_and_result(
                commit_sha=self.c_sha,
                parent_sha=self.p_sha,
                config=res_mod.FormalCoordinatorConfig(),
                state_surface_verdict=empty_v,
                file_records=(),
                boundary_evidence=res_mod.CommitBoundaryEvidence(
                    commit_sha=other_sha,
                    parent_sha=self.p_sha,
                    has_test_delta=True,
                ),
            )
        with self.assertRaises(ValueError):
            rec_mod.build_commit_receipt_and_result(
                commit_sha=self.c_sha,
                parent_sha=self.p_sha,
                config=res_mod.FormalCoordinatorConfig(),
                state_surface_verdict=empty_v,
                file_records=(),
                boundary_evidence=res_mod.CommitBoundaryEvidence(
                    commit_sha=self.c_sha,
                    parent_sha=other_parent,
                    has_test_delta=True,
                ),
            )
        with self.assertRaises(ValueError):
            rec_mod.build_commit_receipt_and_result(
                commit_sha=self.c_sha,
                parent_sha=self.p_sha,
                config=res_mod.FormalCoordinatorConfig(),
                state_surface_verdict=StateSurfaceVerdict(commit_sha=other_sha,
                                                          file_decisions=()),
                file_records=(),
            )

    def test_receipt_build_metadata_validation_and_attachment(self) -> None:
        patch_oid = make_oid("patch_123")
        meta = rec_mod.ReceiptBuildMetadata(
            patch_id=patch_oid,
            change_key="I0123456789abcdef0123456789abcdef01234567",
            recorded_at="2026-11-22T18:00:00Z",
            extra_warnings=("custom warning", ),
            extra_metadata={"origin": "unit_test"},
        )
        res = rec_mod.build_commit_receipt_and_result(
            commit_sha=self.c_sha,
            parent_sha=self.p_sha,
            config=res_mod.FormalCoordinatorConfig(),
            state_surface_verdict=StateSurfaceVerdict(commit_sha=self.c_sha,
                                                      file_decisions=()),
            file_records=(),
            receipt_meta=meta,
        )
        self.assertEqual(res.receipt.patch_id, patch_oid)
        self.assertEqual(res.receipt.metadata["origin"], "unit_test")
        self.assertIn("custom warning", res.warnings)
        with self.assertRaises(ValueError):
            rec_mod.ReceiptBuildMetadata(
                extra_metadata="bad")  # type: ignore[arg-type]

    def test_stage_funnel_counts_each_record_in_exactly_one_bucket(
            self) -> None:

        def _record(
            path: str,
            *,
            resolution_path: str = "B3",
            kind: str | None = "anchored_proof",
            proof_mode: str = "state_transition_proof",
            audited: bool = False,
            counterexample: bool = False,
        ) -> res_mod.FileCoordinationRecord:
            disposition = None if kind is None else make_file_disposition(
                path,
                disposition_kind=kind,
                proof_mode=proof_mode,  # type: ignore[arg-type]
                boundary_reason=(
                    "solver boundary" if kind == "degraded_boundary" else ""),
            )
            return res_mod.FileCoordinationRecord(
                file_path=path,
                resolution_path=resolution_path,  # type: ignore[arg-type]
                disposition=disposition,
                stage2_audited=audited,
                has_counterexample=counterexample,
            )

        records = (
            _record("src/b1_audited.py", resolution_path="B1", audited=True),
            _record("src/b1_clean.py", resolution_path="B1"),
            _record("src/b3_proof.py", audited=True),
            _record("src/b3_exempt.py",
                    kind="approved_ring2_exemption",
                    proof_mode="not_state_mutating",
                    audited=True),
            # Stage-2 never audits degraded, failed, or unverified records.
            _record("src/b3_degraded.py",
                    kind="degraded_boundary",
                    proof_mode="inconclusive_boundary",
                    audited=True),
            _record("src/unverified.py", kind=None, audited=True),
            _record("src/ce.py", kind=None, counterexample=True),
            _record("src/ce_b1.py",
                    resolution_path="B1",
                    audited=True,
                    counterexample=True),
        )
        funnel = rec_mod.build_stage_funnel_metrics(
            verdict=self.verdict,
            file_records=records,
            spec_hygiene_result=None,
            verified_mode="advisory_unverified",
            would_block_under_enforce=True,
            config=res_mod.FormalCoordinatorConfig(),
        )
        per_record_counts = {
            "b1_promoted": 2,
            "b1_scope_audited": 1,
            "b3_proof_verified": 1,
            "b3_exemption_approved": 1,
            "b3_degraded_boundary": 1,
            "unverified_files": 1,
            "counterexample_blocks": 2,
            "stage2_approved": 3,
        }
        self.assertEqual({key: funnel[key]
                          for key in per_record_counts}, per_record_counts)
        self.assertEqual(funnel["stateful_files"], 2)
        self.assertEqual(funnel["total_files"], 2)


class AggregateCodecTest(unittest.TestCase):
    """Covers `gate_v2_aggregate_codec.compose_aggregate_file_records`."""

    def setUp(self) -> None:
        super().setUp()
        self.c_sha = make_oid("agg_c")
        self.ok_solver = art_mod.SolverDispatchResult(engine="smt",
                                                      status="verified",
                                                      passed=True)

    def test_b1_clean_and_scoped_authoring_records(self) -> None:
        dec_clean = make_stateful_decision("src/b1_clean.py")
        dec_scoped = make_stateful_decision("src/b1_scoped.py")
        dec_rej = make_stateful_decision("src/b1_rej.py")
        dec_skip = StateSurfaceFileDecision(
            rel_path="docs/readme.md",
            disposition="stateless_fast_skip",
            fast_skip_reason="non_code",
            diff_tier="tier_a",
        )
        verdict = StateSurfaceVerdict(
            commit_sha=self.c_sha,
            file_decisions=(dec_clean, dec_scoped, dec_rej, dec_skip),
        )
        records = agg_mod.compose_aggregate_file_records(
            verdict,
            authoring_receipts=(
                make_authoring_receipt("src/b1_clean.py", engine="tlc"),
                make_authoring_receipt("src/b1_scoped.py",
                                       engine="smt",
                                       is_constant_state_reset=True),
                make_authoring_receipt("src/b1_rej.py",
                                       engine="smt",
                                       has_domain_restriction=True),
            ),
            exemption_payload={
                "exemption_decisions": [{
                    "file":
                    "src/b1_scoped.py",
                    "verdict":
                    "approve_exemption",
                    "reason":
                    "verified unconditional reset",
                }]
            },
        )
        by_path = {r.file_path: r for r in records}
        self.assertNotIn("docs/readme.md", by_path)
        self.assertEqual(by_path["src/b1_clean.py"].resolution_path, "B1")
        self.assertFalse(by_path["src/b1_clean.py"].stage2_audited)
        self.assertTrue(by_path["src/b1_scoped.py"].stage2_audited)
        self.assertIsNotNone(by_path["src/b1_scoped.py"].disposition)
        self.assertIsNone(by_path["src/b1_rej.py"].disposition)

    def test_b3_anchored_proof_requires_verified_pre_verified_solver(
            self) -> None:
        verdict = StateSurfaceVerdict(
            commit_sha=self.c_sha,
            file_decisions=(
                make_stateful_decision("src/no_solver.py"),
                make_stateful_decision("src/failed_solver.py"),
                make_stateful_decision("src/bad_mode.py"),
                make_stateful_decision("src/verified_ok.py"),
                make_stateful_decision("src/scoped_ok.py"),
                make_stateful_decision("src/scoped_rej.py"),
            ),
        )
        records = agg_mod.compose_aggregate_file_records(
            verdict,
            proposals=(
                types_mod.SpecialistFileProposal(
                    file_path="src/no_solver.py",
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    engine="smt",
                    anchors=(make_symbol_anchor("src/no_solver.py"), ),
                    pre_verified_solver_result=None,
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/failed_solver.py",
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    anchors=(make_symbol_anchor("src/failed_solver.py"), ),
                    pre_verified_solver_result=art_mod.SolverDispatchResult(
                        engine="smt",
                        status="rejected",
                        passed=False,
                        reason="oracle rejected",
                    ),
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/bad_mode.py",
                    kind="anchored_proof",
                    proof_mode="not_state_mutating",
                    pre_verified_solver_result=self.ok_solver,
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/verified_ok.py",
                    kind="anchored_proof",
                    proof_mode="equivalence_proof",
                    engine="smt",
                    anchors=(
                        make_symbol_anchor("src/verified_ok.py",
                                           image_role="pre"),
                        make_symbol_anchor("src/verified_ok.py",
                                           image_role="post"),
                    ),
                    pre_verified_solver_result=self.ok_solver,
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/scoped_ok.py",
                    kind="anchored_proof",
                    proof_mode="state_transition_proof",
                    engine="smt",
                    anchors=(make_symbol_anchor("src/scoped_ok.py"), ),
                    is_constant_state_reset=True,
                    pre_verified_solver_result=self.ok_solver,
                ),
                {
                    "file_path": "src/scoped_rej.py",
                    "kind": "anchored_proof",
                    "proof_mode": "state_transition_proof",
                    "engine": "smt",
                    "has_domain_restriction": True,
                    "anchors": [make_symbol_anchor("src/scoped_rej.py")],
                    "pre_verified_solver_result": {
                        "engine": "smt",
                        "status": "verified",
                        "passed": True,
                    },
                },
            ),
            exemption_payload={
                "exemption_decisions": [
                    {
                        "file": "src/scoped_ok.py",
                        "verdict": "approve_exemption",
                        "reason": "verified reset",
                    },
                    {
                        "file": "src/scoped_rej.py",
                        "verdict": "reject_exemption",
                        "reason": "over-restricted domain",
                    },
                ]
            },
        )
        by_path = {r.file_path: r for r in records}
        self.assertIsNone(by_path["src/no_solver.py"].disposition)
        self.assertIn("pre_verified_solver_result",
                      by_path["src/no_solver.py"].blocking_reasons[0])
        self.assertIsNone(by_path["src/failed_solver.py"].disposition)
        self.assertIsNone(by_path["src/bad_mode.py"].disposition)
        self.assertIsNotNone(by_path["src/verified_ok.py"].disposition)
        self.assertFalse(by_path["src/verified_ok.py"].stage2_audited)
        self.assertIsNotNone(by_path["src/scoped_ok.py"].disposition)
        self.assertTrue(by_path["src/scoped_ok.py"].stage2_audited)
        self.assertIsNone(by_path["src/scoped_rej.py"].disposition)

    def test_b3_anchored_proof_requires_solver_engine_pre_verified_result(
            self) -> None:
        verdict = StateSurfaceVerdict(
            commit_sha=self.c_sha,
            file_decisions=(make_stateful_decision("src/state.py"), ),
        )

        def _compose(engine: str) -> res_mod.FileCoordinationRecord:
            return agg_mod.compose_aggregate_file_records(
                verdict,
                proposals=(
                    types_mod.SpecialistFileProposal(
                        file_path="src/state.py",
                        kind="anchored_proof",
                        proof_mode="state_transition_proof",
                        anchors=(make_symbol_anchor("src/state.py"), ),
                        blocking_findings=("reviewer finding", ),
                        pre_verified_solver_result=art_mod.
                        SolverDispatchResult(
                            engine=engine,  # type: ignore[arg-type]
                            status="verified",
                            passed=True,
                        ),
                    ), ),
            )[0]

        for engine in ("none", "boundary", "stage2_exemption"):
            with self.subTest(non_solver_engine=engine):
                rec = _compose(engine)
                self.assertIsNone(rec.disposition)
                self.assertEqual(rec.engine, engine)
                self.assertIn("needs a tlc/lean/smt", rec.blocking_reasons[0])
                self.assertIn(repr(engine), rec.blocking_reasons[0])
                self.assertIn("reviewer finding", rec.blocking_reasons)
        for engine in sorted(prim_mod.PROOF_SOLVER_ENGINES):
            with self.subTest(solver_engine=engine):
                rec = _compose(engine)
                self.assertIsNotNone(rec.disposition)
                self.assertEqual(rec.engine, engine)

    def test_b1_and_b3_enforce_state_anchor_checker(self) -> None:
        dec_b1 = make_stateful_decision("src/b1_bad_anc.py",
                                        post_added_lines=(10, ))
        dec_b3 = make_stateful_decision("src/b3_empty_anc.py",
                                        post_added_lines=(10, ))
        verdict = StateSurfaceVerdict(commit_sha=self.c_sha,
                                      file_decisions=(dec_b1, dec_b3))
        bad_b1 = make_authoring_receipt(
            "src/b1_bad_anc.py",
            disposition=make_file_disposition(
                "src/b1_bad_anc.py",
                stateful_hunks=dec_b1.stateful_hunks,
                anchors=(make_symbol_anchor("src/b1_bad_anc.py",
                                            start_line=1,
                                            end_line=2), ),
            ),
        )
        records = agg_mod.compose_aggregate_file_records(
            verdict,
            authoring_receipts=(bad_b1, ),
            proposals=(types_mod.SpecialistFileProposal(
                file_path="src/b3_empty_anc.py",
                kind="anchored_proof",
                proof_mode="state_transition_proof",
                engine="smt",
                anchors=(),
                pre_verified_solver_result=self.ok_solver,
            ), ),
            anchor_checker=StateAnchorChecker(),
        )
        by_path = {r.file_path: r for r in records}
        self.assertIsNone(by_path["src/b1_bad_anc.py"].disposition)
        self.assertIn("B1 anchor check failed",
                      by_path["src/b1_bad_anc.py"].blocking_reasons[0])
        self.assertIsNone(by_path["src/b3_empty_anc.py"].disposition)
        self.assertIn("aggregate anchor check failed",
                      by_path["src/b3_empty_anc.py"].blocking_reasons[0])

    def test_b3_ring2_exemption_approved_rejected_and_ring1_forbidden(
            self) -> None:
        verdict = StateSurfaceVerdict(
            commit_sha=self.c_sha,
            file_decisions=(
                make_stateful_decision("src/r2_ok.py", ring="ring2"),
                make_stateful_decision("src/r2_rej.py", ring="ring2"),
                make_stateful_decision("src/r1_ex.py", ring="ring1"),
            ),
        )
        records = agg_mod.compose_aggregate_file_records(
            verdict,
            proposals=(
                types_mod.SpecialistFileProposal(
                    file_path="src/r2_ok.py",
                    kind="exemption_claim",
                    proof_mode="not_state_mutating",
                    exemption_reason="read-only",
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/r2_rej.py",
                    kind="exemption_claim",
                    proof_mode="not_state_mutating",
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/r1_ex.py",
                    kind="exemption_claim",
                    proof_mode="not_state_mutating",
                    exemption_reason="attempt ring1 bypass",
                ),
            ),
            exemption_payload={
                "exemption_decisions": [{
                    "file": "src/r2_ok.py",
                    "verdict": "approve_exemption",
                    "reason": "read-only guard",
                }]
            },
        )
        by_path = {r.file_path: r for r in records}
        self.assertTrue(by_path["src/r2_ok.py"].stage2_audited)
        self.assertEqual(by_path["src/r2_ok.py"].disposition.proof_mode,
                         "not_state_mutating")
        self.assertIsNone(by_path["src/r2_rej.py"].disposition)
        self.assertIsNone(by_path["src/r1_ex.py"].disposition)
        self.assertIn("Ring-1", by_path["src/r1_ex.py"].blocking_reasons[0])

    def test_b3_degraded_counterexample_and_allow_unverified_fallback(
            self) -> None:
        verdict = StateSurfaceVerdict(
            commit_sha=self.c_sha,
            file_decisions=(
                make_stateful_decision("src/deg_ok.py"),
                make_stateful_decision("src/deg_empty.py"),
                make_stateful_decision("src/ce.py"),
                make_stateful_decision("src/missing.py"),
            ),
        )
        records = agg_mod.compose_aggregate_file_records(
            verdict,
            proposals=(
                types_mod.SpecialistFileProposal(
                    file_path="src/deg_ok.py",
                    kind="degraded_boundary",
                    proof_mode="inconclusive_boundary",
                    boundary_reason="nonlinear floating point timeout",
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/deg_empty.py",
                    kind="degraded_boundary",
                    proof_mode="inconclusive_boundary",
                    boundary_reason="",
                ),
                types_mod.SpecialistFileProposal(
                    file_path="src/ce.py",
                    kind="failed_counterexample",
                    proof_mode="state_transition_proof",
                    engine="tlc",
                    counterexample_summary="deadlock at state 3",
                ),
            ),
        )
        by_path = {r.file_path: r for r in records}
        self.assertEqual(by_path["src/deg_ok.py"].disposition.disposition_kind,
                         "degraded_boundary")
        self.assertIsNone(by_path["src/deg_empty.py"].disposition)
        self.assertTrue(by_path["src/ce.py"].has_counterexample)
        self.assertIsNone(by_path["src/missing.py"].disposition)

        allow_recs = agg_mod.compose_aggregate_file_records(
            StateSurfaceVerdict(
                commit_sha=self.c_sha,
                file_decisions=(make_stateful_decision("src/e_allow.py"), ),
            ),
            allow_unverified_reason="explicit human override reason",
        )
        self.assertEqual(allow_recs[0].disposition.disposition_kind,
                         "degraded_boundary")

    def test_degraded_records_honor_strict_anchor_checker(self) -> None:
        verdict = StateSurfaceVerdict(
            commit_sha=self.c_sha,
            file_decisions=(
                make_stateful_decision("src/proposed.py"),
                make_stateful_decision("src/fallback.py"),
            ),
        )
        proposals = (types_mod.SpecialistFileProposal(
            file_path="src/proposed.py",
            kind="degraded_boundary",
            proof_mode="inconclusive_boundary",
            boundary_reason="nonlinear floating point timeout",
            blocking_findings=("reviewer finding", ),
        ), )

        def _compose(
            checker: StateAnchorChecker
        ) -> dict[str, res_mod.FileCoordinationRecord]:
            return {
                rec.file_path: rec
                for rec in agg_mod.compose_aggregate_file_records(
                    verdict,
                    proposals=proposals,
                    allow_unverified_reason="explicit human override reason",
                    anchor_checker=checker,
                )
            }

        strict = _compose(StateAnchorChecker(allow_degraded_boundary=False))
        for path in ("src/proposed.py", "src/fallback.py"):
            with self.subTest(strict_path=path):
                self.assertIsNone(strict[path].disposition)
                self.assertEqual(strict[path].engine, "boundary")
                self.assertEqual(
                    strict[path].blocking_reasons[0],
                    f"{path}: degraded_boundary anchor check failed "
                    "[DEGRADED_BOUNDARY_DISALLOWED].",
                )
        self.assertIn("reviewer finding",
                      strict["src/proposed.py"].blocking_reasons)

        permissive = _compose(StateAnchorChecker())
        for path in ("src/proposed.py", "src/fallback.py"):
            with self.subTest(permissive_path=path):
                self.assertEqual(permissive[path].disposition.disposition_kind,
                                 "degraded_boundary")
        self.assertEqual(permissive["src/proposed.py"].blocking_reasons,
                         ("reviewer finding", ))
        self.assertEqual(permissive["src/fallback.py"].blocking_reasons, ())

    def test_duplicate_normalized_paths_and_invalid_entries_raise_value_error(
            self) -> None:
        verdict = StateSurfaceVerdict(
            commit_sha=self.c_sha,
            file_decisions=(make_stateful_decision("src/a.py"), ),
        )
        with self.assertRaises(ValueError):
            agg_mod.compose_aggregate_file_records(
                verdict,
                authoring_receipts=(
                    make_authoring_receipt("src/a.py"),
                    make_authoring_receipt("./src/a.py"),
                ),
            )
        with self.assertRaises(ValueError):
            agg_mod.compose_aggregate_file_records(
                verdict,
                proposals=(
                    {
                        "file_path": "./src/a.py",
                        "kind": "degraded_boundary",
                        "proof_mode": "inconclusive_boundary",
                        "boundary_reason": "first boundary justification",
                    },
                    {
                        "file_path": "src/a.py",
                        "kind": "degraded_boundary",
                        "proof_mode": "inconclusive_boundary",
                        "boundary_reason": "second boundary justification",
                    },
                ),
            )
        with self.assertRaises(ValueError):
            agg_mod.compose_aggregate_file_records(
                verdict,
                proposals=("bad_entry", ),  # type: ignore[arg-type]
            )


if __name__ == "__main__":
    unittest.main()
