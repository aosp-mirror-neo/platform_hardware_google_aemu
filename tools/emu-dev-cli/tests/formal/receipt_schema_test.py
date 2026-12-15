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
"""Comprehensive 1:1 unit tests for pure zero-I/O `lib.formal.receipt_schema`."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import MappingProxyType
import unittest

from core.architecture_policies import (
    DEFAULT_MAX_FILE_LOC,
    extract_module_policy_markers,
)
from core.architecture_validators import validate_pure_zero_io_module
from lib.dependency_graph_index import DEP_CAP_EXCEEDED
from lib.formal import receipt_anchor_codec as rac
from lib.formal import receipt_codec as rc
from lib.formal import receipt_primitives as rp
from lib.formal import receipt_provenance_codec as rpc
from lib.formal import receipt_provenance_types as rpt
from lib.formal import receipt_result_types as rrt
from lib.formal import receipt_schema as rs
from lib.formal import receipt_types as rt
from lib.formal.anchors import (
    AnchorCheckResult,
    ApprovedHunkExemption,
    FileCoverageDisposition,
    FormalGateError,
    ReceiptCoverageMap,
    StatefulHunkSpan,
    SymbolAnchor,
)
from testlib.formal_fakes import (
    make_authoring_provenance,
    make_authoring_receipt,
    make_b2_decision,
    make_file_disposition,
    make_formal_proof_receipt,
    make_oid,
    make_origin_baseline,
    make_sha256,
    make_stateful_hunk,
    make_symbol_anchor,
)

REPO_ROOT: Path = Path(__file__).absolute().parents[2]
UNICODE_LABEL: str = "测试_🚀_é"

PURE_SCHEMA_MODULES: tuple[str, ...] = (
    "src/lib/formal/receipt_primitives.py",
    "src/lib/formal/receipt_provenance_types.py",
    "src/lib/formal/receipt_result_types.py",
    "src/lib/formal/receipt_types.py",
    "src/lib/formal/receipt_anchor_codec.py",
    "src/lib/formal/receipt_provenance_codec.py",
    "src/lib/formal/receipt_codec.py",
    "src/lib/formal/receipt_schema.py",
)

EXPECTED_FORBIDDEN_DOTTED: tuple[str, ...] = (
    "lib.formal.gate_v2_coordinator",
    "lib.formal.state_surface",
    "lib.formal.upload_gate",
)


class ReceiptSchemaPolicyTest(unittest.TestCase):
    """Verifies AST markers, pure zero-I/O, LOC caps, and facade exports."""

    def test_all_pure_modules_zero_io_markers_and_loc_cap(self) -> None:
        for rel in PURE_SCHEMA_MODULES:
            path = REPO_ROOT / rel
            source = path.read_text(encoding="utf-8")
            self.assertLessEqual(
                len(source.splitlines()),
                DEFAULT_MAX_FILE_LOC,
                f"{rel} exceeds {DEFAULT_MAX_FILE_LOC} LOC",
            )
            markers = extract_module_policy_markers(
                ast.parse(source, filename=rel),
                filename=rel,
            )
            self.assertTrue(markers.pure_zero_io, rel)
            self.assertEqual(markers.forbidden_dotted_imports,
                             EXPECTED_FORBIDDEN_DOTTED, rel)
            io_errs = validate_pure_zero_io_module(source, rel)
            self.assertEqual(io_errs, [], f"{rel}: {io_errs}")
            self.assertNotIn("FakeProcessRunner", source, rel)
            tree = ast.parse(source, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotEqual(
                        node.module,
                        "lib.commit_file_provider",
                        f"{rel} must stay free of lib.commit_file_provider",
                    )

    def test_receipt_schema_all_exports_resolvable(self) -> None:
        for name in rs.__all__:
            self.assertTrue(hasattr(rs, name), f"Missing export {name!r}")
        for mod in (rp, rpt, rrt, rt, rac, rpc, rc):
            for name in mod.__all__:
                self.assertTrue(hasattr(mod, name),
                                f"{mod.__name__} missing {name!r}")
        self.assertEqual(
            rs.VALID_VERIFIED_MODES,
            frozenset({
                "state_transition_proof",
                "equivalence_proof",
                "not_state_mutating",
                "inconclusive_boundary",
                "stateless_fast_skip",
                "advisory_unverified",
            }),
        )
        self.assertEqual(len(rs.ENFORCE_ACCEPTABLE_MODES), 5)
        self.assertNotIn("advisory_unverified", rs.ENFORCE_ACCEPTABLE_MODES)


class ReceiptPrimitivesTest(unittest.TestCase):
    """Tests `receipt_primitives` normalizers, `sanitize_target_id`, and JSON."""

    def test_sanitize_target_id_matches_legacy_edges(self) -> None:
        self.assertEqual(rs.sanitize_target_id("abc123"), "abc123")
        self.assertEqual(rs.sanitize_target_id("a_b-c/d..e"), "a_b-cde")
        long_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9011223344"
        self.assertEqual(len(rs.sanitize_target_id(long_sha)), 24)
        self.assertEqual(rs.sanitize_target_id(long_sha), long_sha[:24])
        self.assertEqual(rs.sanitize_target_id(""), "head")
        self.assertEqual(rs.sanitize_target_id("///...!!!"), "head")
        self.assertEqual(rs.sanitize_target_id(None),
                         "head")  # type: ignore[arg-type]
        self.assertEqual(rs.sanitize_target_id("CL/12345"), "CL12345")
        self.assertEqual(rs.sanitize_target_id("测试_a-1"), "测试_a-1")

    def test_validate_change_key_slug(self) -> None:
        self.assertEqual(rs.validate_change_key_slug("  Iabc123  "), "Iabc123")
        self.assertEqual(rs.validate_change_key_slug(f"cl_{UNICODE_LABEL}"),
                         f"cl_{UNICODE_LABEL}")
        for bad in ("", "   ", ".", "..", "a..b", "a/b", "a\\b", "a\x00b",
                    "a\nb", "a\rb", "D:evil", "a:b", "a<b", "a>b", 'a"b', "a|b",
                    "a?b", "a*b", "a\x1fb"):
            with self.assertRaises(ValueError):
                rs.validate_change_key_slug(bad)
        with self.assertRaises(ValueError):
            rs.validate_change_key_slug(123)  # type: ignore[arg-type]

    def test_oid_sha256_patch_id_and_post_blob_validators(self) -> None:
        oid40 = "A" * 40
        oid64 = "F" * 64
        self.assertEqual(rs.normalize_git_oid(oid40, label="c"), "a" * 40)
        self.assertEqual(rs.normalize_git_oid(oid64, label="c"), "f" * 64)
        self.assertIsNone(rs.normalize_optional_git_oid(None, label="p"))
        self.assertEqual(rs.normalize_optional_git_oid(oid40, label="p"),
                         "a" * 40)
        for bad in (123, "", " " + "a" * 40, "a" * 39, "g" * 40, "0" * 40,
                    "0" * 64):
            with self.assertRaises(ValueError):
                rs.normalize_git_oid(bad, label="c")

        self.assertEqual(
            rs.normalize_post_blob_or_deleted("DELETED", label="x"), "DELETED")
        self.assertEqual(rs.normalize_post_blob_or_deleted(oid40, label="x"),
                         "a" * 40)
        with self.assertRaises(ValueError):
            rs.normalize_post_blob_or_deleted(123, label="x")
        with self.assertRaises(ValueError):
            rs.normalize_post_blob_or_deleted("deleted", label="x")

        self.assertEqual(rs.normalize_sha256_hex("AB" * 32, label="h"),
                         "ab" * 32)
        for bad in (123, "a" * 63, "z" * 64):
            with self.assertRaises(ValueError):
                rs.normalize_sha256_hex(bad, label="h")

        self.assertEqual(rs.normalize_patch_id(""), "")
        self.assertEqual(rs.normalize_patch_id(oid40), "a" * 40)
        with self.assertRaises(ValueError):
            rs.normalize_patch_id("short")

    def test_enum_and_mode_validators(self) -> None:
        for eng in ("tlc", "lean", "smt", "stage2_exemption", "boundary",
                    "none"):
            self.assertEqual(rs.normalize_engine(eng), eng)
        with self.assertRaises(ValueError):
            rs.normalize_engine("../tlc")
        with self.assertRaises(ValueError):
            rs.normalize_engine(1)
        for mode in rs.VALID_VERIFIED_MODES:
            self.assertEqual(rs.normalize_verified_mode(mode), mode)
        with self.assertRaises(ValueError):
            rs.normalize_verified_mode("bogus")
        self.assertEqual(rs.normalize_state_gate_mode("ADVISORY"), "ADVISORY")
        self.assertEqual(rs.normalize_state_gate_mode("ENFORCE"), "ENFORCE")
        with self.assertRaises(ValueError):
            rs.normalize_state_gate_mode("enforce")
        rs.validate_disposition_mode_pair("anchored_proof",
                                          "state_transition_proof",
                                          file_path="a.py")
        with self.assertRaises(ValueError):
            rs.validate_disposition_mode_pair("anchored_proof",
                                              "not_state_mutating",
                                              file_path="a.py")
        with self.assertRaises(ValueError):
            rs.validate_disposition_mode_pair(
                "unknown",  # type: ignore[arg-type]
                "state_transition_proof",
                file_path="a.py")

    def test_path_and_dependency_collection_normalizers(self) -> None:
        self.assertEqual(
            rs.normalize_path_frozenset(["./src/a.py", "src//b.py"],
                                        label="files"),
            frozenset({"src/a.py", "src/b.py"}),
        )
        with self.assertRaises(ValueError):
            rs.normalize_path_frozenset("src/a.py", label="files")
        with self.assertRaises(ValueError):
            rs.normalize_path_frozenset(42, label="files")
        self.assertEqual(rs.normalize_dep_entry(DEP_CAP_EXCEEDED, label="d"),
                         DEP_CAP_EXCEEDED)
        self.assertEqual(rs.normalize_dep_entry("./src/h.h", label="d"),
                         "src/h.h")
        with self.assertRaises(ValueError):
            rs.normalize_dep_entry(123, label="d")
        self.assertEqual(
            rs.normalize_dep_tuple(["src/z.py", DEP_CAP_EXCEEDED, "./src/a.py"],
                                   label="deps"),
            (DEP_CAP_EXCEEDED, "src/a.py", "src/z.py"),
        )

    def test_deep_freeze_thaw_and_strict_json(self) -> None:
        frozen = rs.deep_freeze_json_value({
            "b": [1, 2.5, True, None, UNICODE_LABEL],
            "a": {
                "k": "v"
            },
        })
        self.assertIsInstance(frozen, MappingProxyType)
        self.assertIsInstance(frozen["a"], MappingProxyType)
        self.assertIsInstance(frozen["b"], tuple)
        with self.assertRaises(TypeError):
            frozen["c"] = 1  # type: ignore[index]
        self.assertEqual(
            rs.thaw_json_value(frozen),
            {
                "b": [1, 2.5, True, None, UNICODE_LABEL],
                "a": {
                    "k": "v"
                }
            },
        )
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                rs.deep_freeze_json_value({"x": bad_float})
            with self.assertRaises(ValueError):
                rs.thaw_json_value(bad_float)
        with self.assertRaises(ValueError):
            rs.deep_freeze_json_value({1: "x"})
        with self.assertRaises(ValueError):
            rs.deep_freeze_json_value({1, 2})
        with self.assertRaises(ValueError):
            rs.deep_freeze_json_value(object())
        with self.assertRaises(ValueError):
            rs.thaw_json_value(object())

        encoded = rs.canonical_json_dumps({"z": 1, "a": UNICODE_LABEL})
        self.assertEqual(encoded, f'{{"a":"{UNICODE_LABEL}","z":1}}')
        self.assertEqual(
            rs.canonical_json_sha256({
                "z": 1,
                "a": 2
            }),
            rs.canonical_json_sha256({
                "a": 2,
                "z": 1
            }),
        )
        self.assertEqual(rs.strict_json_loads('{"x": 1.25}'), {"x": 1.25})
        self.assertEqual(rs.strict_json_loads_object('{"a": 1}'), {"a": 1})
        for bad_json in (
                "",
                "   ",
                '{"a": 1, "a": 2}',
                '{"outer": [{"k": 1, "k": 2}]}',
                '{"x": NaN}',
                '{"x": Infinity}',
                '{"x": -Infinity}',
                '{"x": 1e500}',
                '{"x": -1e500}',
        ):
            with self.assertRaises(ValueError, msg=bad_json):
                rs.strict_json_loads(bad_json)
        with self.assertRaises(ValueError):
            rs.strict_json_loads(123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            rs.strict_json_loads_object("[1, 2]")


class ProvenanceAndDecisionTypesTest(unittest.TestCase):
    """Tests `AuthoringFileProvenance`, `ImmutableOriginBaseline`, `B2`."""

    def test_authoring_file_provenance_properties_and_cache_key(self) -> None:
        prov = rs.AuthoringFileProvenance(
            "./src//state.py",
            make_oid("pre"),
            make_oid("post"),
            make_sha256("deps"),
            "lean",
            True,
            False,
            old_path="./src/old_state.py",
        )
        self.assertEqual(prov.rel_path, "src/state.py")
        self.assertEqual(prov.old_path, "src/old_state.py")
        self.assertFalse(prov.is_deleted)
        self.assertTrue(prov.requires_stage2_scope_audit)
        self.assertEqual(len(prov.provenance_sha256), 64)
        self.assertEqual(
            prov.cache_filename,
            f"{prov.provenance_sha256}_lean.json",
        )
        self.assertEqual(hash(prov), hash(prov))
        with self.assertRaises(FrozenInstanceError):
            prov.engine = "smt"  # type: ignore[misc]

        dom_prov = make_authoring_provenance(has_domain_restriction=True)
        self.assertTrue(dom_prov.requires_stage2_scope_audit)
        clean_prov = make_authoring_provenance()
        self.assertFalse(clean_prov.requires_stage2_scope_audit)
        # Deleted file works when pre_blob_sha is non-None; fails if None.
        del_prov = rs.AuthoringFileProvenance(
            "src/deleted.py",
            make_oid("pre"),
            "DELETED",
            make_sha256("d"),
            "tlc",
        )
        self.assertTrue(del_prov.is_deleted)
        with self.assertRaises(ValueError):
            rs.AuthoringFileProvenance(
                "src/deleted.py",
                None,
                "DELETED",
                make_sha256("d"),
                "tlc",
            )
        with self.assertRaises(ValueError):
            rs.compute_provenance_sha256("not-prov")  # type: ignore[arg-type]
        # Distinct provenance fields produce distinct digests.
        p_flip = make_authoring_provenance(is_constant_state_reset=True)
        self.assertNotEqual(clean_prov.provenance_sha256,
                            p_flip.provenance_sha256)

    def test_immutable_origin_baseline(self) -> None:
        base = rs.ImmutableOriginBaseline(
            make_oid("c1"),
            make_oid("p1"),
            make_oid("pid"),
            ["./src/a.py"],  # type: ignore[arg-type]
            ["src/h.h", DEP_CAP_EXCEEDED],  # type: ignore[arg-type]
        )
        self.assertFalse(base.is_root_commit)
        self.assertTrue(base.has_dep_cap_exceeded)
        self.assertIsInstance(base.origin_stateful_files, frozenset)
        self.assertIsInstance(base.origin_stateful_deps, frozenset)
        closure = base.sensitivity_closure(["src/extra.py"],
                                           ["src/inc.h", DEP_CAP_EXCEEDED])
        self.assertEqual(
            closure,
            frozenset({"src/a.py", "src/h.h", "src/extra.py", "src/inc.h"}),
        )
        root_base = make_origin_baseline(root_commit=True)
        self.assertTrue(root_base.is_root_commit)
        same_sha = make_oid("dup")
        with self.assertRaises(ValueError):
            rs.ImmutableOriginBaseline(same_sha, same_sha)

    def test_b2_decision_and_carried_forward_provenance(self) -> None:
        p1 = make_oid("p1")
        p2 = make_oid("p2")
        ok_dec = make_b2_decision(origin_parent_sha=p1, candidate_parent_sha=p1)
        self.assertFalse(ok_dec.is_rebase)
        rebase_dec = make_b2_decision(origin_parent_sha=p1,
                                      candidate_parent_sha=p2)
        self.assertTrue(rebase_dec.is_rebase)
        bad_dec = make_b2_decision(
            allowed=False,
            invalidation_reason="header modified upstream",
            conflicting_dependency_paths=["src/b.h", "./src/a.h"],
            origin_parent_sha=p1,
            candidate_parent_sha=p2,
        )
        self.assertEqual(bad_dec.conflicting_dependency_paths,
                         ("src/a.h", "src/b.h"))
        with self.assertRaises(ValueError):
            rs.B2CarryForwardDecision(allowed=False, invalidation_reason="")
        with self.assertRaises(ValueError):
            rs.B2CarryForwardDecision(allowed=True,
                                      invalidation_reason="unexpected")
        with self.assertRaises(ValueError):
            rs.B2CarryForwardDecision(allowed=True,
                                      conflicting_dependency_paths=("src/a.h",))
        with self.assertRaises(ValueError):
            rs.B2CarryForwardDecision(allowed=True, hop_count=0)

        base = make_origin_baseline(origin_parent_sha=p1)
        cf = rs.CarriedForwardReceiptProvenance(base, make_sha256("orig"),
                                                ok_dec)
        hop2 = cf.advance_hop(candidate_parent_sha=p2)
        self.assertEqual(hop2.origin_baseline, base)
        self.assertEqual(hop2.origin_receipt_sha256, cf.origin_receipt_sha256)
        self.assertEqual(hop2.carry_decision.hop_count, 2)
        self.assertTrue(hop2.carry_decision.is_rebase)
        with self.assertRaises(ValueError):
            rs.CarriedForwardReceiptProvenance(
                "bad",  # type: ignore[arg-type]
                make_sha256("x"),
                ok_dec,
            )
        with self.assertRaises(ValueError):
            rs.CarriedForwardReceiptProvenance(
                base,
                make_sha256("x"),
                "bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            rs.CarriedForwardReceiptProvenance(
                base,
                make_sha256("x"),
                make_b2_decision(origin_parent_sha=p2, candidate_parent_sha=p2),
            )


class AuthoringAndFormalReceiptTypesTest(unittest.TestCase):
    """Tests `AuthoringFileReceipt`, `FormalProofReceipt`, `LastVerified`."""

    def test_authoring_file_receipt_invariants(self) -> None:
        rec = make_authoring_receipt()
        self.assertFalse(rec.requires_stage2_scope_audit)
        self.assertTrue(rec.eligible_for_silent_b1_promotion)
        self.assertEqual(rec.cache_filename, rec.provenance.cache_filename)

        reset_rec = make_authoring_receipt(is_constant_state_reset=True)
        self.assertTrue(reset_rec.requires_stage2_scope_audit)
        self.assertFalse(reset_rec.eligible_for_silent_b1_promotion)

        dom_rec = make_authoring_receipt(
            has_domain_restriction=True,
            stage2_scope_audit_verified=True,
            stage2_scope_audit_reason="caller enforces non-negative length",
        )
        self.assertTrue(dom_rec.requires_stage2_scope_audit)
        self.assertFalse(dom_rec.eligible_for_silent_b1_promotion)

        prov = make_authoring_provenance("src/state.py")
        disp = make_file_disposition("src/state.py")
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt("bad", disp)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(prov, "bad")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(prov, disp, schema_version=2)
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(prov, make_file_disposition("src/other.py"))
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(
                make_authoring_provenance("src/state.py",
                                          old_path="src/old.py"),
                disp,
            )
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(
                make_authoring_provenance("src/state.py",
                                          post_blob_sha_or_deleted="DELETED"),
                disp,
            )
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(
                make_authoring_provenance("src/state.py",
                                          is_constant_state_reset=True),
                disp,
            )
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(
                make_authoring_provenance("src/state.py",
                                          has_domain_restriction=True),
                disp,
            )
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(prov,
                                    disp,
                                    stage2_scope_audit_verified=True)
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(
                prov,
                disp,
                artifact_refs="single-str",  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            rs.AuthoringFileReceipt(
                prov,
                disp,
                metadata="not-dict",  # type: ignore[arg-type]
            )

    def test_formal_proof_receipt_lattice_meet_and_invariants(self) -> None:
        d_exempt = make_file_disposition(
            "src/a.py",
            disposition_kind="approved_ring2_exemption",
            proof_mode="not_state_mutating",
            anchors=(),
        )
        d_equiv = make_file_disposition(
            "src/b.py",
            proof_mode="equivalence_proof",
        )
        d_trans = make_file_disposition(
            "src/c.py",
            proof_mode="state_transition_proof",
            is_constant_state_reset=True,
        )
        d_deg = make_file_disposition(
            "src/d.py",
            disposition_kind="degraded_boundary",
            proof_mode="inconclusive_boundary",
            anchors=(),
            boundary_reason="QEMU macro wall",
        )
        cov_deg = ReceiptCoverageMap(
            dispositions={
                "src/a.py": d_exempt,
                "src/b.py": d_equiv,
                "src/c.py": d_trans,
                "src/d.py": d_deg,
            })
        self.assertEqual(cov_deg.aggregate_mode(), "inconclusive_boundary")
        rec_deg = make_formal_proof_receipt(
            verified_mode="inconclusive_boundary",
            coverage_map=cov_deg,
            boundary_reason="external kernel ioctl blocks TLC",
            verifier_self_modified_files={"src/lib/formal/anchors.py"},
        )
        self.assertTrue(rec_deg.is_degraded)
        self.assertIn("DEGRADED", rec_deg.degraded_banner or "")
        self.assertIn("Verifier Surface Modified",
                      rec_deg.verifier_self_modified_banner or "")
        self.assertTrue(rec_deg.requires_stage2_scope_audit)
        self.assertEqual(rec_deg.unaudited_scope_audit_files, ("src/c.py",))
        self.assertEqual(rec_deg.origin_commit_sha, rec_deg.commit_sha)
        self.assertFalse(rec_deg.is_carried_forward)

        # Mis-labeled lattice mode must raise.
        with self.assertRaises(ValueError):
            make_formal_proof_receipt(verified_mode="state_transition_proof",
                                      coverage_map=cov_deg)
        # Empty coverage_map forbids proof / exemption modes.
        for bad_mode in ("state_transition_proof", "equivalence_proof",
                         "not_state_mutating"):
            with self.assertRaises(ValueError):
                rs.FormalProofReceipt(
                    commit_sha=make_oid("c"),
                    verified_mode=bad_mode,  # type: ignore[arg-type]
                    would_block_under_enforce=False,
                )
        # advisory_unverified allowed even with non-empty coverage map.
        adv = make_formal_proof_receipt(verified_mode="advisory_unverified",
                                        would_block_under_enforce=True,
                                        coverage_map=cov_deg)
        self.assertIsNone(adv.degraded_banner)
        self.assertIsNone(adv.verifier_self_modified_banner)

        # Precedence without degraded: transition > equivalence > exempt.
        cov_t = ReceiptCoverageMap(dispositions={
            "src/a.py": d_exempt,
            "src/b.py": d_equiv,
            "src/c.py": d_trans,
        })
        self.assertEqual(cov_t.aggregate_mode(), "state_transition_proof")
        cov_e = ReceiptCoverageMap(dispositions={
            "src/a.py": d_exempt,
            "src/b.py": d_equiv,
        })
        self.assertEqual(cov_e.aggregate_mode(), "equivalence_proof")

        # Authoring provenance audit/parity error checks.
        c_sha = make_oid("c1")
        p_sha = make_oid("p1")
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(c_sha,
                                  "stateless_fast_skip",
                                  False,
                                  schema_version=99)
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(c_sha,
                                  "stateless_fast_skip",
                                  False,
                                  parent_sha=c_sha)
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(
                c_sha,
                "stateless_fast_skip",
                False,
                coverage_map="bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(
                c_sha,
                "stateless_fast_skip",
                False,
                authoring_provenance="bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(
                c_sha,
                "stateless_fast_skip",
                False,
                authoring_provenance={"src/x.py": "bad"
                                     },  # type: ignore[dict-item]
            )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(
                c_sha,
                "stateless_fast_skip",
                False,
                authoring_provenance={
                    "src/x.py": make_authoring_provenance("src/y.py"),
                },
            )
        with self.assertRaises(ValueError):
            make_formal_proof_receipt(
                c_sha,
                parent_sha=p_sha,
                authoring_provenance={
                    "src/state.py":
                        make_authoring_provenance("src/state.py",
                                                  old_path="src/prev.py"),
                },
            )
        with self.assertRaises(ValueError):
            make_formal_proof_receipt(
                c_sha,
                parent_sha=p_sha,
                authoring_provenance={
                    "src/state.py":
                        make_authoring_provenance(
                            "src/state.py", post_blob_sha_or_deleted="DELETED"),
                },
            )
        with self.assertRaises(ValueError):
            make_formal_proof_receipt(
                c_sha,
                parent_sha=p_sha,
                authoring_provenance={
                    "src/state.py":
                        make_authoring_provenance("src/state.py",
                                                  is_constant_state_reset=True),
                },
            )
        with self.assertRaises(ValueError):
            make_formal_proof_receipt(
                c_sha,
                parent_sha=p_sha,
                authoring_provenance={
                    "src/state.py":
                        make_authoring_provenance("src/state.py",
                                                  has_domain_restriction=True),
                },
            )
        # Authoring provenance flag triggers scope_audit_required_files directly.
        skip_with_prov = rs.FormalProofReceipt(
            c_sha,
            "advisory_unverified",
            True,
            authoring_provenance={
                "src/extra.py":
                    make_authoring_provenance("src/extra.py",
                                              has_domain_restriction=True),
            },
        )
        self.assertEqual(skip_with_prov.scope_audit_required_files,
                         frozenset({"src/extra.py"}))
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(
                c_sha,
                "stateless_fast_skip",
                False,
                boundary_evidence_commit_sha=make_oid("other"),
            )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(
                c_sha,
                "stateless_fast_skip",
                False,
                metadata="bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(
                c_sha,
                "stateless_fast_skip",
                False,
                b2_carry_forward="bad",  # type: ignore[arg-type]
            )
        # Self-referential B2 rejected, parent mismatch rejected, denied requires advisory.
        b2_self = rs.CarriedForwardReceiptProvenance(
            make_origin_baseline(origin_commit_sha=c_sha,
                                 origin_parent_sha=p_sha),
            make_sha256("orig"),
            make_b2_decision(origin_parent_sha=p_sha,
                             candidate_parent_sha=p_sha),
        )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(c_sha,
                                  "stateless_fast_skip",
                                  False,
                                  parent_sha=p_sha,
                                  b2_carry_forward=b2_self)
        orig_base = make_origin_baseline(origin_commit_sha=make_oid("ps1"),
                                         origin_parent_sha=p_sha)
        b2_denied = rs.CarriedForwardReceiptProvenance(
            orig_base,
            make_sha256("orig"),
            make_b2_decision(allowed=False,
                             invalidation_reason="drift",
                             origin_parent_sha=p_sha,
                             candidate_parent_sha=p_sha),
        )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(c_sha,
                                  "stateless_fast_skip",
                                  False,
                                  parent_sha=p_sha,
                                  b2_carry_forward=b2_denied)
        b2_ok = rs.CarriedForwardReceiptProvenance(
            orig_base,
            make_sha256("orig"),
            make_b2_decision(origin_parent_sha=p_sha,
                             candidate_parent_sha=make_oid("other_p")),
        )
        with self.assertRaises(ValueError):
            rs.FormalProofReceipt(c_sha,
                                  "stateless_fast_skip",
                                  False,
                                  parent_sha=p_sha,
                                  b2_carry_forward=b2_ok)
        b2_good = rs.CarriedForwardReceiptProvenance(
            orig_base,
            make_sha256("orig"),
            make_b2_decision(origin_parent_sha=p_sha,
                             candidate_parent_sha=p_sha),
        )
        carried = rs.FormalProofReceipt(c_sha,
                                        "stateless_fast_skip",
                                        False,
                                        parent_sha=p_sha,
                                        b2_carry_forward=b2_good)
        self.assertTrue(carried.is_carried_forward)
        self.assertEqual(carried.origin_commit_sha, orig_base.origin_commit_sha)
        self.assertEqual(rs.derive_origin_baseline(carried), orig_base)
        direct_base = rs.derive_origin_baseline(rec_deg,
                                                stateful_deps=["src/hdr.h"])
        self.assertEqual(direct_base.origin_commit_sha, rec_deg.commit_sha)
        self.assertEqual(direct_base.origin_stateful_deps,
                         frozenset({"src/hdr.h"}))

    def test_last_verified_record_and_validation_results(self) -> None:
        base = make_origin_baseline()
        rec = rs.LastVerifiedFormalReceiptRecord(
            receipt_mode="state_transition_proof",
            origin_baseline=base,
            origin_receipt_sha256=make_sha256("r1"),
            latest_carried_commit_sha=base.origin_commit_sha,
            formal_scratch_dir="/tmp/scratch",
            recorded_at="2026-11-20T00:00:00Z",
        )
        hop = rec.with_carried_commit(make_oid("ps2"),
                                      recorded_at="2026-11-20T01:00:00Z",
                                      formal_scratch_dir="/tmp/s2")
        self.assertEqual(hop.origin_baseline, base)
        self.assertEqual(hop.carry_hop_count, 1)
        self.assertEqual(hop.latest_carried_commit_sha, make_oid("ps2"))
        self.assertEqual(hop.formal_scratch_dir, "/tmp/s2")
        hop_keep = rec.with_carried_commit(make_oid("ps3"))
        self.assertEqual(hop_keep.formal_scratch_dir, "/tmp/scratch")
        with self.assertRaises(ValueError):
            rs.LastVerifiedFormalReceiptRecord("advisory_unverified", base,
                                               make_sha256("r1"),
                                               base.origin_commit_sha)
        with self.assertRaises(ValueError):
            rs.LastVerifiedFormalReceiptRecord(
                "state_transition_proof",
                "bad",  # type: ignore[arg-type]
                make_sha256("r1"),
                base.origin_commit_sha,
            )
        with self.assertRaises(ValueError):
            rs.LastVerifiedFormalReceiptRecord("state_transition_proof", base,
                                               make_sha256("r1"),
                                               make_oid("different"))

        issue = rs.ReceiptValidationIssue(
            code="BAD",
            message="failed check",
            remediation="fix it",
            file_path="./src/state.py",
            details={"n": 1},
        )
        self.assertEqual(issue.file_path, "src/state.py")
        with self.assertRaises(ValueError):
            rs.ReceiptValidationIssue("X", "m", "f",
                                      details="bad")  # type: ignore[arg-type]

        ok_res = rs.ReceiptValidationResult(
            valid=True,
            verified_mode="state_transition_proof",
            enforce_allowed=True,
            receipt_sha256=make_sha256("r"),
        )
        ok_res.raise_for_issues()
        fail_res = rs.ReceiptValidationResult(
            valid=False,
            verified_mode="advisory_unverified",
            enforce_allowed=False,
            issues=(issue,),
        )
        with self.assertRaises(FormalGateError) as ctx:
            fail_res.raise_for_issues()
        self.assertEqual(ctx.exception.error_code, "RECEIPT_VALIDATION_FAILED")
        with self.assertRaises(ValueError):
            rs.ReceiptValidationResult(
                valid=True,
                verified_mode="state_transition_proof",
                enforce_allowed=True,
                issues=(issue,),
            )
        with self.assertRaises(ValueError):
            rs.ReceiptValidationResult(
                valid=False,
                verified_mode="state_transition_proof",
                enforce_allowed=True,
            )
        with self.assertRaises(ValueError):
            rs.ReceiptValidationResult(
                valid=False,
                verified_mode="state_transition_proof",
                enforce_allowed=False,
                issues=("bad",),  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            rs.ReceiptValidationResult(
                valid=True,
                verified_mode="state_transition_proof",
                enforce_allowed=True,
                anchor_result="bad",  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            rs.ReceiptValidationResult(
                valid=True,
                verified_mode="state_transition_proof",
                enforce_allowed=True,
                b2_decision="bad",  # type: ignore[arg-type]
            )
        # Real AnchorCheckResult passes type check.
        res_with_anc = rs.ReceiptValidationResult(
            valid=True,
            verified_mode="stateless_fast_skip",
            enforce_allowed=True,
            anchor_result=AnchorCheckResult(passed=True),
        )
        self.assertIsNotNone(res_with_anc.anchor_result)


class ReceiptCodecRoundTripTest(unittest.TestCase):
    """Tests canonical JSON round-trips and strict decode rejection."""

    def test_full_formal_receipt_round_trip_with_unicode_and_b2(self) -> None:
        p1 = make_oid("parent1")
        p2 = make_oid("parent2")
        hunk = make_stateful_hunk("src/state.py",
                                  pre_removed_lines=(4,),
                                  post_added_lines=(4, 5),
                                  description=UNICODE_LABEL)
        anchor = make_symbol_anchor("src/state.py",
                                    "transition",
                                    1,
                                    10,
                                    enclosing_start_line=1,
                                    enclosing_end_line=12,
                                    anchor_id="a-1")
        ex = ApprovedHunkExemption("src/state.py",
                                   1,
                                   f"reason {UNICODE_LABEL}",
                                   stage2_verified=True,
                                   exemption_id="ex-1")
        disp = FileCoverageDisposition(
            file_path="src/state.py",
            disposition_kind="anchored_proof",
            proof_mode="state_transition_proof",
            stateful_hunks=(hunk,),
            anchors=(anchor,),
            exemptions=(ex,),
            has_domain_restriction=True,
        )
        cov = ReceiptCoverageMap(dispositions={"src/state.py": disp})
        prov = make_authoring_provenance("src/state.py",
                                         has_domain_restriction=True)
        orig_base = make_origin_baseline(
            origin_commit_sha=make_oid("ps1"),
            origin_parent_sha=p1,
            origin_patch_id=make_oid("patch"),
            origin_stateful_files=("src/state.py",),
            origin_stateful_deps=("src/hdr.h",))
        b2 = rs.CarriedForwardReceiptProvenance(
            orig_base,
            make_sha256("orig_receipt"),
            make_b2_decision(origin_parent_sha=p1,
                             candidate_parent_sha=p2,
                             hop_count=2),
        )
        c_sha = make_oid("ps2")
        receipt = rs.FormalProofReceipt(
            commit_sha=c_sha,
            parent_sha=p2,
            verified_mode="state_transition_proof",
            would_block_under_enforce=False,
            coverage_map=cov,
            authoring_provenance={"src/state.py": prov},
            b2_carry_forward=b2,
            blocking_finding_count=0,
            verifier_self_modified_files=frozenset(
                {"src/lib/formal/anchors.py"}),
            stage2_scope_audited_files=frozenset({"src/state.py"}),
            patch_id=make_oid("p2_id"),
            change_key=f"I{UNICODE_LABEL}",
            recorded_at="2026-11-20T12:34:56Z",
            formal_scratch_dir="/cache/scratch",
            metadata={
                "note": UNICODE_LABEL,
                "count": 3
            },
        )
        blob = rs.encode_receipt_json(receipt)
        decoded = rs.decode_receipt_json(blob)
        self.assertEqual(decoded, receipt)
        self.assertEqual(rs.encode_receipt_json(decoded), blob)
        self.assertEqual(rs.compute_receipt_sha256(decoded),
                         rs.compute_receipt_sha256(receipt))
        self.assertIn(UNICODE_LABEL, blob)

        # AuthoringFileReceipt round-trip.
        auth = rs.AuthoringFileReceipt(
            provenance=prov,
            disposition=disp,
            stage2_scope_audit_verified=True,
            stage2_scope_audit_reason=f"checked {UNICODE_LABEL}",
            artifact_refs=("artifact://1",),
            created_at="2026-11-20T00:00:00Z",
            metadata={"solver": "tlc"},
        )
        auth_blob = rs.encode_authoring_receipt_json(auth)
        self.assertEqual(rs.decode_authoring_receipt_json(auth_blob), auth)

        # LastVerifiedFormalReceiptRecord round-trip.
        last_rec = rs.LastVerifiedFormalReceiptRecord(
            receipt_mode="state_transition_proof",
            origin_baseline=orig_base,
            origin_receipt_sha256=make_sha256("orig_receipt"),
            latest_carried_commit_sha=c_sha,
            formal_scratch_dir="/cache/scratch",
            recorded_at="2026-11-20T12:34:56Z",
            carry_hop_count=2,
        )
        last_dict = rs.last_verified_record_to_dict(last_rec)
        self.assertEqual(rs.last_verified_record_from_dict(last_dict), last_rec)

    def test_codec_rejects_malformed_and_unknown_fields(self) -> None:
        with self.assertRaises(ValueError):
            rac.require_mapping_keys([],
                                     required=frozenset(),
                                     allowed=frozenset(),
                                     label="x")
        with self.assertRaises(ValueError):
            rac.require_mapping_keys({1: "a"},
                                     required=frozenset(),
                                     allowed=frozenset(),
                                     label="x")
        with self.assertRaises(ValueError):
            rac.require_mapping_keys({},
                                     required=frozenset({"req"}),
                                     allowed=frozenset({"req"}),
                                     label="x")
        with self.assertRaises(ValueError):
            rac.require_mapping_keys({"extra": 1},
                                     required=frozenset(),
                                     allowed=frozenset(),
                                     label="x")
        with self.assertRaises(ValueError):
            rac.require_json_list("nope", label="x")
        with self.assertRaises(ValueError):
            rs.coverage_map_from_dict([])
        with self.assertRaises(ValueError):
            rs.coverage_map_from_dict({1: {}})
        with self.assertRaises(ValueError):
            rs.authoring_receipt_from_dict({
                "schema_version":
                    1,
                "provenance":
                    rs.authoring_provenance_to_dict(make_authoring_provenance()
                                                   ),
                "disposition":
                    rs.disposition_to_dict(make_file_disposition()),
                "metadata":
                    "not-dict",
            })
        with self.assertRaises(ValueError):
            rs.receipt_from_dict({
                "schema_version": 1,
                "commit_sha": make_oid("c"),
                "verified_mode": "stateless_fast_skip",
                "would_block_under_enforce": False,
                "authoring_provenance": [],
            })
        with self.assertRaises(ValueError):
            rs.receipt_from_dict({
                "schema_version": 1,
                "commit_sha": make_oid("c"),
                "verified_mode": "stateless_fast_skip",
                "would_block_under_enforce": False,
                "metadata": [],
            })
        with self.assertRaises(ValueError):
            rs.receipt_from_dict({
                "schema_version": True,
                "commit_sha": make_oid("c"),
                "verified_mode": "stateless_fast_skip",
                "would_block_under_enforce": False,
            })
        with self.assertRaises(ValueError):
            rs.compute_receipt_sha256("not-receipt")  # type: ignore[arg-type]
        # Duplicate key & NaN rejected in decode_receipt_json.
        with self.assertRaises(ValueError):
            rs.decode_receipt_json('{"commit_sha": "a", "commit_sha": "b"}')
        with self.assertRaises(ValueError):
            rs.decode_receipt_json('{"schema_version": NaN}')
        # Anchor codec helpers round-trip directly.
        h = make_stateful_hunk()
        self.assertEqual(
            rs.stateful_hunk_from_dict(rs.stateful_hunk_to_dict(h)), h)
        a = make_symbol_anchor()
        self.assertEqual(
            rs.symbol_anchor_from_dict(rs.symbol_anchor_to_dict(a)), a)
        e = ApprovedHunkExemption("src/state.py", 0, "ok")
        self.assertEqual(
            rs.approved_exemption_from_dict(rs.approved_exemption_to_dict(e)),
            e)
        # Unhashable JSON types in enum/frozenset fields raise ValueError (not TypeError).
        with self.assertRaises(ValueError):
            rs.symbol_anchor_from_dict({
                "file_path": "src/a.py",
                "symbol_name": "f",
                "start_line": 1,
                "end_line": 2,
                "image_role": [],
            })
        with self.assertRaises(ValueError):
            rs.stateful_hunk_from_dict({
                "file_path": "src/a.py",
                "hunk_index": 0,
                "ring": {},
            })
        with self.assertRaises(ValueError):
            rs.approved_exemption_from_dict({
                "file_path": "src/a.py",
                "hunk_index": 0,
                "reason": "ok",
                "ring": [],
            })
        with self.assertRaises(ValueError):
            rs.disposition_from_dict({
                "file_path": "src/a.py",
                "disposition_kind": {},
                "proof_mode": "state_transition_proof",
            })
        with self.assertRaises(ValueError):
            rs.disposition_from_dict({
                "file_path": "src/a.py",
                "disposition_kind": "anchored_proof",
                "proof_mode": [],
            })
        for bad_field in ("verifier_self_modified_files",
                          "stage2_scope_audited_files"):
            with self.assertRaises(ValueError):
                rs.receipt_from_dict({
                    "schema_version": 1,
                    "commit_sha": make_oid("c"),
                    "verified_mode": "stateless_fast_skip",
                    "would_block_under_enforce": False,
                    bad_field: [{}],
                })
        for bad_field in ("origin_stateful_files", "origin_stateful_deps"):
            payload = {
                "origin_commit_sha": make_oid("c"),
                "origin_stateful_files": ["src/a.py"],
                "origin_stateful_deps": [],
            }
            payload[bad_field] = [{}]
            with self.assertRaises(ValueError):
                rs.origin_baseline_from_dict(payload)

    def test_sha256_fullmatch_surrogates_and_json_depth_hardening(self) -> None:
        # Reject trailing newline in 64-hex SHA-256 digests (`fullmatch`).
        good_hex = "a" * 64
        self.assertEqual(rs.normalize_sha256_hex(good_hex, label="h"), good_hex)
        for bad_hex in (good_hex + "\n", "\n" + good_hex, good_hex + " "):
            with self.assertRaises(ValueError):
                rs.normalize_sha256_hex(bad_hex, label="h")

        # Reject lone UTF-16 surrogates (raw and `\uXXXX`-escaped JSON strings).
        for bad_json in (
                '{"k": "\\ud800"}',
                '{"\\ud800": "v"}',
                '["\\udfff"]',
                '{"k": "\ud800"}',
        ):
            with self.assertRaisesRegex(ValueError, "surrogate"):
                rs.strict_json_loads(bad_json, label="payload")
        with self.assertRaisesRegex(ValueError, "surrogate"):
            rs.deep_freeze_json_value({"a": ["\ud800"]}, label="root")
        with self.assertRaisesRegex(ValueError, "surrogate"):
            rs.deep_freeze_json_value({"\udc00": 1}, label="root")

        # Reject extreme nesting causing C-level `RecursionError` as `ValueError`.
        deep_raw = "[" * 1200 + "0" + "]" * 1200
        with self.assertRaises(ValueError):
            rs.strict_json_loads(deep_raw, label="deep")

        # Reject nesting exceeding `MAX_JSON_DEPTH` iteratively.
        over_cap = rs.MAX_JSON_DEPTH + 4
        capped_raw = "[" * over_cap + "0" + "]" * over_cap
        with self.assertRaisesRegex(ValueError, "depth"):
            rs.strict_json_loads(capped_raw, label="capped")

        nested: object = 0
        for _ in range(over_cap):
            nested = [nested]
        with self.assertRaisesRegex(ValueError, "depth"):
            rs.deep_freeze_json_value(nested, label="root")

        # Lazy error path labels still format exact failing key/index chain.
        with self.assertRaisesRegex(ValueError, r"root\['a'\]\[1\]\['b'\]"):
            rs.deep_freeze_json_value(
                {"a": [1, {"b": float("nan")}]}, label="root")


if __name__ == "__main__":
    unittest.main()
