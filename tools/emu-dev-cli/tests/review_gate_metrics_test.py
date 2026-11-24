#!/usr/bin/env python3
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
"""1:1 unit tests for `commands.harness.review_gate_metrics`."""

from __future__ import annotations

from typing import Any
import unittest

from commands.harness import review_gate_metrics as rgm
from lib.formal.anchors import PROOF_MODE_PRECEDENCE
from lib.formal.stage0_tree_checks_candidates import STAGE2_COUNT_KEY_BY_ACTION


class VerifiedModeAndStageFunnelTest(unittest.TestCase):
    """Tests `verified_mode` validation and `stage_funnel` counter builders."""

    def test_module_metadata_and_single_sourced_keys(self) -> None:
        self.assertTrue(rgm.__PURE_ZERO_IO__)
        self.assertEqual(rgm.__all__, sorted(rgm.__all__))
        for name in rgm.__all__:
            self.assertTrue(hasattr(rgm, name), f"Missing export: {name}")
        self.assertEqual(
            rgm.VALID_VERIFIED_MODES,
            frozenset(PROOF_MODE_PRECEDENCE),
        )
        for key in STAGE2_COUNT_KEY_BY_ACTION.values():
            self.assertIn(key, rgm.STAGE_FUNNEL_KEYS)

    def test_validate_verified_mode_accepts_all_six_and_default(self) -> None:
        self.assertEqual(
            rgm.validate_verified_mode(None),
            "advisory_unverified",
        )
        for mode in (
                "state_transition_proof",
                "equivalence_proof",
                "not_state_mutating",
                "inconclusive_boundary",
                "stateless_fast_skip",
                "advisory_unverified",
        ):
            self.assertEqual(rgm.validate_verified_mode(mode), mode)

    def test_validate_verified_mode_rejects_invalid_values(self) -> None:
        for bad in ("", "unknown", "none", 123, True):
            with self.assertRaises(ValueError):
                rgm.validate_verified_mode(bad)
            with self.assertRaises(ValueError):
                rgm.validate_verified_mode(None, default=bad)  # type: ignore[arg-type]
        self.assertEqual(
            rgm.validate_verified_mode(None, default="equivalence_proof"),
            "equivalence_proof",
        )

    def test_normalize_stage_funnel_empty_and_populated(self) -> None:
        empty = rgm.normalize_stage_funnel(None)
        self.assertEqual(set(empty), set(rgm.STAGE_FUNNEL_KEYS))
        self.assertTrue(all(val == 0 for val in empty.values()))

        filled = rgm.normalize_stage_funnel({
            "stage0_blocking": 2,
            "stage1_raw_blocking": 5,
            "stage1_normalized_blocking": 3,
            "stage2_kept_blocking": 1,
            "stage2_downgraded_warning": 1,
            "stage2_downgraded_pre_existing": 1,
            "stage2_dropped": 0,
            "final_diff_bounded_blocking": 3,
        })
        self.assertEqual(filled["stage0_blocking"], 2)
        self.assertEqual(filled["stage2_downgraded_pre_existing"], 1)

    def test_normalize_stage_funnel_rejects_bad_values(self) -> None:
        for bad_val in (-1, True, "2"):
            with self.assertRaises(ValueError):
                rgm.normalize_stage_funnel({"stage0_blocking": bad_val})
        bad_raw: Any = "not-a-mapping"
        with self.assertRaises(TypeError):
            rgm.normalize_stage_funnel(bad_raw)

    def test_count_blocking_findings_and_build_stage_funnel(self) -> None:
        s0: list[Any] = [{
            "specialist":
                "stage0-deterministic",
            "findings": [
                {
                    "severity": "blocking"
                },
                {
                    "severity": "warning"
                },
                "skip-non-mapping",
            ],
        }]
        s1_raw = [
            {
                "specialist": "constants-auditor",
                "findings": [{
                    "severity": "BLOCKING"
                }],
            },
            {
                "specialist":
                    "concurrency-and-safety-auditor",
                "findings": [
                    {
                        "severity": "blocking"
                    },
                    {
                        "severity": "blocking"
                    },
                ],
            },
        ]
        s1_norm = [
            s0[0],
            {
                "specialist": "constants-auditor",
                "findings": [{
                    "severity": "warning"
                }],
            },
            s1_raw[1],
        ]
        bad_list: list[Any] = ["not-a-dict"]
        self.assertEqual(rgm.count_blocking_findings(bad_list), 0)
        self.assertEqual(rgm.count_blocking_findings(s0, only_stage0=True), 1)
        self.assertEqual(
            rgm.count_blocking_findings(s1_norm, include_stage0=False), 2)

        funnel = rgm.build_stage_funnel(
            stage0_outputs=s0,
            stage1_raw_outputs=s1_raw,
            stage1_normalized_outputs=s1_norm,
            stage2_counts={
                "stage2_kept_blocking": 1,
                "stage2_downgraded_warning": 0,
                "stage2_downgraded_pre_existing": 1,
                "stage2_dropped": 0,
            },
            final_diff_bounded_blocking=2,
        )
        self.assertEqual(
            funnel,
            {
                "stage0_blocking": 1,
                "stage1_raw_blocking": 3,
                "stage1_normalized_blocking": 2,
                "stage2_kept_blocking": 1,
                "stage2_downgraded_warning": 0,
                "stage2_downgraded_pre_existing": 1,
                "stage2_dropped": 0,
                "final_diff_bounded_blocking": 2,
            },
        )

    def test_default_stage_funnel_leaves_final_diff_bounded_zero_by_default(
        self,) -> None:
        raw = [{
            "specialist": "concurrency-and-safety-auditor",
            "findings": [{
                "severity": "blocking"
            }],
        }]
        prelim = rgm.default_stage_funnel(raw)
        self.assertEqual(prelim["stage1_raw_blocking"], 1)
        self.assertEqual(prelim["final_diff_bounded_blocking"], 0)
        explicit = rgm.default_stage_funnel(raw, final_blocking=2)
        self.assertEqual(explicit["final_diff_bounded_blocking"], 2)
        for bad_fin in (-1, -5, False, True, "2"):
            with self.assertRaises(ValueError):
                rgm.default_stage_funnel(raw, final_blocking=bad_fin)  # type: ignore[arg-type]

    def test_build_stage_funnel_rejects_non_mapping_stage2_counts(self) -> None:
        for bad_s2 in ([], "", 0, False, [1], "bad", 42):
            with self.assertRaises(TypeError):
                rgm.build_stage_funnel(stage2_counts=bad_s2)  # type: ignore[arg-type]
        self.assertEqual(
            rgm.build_stage_funnel(stage2_counts={})["stage2_dropped"], 0
        )

    def test_require_optional_bool_validation(self) -> None:
        self.assertIsNone(rgm.require_optional_bool(None, "flag"))
        self.assertTrue(rgm.require_optional_bool(True, "flag"))
        self.assertFalse(rgm.require_optional_bool(False, "flag"))
        with self.assertRaises(TypeError):
            rgm.require_optional_bool(1, "flag")


class FinalizeMetricsRecordTest(unittest.TestCase):
    """Tests `finalize_metrics_record` interaction with explicit overrides."""

    def test_synthesizes_funnel_when_omitted_and_marks_stage0_blocking(
        self,) -> None:
        raw = [{
            "specialist": "stage0-deterministic",
            "findings": [{
                "severity": "blocking"
            }],
        }]
        synthesized = rgm.finalize_metrics_record({}, raw,
                                                  {"blocking_count": 1}, {})
        self.assertEqual(synthesized["stage_funnel"]["stage0_blocking"], 1)
        self.assertTrue(synthesized["would_block_under_enforce"])
        self.assertEqual(synthesized["verified_mode"], "advisory_unverified")

    def test_oob_blocking_finding_without_override_resolves_false(self) -> None:
        raw = [{
            "specialist":
                "concurrency-and-safety-auditor",
            "findings": [{
                "file": "x.cc",
                "line": 999,
                "severity": "blocking",
                "message": "stale",
            }],
        }]
        metrics = {
            "stage_funnel": rgm.default_stage_funnel(raw),
            "would_block_under_enforce": False,
        }
        finalized = rgm.finalize_metrics_record({}, raw, {"blocking_count": 0},
                                                metrics)
        self.assertEqual(finalized["stage_funnel"]["stage1_raw_blocking"], 1)
        self.assertEqual(
            finalized["stage_funnel"]["final_diff_bounded_blocking"], 0)
        self.assertFalse(finalized["would_block_under_enforce"])

    def test_explicit_would_block_survives_dropped_oob_stage1_blocking(
        self,) -> None:
        raw = [{
            "specialist":
                "concurrency-and-safety-auditor",
            "findings": [{
                "file": "x.cc",
                "line": 999,
                "severity": "blocking",
                "message": "stale",
            }],
        }]
        metrics = {
            "stage_funnel": rgm.default_stage_funnel(raw),
            "would_block_under_enforce": True,
        }
        finalized = rgm.finalize_metrics_record({}, raw, {"blocking_count": 0},
                                                metrics)
        self.assertEqual(
            finalized["stage_funnel"]["final_diff_bounded_blocking"], 0)
        self.assertTrue(finalized["would_block_under_enforce"])

    def test_would_block_override_keyword_and_manifest_mode(self) -> None:
        metrics = {
            "stage_funnel": rgm.normalize_stage_funnel(None),
            "would_block_under_enforce": True,
        }
        overridden_false = rgm.finalize_metrics_record(
            {"verified_mode": "inconclusive_boundary"},
            [],
            {"blocking_count": 0},
            metrics,
            would_block_override=False,
        )
        self.assertEqual(overridden_false["verified_mode"],
                         "inconclusive_boundary")
        self.assertFalse(overridden_false["would_block_under_enforce"])

        overridden_true = rgm.finalize_metrics_record(
            {},
            [],
            {"blocking_count": 0},
            {"stage_funnel": rgm.normalize_stage_funnel(None)},
            would_block_override=True,
        )
        self.assertTrue(overridden_true["would_block_under_enforce"])

        # Active diff-bounded blocking stays True even if override=False.
        active_blocking = rgm.finalize_metrics_record(
            {},
            [],
            {"blocking_count": 1},
            {},
            would_block_override=False,
        )
        self.assertTrue(active_blocking["would_block_under_enforce"])

    def test_build_wave_metrics_record_normalizes_blocking_case(self) -> None:
        raw = [{
            "specialist": "constants-auditor",
            "duration_sec": 1.2345,
            "checked_count": 2,
            "findings": [
                {"severity": "BLOCKING"},
                {"severity": " blocking "},
                {"severity": "warning"},
            ],
        }]
        rec = rgm.build_wave_metrics_record(
            {"target_type": "git_commit", "target_id": "abc"},
            raw,
            0.5,
            recorded_at="2026-11-22T00:00:00+00:00",
            change_key="Iabc",
        )
        self.assertEqual(rec["agents"][0]["blocking_count"], 2)
        self.assertEqual(rec["stage_funnel"]["stage1_raw_blocking"], 2)
        self.assertEqual(rec["parallel_speedup"], 2.47)

    def test_build_wave_metrics_record_funnel_mode_and_fail_closed_block(
        self,
    ) -> None:
        s0_raw = [{
            "specialist": "stage0-deterministic",
            "findings": [{"severity": "blocking"}],
        }]
        # Active stage0_blocking stays True even when kwarg or manifest passes False.
        rec_s0_kw = rgm.build_wave_metrics_record(
            {"target_type": "git_commit", "target_id": "a"},
            s0_raw,
            1.0,
            recorded_at="2026-11-22T00:00:00+00:00",
            change_key="Ia",
            would_block_under_enforce=False,
        )
        self.assertTrue(rec_s0_kw["would_block_under_enforce"])
        rec_s0_manifest = rgm.build_wave_metrics_record(
            {"would_block_under_enforce": False},
            s0_raw,
            1.0,
            recorded_at="2026-11-22T00:00:00+00:00",
            change_key="Ia",
        )
        self.assertTrue(rec_s0_manifest["would_block_under_enforce"])
        # Active final_diff_bounded_blocking in stage_funnel stays True despite False.
        rec_funnel = rgm.build_wave_metrics_record(
            {"would_block_under_enforce": False, "verified_mode": "equivalence_proof"},
            [],
            1.0,
            recorded_at="2026-11-22T00:00:00+00:00",
            change_key="Ib",
            stage_funnel={"final_diff_bounded_blocking": 2},
            would_block_under_enforce=False,
        )
        self.assertTrue(rec_funnel["would_block_under_enforce"])
        self.assertEqual(rec_funnel["verified_mode"], "equivalence_proof")
        self.assertEqual(rec_funnel["stage_funnel"]["final_diff_bounded_blocking"], 2)
        # Non-blocking wave obeys manifest/kwarg verified_mode and explicit bool flags.
        rec_clear_override = rgm.build_wave_metrics_record(
            {"would_block_under_enforce": True, "verified_mode": "not_state_mutating"},
            [],
            1.0,
            recorded_at="2026-11-22T00:00:00+00:00",
            change_key="Ic",
            verified_mode="state_transition_proof",
            would_block_under_enforce=False,
        )
        self.assertFalse(rec_clear_override["would_block_under_enforce"])
        self.assertEqual(rec_clear_override["verified_mode"], "state_transition_proof")
        rec_manifest_true = rgm.build_wave_metrics_record(
            {"would_block_under_enforce": True},
            [],
            1.0,
            recorded_at="2026-11-22T00:00:00+00:00",
            change_key="Id",
        )
        self.assertTrue(rec_manifest_true["would_block_under_enforce"])
        with self.assertRaises(ValueError):
            rgm.build_wave_metrics_record(
                {}, [], 1.0, recorded_at="t", change_key="Ie", verified_mode="bad"
            )
        bad_flag: Any = "true"
        with self.assertRaises(TypeError):
            rgm.build_wave_metrics_record(
                {"would_block_under_enforce": bad_flag},
                [],
                1.0,
                recorded_at="t",
                change_key="If",
                would_block_under_enforce=False,
            )


if __name__ == "__main__":
    unittest.main()
