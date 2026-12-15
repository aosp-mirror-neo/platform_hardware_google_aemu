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
"""Tests for `ai_analysis_schema` and `InlineQaService` AI analysis state."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from commands.gerrit import ai_analysis
from commands.gerrit import ai_analysis_schema
from commands.gerrit.ai_analysis import (
    _extract_analysis_json_from_text,
    build_ai_analysis_prompt,
    parse_ai_analysis_from_conversation,
)
from commands.gerrit.ai_analysis_schema import (
    ALTERNATIVE_VERDICTS,
    EXPECTED_ANALYSIS_KEYS,
    MAX_ALTERNATIVES,
    SCOPE_ASSESSMENTS,
    _coerce_optional_text,
    _normalize_alternatives,
    build_ai_analysis_response_payload,
    is_ready_ai_analysis_entry,
    normalize_ai_analysis_payload,
    normalize_persisted_ai_analysis_entry,
)
from commands.gerrit.services import (
    DiffService,
    GerritWorkspaceContext,
    InlineQaService,
    ReviewQueueService,
)

_UNICODE_SAMPLE = "café_测试_🚀_تجربة"

_EXPECTED_NORMALIZED_KEYS = frozenset({
    "scope_assessment",
    "scope_label",
    "scope_icon",
    "scope_tone",
    "bottom_line",
    "in_your_own_words",
    "underlying_problem",
    "chosen_solution",
    "blast_radius",
    "state_machine_delta",
    "key_tradeoffs",
    "alternatives",
})

_EXPECTED_ALT_KEYS = frozenset({
    "id",
    "verdict",
    "verdict_label",
    "verdict_icon",
    "verdict_tone",
    "title",
    "how_it_works",
    "tradeoff",
    "ask_prompt",
    "review_comment_draft",
})

_RESPONSE_KEYS_NONE = frozenset({
    "status",
    "cl",
    "patch_set",
    "analysis_status",
    "conversation_id",
    "analyzed_by",
    "shared",
    "analysis",
    "error",
})

_RESPONSE_KEYS_ENTRY = _RESPONSE_KEYS_NONE | {"updated_at"}


def _make_inline_qa_service(
    root: Path,
    *,
    enable_shared: bool = True,
    viewer: str = "reviewer@google.com",
) -> tuple[InlineQaService, Path, Path | None]:
    """Builds an isolated `InlineQaService` backed by temp cache directories."""
    ctx = GerritWorkspaceContext(
        default_viewer=viewer,
        default_query="status:open",
        auth_email=viewer,
    )
    local_dir = root / "local_ai"
    local_dir.mkdir(parents=True, exist_ok=True)
    ctx._ai_analysis_cache_dir = local_dir
    ctx._qa_cache_dir = None

    shared_dir: Path | None = None
    if enable_shared:
        shared_dir = root / "shared"
        (shared_dir / "ai_analysis").mkdir(parents=True, exist_ok=True)
    ctx._shared_gerrit_dir = shared_dir

    diff_svc = DiffService(context=ctx)
    queue_svc = ReviewQueueService(context=ctx, diff_service=diff_svc)
    qa_svc = InlineQaService(
        context=ctx,
        diff_service=diff_svc,
        queue_service=queue_svc,
    )
    return qa_svc, local_dir, shared_dir


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class AiAnalysisSchemaConstantsAndCoercionTest(unittest.TestCase):
    """Covers exported constants, re-exports, and `_coerce_optional_text`."""

    def test_module_exports_and_ai_analysis_reexports(self) -> None:
        self.assertEqual(
            set(ai_analysis_schema.__all__),
            {
                "ALTERNATIVE_VERDICTS",
                "EXPECTED_ANALYSIS_KEYS",
                "MAX_ALTERNATIVES",
                "SCOPE_ASSESSMENTS",
                "build_ai_analysis_response_payload",
                "is_ready_ai_analysis_entry",
                "normalize_ai_analysis_payload",
                "normalize_persisted_ai_analysis_entry",
            },
        )
        self.assertEqual(MAX_ALTERNATIVES, 3)
        self.assertEqual(
            EXPECTED_ANALYSIS_KEYS,
            frozenset({
                "underlying_problem",
                "chosen_solution",
                "alternatives",
                "bottom_line",
                "in_your_own_words",
                "blast_radius",
                "state_machine_delta",
            }),
        )

        # Verify `ai_analysis` re-exports exact `ai_analysis_schema` objects.
        for name in (
                "ALTERNATIVE_VERDICTS",
                "MAX_ALTERNATIVES",
                "SCOPE_ASSESSMENTS",
                "build_ai_analysis_response_payload",
                "is_ready_ai_analysis_entry",
                "normalize_ai_analysis_payload",
                "normalize_persisted_ai_analysis_entry",
        ):
            self.assertIn(name, ai_analysis.__all__)
            self.assertIs(
                getattr(ai_analysis, name),
                getattr(ai_analysis_schema, name),
            )
        self.assertIs(ai_analysis.EXPECTED_ANALYSIS_KEYS,
                      EXPECTED_ANALYSIS_KEYS)

    def test_scope_and_verdict_metadata_tables_are_complete(self) -> None:
        self.assertEqual(
            set(SCOPE_ASSESSMENTS.keys()),
            {
                "root_cause",
                "symptom_patch",
                "incremental_step",
                "feature_or_refactor",
            },
        )
        for key, meta in SCOPE_ASSESSMENTS.items():
            self.assertEqual(set(meta.keys()), {"label", "icon", "tone"}, key)
            for field, val in meta.items():
                self.assertIsInstance(val, str, f"{key}.{field}")
                self.assertTrue(val.strip(), f"{key}.{field}")

        self.assertEqual(
            set(ALTERNATIVE_VERDICTS.keys()),
            {"worth_asking", "viable_tradeoff", "worse_fit"},
        )
        for key, meta in ALTERNATIVE_VERDICTS.items():
            self.assertEqual(set(meta.keys()), {"label", "icon", "tone"}, key)
            for field, val in meta.items():
                self.assertIsInstance(val, str, f"{key}.{field}")
                self.assertTrue(val.strip(), f"{key}.{field}")

    def test_coerce_optional_text_handles_strings_unicode_and_malformed(
        self,) -> None:
        self.assertEqual(_coerce_optional_text("plain"), "plain")
        self.assertEqual(_coerce_optional_text("  padded\t\n "), "padded")
        self.assertEqual(_coerce_optional_text(""), "")
        self.assertEqual(_coerce_optional_text("   \t\r\n  "), "")
        self.assertEqual(
            _coerce_optional_text(f"  {_UNICODE_SAMPLE}  "),
            _UNICODE_SAMPLE,
        )
        for bad in (
                None,
                0,
                42,
                3.14,
                True,
                False,
                b"bytes",
            ["list"],
            {
                "k": "v"
            },
            ("tuple",),
            {"set"},
        ):
            self.assertEqual(_coerce_optional_text(bad), "", repr(bad))


class NormalizeAiAnalysisPayloadTest(unittest.TestCase):
    """Covers `normalize_ai_analysis_payload` and `_normalize_alternatives`."""

    def test_normalize_full_payload_preserves_fields_and_unicode(self) -> None:
        raw = {
            "scope_assessment":
                "  ROOT_CAUSE  ",
            "bottom_line":
                f"  Fixes race {_UNICODE_SAMPLE}  ",
            "summary":
                "Should not override bottom_line",
            "in_your_own_words":
                f"  Reads state under lock {_UNICODE_SAMPLE}. ",
            "underlying_problem":
                f"  Stale cache shadowed shared {_UNICODE_SAMPLE}. ",
            "chosen_solution":
                f"  Normalize schema directly {_UNICODE_SAMPLE}. ",
            "blast_radius":
                f"  Touches inline_qa_service {_UNICODE_SAMPLE}. ",
            "state_machine_delta":
                f"  ready -> not_analyzed on corrupt {_UNICODE_SAMPLE}. ",
            "key_tradeoffs": [
                f"  Tradeoff one {_UNICODE_SAMPLE} ",
                "Tradeoff two",
            ],
            "alternatives": [{
                "verdict": "worth_asking",
                "title": f"Schema gate {_UNICODE_SAMPLE}",
                "how_it_works": f"Validate before disk read {_UNICODE_SAMPLE}.",
                "tradeoff": f"Extra check {_UNICODE_SAMPLE}.",
                "ask_prompt": f"Check prompt {_UNICODE_SAMPLE}?",
                "review_comment_draft": f"Consider draft {_UNICODE_SAMPLE}?",
            }],
        }
        res = normalize_ai_analysis_payload(raw)
        self.assertEqual(set(res.keys()), _EXPECTED_NORMALIZED_KEYS)
        self.assertEqual(res["scope_assessment"], "root_cause")
        self.assertEqual(res["scope_label"], "Fixes Root Cause")
        self.assertEqual(res["scope_icon"],
                         SCOPE_ASSESSMENTS["root_cause"]["icon"])
        self.assertEqual(res["scope_tone"], "good")
        self.assertEqual(res["bottom_line"], f"Fixes race {_UNICODE_SAMPLE}")
        self.assertEqual(
            res["in_your_own_words"],
            f"Reads state under lock {_UNICODE_SAMPLE}.",
        )
        self.assertEqual(
            res["underlying_problem"],
            f"Stale cache shadowed shared {_UNICODE_SAMPLE}.",
        )
        self.assertEqual(
            res["chosen_solution"],
            f"Normalize schema directly {_UNICODE_SAMPLE}.",
        )
        self.assertEqual(
            res["blast_radius"],
            f"Touches inline_qa_service {_UNICODE_SAMPLE}.",
        )
        self.assertEqual(
            res["state_machine_delta"],
            f"ready -> not_analyzed on corrupt {_UNICODE_SAMPLE}.",
        )
        self.assertEqual(
            res["key_tradeoffs"],
            [f"Tradeoff one {_UNICODE_SAMPLE}", "Tradeoff two"],
        )
        self.assertEqual(len(res["alternatives"]), 1)
        alt = res["alternatives"][0]
        self.assertEqual(set(alt.keys()), _EXPECTED_ALT_KEYS)
        self.assertEqual(alt["id"], "alt-1")
        self.assertEqual(alt["verdict"], "worth_asking")
        self.assertEqual(alt["verdict_label"], "Worth Asking Author")
        self.assertEqual(alt["verdict_icon"],
                         ALTERNATIVE_VERDICTS["worth_asking"]["icon"])
        self.assertEqual(alt["verdict_tone"], "warn")
        self.assertEqual(alt["title"], f"Schema gate {_UNICODE_SAMPLE}")
        self.assertEqual(
            alt["how_it_works"],
            f"Validate before disk read {_UNICODE_SAMPLE}.",
        )
        self.assertEqual(alt["tradeoff"], f"Extra check {_UNICODE_SAMPLE}.")
        self.assertEqual(alt["ask_prompt"], f"Check prompt {_UNICODE_SAMPLE}?")
        self.assertEqual(
            alt["review_comment_draft"],
            f"Consider draft {_UNICODE_SAMPLE}?",
        )

    def test_scope_assessment_variants_and_fallback(self) -> None:
        for key, meta in SCOPE_ASSESSMENTS.items():
            for candidate in (key, f"  {key.upper()}  "):
                out = normalize_ai_analysis_payload(
                    {"scope_assessment": candidate})
                self.assertEqual(out["scope_assessment"], key)
                self.assertEqual(out["scope_label"], meta["label"])
                self.assertEqual(out["scope_icon"], meta["icon"])
                self.assertEqual(out["scope_tone"], meta["tone"])

        default_meta = SCOPE_ASSESSMENTS["feature_or_refactor"]
        for bad_scope in (
                "unknown_scope",
                "",
                "   ",
                None,
                42,
                True,
            ["root_cause"],
            {
                "scope": "root_cause"
            },
        ):
            out = normalize_ai_analysis_payload({"scope_assessment": bad_scope})
            self.assertEqual(out["scope_assessment"], "feature_or_refactor")
            self.assertEqual(out["scope_label"], default_meta["label"])
            self.assertEqual(out["scope_icon"], default_meta["icon"])
            self.assertEqual(out["scope_tone"], default_meta["tone"])

    def test_bottom_line_legacy_summary_alias_precedence(self) -> None:
        self.assertEqual(
            normalize_ai_analysis_payload({
                "bottom_line": "  Primary verdict  ",
                "summary": "Legacy summary",
            })["bottom_line"],
            "Primary verdict",
        )
        for empty_or_bad in ("", "   ", None, 123, ["a"], {"a": 1}):
            res = normalize_ai_analysis_payload({
                "bottom_line": empty_or_bad,
                "summary": f"  Legacy fallback {_UNICODE_SAMPLE}  ",
            })
            self.assertEqual(
                res["bottom_line"],
                f"Legacy fallback {_UNICODE_SAMPLE}",
            )
        self.assertEqual(
            normalize_ai_analysis_payload({
                "bottom_line": 123,
                "summary": ["bad"],
            })["bottom_line"],
            "",
        )

    def test_key_tradeoffs_coercion_filtering_and_cap(self) -> None:
        # Non-strings and blanks are dropped before capping at 4 entries.
        res_list = normalize_ai_analysis_payload({
            "key_tradeoffs": [
                123,
                None,
                True,
                {
                    "nested": "dict"
                },
                ["nested"],
                "   ",
                "  First  ",
                f"Second {_UNICODE_SAMPLE}",
                "Third",
                "Fourth",
                "Fifth should be dropped",
            ],
        })
        self.assertEqual(
            res_list["key_tradeoffs"],
            ["First", f"Second {_UNICODE_SAMPLE}", "Third", "Fourth"],
        )

        # Single non-empty string wraps into a 1-element list.
        self.assertEqual(
            normalize_ai_analysis_payload({
                "key_tradeoffs": f"  Solo tradeoff {_UNICODE_SAMPLE}  ",
            })["key_tradeoffs"],
            [f"Solo tradeoff {_UNICODE_SAMPLE}"],
        )
        self.assertEqual(
            normalize_ai_analysis_payload({
                "key_tradeoffs": "   \t\n  ",
            })["key_tradeoffs"],
            [],
        )
        for bad in (None, 42, True, {"a": "b"}, ("t1", "t2")):
            self.assertEqual(
                normalize_ai_analysis_payload({"key_tradeoffs": bad
                                              })["key_tradeoffs"],
                [],
                repr(bad),
            )

    def test_malformed_field_types_and_non_dict_payloads(self) -> None:
        malformed = normalize_ai_analysis_payload({
            "scope_assessment": 99,
            "bottom_line": ["not", "str"],
            "summary": {
                "bad": 1
            },
            "in_your_own_words": {
                "bad": "dict"
            },
            "underlying_problem": True,
            "chosen_solution": b"raw-bytes",
            "blast_radius": 123.45,
            "state_machine_delta": ["delta"],
            "key_tradeoffs": {
                "bad": "map"
            },
            "alternatives": "not-a-list",
        })
        self.assertEqual(set(malformed.keys()), _EXPECTED_NORMALIZED_KEYS)
        self.assertEqual(malformed["scope_assessment"], "feature_or_refactor")
        for field in (
                "bottom_line",
                "in_your_own_words",
                "underlying_problem",
                "chosen_solution",
                "blast_radius",
                "state_machine_delta",
        ):
            self.assertEqual(malformed[field], "", field)
        self.assertEqual(malformed["key_tradeoffs"], [])
        self.assertEqual(malformed["alternatives"], [])

        for bad_top in (None, "bad", ["list"], 42, True, {}):
            out = normalize_ai_analysis_payload(
                bad_top)  # type: ignore[arg-type]
            self.assertEqual(set(out.keys()), _EXPECTED_NORMALIZED_KEYS)
            self.assertEqual(out["scope_assessment"], "feature_or_refactor")
            self.assertEqual(out["bottom_line"], "")
            self.assertEqual(out["in_your_own_words"], "")
            self.assertEqual(out["blast_radius"], "")
            self.assertEqual(out["state_machine_delta"], "")
            self.assertEqual(out["key_tradeoffs"], [])
            self.assertEqual(out["alternatives"], [])

    def test_normalize_alternatives_non_list_and_empty(self) -> None:
        for bad in (None, "not-a-list", {}, 123, True, ({"title": "a"},)):
            self.assertEqual(_normalize_alternatives(bad), [], repr(bad))
        self.assertEqual(_normalize_alternatives([]), [])

    def test_normalize_alternatives_aliases_defaults_verdicts_and_skip(
        self,) -> None:
        alts = _normalize_alternatives([
            "not-a-dict",
            {
                "verdict": "  WORSE_FIT  ",
                "title": "   ",
                "how_it_works": None,
                "description": f"  Alias desc {_UNICODE_SAMPLE}  ",
                "tradeoff": 42,
                "pros_cons": f"  Alias tradeoff {_UNICODE_SAMPLE}  ",
            },
            {
                "verdict": "unknown-verdict",
                "title": "Keep Title Only",
                "how_it_works": "   ",
                "ask_prompt": 123,
                "review_comment_draft": ["bad"],
            },
        ])
        self.assertEqual(len(alts), 2)

        first = alts[0]
        self.assertEqual(first["id"], "alt-2")
        self.assertEqual(first["verdict"], "worse_fit")
        self.assertEqual(first["verdict_label"], "Rightly Avoided")
        self.assertEqual(first["verdict_icon"],
                         ALTERNATIVE_VERDICTS["worse_fit"]["icon"])
        self.assertEqual(first["verdict_tone"], "muted")
        self.assertEqual(first["title"], "Alternative 2")
        self.assertEqual(
            first["how_it_works"],
            f"Alias desc {_UNICODE_SAMPLE}",
        )
        self.assertEqual(
            first["tradeoff"],
            f"Alias tradeoff {_UNICODE_SAMPLE}",
        )
        self.assertIn(f"Alias desc {_UNICODE_SAMPLE}", first["ask_prompt"])
        self.assertIn(
            f"Alias desc {_UNICODE_SAMPLE}",
            first["review_comment_draft"],
        )

        second = alts[1]
        self.assertEqual(second["id"], "alt-3")
        self.assertEqual(second["verdict"], "viable_tradeoff")
        self.assertEqual(second["verdict_label"], "Viable Tradeoff")
        self.assertEqual(second["verdict_tone"], "focus")
        self.assertEqual(second["title"], "Keep Title Only")
        self.assertEqual(second["how_it_works"], "")
        self.assertIn("`Keep Title Only`", second["ask_prompt"])
        self.assertIn("keep title only", second["review_comment_draft"])

        # Canonical keys win over legacy aliases when both are present.
        precedence = _normalize_alternatives([{
            "verdict": "worth_asking",
            "title": "Canonical",
            "how_it_works": "Primary text",
            "description": "Legacy alias ignored",
            "tradeoff": "Primary tradeoff",
            "pros_cons": "Legacy pros/cons ignored",
        }])
        self.assertEqual(precedence[0]["how_it_works"], "Primary text")
        self.assertEqual(precedence[0]["tradeoff"], "Primary tradeoff")

        # Empty title and `how_it_works` are skipped even if tradeoff is set.
        skipped = _normalize_alternatives([{
            "title": "  ",
            "how_it_works": None,
            "description": 123,
            "tradeoff": "Orphan tradeoff",
        }])
        self.assertEqual(skipped, [])

    def test_normalize_alternatives_enforces_max_cap(self) -> None:
        raw_five = [{
            "title": f"Alt {i}",
            "how_it_works": f"Plan {i}"
        } for i in range(1, 6)]
        bounded = _normalize_alternatives(raw_five)
        self.assertEqual([a["id"] for a in bounded],
                         ["alt-1", "alt-2", "alt-3"])
        self.assertEqual([a["title"] for a in bounded],
                         ["Alt 1", "Alt 2", "Alt 3"])

        # Cap slices the raw list to MAX_ALTERNATIVES before filtering.
        raw_with_bad = [
            "bad-1",
            {
                "title": "",
                "how_it_works": ""
            },
            {
                "title": "Kept 3",
                "how_it_works": "Third slot"
            },
            {
                "title": "Dropped 4",
                "how_it_works": "Outside cap"
            },
        ]
        sliced = _normalize_alternatives(raw_with_bad)
        self.assertEqual(len(sliced), 1)
        self.assertEqual(sliced[0]["id"], "alt-3")
        self.assertEqual(sliced[0]["title"], "Kept 3")

    def test_normalize_is_idempotent_and_non_mutating(self) -> None:
        raw = {
            "scope_assessment":
                "incremental_step",
            "bottom_line":
                "  Bounded step  ",
            "in_your_own_words":
                "  Adds helper module.  ",
            "underlying_problem":
                "Large service file.",
            "chosen_solution":
                "Extract schema validator.",
            "blast_radius":
                "Gerrit inline Q&A only.",
            "state_machine_delta":
                "",
            "key_tradeoffs": ["  A  ", 1, "B"],
            "alternatives": [{
                "verdict": "worth_asking",
                "title": "Inline dict check",
                "how_it_works": "Keep validation inside service.",
                "tradeoff": "Harder to unit test.",
            }],
        }
        snapshot = copy.deepcopy(raw)
        once = normalize_ai_analysis_payload(raw)
        self.assertEqual(raw, snapshot)
        twice = normalize_ai_analysis_payload(once)
        self.assertEqual(once, twice)


class PersistedEntryAndResponsePayloadTest(unittest.TestCase):
    """Covers ready-checks, persisted entry normalization, and responses."""

    def test_is_ready_ai_analysis_entry_edge_cases(self) -> None:
        self.assertTrue(
            is_ready_ai_analysis_entry({
                "analysis_status": "ready",
                "analysis": {
                    "bottom_line": "ok"
                },
            }))
        self.assertTrue(
            is_ready_ai_analysis_entry({
                "analysis_status": "ready",
                "analysis": {},
            }))

        for bad_entry in (
                None,
                "ready",
            ["ready"],
                123,
                True,
            {},
            {
                "analysis_status": "thinking",
                "analysis": {
                    "ok": 1
                }
            },
            {
                "analysis_status": "error",
                "analysis": {
                    "ok": 1
                }
            },
            {
                "analysis_status": "not_analyzed",
                "analysis": {
                    "ok": 1
                }
            },
            {
                "analysis_status": "",
                "analysis": {
                    "ok": 1
                }
            },
            {
                "analysis_status": "READY",
                "analysis": {
                    "ok": 1
                }
            },
            {
                "analysis_status": None,
                "analysis": {
                    "ok": 1
                }
            },
            {
                "analysis_status": "ready"
            },
            {
                "analysis_status": "ready",
                "analysis": None
            },
            {
                "analysis_status": "ready",
                "analysis": "not-a-dict"
            },
            {
                "analysis_status": "ready",
                "analysis": ["bad"]
            },
            {
                "analysis_status": "ready",
                "analysis": 0
            },
            {
                "analysis_status": "ready",
                "analysis": False
            },
        ):
            self.assertFalse(
                is_ready_ai_analysis_entry(bad_entry),  # type: ignore[arg-type]
                repr(bad_entry),
            )

    def test_normalize_persisted_entry_renormalizes_legacy_ready(self) -> None:
        raw = {
            "analysis_status": "ready",
            "conversation_id": "conv-legacy-1",
            "analyzed_by": f"dev_{_UNICODE_SAMPLE}",
            "updated_at": "2026-11-22T10:00:00+00:00",
            "shared": False,
            "analysis": {
                "scope_assessment":
                    "symptom_patch",
                "summary":
                    f"Legacy cached {_UNICODE_SAMPLE}",
                "underlying_problem":
                    "Stale payload.",
                "chosen_solution":
                    "Re-normalize on read.",
                "key_tradeoffs":
                    "Single tradeoff string",
                "alternatives": [{
                    "title": "Rewrite cache",
                    "description": "Use new format",
                    "pros_cons": "Drops old cache entries",
                }],
            },
        }
        snapshot = copy.deepcopy(raw)
        norm = normalize_persisted_ai_analysis_entry(raw)
        self.assertEqual(raw, snapshot)
        self.assertEqual(norm["analysis_status"], "ready")
        self.assertTrue(is_ready_ai_analysis_entry(norm))
        self.assertEqual(norm["conversation_id"], "conv-legacy-1")
        self.assertEqual(norm["analyzed_by"], f"dev_{_UNICODE_SAMPLE}")
        self.assertEqual(
            norm["analysis"]["bottom_line"],
            f"Legacy cached {_UNICODE_SAMPLE}",
        )
        self.assertEqual(norm["analysis"]["in_your_own_words"], "")
        self.assertEqual(norm["analysis"]["blast_radius"], "")
        self.assertEqual(norm["analysis"]["state_machine_delta"], "")
        self.assertEqual(
            norm["analysis"]["scope_label"],
            "Patches Symptom / Workaround",
        )
        self.assertEqual(
            norm["analysis"]["key_tradeoffs"],
            ["Single tradeoff string"],
        )
        self.assertEqual(
            norm["analysis"]["alternatives"][0]["how_it_works"],
            "Use new format",
        )
        self.assertEqual(
            norm["analysis"]["alternatives"][0]["tradeoff"],
            "Drops old cache entries",
        )

    def test_normalize_persisted_entry_downgrades_corrupt_ready(self) -> None:
        for bad_analysis in ("not-a-dict", "", ["list"], 123, 0, False, True):
            raw = {
                "analysis_status": "ready",
                "conversation_id": "conv-bad",
                "analysis": bad_analysis,
            }
            snapshot = copy.deepcopy(raw)
            norm = normalize_persisted_ai_analysis_entry(raw)
            self.assertEqual(raw, snapshot)
            self.assertEqual(norm["analysis_status"], "not_analyzed",
                             repr(bad_analysis))
            self.assertIsNone(norm["analysis"], repr(bad_analysis))
            self.assertFalse(is_ready_ai_analysis_entry(norm))

        none_entry = normalize_persisted_ai_analysis_entry({
            "analysis_status": "ready",
            "analysis": None,
        })
        self.assertEqual(none_entry["analysis_status"], "not_analyzed")
        self.assertIsNone(none_entry["analysis"])
        self.assertFalse(is_ready_ai_analysis_entry(none_entry))

        missing_entry = normalize_persisted_ai_analysis_entry({
            "analysis_status": "ready",
            "conversation_id": "conv-missing",
        })
        self.assertEqual(missing_entry["analysis_status"], "not_analyzed")
        self.assertNotIn("analysis", missing_entry)
        self.assertFalse(is_ready_ai_analysis_entry(missing_entry))

    def test_normalize_persisted_entry_preserves_non_ready_statuses(
        self,) -> None:
        thinking_none = normalize_persisted_ai_analysis_entry({
            "analysis_status": "thinking",
            "conversation_id": "conv-think-1",
            "analysis": None,
        })
        self.assertEqual(thinking_none["analysis_status"], "thinking")
        self.assertIsNone(thinking_none["analysis"])

        thinking_bad = normalize_persisted_ai_analysis_entry({
            "analysis_status": "thinking",
            "analysis": "corrupt-str",
        })
        self.assertEqual(thinking_bad["analysis_status"], "thinking")
        self.assertIsNone(thinking_bad["analysis"])

        error_entry = normalize_persisted_ai_analysis_entry({
            "analysis_status": "error",
            "error": f"Bridge offline {_UNICODE_SAMPLE}",
            "analysis": [1, 2],
        })
        self.assertEqual(error_entry["analysis_status"], "error")
        self.assertEqual(error_entry["error"],
                         f"Bridge offline {_UNICODE_SAMPLE}")
        self.assertIsNone(error_entry["analysis"])

        not_analyzed_with_dict = normalize_persisted_ai_analysis_entry({
            "analysis_status": "not_analyzed",
            "analysis": {
                "summary": "Stale draft"
            },
        })
        self.assertEqual(
            not_analyzed_with_dict["analysis_status"],
            "not_analyzed",
        )
        self.assertEqual(
            not_analyzed_with_dict["analysis"]["bottom_line"],
            "Stale draft",
        )
        self.assertFalse(is_ready_ai_analysis_entry(not_analyzed_with_dict))

    def test_build_response_payload_for_none_entry(self) -> None:
        for shared_cfg in (False, True):
            payload = build_ai_analysis_response_payload(
                "44003694",
                2,
                shared_dir_configured=shared_cfg,
            )
            self.assertEqual(set(payload.keys()), _RESPONSE_KEYS_NONE)
            self.assertEqual(
                payload, {
                    "status": "ok",
                    "cl": "44003694",
                    "patch_set": 2,
                    "analysis_status": "not_analyzed",
                    "conversation_id": "",
                    "analyzed_by": "",
                    "shared": False,
                    "analysis": None,
                    "error": "",
                })

    def test_build_response_payload_fills_defaults_and_shared_flag(
        self,) -> None:
        minimal = build_ai_analysis_response_payload("44003694", 3, {})
        self.assertEqual(set(minimal.keys()), _RESPONSE_KEYS_ENTRY)
        self.assertEqual(minimal["status"], "ok")
        self.assertEqual(minimal["cl"], "44003694")
        self.assertEqual(minimal["patch_set"], 3)
        self.assertEqual(minimal["analysis_status"], "not_analyzed")
        self.assertEqual(minimal["conversation_id"], "")
        self.assertEqual(minimal["analyzed_by"], "")
        self.assertFalse(minimal["shared"])
        self.assertEqual(minimal["updated_at"], "")
        self.assertIsNone(minimal["analysis"])
        self.assertEqual(minimal["error"], "")

        full_entry = {
            "analysis_status": "ready",
            "conversation_id": f"  conv-{_UNICODE_SAMPLE}  ",
            "analyzed_by": f"alice_{_UNICODE_SAMPLE}",
            "shared": False,
            "updated_at": "2026-11-22T12:34:56+00:00",
            "analysis": {
                "bottom_line": f"Done {_UNICODE_SAMPLE}"
            },
            "error": None,
        }
        payload_local = build_ai_analysis_response_payload(
            "44003694", 2, full_entry, shared_dir_configured=False)
        self.assertFalse(payload_local["shared"])
        self.assertEqual(
            payload_local["conversation_id"],
            f"conv-{_UNICODE_SAMPLE}",
        )
        self.assertEqual(payload_local["analyzed_by"],
                         f"alice_{_UNICODE_SAMPLE}")
        self.assertEqual(payload_local["updated_at"],
                         "2026-11-22T12:34:56+00:00")
        self.assertEqual(payload_local["error"], "")
        self.assertEqual(
            payload_local["analysis"],
            {"bottom_line": f"Done {_UNICODE_SAMPLE}"},
        )

        payload_shared_cfg = build_ai_analysis_response_payload(
            "44003694", 2, full_entry, shared_dir_configured=True)
        self.assertTrue(payload_shared_cfg["shared"])

        entry_shared = build_ai_analysis_response_payload(
            "44003694",
            2,
            {
                "analysis_status": "thinking",
                "shared": True
            },
            shared_dir_configured=False,
        )
        self.assertTrue(entry_shared["shared"])

        empty_status = build_ai_analysis_response_payload(
            "44003694",
            2,
            {
                "analysis_status": "",
                "conversation_id": None,
                "error": ""
            },
        )
        self.assertEqual(empty_status["analysis_status"], "not_analyzed")
        self.assertEqual(empty_status["conversation_id"], "")

    def test_build_response_payload_protects_envelope_keys(self) -> None:
        poisoned = {
            "status":
                "error",
            "cl":
                "99999999",
            "patch_set":
                999,
            "analysis_status":
                "ready",
            "analysis":
                normalize_ai_analysis_payload(
                    {"in_your_own_words": "Clean summary"}),
            "unexpected_field":
                "should-not-leak",
        }
        payload = build_ai_analysis_response_payload(
            "44003694",
            2,
            poisoned,
            shared_dir_configured=False,
        )
        self.assertEqual(set(payload.keys()), _RESPONSE_KEYS_ENTRY)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["cl"], "44003694")
        self.assertEqual(payload["patch_set"], 2)
        self.assertEqual(payload["analysis_status"], "ready")
        self.assertEqual(payload["conversation_id"], "")
        self.assertEqual(payload["analyzed_by"], "")
        self.assertEqual(payload["updated_at"], "")
        self.assertEqual(payload["error"], "")
        self.assertFalse(payload["shared"])
        self.assertNotIn("unexpected_field", payload)


class AiAnalysisPromptAndExtractionTest(unittest.TestCase):
    """Covers `ai_analysis.py` schema integration for the new keys."""

    def test_prompt_extraction_and_conversation_parse_with_unicode(
        self,) -> None:
        prompt = build_ai_analysis_prompt(
            cl_id="44003694",
            patch_set=2,
            subject=f"feat: Schema check {_UNICODE_SAMPLE}",
            project="platform/hardware/google/aemu",
            commit_message=f"Add schema normalization {_UNICODE_SAMPLE}",
            diff_files=[{
                "file": "src/ai_analysis_schema.py",
                "additions": 3,
                "deletions": 0,
                "lines": [{
                    "text": "+def normalize(): pass"
                }],
            }],
            bug_context="",
        )
        for key in (
                "in_your_own_words",
                "blast_radius",
                "state_machine_delta",
        ):
            self.assertIn(f'"{key}"', prompt)
            fenced = f'```json\n{{"{key}": "val {_UNICODE_SAMPLE}"}}\n```'
            self.assertEqual(
                _extract_analysis_json_from_text(fenced),
                {key: f"val {_UNICODE_SAMPLE}"},
            )
            bare = f'prefix {{"{key}": "bare {_UNICODE_SAMPLE}"}} suffix'
            self.assertEqual(
                _extract_analysis_json_from_text(bare),
                {key: f"bare {_UNICODE_SAMPLE}"},
            )
        self.assertIsNone(_extract_analysis_json_from_text('{"other": 1}'))
        self.assertIsNone(_extract_analysis_json_from_text(""))

        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp)
            logs_dir = brain / "conv-utf8" / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            step = {
                "type":
                    "PLANNER_RESPONSE",
                "content": ("```json\n" + json.dumps(
                    {
                        "scope_assessment": "root_cause",
                        "in_your_own_words": f"Summary {_UNICODE_SAMPLE}",
                        "blast_radius": f"Blast {_UNICODE_SAMPLE}",
                        "state_machine_delta": f"Delta {_UNICODE_SAMPLE}",
                    },
                    ensure_ascii=False,
                ) + "\n```"),
            }
            (logs_dir / "transcript.jsonl").write_text(
                json.dumps(step, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            parsed = parse_ai_analysis_from_conversation("conv-utf8",
                                                         brain_root=brain)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed["scope_assessment"], "root_cause")
            self.assertEqual(parsed["in_your_own_words"],
                             f"Summary {_UNICODE_SAMPLE}")
            self.assertEqual(parsed["blast_radius"], f"Blast {_UNICODE_SAMPLE}")
            self.assertEqual(parsed["state_machine_delta"],
                             f"Delta {_UNICODE_SAMPLE}")


class InlineQaServiceAiAnalysisRegressionTest(unittest.TestCase):
    """Regression tests for `inline_qa_service.py` cache and lock paths."""

    def test_corrupt_local_cache_does_not_shadow_shared_thinking_entry(
        self,) -> None:
        corrupt_local_variants = [
            {
                "analysis_status": "ready",
                "conversation_id": "conv-corrupt-str",
                "error": "stale local error",
                "analyzed_by": "stale-user",
                "analysis": "not-a-dict",
            },
            {
                "analysis_status": "ready",
                "conversation_id": "conv-corrupt-none",
                "error": "stale local error",
                "analysis": None,
            },
            {
                "analysis_status": "ready",
                "conversation_id": "conv-corrupt-missing",
                "error": "stale local error",
            },
            {
                "analysis_status": "not_analyzed",
                "conversation_id": "conv-stale-not-analyzed",
                "error": "leaked error",
                "analysis": None,
            },
            {
                "analysis_status": "",
                "conversation_id": "conv-empty-status",
                "error": "leaked error",
            },
            {
                "analysis_status": "   ",
                "conversation_id": "conv-ws-status",
                "error": "leaked error",
            },
            {
                "analysis_status": None,
                "error": "leaked error",
            },
            {
                "error": "leaked missing status",
            },
            {
                "analysis_status": 123,
                "error": "leaked non-string status",
            },
        ]
        for idx, local_payload in enumerate(corrupt_local_variants):
            with self.subTest(variant=idx, payload=local_payload):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    qa_svc, local_dir, shared_dir = _make_inline_qa_service(
                        root)
                    assert shared_dir is not None
                    cl_id = str(44010000 + idx)
                    fname = f"cl_{cl_id}_ps_2.json"
                    _write_json(local_dir / fname, local_payload)
                    _write_json(
                        shared_dir / "ai_analysis" / fname,
                        {
                            "analysis_status": "thinking",
                            "conversation_id": f"conv-shared-thinking-{idx}",
                            "analyzed_by": f"teammate_{_UNICODE_SAMPLE}",
                            "updated_at": "2026-11-22T15:00:00+00:00",
                            "analysis": None,
                            "error": "",
                        },
                    )
                    res = qa_svc.get_ai_analysis(cl_id,
                                                 patchset=2,
                                                 brain_root=root / "brain")
                    self.assertEqual(res["status"], "ok")
                    self.assertEqual(res["cl"], cl_id)
                    self.assertEqual(res["patch_set"], 2)
                    self.assertEqual(res["analysis_status"], "thinking")
                    self.assertEqual(
                        res["conversation_id"],
                        f"conv-shared-thinking-{idx}",
                    )
                    self.assertEqual(
                        res["analyzed_by"],
                        f"teammate_{_UNICODE_SAMPLE}",
                    )
                    self.assertTrue(res["shared"])
                    self.assertEqual(res["error"], "")
                    self.assertIsNone(res["analysis"])

    def test_corrupt_local_cache_read_before_shared_ready_entry_arrives(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qa_svc, local_dir, shared_dir = _make_inline_qa_service(root)
            assert shared_dir is not None
            cl_id = "44020001"
            fname = f"cl_{cl_id}_ps_1.json"

            # Step 1: only a corrupt local cache file exists (stale fields).
            _write_json(
                local_dir / fname,
                {
                    "analysis_status": "ready",
                    "conversation_id": "conv-corrupt-stale",
                    "analyzed_by": "stale-owner",
                    "error": "must not leak",
                    "analysis": "corrupt-string",
                },
            )
            first = qa_svc.get_ai_analysis(cl_id,
                                           patchset=1,
                                           brain_root=root / "brain")
            self.assertEqual(first["analysis_status"], "not_analyzed")
            self.assertEqual(first["conversation_id"], "")
            self.assertEqual(first["analyzed_by"], "")
            self.assertEqual(first["error"], "")
            self.assertFalse(first["shared"])
            self.assertIsNone(first["analysis"])
            # Must not cache downgraded entry, else later shared reads stall.
            self.assertNotIn((cl_id, 1), qa_svc._ai_analysis_state)
            # Analyzer conv_id tracking stays isolated from inline Q&A history.
            self.assertIn("conv-corrupt-stale", qa_svc._analyzer_conv_ids)

            # Step 2: a teammate later publishes a valid shared "ready" entry.
            _write_json(
                shared_dir / "ai_analysis" / fname,
                {
                    "analysis_status": "ready",
                    "conversation_id": "conv-shared-ready-1",
                    "analyzed_by": f"teammate_{_UNICODE_SAMPLE}",
                    "updated_at": "2026-11-22T16:00:00+00:00",
                    "analysis": {
                        "scope_assessment": "root_cause",
                        "bottom_line": f"Shared verdict {_UNICODE_SAMPLE}",
                        "in_your_own_words": f"Explained {_UNICODE_SAMPLE}",
                        "blast_radius": "inline_qa_service only.",
                        "state_machine_delta": "none",
                    },
                },
            )
            second = qa_svc.get_ai_analysis(cl_id,
                                            patchset=1,
                                            brain_root=root / "brain")
            self.assertEqual(second["analysis_status"], "ready")
            self.assertTrue(second["shared"])
            self.assertEqual(second["conversation_id"], "conv-shared-ready-1")
            self.assertEqual(
                second["analyzed_by"],
                f"teammate_{_UNICODE_SAMPLE}",
            )
            self.assertEqual(second["error"], "")
            self.assertEqual(
                second["analysis"]["in_your_own_words"],
                f"Explained {_UNICODE_SAMPLE}",
            )
            self.assertEqual(
                second["analysis"]["blast_radius"],
                "inline_qa_service only.",
            )

    def test_corrupt_local_read_then_shared_thinking_then_shared_ready(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qa_svc, local_dir, shared_dir = _make_inline_qa_service(root)
            assert shared_dir is not None
            cl_id = "44020002"
            fname = f"cl_{cl_id}_ps_4.json"
            shared_file = shared_dir / "ai_analysis" / fname

            _write_json(
                local_dir / fname,
                {
                    "analysis_status": "ready",
                    "conversation_id": "conv-bad-seq",
                    "error": "old error",
                    "analysis": None,
                },
            )
            res0 = qa_svc.get_ai_analysis(cl_id,
                                          patchset=4,
                                          brain_root=root / "brain")
            self.assertEqual(res0["analysis_status"], "not_analyzed")
            self.assertNotIn((cl_id, 4), qa_svc._ai_analysis_state)

            _write_json(
                shared_file,
                {
                    "analysis_status": "thinking",
                    "conversation_id": "conv-team-thinking",
                    "analyzed_by": "teammate",
                    "analysis": None,
                },
            )
            res1 = qa_svc.get_ai_analysis(cl_id,
                                          patchset=4,
                                          brain_root=root / "brain")
            self.assertEqual(res1["analysis_status"], "thinking")
            self.assertEqual(res1["conversation_id"], "conv-team-thinking")
            self.assertTrue(res1["shared"])

            _write_json(
                shared_file,
                {
                    "analysis_status": "ready",
                    "conversation_id": "conv-team-thinking",
                    "analyzed_by": "teammate",
                    "analysis": {
                        "in_your_own_words": "Finished shared analysis.",
                    },
                },
            )
            res2 = qa_svc.get_ai_analysis(cl_id,
                                          patchset=4,
                                          brain_root=root / "brain")
            self.assertEqual(res2["analysis_status"], "ready")
            self.assertEqual(
                res2["analysis"]["in_your_own_words"],
                "Finished shared analysis.",
            )

    def test_corrupt_local_cache_alone_allows_force_false_reanalysis(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qa_svc, local_dir, _ = _make_inline_qa_service(root)
            cl_id = "44020003"
            _write_json(
                local_dir / f"cl_{cl_id}_ps_1.json",
                {
                    "analysis_status": "ready",
                    "conversation_id": "conv-corrupt-only",
                    "error": "stale failure",
                    "analysis": "not-a-dict",
                },
            )
            with patch.object(
                    qa_svc,
                    "_build_ai_analysis_prompt_for_cl",
                    return_value="prompt",
            ), patch.object(
                    qa_svc,
                    "_dispatch_code_qa_prompt",
                    return_value=(True, "conv-fresh-1", ""),
            ) as mock_dispatch:
                started = qa_svc.trigger_or_cancel_ai_analysis(
                    cl_id,
                    action="analyze",
                    patchset=1,
                    project="platform/hardware/google/aemu",
                    force=False,
                    brain_root=root / "brain",
                )
            self.assertEqual(mock_dispatch.call_count, 1)
            self.assertEqual(started["analysis_status"], "thinking")
            self.assertEqual(started["conversation_id"], "conv-fresh-1")

    def test_start_ai_analysis_under_lock_normalizes_legacy_ready_envelope(
        self,) -> None:
        # Exercise lock-protected race path in `_start_ai_analysis` where the
        # pre-lock `get_ai_analysis` returns `not_analyzed` but another caller
        # inserted a legacy persisted entry into `_ai_analysis_state` before the
        # lock was acquired.
        for enable_shared in (False, True):
            with self.subTest(enable_shared=enable_shared):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    qa_svc, _, _ = _make_inline_qa_service(
                        root, enable_shared=enable_shared)
                    cl_id = "44003694"
                    ps = 2
                    analysis_payload = normalize_ai_analysis_payload({
                        "scope_assessment": "root_cause",
                        "in_your_own_words": f"Safe envelope {_UNICODE_SAMPLE}",
                    })
                    qa_svc._ai_analysis_state[(cl_id, ps)] = {
                        "status": "poisoned-status",
                        "cl": "00000000",
                        "patch_set": 999,
                        "analysis_status": "ready",
                        "analysis": analysis_payload,
                        "extra_untrusted": "must-not-leak",
                        # Deliberately omit conversation_id, analyzed_by,
                        # shared, updated_at, and error (legacy entry shape).
                    }
                    stale_pre_lock = build_ai_analysis_response_payload(
                        cl_id, ps)
                    with patch.object(
                            qa_svc,
                            "get_ai_analysis",
                            return_value=stale_pre_lock,
                    ), patch.object(
                            qa_svc,
                            "_dispatch_code_qa_prompt",
                    ) as mock_dispatch:
                        res = qa_svc._start_ai_analysis(
                            cl_id,
                            patchset=ps,
                            project="platform/hardware/google/aemu",
                            subject="test",
                            project_id=None,
                            force=False,
                            brain_root=root / "brain",
                        )
                    self.assertEqual(mock_dispatch.call_count, 0)
                    self.assertEqual(set(res.keys()), _RESPONSE_KEYS_ENTRY)
                    self.assertEqual(res["status"], "ok")
                    self.assertEqual(res["cl"], cl_id)
                    self.assertEqual(res["patch_set"], ps)
                    self.assertEqual(res["analysis_status"], "ready")
                    self.assertEqual(res["conversation_id"], "")
                    self.assertEqual(res["analyzed_by"], "")
                    self.assertEqual(res["updated_at"], "")
                    self.assertEqual(res["error"], "")
                    self.assertEqual(res["shared"], enable_shared)
                    self.assertEqual(res["analysis"], analysis_payload)
                    self.assertNotIn("extra_untrusted", res)

    def test_start_ai_analysis_under_lock_normalizes_thinking_envelope(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qa_svc, _, _ = _make_inline_qa_service(root, enable_shared=True)
            cl_id = "44003695"
            ps = 3
            qa_svc._ai_analysis_state[(cl_id, ps)] = {
                "status": "override",
                "cl": "11111111",
                "patch_set": 77,
                "analysis_status": "thinking",
                "conversation_id": "  conv-race-think  ",
                "leaked_key": "drop-me",
            }
            stale_pre_lock = build_ai_analysis_response_payload(cl_id, ps)
            with patch.object(
                    qa_svc,
                    "get_ai_analysis",
                    return_value=stale_pre_lock,
            ), patch.object(
                    qa_svc,
                    "_dispatch_code_qa_prompt",
            ) as mock_dispatch:
                res = qa_svc._start_ai_analysis(
                    cl_id,
                    patchset=ps,
                    project="platform/hardware/google/aemu",
                    subject="test",
                    project_id=None,
                    force=False,
                    brain_root=root / "brain",
                )
            self.assertEqual(mock_dispatch.call_count, 0)
            self.assertEqual(set(res.keys()), _RESPONSE_KEYS_ENTRY)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["cl"], cl_id)
            self.assertEqual(res["patch_set"], ps)
            self.assertEqual(res["analysis_status"], "thinking")
            self.assertEqual(res["conversation_id"], "conv-race-think")
            self.assertEqual(res["analyzed_by"], "")
            self.assertEqual(res["updated_at"], "")
            self.assertEqual(res["error"], "")
            self.assertTrue(res["shared"])
            self.assertIsNone(res["analysis"])
            self.assertNotIn("leaked_key", res)

    def test_disk_cache_poisoned_envelope_keys_normalized_end_to_end(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qa_svc, local_dir, _ = _make_inline_qa_service(root,
                                                           enable_shared=False)
            cl_id = "44003696"
            ps = 5
            _write_json(
                local_dir / f"cl_{cl_id}_ps_{ps}.json",
                {
                    "status": "corrupt",
                    "cl": "88888888",
                    "patch_set": 999,
                    "unexpected": "secret",
                    "analysis_status": "ready",
                    "analysis": {
                        "scope_assessment": "incremental_step",
                        "summary": f"Legacy summary {_UNICODE_SAMPLE}",
                    },
                },
            )
            direct = qa_svc.get_ai_analysis(cl_id,
                                            patchset=ps,
                                            brain_root=root / "brain")
            self.assertEqual(set(direct.keys()), _RESPONSE_KEYS_ENTRY)
            self.assertEqual(direct["status"], "ok")
            self.assertEqual(direct["cl"], cl_id)
            self.assertEqual(direct["patch_set"], ps)
            self.assertEqual(
                direct["analysis"]["bottom_line"],
                f"Legacy summary {_UNICODE_SAMPLE}",
            )
            self.assertEqual(direct["analysis"]["in_your_own_words"], "")
            self.assertFalse(direct["shared"])
            self.assertNotIn("unexpected", direct)

            # Verify `_start_ai_analysis` lock path returns the same payload.
            stale_pre_lock = build_ai_analysis_response_payload(cl_id, ps)
            with patch.object(
                    qa_svc,
                    "get_ai_analysis",
                    return_value=stale_pre_lock,
            ), patch.object(
                    qa_svc,
                    "_dispatch_code_qa_prompt",
            ) as mock_dispatch:
                under_lock = qa_svc._start_ai_analysis(
                    cl_id,
                    patchset=ps,
                    project="platform/hardware/google/aemu",
                    subject="test",
                    project_id=None,
                    force=False,
                    brain_root=root / "brain",
                )
            self.assertEqual(mock_dispatch.call_count, 0)
            self.assertEqual(under_lock, direct)


if __name__ == "__main__":
    unittest.main()
