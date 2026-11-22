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
"""Standalone unit tests for formal receipt hydration and swarm status lookup.

Zero dependencies on downstream `7b-2`/`7b-3`/`7b-4` modules so this suite runs
directly against `7b-1` (`formal_receipt_status.py`, `review_swarm_status.py`,
`queue_service.py`, and `vote_submit_service.py`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from commands.gerrit.services.context import GerritWorkspaceContext
from commands.gerrit.services.queue_service import (
    GerritQueueService,
    enrich_change_for_ui,
)
from commands.gerrit.services.vote_submit_service import (
    GerritVoteSubmitService,
    OWNER_NOTIFY_HANDLING,
)
import commands.harness.formal_receipt_status as frs
from commands.harness.formal_receipt_status import (
    DEGRADED_VERIFIED_MODES,
    FAILED_VERIFIED_MODES,
    FORMAL_PROOF_RECEIPT_FILENAME,
    MAX_FORMAL_RECEIPT_BYTES,
    MAX_REASON_CHARS,
    MAX_SURFACE_PATHS,
    PASSING_VERIFIED_MODES,
    attach_formal_receipt_fields,
    build_receipt_only_swarm_status,
    has_usable_revision_slug,
    is_contained_dir,
    is_hex_revision_slug,
    load_matching_formal_proof_receipt,
    normalize_formal_proof_receipt,
    receipt_matches_revision,
)
from commands.harness.review_history import METRICS_REPORT_FILENAME
from commands.harness.review_swarm_status import (
    ACTIVE_SWARM_STALE_SEC,
    DIFF_MANIFEST_FILENAME,
    GERRIT_REVIEW_PAYLOAD_FILENAME,
    RECENT_PREP_PRESERVE_SEC,
    SWARM_STATUS_FILENAME,
    _doc_matches_cl_id,
    _extract_findings_from_gerrit_payload,
    _has_required_file,
    _latest_dir_mtime,
    _parse_iso_utc,
    _parse_single_payload_comment,
    _preserve_recent_started_at,
    _utc_now,
    read_cl_swarm_status,
    record_specialist_completion,
    resolve_swarm_dir_for_cl,
    write_auditing_swarm_status,
    write_completed_swarm_status,
    write_initial_swarm_status,
)
from commands.harness.review_targets import sanitize_target_id
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    REVIEW_VERDICT_LOCAL_FILENAME,
)

_UNICODE_TAG = "测试_🚀_é"
_PS1_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_PS2_SHA = "f0e1d2c3b4a5968778695a4b3c2d1e0f98765432"
_PATCH_ID_1 = "11223344556677889900aabbccddeeff00112233"
_SHA256_REV = "0123456789abcdef" * 4


def _make_change(cl_number: int, revision: str, patchset: int = 2) -> dict:
    return {
        "_number": cl_number,
        "subject": f"fix(state): Guard transition {_UNICODE_TAG}",
        "project": "platform/hardware/google/aemu",
        "branch": "studio-main",
        "status": "NEW",
        "owner": {
            "name": "Dev",
            "email": "dev@google.com",
        },
        "current_revision": revision,
        "current_revision_number": patchset,
        "revisions": {
            revision: {
                "_number": patchset,
                "commit": {
                    "subject": f"fix(state): Guard transition {_UNICODE_TAG}",
                    "parents": [],
                },
                "files": {},
            }
        },
        "labels": {},
        "reviewers": {},
        "updated": "2026-11-22 10:00:00.000000000",
        "created": "2026-11-22 09:00:00.000000000",
    }


def _make_canonical_receipt(
    commit_sha: str,
    *,
    verified_mode: str = "equivalence_proof",
    would_block_under_enforce: bool = False,
    blocking_finding_count: int = 0,
    boundary_reason: str = "",
    verifier_self_modified_files: list[str] | None = None,
    patch_id: str = "",
    recorded_at: str = "2026-11-22T12:00:00+00:00",
) -> dict:
    """Returns a JSON dict matching `lib.formal.receipt_codec.receipt_to_dict`."""
    return {
        "authoring_provenance": {},
        "b2_carry_forward":
            None,
        "blocking_finding_count":
            blocking_finding_count,
        "boundary_evidence_commit_sha":
            None,
        "boundary_reason":
            boundary_reason,
        "change_key":
            "Ideadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        "commit_sha":
            commit_sha,
        "coverage_map": {
            "dispositions": {}
        },
        "formal_scratch_dir":
            "",
        "has_commit_boundary_test_delta":
            False,
        "metadata": {},
        "parent_sha":
            "0" * 40,
        "patch_id":
            patch_id,
        "recorded_at":
            recorded_at,
        "schema_version":
            1,
        "stage2_scope_audited_files": [],
        "verified_mode":
            verified_mode,
        "verifier_self_modified_files":
            list(verifier_self_modified_files or []),
        "would_block_under_enforce":
            would_block_under_enforce,
    }


def _make_shared_services(
    viewer: str = "dev@google.com",
) -> tuple[GerritQueueService, GerritVoteSubmitService]:
    ctx = GerritWorkspaceContext(
        default_viewer=viewer,
        auth_email=viewer,
        actor_policy=ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT),
    )
    queue_svc = GerritQueueService(context=ctx)
    vote_svc = GerritVoteSubmitService(context=ctx, queue_service=queue_svc)
    return queue_svc, vote_svc


class FormalReceiptStatusTest(unittest.TestCase):
    """Covers revision slugs, containment, bounded I/O, and normalization."""

    def test_module_exports_and_mode_constants(self) -> None:
        self.assertEqual(
            PASSING_VERIFIED_MODES &
            (FAILED_VERIFIED_MODES | DEGRADED_VERIFIED_MODES),
            frozenset(),
        )
        self.assertEqual(
            FAILED_VERIFIED_MODES & DEGRADED_VERIFIED_MODES,
            frozenset(),
        )
        for symbol in frs.__all__:
            self.assertTrue(hasattr(frs, symbol), f"Missing export: {symbol}")

    def test_is_hex_revision_slug_strict_ascii_bounds(self) -> None:
        for good in (
                "1234567",
                "ABCDEF0",
                f"  {_PS1_SHA.upper()}  ",
                _SHA256_REV,
        ):
            self.assertTrue(is_hex_revision_slug(good), good)
        for bad in (
                "",
                "   ",
                "123456",
                "0" * 65,
                "head",
                "123456g",
                "99999999_deadbeef",
                "../../etc",
                "١٢٣٤٥٦٧",  # Non-ASCII Arabic-Indic digits must not match re.ASCII.
                "deadbee\x00",
        ):
            self.assertFalse(is_hex_revision_slug(bad), repr(bad))

    def test_has_usable_revision_slug_accepts_safe_and_rejects_unsafe(
        self,) -> None:
        for good in (
                _PS1_SHA,
                "  head  ",
                "rev-1",
                "ps2",
                "rev测试é",
        ):
            self.assertTrue(has_usable_revision_slug(good), good)
        for bad in (
                "",
                "   ",
                ".",
                "..",
                "...",
                "a..b",
                "foo/bar",
                "foo\\bar",
                "99999999_deadbeef",
                "---",
                "abc\x00def",
        ):
            self.assertFalse(has_usable_revision_slug(bad), repr(bad))

    def test_is_contained_dir_and_unicode_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="frs_测试_é_") as tmp:
            root = Path(tmp) / "review-swarm"
            root.mkdir()
            resolved_root = root.resolve(strict=True)

            child = root / f"43990001_{_UNICODE_TAG}"
            child.mkdir()
            self.assertTrue(is_contained_dir(child, resolved_root))
            # Root itself is rejected (must be strictly inside root).
            self.assertFalse(is_contained_dir(root, resolved_root))
            # Non-existent dir and regular file are rejected.
            self.assertFalse(is_contained_dir(root / "missing", resolved_root))
            reg_file = root / "not_a_dir.json"
            reg_file.write_text("{}", encoding="utf-8")
            self.assertFalse(is_contained_dir(reg_file, resolved_root))
            # Symlink pointing inside and outside root are both rejected.
            outside = Path(tmp) / "outside_dir"
            outside.mkdir()
            sym_out = root / "escape_link"
            sym_out.symlink_to(outside, target_is_directory=True)
            self.assertFalse(is_contained_dir(sym_out, resolved_root))
            sym_in = root / "inner_link"
            sym_in.symlink_to(child, target_is_directory=True)
            self.assertFalse(is_contained_dir(sym_in, resolved_root))
            # Parent outside root is rejected.
            self.assertFalse(is_contained_dir(outside, resolved_root))

            # OSError during candidate.resolve() fails closed.
            orig_resolve = Path.resolve

            def fake_resolve(self_path: Path, strict: bool = False) -> Path:
                if self_path == child:
                    raise OSError("boom")
                return orig_resolve(self_path, strict=strict)

            with patch.object(Path, "resolve", fake_resolve):
                self.assertFalse(is_contained_dir(child, resolved_root))

    def test_optional_str_and_receipt_matches_revision(self) -> None:
        self.assertEqual(frs._optional_str({"k": "  abc  "}, "k"), "abc")
        self.assertEqual(
            frs._optional_str({"k": f"  {_UNICODE_TAG}  "}, "k", max_len=4),
            f"{_UNICODE_TAG}"[:4],
        )
        self.assertEqual(frs._optional_str({"k": 123}, "k"), "")
        self.assertEqual(frs._optional_str({"k": None}, "k"), "")
        self.assertEqual(frs._optional_str({}, "k"), "")

        self.assertTrue(
            receipt_matches_revision({"commit_sha": _PS1_SHA.upper()},
                                     _PS1_SHA))
        self.assertTrue(
            receipt_matches_revision(
                {
                    "commit_sha": _PS2_SHA,
                    "patch_id": f" {_PATCH_ID_1.upper()} "
                },
                _PATCH_ID_1,
            ))
        self.assertFalse(
            receipt_matches_revision({"commit_sha": _PS1_SHA}, _PS1_SHA[:12]))
        self.assertFalse(receipt_matches_revision({"commit_sha": _PS1_SHA}, ""))
        self.assertFalse(
            receipt_matches_revision({"commit_sha": _PS1_SHA}, "   "))
        self.assertFalse(
            receipt_matches_revision({"commit_sha": 12345}, "12345"))
        self.assertFalse(receipt_matches_revision({}, _PS1_SHA))

    def test_normalize_receipt_modes_flags_and_reasons(self) -> None:
        for mode in PASSING_VERIFIED_MODES:
            norm = normalize_formal_proof_receipt({
                "commit_sha": _PS1_SHA,
                "patch_id": _PATCH_ID_1,
                "verified_mode": f"  {mode.upper()}  ",
                "engine": "tlc",
                "recorded_at": "2026-11-22T12:00:00Z",
            })
            self.assertEqual(norm["verified_mode"], mode)
            self.assertFalse(norm["failed"], mode)
            self.assertFalse(norm["degraded"], mode)
            self.assertEqual(norm["banner"], "")
            self.assertEqual(norm["blocking_finding_count"], 0)
            self.assertFalse(norm["verifier_surface_modified"])
            self.assertEqual(norm["verifier_surface_paths"], [])
            self.assertEqual(norm["engine"], "tlc")
            self.assertEqual(norm["recorded_at"], "2026-11-22T12:00:00Z")

        for mode in ("inconclusive_boundary", "advisory_unverified", "",
                     "weird"):
            norm = normalize_formal_proof_receipt({
                "commit_sha": _PS1_SHA,
                "verified_mode": mode,
            })
            self.assertFalse(norm["failed"], mode)
            self.assertTrue(norm["degraded"], mode)
            self.assertEqual(norm["banner"], "[Formal State Gate: DEGRADED]")

        for mode in FAILED_VERIFIED_MODES:
            norm = normalize_formal_proof_receipt({
                "commit_sha": _PS1_SHA,
                "verified_mode": mode,
                "degraded": True,
                "reason": f"Counterexample {_UNICODE_TAG}",
            })
            self.assertTrue(norm["failed"], mode)
            self.assertFalse(norm["degraded"], mode)
            self.assertEqual(
                norm["banner"],
                f"[Formal State Gate: FAILED - Counterexample {_UNICODE_TAG}]",
            )

        for status_val in ("failed", "rejected", "failed_counterexample"):
            norm = normalize_formal_proof_receipt({
                "verified_mode": "equivalence_proof",
                "status": status_val.upper(),
            })
            self.assertTrue(norm["failed"], status_val)
            self.assertFalse(norm["degraded"], status_val)
            self.assertEqual(norm["banner"], "[Formal State Gate: FAILED]")

        # `failed=True` overrides passing mode and `degraded` flag.
        flagged_fail = normalize_formal_proof_receipt({
            "verified_mode": "equivalence_proof",
            "failed": True,
            "degraded": True,
            "banner": f"custom banner {_UNICODE_TAG}",
        })
        self.assertTrue(flagged_fail["failed"])
        self.assertFalse(flagged_fail["degraded"])
        self.assertEqual(flagged_fail["banner"],
                         f"custom banner {_UNICODE_TAG}")

        # `status="degraded"`, `degraded=True`, `would_block_under_enforce=True`.
        for extra in (
            {
                "status": "degraded"
            },
            {
                "degraded": True
            },
            {
                "would_block_under_enforce": True
            },
        ):
            norm = normalize_formal_proof_receipt({
                "verified_mode": "equivalence_proof",
                **extra,
            })
            self.assertFalse(norm["failed"], str(extra))
            self.assertTrue(norm["degraded"], str(extra))

        # Truthy strings must NOT coerce to True booleans.
        str_flags = normalize_formal_proof_receipt({
            "verified_mode": "equivalence_proof",
            "would_block_under_enforce": "true",
            "degraded": "true",
            "failed": "true",
            "verifier_surface_modified": "true",
        })
        self.assertFalse(str_flags["would_block_under_enforce"])
        self.assertFalse(str_flags["degraded"])
        self.assertFalse(str_flags["failed"])
        self.assertFalse(str_flags["verifier_surface_modified"])

        # Reason precedence + MAX_REASON_CHARS truncation.
        long_reason = f"{_UNICODE_TAG}_" + ("x" * (MAX_REASON_CHARS + 50))
        norm_prec = normalize_formal_proof_receipt({
            "verified_mode": "inconclusive_boundary",
            "degraded_reason": long_reason,
            "reason": "lower",
            "boundary_reason": "lowest",
            "invalidation_reason": "last",
        })
        self.assertEqual(len(norm_prec["degraded_reason"]), MAX_REASON_CHARS)
        self.assertTrue(norm_prec["degraded_reason"].startswith(_UNICODE_TAG))

        for key in ("reason", "boundary_reason", "invalidation_reason"):
            norm_fb = normalize_formal_proof_receipt({
                "verified_mode": "inconclusive_boundary",
                key: f"hit-{key}-{_UNICODE_TAG}",
            })
            self.assertEqual(norm_fb["degraded_reason"],
                             f"hit-{key}-{_UNICODE_TAG}")

    def test_normalize_canonical_receipt_codec_fields_and_blocking_count(
        self,) -> None:
        # Canonical `receipt_codec.py` emits `verifier_self_modified_files` and
        # `blocking_finding_count` instead of `verifier_surface_paths`.
        raw_clean = _make_canonical_receipt(
            _PS1_SHA,
            verified_mode="equivalence_proof",
            would_block_under_enforce=False,
            blocking_finding_count=0,
            verifier_self_modified_files=[
                f"tools/emu-dev-cli/src/lib/formal/tlc_{_UNICODE_TAG}.py",
                "tools/emu-dev-cli/src/lib/formal/receipt_codec.py",
                "",
            ],
            patch_id=_PATCH_ID_1,
        )
        norm_clean = normalize_formal_proof_receipt(raw_clean)
        self.assertFalse(norm_clean["failed"])
        self.assertFalse(norm_clean["degraded"])
        self.assertEqual(norm_clean["blocking_finding_count"], 0)
        self.assertTrue(norm_clean["verifier_surface_modified"])
        self.assertEqual(
            norm_clean["verifier_surface_paths"],
            [
                f"tools/emu-dev-cli/src/lib/formal/tlc_{_UNICODE_TAG}.py",
                "tools/emu-dev-cli/src/lib/formal/receipt_codec.py",
            ],
        )

        # `verifier_surface_paths` absent or empty list still falls back to
        # `verifier_self_modified_files`; explicit False cannot mask non-empty paths.
        norm_explicit_false = normalize_formal_proof_receipt({
            "verified_mode": "verified",
            "verifier_surface_modified": False,
            "verifier_surface_paths": [],
            "verifier_self_modified_files": ["src/formal/checker.py"],
        })
        self.assertTrue(norm_explicit_false["verifier_surface_modified"])
        self.assertEqual(
            norm_explicit_false["verifier_surface_paths"],
            ["src/formal/checker.py"],
        )

        # Explicit `verifier_surface_paths` wins when non-empty and is bounded.
        many_paths = [f"src/f_{i}.py" for i in range(MAX_SURFACE_PATHS + 10)]
        norm_capped = normalize_formal_proof_receipt({
            "verified_mode": "verified",
            "verifier_surface_paths": many_paths,
            "verifier_self_modified_files": ["ignored.py"],
        })
        self.assertTrue(norm_capped["verifier_surface_modified"])
        self.assertEqual(len(norm_capped["verifier_surface_paths"]),
                         MAX_SURFACE_PATHS)
        self.assertEqual(norm_capped["verifier_surface_paths"][0], "src/f_0.py")

        # Non-list `verifier_surface_paths` falls back to `verifier_self_modified_files`.
        norm_bad_type = normalize_formal_proof_receipt({
            "verified_mode": "verified",
            "verifier_surface_paths": "not-a-list",
            "verifier_self_modified_files": ["src/gate.py", 123, "  "],
        })
        self.assertTrue(norm_bad_type["verifier_surface_modified"])
        self.assertEqual(norm_bad_type["verifier_surface_paths"],
                         ["src/gate.py"])

        # Empty `verifier_self_modified_files` preserves `verifier_surface_modified=False`
        # unless flag is explicitly True.
        norm_empty_vsm = normalize_formal_proof_receipt(
            _make_canonical_receipt(_PS1_SHA, verifier_self_modified_files=[]))
        self.assertFalse(norm_empty_vsm["verifier_surface_modified"])
        self.assertEqual(norm_empty_vsm["verifier_surface_paths"], [])

        norm_flag_only = normalize_formal_proof_receipt({
            "verified_mode": "verified",
            "verifier_surface_modified": True,
        })
        self.assertTrue(norm_flag_only["verifier_surface_modified"])
        self.assertEqual(norm_flag_only["verifier_surface_paths"], [])

        # `blocking_finding_count > 0` MUST fail closed even when
        # `would_block_under_enforce=False` and `verified_mode="equivalence_proof"`.
        raw_blocking = _make_canonical_receipt(
            _PS1_SHA,
            verified_mode="equivalence_proof",
            would_block_under_enforce=False,
            blocking_finding_count=2,
        )
        norm_blocking = normalize_formal_proof_receipt(raw_blocking)
        self.assertTrue(norm_blocking["degraded"])
        self.assertFalse(norm_blocking["failed"])
        self.assertEqual(norm_blocking["blocking_finding_count"], 2)
        self.assertIn("2 blocking finding", norm_blocking["degraded_reason"])
        self.assertIn("[Formal State Gate: DEGRADED", norm_blocking["banner"])

        # Explicit `boundary_reason` is retained when `blocking_finding_count > 0`.
        raw_blocking_reason = _make_canonical_receipt(
            _PS1_SHA,
            verified_mode="equivalence_proof",
            would_block_under_enforce=False,
            blocking_finding_count=1,
            boundary_reason=f"Invariant check pending {_UNICODE_TAG}",
        )
        norm_br = normalize_formal_proof_receipt(raw_blocking_reason)
        self.assertTrue(norm_br["degraded"])
        self.assertEqual(
            norm_br["degraded_reason"],
            f"Invariant check pending {_UNICODE_TAG}",
        )

        # Already-failed receipt with `blocking_finding_count > 0` stays `failed=True`.
        norm_failed_blk = normalize_formal_proof_receipt({
            "verified_mode": "rejected",
            "blocking_finding_count": 3,
        })
        self.assertTrue(norm_failed_blk["failed"])
        self.assertFalse(norm_failed_blk["degraded"])
        self.assertEqual(norm_failed_blk["blocking_finding_count"], 3)

        # Malformed/non-integer/bool/negative `blocking_finding_count` fails closed.
        for bad_count in (-1, True, False, "2", 1.5, [1], {}):
            norm_bad = normalize_formal_proof_receipt({
                "verified_mode": "equivalence_proof",
                "would_block_under_enforce": False,
                "blocking_finding_count": bad_count,
            })
            self.assertTrue(norm_bad["degraded"], repr(bad_count))
            self.assertFalse(norm_bad["failed"], repr(bad_count))
            self.assertEqual(norm_bad["blocking_finding_count"], 0)
            self.assertIn("blocking_finding_count", norm_bad["degraded_reason"])

    def test_bounded_io_logs_type_mode_and_mismatch_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="frs_io_测试_") as tmp:
            root = Path(tmp) / "review-swarm"
            target_dir = root / sanitize_target_id(_PS1_SHA)
            target_dir.mkdir(parents=True)
            receipt_file = target_dir / FORMAL_PROOF_RECEIPT_FILENAME

            # Exact MAX_FORMAL_RECEIPT_BYTES payload succeeds.
            prefix = f'{{"commit_sha":"{_PS1_SHA}","verified_mode":"verified","pad":"'
            suffix = '"}'
            pad_len = MAX_FORMAL_RECEIPT_BYTES - len(prefix) - len(suffix)
            exact_text = prefix + ("a" * pad_len) + suffix
            self.assertEqual(len(exact_text.encode("utf-8")),
                             MAX_FORMAL_RECEIPT_BYTES)
            receipt_file.write_text(exact_text, encoding="utf-8")
            loaded = load_matching_formal_proof_receipt(target_dir, root,
                                                        _PS1_SHA)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["verified_mode"], "verified")

            # MAX_FORMAL_RECEIPT_BYTES + 1 byte fails closed with WARNING.
            receipt_file.write_bytes(exact_text.encode("utf-8") + b" ")
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING") as cm:
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA))
            self.assertIn("oversized", "\n".join(cm.output).lower())

            # Non-object JSON values log exact `type(parsed).__name__` & expected type.
            for raw_json, expected_type in (
                ("[1, 2, 3]", "list"),
                ('"hello"', "str"),
                ("42", "int"),
                ("true", "bool"),
                ("null", "NoneType"),
                ("3.5", "float"),
            ):
                receipt_file.write_text(raw_json, encoding="utf-8")
                with self.assertLogs("commands.harness.formal_receipt_status",
                                     level="WARNING") as cm:
                    self.assertIsNone(
                        load_matching_formal_proof_receipt(
                            target_dir, root, _PS1_SHA))
                log_line = "\n".join(cm.output)
                self.assertIn(f"got {expected_type}", log_line)
                self.assertIn("expected JSON object", log_line)

            # Malformed JSON & bad UTF-8 bytes & RecursionError fail closed.
            receipt_file.write_text("{broken", encoding="utf-8")
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING"):
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA))

            receipt_file.write_bytes(b"\xff\xfe\xfd")
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING"):
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA))

            receipt_file.write_text('{"a": 1}', encoding="utf-8")
            with patch(
                    "commands.harness.formal_receipt_status.json.loads",
                    side_effect=RecursionError("too deep"),
            ), self.assertLogs("commands.harness.formal_receipt_status",
                               level="WARNING"):
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA))

            # Directory entry logs `directory`, `oct(stat.S_IFDIR)`, and expected regular file.
            receipt_file.unlink()
            receipt_file.mkdir()
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING") as cm:
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA))
            dir_log = "\n".join(cm.output)
            self.assertIn(oct(stat.S_IFDIR), dir_log)
            self.assertIn("regular file", dir_log.lower())

            # Symlinked receipt fails closed with WARNING.
            receipt_file.rmdir()
            outside = Path(tmp) / "outside.json"
            outside.write_text(
                json.dumps({
                    "commit_sha": _PS1_SHA,
                    "verified_mode": "verified"
                }),
                encoding="utf-8",
            )
            receipt_file.symlink_to(outside)
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING") as cm:
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA))
            self.assertIn("symlinked", "\n".join(cm.output).lower())

            # Stale revision mismatch logs actual `commit_sha` / `patch_id` and expected rev.
            receipt_file.unlink()
            receipt_file.write_text(
                json.dumps({
                    "commit_sha": _PS2_SHA,
                    "patch_id": _PATCH_ID_1,
                    "verified_mode": "verified",
                }),
                encoding="utf-8",
            )
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="DEBUG") as cm:
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA))
            mismatch_log = "\n".join(cm.output)
            self.assertIn(_PS2_SHA, mismatch_log)
            self.assertIn(_PATCH_ID_1, mismatch_log)
            self.assertIn(_PS1_SHA, mismatch_log)

            # Short-SHA vs full-SHA mismatch distinguishes both lengths in log.
            receipt_file.write_text(
                json.dumps({
                    "commit_sha": _PS1_SHA,
                    "verified_mode": "verified"
                }),
                encoding="utf-8",
            )
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="DEBUG") as cm_short:
                self.assertIsNone(
                    load_matching_formal_proof_receipt(target_dir, root,
                                                       _PS1_SHA[:12]))
            short_log = "\n".join(cm_short.output)
            self.assertIn(f"commit_sha={_PS1_SHA!r}", short_log)
            self.assertIn("patch_id=None", short_log)
            self.assertIn(f"expected={_PS1_SHA[:12]!r}", short_log)

            # Synthetic non-regular file mode (`socket` / unknown bitmask) logs kind & oct mode.
            for synth_mode, expected_kind in (
                (stat.S_IFSOCK | 0o600, "socket"),
                (0o160000 | 0o600, "non-regular"),
            ):
                fake_st = MagicMock(st_mode=synth_mode)
                with patch(
                        "commands.harness.formal_receipt_status.os.fstat",
                        return_value=fake_st,
                ), self.assertLogs("commands.harness.formal_receipt_status",
                                   level="WARNING") as cm_mode:
                    self.assertIsNone(
                        load_matching_formal_proof_receipt(
                            target_dir, root, _PS1_SHA))
                mode_log = "\n".join(cm_mode.output)
                self.assertIn(f"got {expected_kind}", mode_log)
                self.assertIn(oct(stat.S_IFMT(synth_mode)), mode_log)
                self.assertIn("expected regular file", mode_log)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX mkfifo required")
    def test_fifo_receipt_fails_closed_with_mode_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            target_dir = root / sanitize_target_id(_PS1_SHA)
            target_dir.mkdir(parents=True)
            fifo_path = target_dir / FORMAL_PROOF_RECEIPT_FILENAME
            os.mkfifo(fifo_path)

            result: list[dict | None] = []
            with self.assertLogs("commands.harness.formal_receipt_status",
                                 level="WARNING") as cm:
                worker = threading.Thread(
                    target=lambda: result.append(
                        load_matching_formal_proof_receipt(
                            target_dir, root, _PS1_SHA)),
                    daemon=True,
                )
                worker.start()
                worker.join(timeout=3.0)
                self.assertFalse(worker.is_alive())
            self.assertEqual(result, [None])
            fifo_log = "\n".join(cm.output)
            self.assertIn(oct(stat.S_IFIFO), fifo_log)
            self.assertIn("regular file", fifo_log.lower())

    def test_read_bounded_contained_json_error_paths_and_containment(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            target_dir = root / sanitize_target_id(_PS1_SHA)
            target_dir.mkdir(parents=True)
            resolved_root = root.resolve(strict=True)
            resolved_dir = target_dir.resolve(strict=True)
            receipt_file = target_dir / FORMAL_PROOF_RECEIPT_FILENAME

            # Missing file returns None without error.
            self.assertIsNone(
                frs._read_bounded_contained_json(receipt_file, resolved_dir,
                                                 resolved_root))

            # Empty rev / missing cache_root return None cleanly.
            self.assertIsNone(
                load_matching_formal_proof_receipt(target_dir, root, "   "))
            self.assertIsNone(
                load_matching_formal_proof_receipt(target_dir,
                                                   Path(tmp) / "missing_root",
                                                   _PS1_SHA))

            receipt_file.write_text(json.dumps({"commit_sha": _PS1_SHA}),
                                    encoding="utf-8")

            # Escape outside containment after resolve() logs WARNING.
            outside = Path(tmp) / "escaped.json"
            outside.write_text("{}", encoding="utf-8")
            orig_resolve = Path.resolve

            def escape_resolve(self_path: Path, strict: bool = False) -> Path:
                if self_path == receipt_file:
                    return outside.resolve(strict=True)
                return orig_resolve(self_path, strict=strict)

            with patch.object(Path, "resolve", escape_resolve), self.assertLogs(
                    "commands.harness.formal_receipt_status", level="WARNING"):
                self.assertIsNone(
                    frs._read_bounded_contained_json(receipt_file, resolved_dir,
                                                     resolved_root))

            # OSError during inspect/resolve logs DEBUG.
            def fail_resolve(self_path: Path, strict: bool = False) -> Path:
                if self_path == receipt_file:
                    raise OSError("stat failed")
                return orig_resolve(self_path, strict=strict)

            with patch.object(Path, "resolve", fail_resolve), self.assertLogs(
                    "commands.harness.formal_receipt_status", level="DEBUG"):
                self.assertIsNone(
                    frs._read_bounded_contained_json(receipt_file, resolved_dir,
                                                     resolved_root))

            # OSError during os.open logs WARNING (path-scoped).
            orig_open = os.open

            def fail_open(path: object, flags: int, *args: object) -> int:
                if Path(os.fspath(
                        path)) == receipt_file:  # type: ignore[arg-type]
                    raise PermissionError("denied")
                return orig_open(path, flags, *args)  # type: ignore[arg-type]

            with patch("commands.harness.formal_receipt_status.os.open", fail_open), \
                 self.assertLogs("commands.harness.formal_receipt_status", level="WARNING"):
                self.assertIsNone(
                    frs._read_bounded_contained_json(receipt_file, resolved_dir,
                                                     resolved_root))

            # OSError during os.fstat still closes the opened fd and logs WARNING.
            closed_fds: list[int] = []
            orig_close = os.close

            def track_close(fd: int) -> None:
                closed_fds.append(fd)
                orig_close(fd)

            with patch(
                    "commands.harness.formal_receipt_status.os.fstat",
                    side_effect=OSError("fstat boom"),
            ), patch(
                    "commands.harness.formal_receipt_status.os.close",
                    track_close,
            ), self.assertLogs("commands.harness.formal_receipt_status",
                               level="WARNING"):
                self.assertIsNone(
                    frs._read_bounded_contained_json(receipt_file, resolved_dir,
                                                     resolved_root))
            self.assertEqual(len(closed_fds), 1)

            # Fallback dir is used when primary dir is uncontained or mismatched.
            fallback_dir = root / f"fallback_{_UNICODE_TAG}"
            fallback_dir.mkdir()
            (fallback_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps({
                    "commit_sha": _PS2_SHA,
                    "verified_mode": "state_transition_proof",
                }),
                encoding="utf-8",
            )
            outside_dir = Path(tmp) / "outside_primary"
            outside_dir.mkdir()
            hit = load_matching_formal_proof_receipt(outside_dir,
                                                     root,
                                                     _PS2_SHA,
                                                     fallback_dir=fallback_dir)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit["verified_mode"], "state_transition_proof")

            # Equal fallback_dir is deduplicated cleanly.
            self.assertEqual(
                load_matching_formal_proof_receipt(fallback_dir,
                                                   root,
                                                   _PS2_SHA,
                                                   fallback_dir=fallback_dir)
                ["verified_mode"],  # type: ignore[index]
                "state_transition_proof",
            )

    def test_attach_and_build_receipt_only_status_are_immutable(self) -> None:
        base = {"state": "completed", "target_id": "43129850"}
        self.assertIs(attach_formal_receipt_fields(base, None), base)

        receipt = normalize_formal_proof_receipt(
            _make_canonical_receipt(
                _PS1_SHA,
                verified_mode="equivalence_proof",
                blocking_finding_count=1,
                verifier_self_modified_files=["src/lib/formal/x.py"],
            ))
        merged = attach_formal_receipt_fields(base, receipt)
        self.assertIsNot(merged, base)
        self.assertNotIn("formal_proof_receipt", base)
        self.assertEqual(merged["verified_mode"], "equivalence_proof")
        self.assertTrue(merged["formal_gate_degraded"])
        self.assertFalse(merged["formal_gate_failed"])
        self.assertIn("1 blocking finding", merged["formal_gate_reason"])

        only = build_receipt_only_swarm_status("43129850",
                                               f"  {_PS1_SHA}  ",
                                               receipt,
                                               has_review_payload=True)
        self.assertEqual(only["state"], "formal_receipt")
        self.assertEqual(only["phase"], "formal_receipt")
        self.assertEqual(only["current_revision"], _PS1_SHA)
        self.assertTrue(only["has_review_payload"])
        self.assertTrue(only["formal_gate_degraded"])


class ReviewSwarmStatusTest(unittest.TestCase):
    """Covers `review_swarm_status.py` lifecycle, symlink guards, and revision isolation."""

    def test_time_helpers_and_payload_comment_parsing(self) -> None:
        fixed = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(_utc_now(fixed), fixed)
        self.assertIsNotNone(_utc_now().tzinfo)

        self.assertEqual(_parse_iso_utc("2026-11-22T12:00:00Z"), fixed)
        self.assertEqual(_parse_iso_utc("2026-11-22T12:00:00"), fixed)
        self.assertIsNone(_parse_iso_utc(""))
        self.assertIsNone(_parse_iso_utc("not-a-timestamp"))

        comment = _parse_single_payload_comment(
            f"src/{_UNICODE_TAG}.py",
            {
                "line": 17,
                "message": (f"[security] Handle {_UNICODE_TAG} safely.\n\n"
                            f"Suggested fix:\nUse strict check."),
                "unresolved": True,
            },
        )
        self.assertEqual(comment["category"], "security")
        self.assertEqual(comment["severity"], "blocking")
        self.assertEqual(comment["line"], 17)
        self.assertEqual(comment["message"], f"Handle {_UNICODE_TAG} safely.")
        self.assertEqual(comment["suggested_fix"], "Use strict check.")

        warn_comment = _parse_single_payload_comment("a.py", {
            "message": "Plain advisory note",
            "unresolved": False
        })
        self.assertEqual(warn_comment["category"], "review")
        self.assertEqual(warn_comment["severity"], "warning")
        self.assertEqual(warn_comment["line"], 1)

        self.assertEqual(_extract_findings_from_gerrit_payload(None), [])
        self.assertEqual(
            _extract_findings_from_gerrit_payload({"comments": "bad"}), [])
        extracted = _extract_findings_from_gerrit_payload({
            "comments": {
                "bad.py":
                    "not-a-list",
                "good.py": [
                    "not-a-dict",
                    {
                        "line": 5,
                        "message": "[lint] Nit",
                        "unresolved": False
                    },
                ],
            }
        })
        self.assertEqual(len(extracted), 1)
        self.assertEqual(extracted[0]["category"], "lint")

    def test_doc_matches_cl_id_and_has_required_file(self) -> None:
        self.assertFalse(_doc_matches_cl_id(None, "431"))
        self.assertTrue(_doc_matches_cl_id({"target_id": "431"}, "431"))
        self.assertFalse(_doc_matches_cl_id({"target_id": "999"}, "431"))
        self.assertTrue(_doc_matches_cl_id({}, "431", require_explicit=False))
        self.assertFalse(_doc_matches_cl_id({}, "431", require_explicit=True))

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "bundle"
            d.mkdir()
            outside = Path(tmp) / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            self.assertTrue(_has_required_file(d, None))
            self.assertFalse(_has_required_file(d, "missing.json"))
            link = d / GERRIT_REVIEW_PAYLOAD_FILENAME
            link.symlink_to(outside)
            self.assertFalse(
                _has_required_file(d, GERRIT_REVIEW_PAYLOAD_FILENAME))
            link.unlink()
            link.write_text("{}", encoding="utf-8")
            self.assertTrue(
                _has_required_file(d, GERRIT_REVIEW_PAYLOAD_FILENAME))

    def test_lifecycle_writes_and_preserve_recent_started_at(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_root = Path(tmp) / f"swarm_{_UNICODE_TAG}"
            out_dir = cache_root / f"43129850_{sanitize_target_id(_PS1_SHA)}"
            specs = [
                {
                    "name": "modularity",
                    "role": "Modularity",
                    "model": "flash"
                },
                {
                    "name": "security",
                    "role": "Security",
                    "model": "inherit"
                },
            ]
            manifest = {
                "target_type": "gerrit_cl",
                "target_id": "43129850",
                "current_revision": _PS1_SHA,
                "subject": f"feat: lifecycle {_UNICODE_TAG}",
                "round_number": 1,
                "review_scope": "full",
            }
            path = write_initial_swarm_status(out_dir, manifest, specs)
            first = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(first["phase"], "queued")

            # Re-writing right away preserves started_at and switches phase to preparing.
            write_initial_swarm_status(out_dir, manifest, specs)
            second = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(second["phase"], "preparing")
            self.assertEqual(second["started_at"], first["started_at"])

            # Beyond max_age_sec does NOT preserve started_at.
            later = _parse_iso_utc(
                first["started_at"]) + timedelta(  # type: ignore[operator]
                    seconds=RECENT_PREP_PRESERVE_SEC + 10)
            self.assertIsNone(
                _preserve_recent_started_at(path, later,
                                            RECENT_PREP_PRESERVE_SEC))

            status_doc = write_auditing_swarm_status(out_dir, manifest, specs)
            self.assertEqual(status_doc["phase"], "auditing")
            self.assertEqual(status_doc["started_at"], first["started_at"])

            record_specialist_completion(
                out_dir,
                status_doc,
                {
                    "specialist": "security",
                    "duration_sec": 4.2,
                    "findings": [{}]
                },
            )
            mid = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(mid["completed_specialists"], 1)

            # Stale running swarm returns None unless metrics or receipt exist.
            stale_now = _parse_iso_utc(
                mid["started_at"]) + timedelta(  # type: ignore[operator]
                    seconds=ACTIVE_SWARM_STALE_SEC + 5)
            self.assertIsNone(
                read_cl_swarm_status(
                    43129850,
                    current_revision=_PS1_SHA,
                    cache_root=cache_root,
                    now_dt=stale_now,
                ))

            write_completed_swarm_status(
                out_dir,
                status_doc,
                {
                    "total_findings": 0,
                    "findings": []
                },
                {
                    "agents": [{
                        "specialist": "security"
                    }],
                    "wall_clock_sec": 5.0
                },
            )
            done = read_cl_swarm_status(43129850,
                                        current_revision=_PS1_SHA,
                                        cache_root=cache_root)
            self.assertIsNotNone(done)
            assert done is not None
            self.assertEqual(done["state"], "completed")
            # Completed status is not preserved as running started_at.
            self.assertIsNone(
                _preserve_recent_started_at(path, datetime.now(timezone.utc),
                                            ACTIVE_SWARM_STALE_SEC))

            # Running status with invalid/missing `started_at` is not preserved.
            bad_ts_path = cache_root / "bad_ts_status.json"
            bad_ts_path.write_text(
                json.dumps({
                    "state": "running",
                    "started_at": "invalid-ts"
                }),
                encoding="utf-8",
            )
            self.assertIsNone(
                _preserve_recent_started_at(
                    bad_ts_path,
                    datetime.now(timezone.utc),
                    ACTIVE_SWARM_STALE_SEC,
                ))

            # Active (non-stale) running status attaches matching `patch_id` receipt.
            run_dir = cache_root / f"43129851_{sanitize_target_id(_PATCH_ID_1)}"
            write_initial_swarm_status(
                run_dir,
                {
                    "target_type": "gerrit_cl",
                    "target_id": "43129851",
                    "current_revision": _PATCH_ID_1,
                },
                specs,
            )
            (run_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps(
                    _make_canonical_receipt(
                        _PS2_SHA,
                        patch_id=_PATCH_ID_1,
                        verified_mode="equivalence_proof",
                    )),
                encoding="utf-8",
            )
            live = read_cl_swarm_status(43129851,
                                        current_revision=_PATCH_ID_1,
                                        cache_root=cache_root)
            self.assertIsNotNone(live)
            assert live is not None
            self.assertEqual(live["state"], "running")
            self.assertEqual(live["verified_mode"], "equivalence_proof")
            self.assertFalse(live["formal_gate_degraded"])

    def test_latest_dir_mtime_ignores_symlinked_receipt_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            root.mkdir()
            old_dir = root / f"43129850_{sanitize_target_id(_PS1_SHA)}"
            new_dir = root / f"43129850_{sanitize_target_id(_PS2_SHA)}"
            old_dir.mkdir()
            new_dir.mkdir()

            old_status = old_dir / SWARM_STATUS_FILENAME
            old_status.write_text('{"state":"completed"}', encoding="utf-8")
            new_status = new_dir / SWARM_STATUS_FILENAME
            new_status.write_text('{"state":"completed"}', encoding="utf-8")
            os.utime(old_status, (1_700_000_100, 1_700_000_100))
            os.utime(new_status, (1_700_000_500, 1_700_000_500))

            # Point a symlinked formal_proof_receipt.json inside `old_dir` to an
            # external file with a far-future mtime (+10 years); must be ignored.
            future_file = Path(tmp) / "future_receipt.json"
            future_file.write_text("{}", encoding="utf-8")
            os.utime(future_file, (2_000_000_000, 2_000_000_000))
            (old_dir / FORMAL_PROOF_RECEIPT_FILENAME).symlink_to(future_file)
            # Dangling symlink for diff_manifest.json must also be ignored safely.
            (old_dir / DIFF_MANIFEST_FILENAME).symlink_to(
                Path(tmp) / "does_not_exist.json")

            self.assertAlmostEqual(_latest_dir_mtime(old_dir),
                                   1_700_000_100,
                                   places=0)
            self.assertAlmostEqual(_latest_dir_mtime(new_dir),
                                   1_700_000_500,
                                   places=0)
            # Without current_revision, selection picks genuinely newer `new_dir`.
            self.assertEqual(
                resolve_swarm_dir_for_cl(43129850, cache_root=root),
                new_dir,
            )

            # Empty directory falls back to the directory's own lstat mtime, and
            # transient OSError on candidate `lstat()` is skipped gracefully.
            empty_dir = root / "43129999"
            empty_dir.mkdir()
            self.assertAlmostEqual(_latest_dir_mtime(empty_dir),
                                   empty_dir.lstat().st_mtime,
                                   places=1)
            orig_lstat = Path.lstat

            def fail_old_status_lstat(self_path: Path) -> os.stat_result:
                if self_path == old_status:
                    raise OSError("vanished")
                return orig_lstat(self_path)

            with patch.object(Path, "lstat", fail_old_status_lstat):
                self.assertAlmostEqual(
                    _latest_dir_mtime(old_dir),
                    old_dir.lstat().st_mtime,
                    places=1,
                )

    def test_resolve_swarm_dir_does_not_fall_back_to_stale_patchset_dir(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            root.mkdir()
            ps1_dir = root / f"43129850_{sanitize_target_id(_PS1_SHA)}"
            ps1_dir.mkdir()
            (ps1_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                '{"comments": {"old.py": [{"line": 1, "message": "stale"}]}}',
                encoding="utf-8",
            )
            write_completed_swarm_status(
                ps1_dir,
                {
                    "target_id": "43129850",
                    "current_revision": _PS1_SHA
                },
                {
                    "total_findings": 1,
                    "findings": [{
                        "file": "old.py"
                    }]
                },
                {
                    "agents": [],
                    "wall_clock_sec": 1.0
                },
            )

            # Querying PS2 when only PS1 dir exists MUST return None, NOT `ps1_dir`.
            self.assertIsNone(
                resolve_swarm_dir_for_cl(43129850, _PS2_SHA, cache_root=root))
            self.assertIsNone(
                resolve_swarm_dir_for_cl(
                    43129850,
                    _PS2_SHA,
                    cache_root=root,
                    required_file=GERRIT_REVIEW_PAYLOAD_FILENAME,
                ))

            # Even with `{cl}_{ps2}` lacking `gerrit_review_payload.json`,
            # querying PS2 with `required_file` MUST NOT fall back to `ps1_dir`.
            ps2_dir = root / f"43129850_{sanitize_target_id(_PS2_SHA)}"
            ps2_dir.mkdir()
            self.assertIsNone(
                resolve_swarm_dir_for_cl(
                    43129850,
                    _PS2_SHA,
                    cache_root=root,
                    required_file=GERRIT_REVIEW_PAYLOAD_FILENAME,
                ))

            # Adding legacy unversioned `{cl}` dir without matching revision status fails closed.
            legacy_dir = root / "43129850"
            legacy_dir.mkdir()
            (legacy_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                '{"comments": {}}', encoding="utf-8")
            self.assertIsNone(
                resolve_swarm_dir_for_cl(
                    43129850,
                    _PS2_SHA,
                    cache_root=root,
                    required_file=GERRIT_REVIEW_PAYLOAD_FILENAME,
                )
            )
            # Once legacy status records `_PS2_SHA`, fallback matches.
            write_completed_swarm_status(
                legacy_dir,
                {"target_id": "43129850", "current_revision": _PS2_SHA},
                {"total_findings": 0, "findings": []},
                {"agents": [], "wall_clock_sec": 0.5},
            )
            self.assertEqual(
                resolve_swarm_dir_for_cl(
                    43129850,
                    _PS2_SHA,
                    cache_root=root,
                    required_file=GERRIT_REVIEW_PAYLOAD_FILENAME,
                ),
                legacy_dir,
            )
            ps2_dir.rmdir()
            self.assertEqual(
                resolve_swarm_dir_for_cl(43129850, _PS2_SHA, cache_root=root),
                legacy_dir,
            )

            # Unusable/malformed non-empty revision slugs return None (fail closed).
            for bad_rev in ("99999999_deadbeef", "../../etc", "foo/bar", "..."):
                self.assertIsNone(
                    resolve_swarm_dir_for_cl(43129850, bad_rev,
                                             cache_root=root),
                    bad_rev,
                )

            # Missing cache root returns None.
            self.assertIsNone(
                resolve_swarm_dir_for_cl(43129850,
                                         _PS1_SHA,
                                         cache_root=Path(tmp) / "nope"))

            # `OSError` during `root.resolve(strict=True)` fails closed.
            orig_resolve = Path.resolve

            def fail_root_resolve(self_path: Path,
                                  strict: bool = False) -> Path:
                if self_path == root:
                    raise OSError("unreadable root")
                return orig_resolve(self_path, strict=strict)

            with patch.object(Path, "resolve", fail_root_resolve):
                self.assertIsNone(
                    resolve_swarm_dir_for_cl(43129850,
                                             _PS1_SHA,
                                             cache_root=root))

    def test_read_cl_swarm_status_prevents_ps2_receipt_on_ps1_status(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            ps1_dir = root / f"43990001_{sanitize_target_id(_PS1_SHA)}"
            ps1_dir.mkdir(parents=True)
            write_completed_swarm_status(
                ps1_dir,
                {
                    "target_id": "43990001",
                    "current_revision": _PS1_SHA
                },
                {
                    "total_findings": 1,
                    "findings": [{
                        "file": "ps1.py"
                    }]
                },
                {
                    "agents": [],
                    "wall_clock_sec": 2.0
                },
            )
            ps2_sha_dir = root / sanitize_target_id(_PS2_SHA)
            ps2_sha_dir.mkdir(parents=True)
            (ps2_sha_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps(
                    _make_canonical_receipt(
                        _PS2_SHA,
                        verified_mode="inconclusive_boundary",
                        would_block_under_enforce=True,
                        boundary_reason=f"PS2 timeout {_UNICODE_TAG}",
                        verifier_self_modified_files=[
                            f"src/lib/formal/tlc_{_UNICODE_TAG}.py"
                        ],
                    )),
                encoding="utf-8",
            )

            # Reading PS2 MUST return receipt-only PS2 status, NOT attach PS2's
            # receipt onto PS1's `completed` status/findings.
            ps2_status = read_cl_swarm_status(43990001,
                                              current_revision=_PS2_SHA,
                                              cache_root=root)
            self.assertIsNotNone(ps2_status)
            assert ps2_status is not None
            self.assertEqual(ps2_status["state"], "formal_receipt")
            self.assertEqual(ps2_status["current_revision"], _PS2_SHA)
            self.assertEqual(ps2_status["total_findings"], 0)
            self.assertTrue(ps2_status["formal_gate_degraded"])
            self.assertEqual(ps2_status["formal_gate_reason"],
                             f"PS2 timeout {_UNICODE_TAG}")
            self.assertTrue(
                ps2_status["formal_proof_receipt"]["verifier_surface_modified"])

            # Empty revision returns latest PS1 status with NO formal receipt.
            unversioned = read_cl_swarm_status(43990001,
                                               current_revision="",
                                               cache_root=root)
            self.assertIsNotNone(unversioned)
            assert unversioned is not None
            self.assertEqual(unversioned["state"], "completed")
            self.assertNotIn("formal_proof_receipt", unversioned)

            # Reading with a symlinked `gerrit_review_payload.json` reports False.
            outside_payload = Path(tmp) / "outside_payload.json"
            outside_payload.write_text('{"comments":{}}', encoding="utf-8")
            (ps1_dir /
             GERRIT_REVIEW_PAYLOAD_FILENAME).symlink_to(outside_payload)
            ps1_status = read_cl_swarm_status(43990001,
                                              current_revision=_PS1_SHA,
                                              cache_root=root)
            self.assertIsNotNone(ps1_status)
            assert ps1_status is not None
            self.assertFalse(ps1_status["has_review_payload"])

    def test_read_cl_swarm_status_foreign_target_id_and_metrics_fallback(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            cl_dir = root / f"43990002_{sanitize_target_id(_PS1_SHA)}"
            cl_dir.mkdir(parents=True)
            # Metrics fallback hydrated with matching `patch_id` receipt.
            (cl_dir / METRICS_REPORT_FILENAME).write_text(
                json.dumps({
                    "target_id": "43990002",
                    "round_number": 3,
                    "wall_clock_sec": 7.5,
                    "agents": [{
                        "specialist": "security",
                        "role": "Security"
                    }],
                }),
                encoding="utf-8",
            )
            (cl_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps(
                    _make_canonical_receipt(
                        _PS1_SHA,
                        verified_mode="equivalence_proof",
                        blocking_finding_count=2,
                        would_block_under_enforce=False,
                    )),
                encoding="utf-8",
            )
            res = read_cl_swarm_status(43990002,
                                       current_revision=_PS1_SHA,
                                       cache_root=root)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["state"], "completed")
            self.assertEqual(res["round_number"], 3)
            self.assertTrue(res["formal_gate_degraded"])
            self.assertIn("2 blocking finding", res["formal_gate_reason"])

            # Poisoning `target_id` turns directory into receipt-only status (never
            # exposes another CL's metrics).
            (cl_dir / METRICS_REPORT_FILENAME).write_text(
                json.dumps({
                    "target_id": "99999999",
                    "agents": []
                }),
                encoding="utf-8",
            )
            poisoned = read_cl_swarm_status(43990002,
                                            current_revision=_PS1_SHA,
                                            cache_root=root)
            self.assertIsNotNone(poisoned)
            assert poisoned is not None
            self.assertEqual(poisoned["state"], "formal_receipt")

            # Non-hex revision with no CL dir returns None cleanly.
            self.assertIsNone(
                read_cl_swarm_status(43990009,
                                     current_revision="not-hex-slug",
                                     cache_root=root))
            # Hex revision with neither CL dir nor bare-SHA receipt returns None.
            self.assertIsNone(
                read_cl_swarm_status(43990009,
                                     current_revision=_PS2_SHA,
                                     cache_root=root))

    def test_read_cl_swarm_status_reports_policy_verdict_with_formal_receipt(
        self,) -> None:
        human = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
        auto = ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "review-swarm"
            cl_dir = root / f"43990003_{sanitize_target_id(_PS1_SHA)}"
            cl_dir.mkdir(parents=True)
            (cl_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps(
                    _make_canonical_receipt(
                        _PS1_SHA,
                        verified_mode="inconclusive_boundary",
                        would_block_under_enforce=True,
                        boundary_reason=f"Z3 timeout {_UNICODE_TAG}",
                    )),
                encoding="utf-8",
            )
            local_verdict = cl_dir / REVIEW_VERDICT_LOCAL_FILENAME
            local_verdict.write_text('{"comments": {}}', encoding="utf-8")

            def read(policy: ActorPolicy,
                     allow_alternate: bool = False) -> dict:
                status = read_cl_swarm_status(43990003,
                                              current_revision=_PS1_SHA,
                                              cache_root=root,
                                              actor_policy=policy,
                                              allow_alternate=allow_alternate)
                self.assertIsNotNone(status)
                assert status is not None
                return status

            # Receipt-only status reports the verdict expected by the policy.
            receipt_only = read(human)
            self.assertEqual(receipt_only["state"], "formal_receipt")
            self.assertEqual(receipt_only["verdict_filename"],
                             REVIEW_VERDICT_LOCAL_FILENAME)
            self.assertTrue(receipt_only["has_review_payload"])
            self.assertTrue(receipt_only["formal_gate_degraded"])

            # An autonomous actor expects the Gerrit payload unless the
            # alternate verdict is explicitly allowed.
            strict = read(auto)
            self.assertEqual(strict["verdict_filename"],
                             GERRIT_REVIEW_PAYLOAD_FILENAME)
            self.assertFalse(strict["has_review_payload"])
            alternate = read(auto, allow_alternate=True)
            self.assertEqual(alternate["verdict_filename"],
                             REVIEW_VERDICT_LOCAL_FILENAME)
            self.assertTrue(alternate["has_review_payload"])

            # A completed status keeps both verdict and formal receipt fields.
            write_completed_swarm_status(
                cl_dir,
                {
                    "target_id": "43990003",
                    "current_revision": _PS1_SHA
                },
                {
                    "total_findings": 0,
                    "findings": []
                },
                {
                    "agents": [],
                    "wall_clock_sec": 1.0
                },
            )
            completed = read(human)
            self.assertEqual(completed["state"], "completed")
            self.assertEqual(completed["verdict_filename"],
                             REVIEW_VERDICT_LOCAL_FILENAME)
            self.assertTrue(completed["has_review_payload"])
            self.assertTrue(completed["formal_gate_degraded"])
            self.assertEqual(completed["formal_gate_reason"],
                             f"Z3 timeout {_UNICODE_TAG}")

            # A symlinked verdict never counts, even as the alternate.
            outside_verdict = Path(tmp) / "outside_verdict.json"
            outside_verdict.write_text('{"comments": {}}', encoding="utf-8")
            local_verdict.unlink()
            local_verdict.symlink_to(outside_verdict)
            self.assertFalse(read(human)["has_review_payload"])
            linked_alternate = read(auto, allow_alternate=True)
            self.assertFalse(linked_alternate["has_review_payload"])
            self.assertEqual(linked_alternate["verdict_filename"],
                             GERRIT_REVIEW_PAYLOAD_FILENAME)


class ServiceRevisionThreadingTest(unittest.TestCase):
    """Covers revision-threaded lookups in `queue_service` and `vote_submit_service`."""

    def test_queue_service_and_enrich_change_thread_revisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness_base = Path(tmp) / f"harness_{_UNICODE_TAG}"
            swarm_root = harness_base / "review-swarm"

            # PS1 has completed swarm status; PS2 only has a bare-SHA canonical receipt.
            ps1_dir = swarm_root / f"43888111_{sanitize_target_id(_PS1_SHA)}"
            ps1_dir.mkdir(parents=True)
            write_completed_swarm_status(
                ps1_dir,
                {
                    "target_id": "43888111",
                    "current_revision": _PS1_SHA
                },
                {
                    "total_findings": 1,
                    "findings": [{
                        "file": "ps1.py"
                    }]
                },
                {
                    "agents": [],
                    "wall_clock_sec": 1.0
                },
            )
            ps2_sha_dir = swarm_root / sanitize_target_id(_PS2_SHA)
            ps2_sha_dir.mkdir(parents=True)
            (ps2_sha_dir / FORMAL_PROOF_RECEIPT_FILENAME).write_text(
                json.dumps(
                    _make_canonical_receipt(
                        _PS2_SHA,
                        verified_mode="equivalence_proof",
                        would_block_under_enforce=False,
                        blocking_finding_count=1,
                        boundary_reason=f"Blocking invariant {_UNICODE_TAG}",
                        verifier_self_modified_files=[
                            f"src/lib/formal/gate_{_UNICODE_TAG}.py"
                        ],
                    )),
                encoding="utf-8",
            )

            ps2_change = _make_change(43888111, _PS2_SHA, patchset=2)
            with patch(
                    "commands.harness.review_swarm_status.get_harness_base_dir",
                    return_value=harness_base,
            ):
                enriched = enrich_change_for_ui(
                    ps2_change,
                    viewer_email="dev@google.com",
                    now_dt=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc),
                )
                sw = enriched["swarm_status"]
                self.assertEqual(sw["state"], "formal_receipt")
                self.assertTrue(sw["formal_gate_degraded"])
                self.assertEqual(sw["formal_gate_reason"],
                                 f"Blocking invariant {_UNICODE_TAG}")
                self.assertEqual(
                    sw["formal_proof_receipt"]["verifier_surface_paths"],
                    [f"src/lib/formal/gate_{_UNICODE_TAG}.py"],
                )

                queue_svc, _ = _make_shared_services()
                # Explicit revisions map wins over cached known revision; blanks ignored.
                queue_svc._record_known_revisions(
                    [_make_change(43888111, _PS1_SHA, patchset=1)])
                explicit = queue_svc.get_swarm_statuses(
                    ["43888111", "  "], revisions={"43888111": _PS2_SHA})
                self.assertEqual(list(explicit.keys()), ["43888111"])
                self.assertEqual(explicit["43888111"]["state"],
                                 "formal_receipt")
                self.assertTrue(explicit["43888111"]["formal_gate_degraded"])

                # Updating known revision to PS2 threads into both `get_swarm_statuses`
                # and `run_harness_action`.
                queue_svc._record_known_revisions([ps2_change])
                cached = queue_svc.get_swarm_statuses(["43888111"])
                self.assertEqual(cached["43888111"]["state"], "formal_receipt")
                self.assertTrue(cached["43888111"]["formal_gate_degraded"])

                with patch(
                        "commands.gerrit.services.queue_service.SubprocessRunner"
                ) as mock_runner_cls:
                    mock_runner_cls.return_value.run.return_value = MagicMock(
                        returncode=0, stdout='{"ok": true}', stderr="")
                    action_res = queue_svc.run_harness_action(
                        43888111, "review-swarm")
                self.assertEqual(action_res["status"], "ok")
                self.assertEqual(action_res["swarm_status"]["state"],
                                 "formal_receipt")
                self.assertTrue(
                    action_res["swarm_status"]["formal_gate_degraded"])

    def test_post_swarm_review_blocks_stale_ps1_payload_on_ps2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness_base = Path(tmp) / f"harness_{_UNICODE_TAG}"
            swarm_root = harness_base / "review-swarm"
            ps1_dir = swarm_root / f"43888222_{sanitize_target_id(_PS1_SHA)}"
            ps1_dir.mkdir(parents=True)
            (ps1_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                json.dumps(
                    {"comments": {
                        "ps1.py": [{
                            "line": 1,
                            "message": "old"
                        }]
                    }}),
                encoding="utf-8",
            )

            queue_svc, vote_svc = _make_shared_services()
            queue_svc._record_known_revisions(
                [_make_change(43888222, _PS2_SHA, patchset=2)])

            with patch(
                    "commands.harness.review_swarm_status.get_harness_base_dir",
                    return_value=harness_base,
            ), patch("shutil.which", return_value="/usr/bin/gob-curl"):
                # Must refuse to post stale PS1 payload while known revision is PS2.
                with patch.object(vote_svc,
                                  "_post_single_vote",
                                  return_value={"ok": True}) as mock_blocked:
                    with self.assertRaises(ValueError):
                        vote_svc.post_swarm_review(43888222)
                mock_blocked.assert_not_called()

                # Adding a symlinked payload inside PS2 dir is also rejected.
                ps2_dir = swarm_root / f"43888222_{sanitize_target_id(_PS2_SHA)}"
                ps2_dir.mkdir()
                outside_payload = Path(tmp) / "evil.json"
                outside_payload.write_text('{"comments": {}}', encoding="utf-8")
                (ps2_dir /
                 GERRIT_REVIEW_PAYLOAD_FILENAME).symlink_to(outside_payload)
                with patch.object(vote_svc,
                                  "_post_single_vote",
                                  return_value={"ok": True}) as mock_symlink:
                    with self.assertRaises(ValueError):
                        vote_svc.post_swarm_review(43888222)
                mock_symlink.assert_not_called()
                (ps2_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).unlink()

                # Legacy unversioned `{cl}` dir requires status recording PS2.
                legacy_dir = swarm_root / "43888222"
                legacy_dir.mkdir()
                (legacy_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                    json.dumps({
                        "message": f"legacy {_UNICODE_TAG}",
                        "comments": {}
                    }),
                    encoding="utf-8",
                )
                write_completed_swarm_status(
                    legacy_dir,
                    {"target_id": "43888222", "current_revision": _PS2_SHA},
                    {"total_findings": 0, "findings": []},
                    {"agents": [], "wall_clock_sec": 0.5},
                )
                with patch.object(vote_svc,
                                  "_post_single_vote",
                                  return_value={"ok": True}) as mock_post:
                    res = vote_svc.post_swarm_review(43888222)
                self.assertEqual(res["status"], "ok")
                posted_payload = json.loads(mock_post.call_args.args[2])
                self.assertEqual(posted_payload["notify"],
                                 OWNER_NOTIFY_HANDLING)
                self.assertIn(_UNICODE_TAG, posted_payload["message"])

                # Exact PS2 payload wins over legacy once written.
                (ps2_dir / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                    json.dumps({
                        "message": "ps2 exact",
                        "comments": {}
                    }),
                    encoding="utf-8",
                )
                with patch.object(vote_svc,
                                  "_post_single_vote",
                                  return_value={"ok": True}) as mock_post_ps2:
                    res_ps2 = vote_svc.post_swarm_review(43888222)
                self.assertEqual(res_ps2["status"], "ok")
                posted_ps2 = json.loads(mock_post_ps2.call_args.args[2])
                self.assertEqual(posted_ps2["message"], "ps2 exact")

    def test_post_swarm_review_ignores_path_b_unversioned_payload_mirror(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness_base = Path(tmp) / "harness"
            swarm_root = harness_base / "review-swarm"
            unversioned = swarm_root / "43888333"
            unversioned.mkdir(parents=True)
            (unversioned / GERRIT_REVIEW_PAYLOAD_FILENAME).write_text(
                json.dumps({"comments": {"ps1.py": [{"line": 1, "message": "stale"}]}}),
                encoding="utf-8",
            )
            queue_svc, vote_svc = _make_shared_services()
            queue_svc._record_known_revisions(
                [_make_change(43888333, _PS2_SHA, patchset=2)]
            )
            with patch(
                "commands.harness.review_swarm_status.get_harness_base_dir",
                return_value=harness_base,
            ), patch("shutil.which", return_value="/usr/bin/gob-curl"):
                with patch.object(
                    vote_svc, "_post_single_vote", return_value={"ok": True}
                ) as mock_post:
                    with self.assertRaises(ValueError):
                        vote_svc.post_swarm_review(43888333)
                mock_post.assert_not_called()
                # Also reject when unversioned status explicitly records PS1.
                write_completed_swarm_status(
                    unversioned,
                    {"target_id": "43888333", "current_revision": _PS1_SHA},
                    {"total_findings": 1, "findings": []},
                    {"agents": [], "wall_clock_sec": 0.5},
                )
                with patch.object(
                    vote_svc, "_post_single_vote", return_value={"ok": True}
                ) as mock_post_ps1:
                    with self.assertRaises(ValueError):
                        vote_svc.post_swarm_review(43888333)
                mock_post_ps1.assert_not_called()


if __name__ == "__main__":
    unittest.main()
