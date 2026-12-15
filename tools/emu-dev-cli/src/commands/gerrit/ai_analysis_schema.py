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
"""Pure normalization helpers for per-CL Intangibles AI Analysis payloads."""

from __future__ import annotations

from typing import Any

MAX_ALTERNATIVES: int = 3

SCOPE_ASSESSMENTS: dict[str, dict[str, str]] = {
    "root_cause": {
        "label": "Fixes Root Cause",
        "icon": "🎯",
        "tone": "good",
    },
    "symptom_patch": {
        "label": "Patches Symptom / Workaround",
        "icon": "🩹",
        "tone": "warn",
    },
    "incremental_step": {
        "label": "Incremental Step",
        "icon": "🧱",
        "tone": "focus",
    },
    "feature_or_refactor": {
        "label": "Design / Feature Choice",
        "icon": "🧭",
        "tone": "focus",
    },
}

ALTERNATIVE_VERDICTS: dict[str, dict[str, str]] = {
    "worth_asking": {
        "label": "Worth Asking Author",
        "icon": "💡",
        "tone": "warn",
    },
    "viable_tradeoff": {
        "label": "Viable Tradeoff",
        "icon": "⚖️",
        "tone": "focus",
    },
    "worse_fit": {
        "label": "Rightly Avoided",
        "icon": "✓",
        "tone": "muted",
    },
}

EXPECTED_ANALYSIS_KEYS: frozenset[str] = frozenset({
    "underlying_problem",
    "chosen_solution",
    "alternatives",
    "bottom_line",
    "in_your_own_words",
    "blast_radius",
    "state_machine_delta",
})


def _coerce_optional_text(value: Any) -> str:
    """Extracts a stripped string value, ignoring malformed non-string types."""
    return value.strip() if isinstance(value, str) else ""


def _normalize_alternatives(raw_alts: Any) -> list[dict[str, Any]]:
    """Normalizes bounded alternative-solution cards from a raw payload."""
    if not isinstance(raw_alts, list):
        return []
    alternatives: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_alts[:MAX_ALTERNATIVES], start=1):
        if not isinstance(item, dict):
            continue
        title = _coerce_optional_text(item.get("title"))
        how_it_works = (_coerce_optional_text(item.get("how_it_works")) or
                        _coerce_optional_text(item.get("description")))
        tradeoff = (_coerce_optional_text(item.get("tradeoff")) or
                    _coerce_optional_text(item.get("pros_cons")))
        if not title and not how_it_works:
            continue
        raw_verdict = _coerce_optional_text(item.get("verdict")).lower()
        verdict_key = (raw_verdict if raw_verdict in ALTERNATIVE_VERDICTS else
                       "viable_tradeoff")
        verdict_meta = ALTERNATIVE_VERDICTS[verdict_key]
        ask_prompt = _coerce_optional_text(item.get("ask_prompt")) or (
            f"Can you check the codebase to compare the alternative `{title}` "
            f"({how_it_works}) against this CL's approach?")
        review_draft = _coerce_optional_text(
            item.get("review_comment_draft")) or (
                f"Out of curiosity, did we consider {title.lower()}? "
                f"({how_it_works})")
        alternatives.append({
            "id": f"alt-{idx}",
            "verdict": verdict_key,
            "verdict_label": verdict_meta["label"],
            "verdict_icon": verdict_meta["icon"],
            "verdict_tone": verdict_meta["tone"],
            "title": title or f"Alternative {idx}",
            "how_it_works": how_it_works,
            "tradeoff": tradeoff,
            "ask_prompt": ask_prompt,
            "review_comment_draft": review_draft,
        })
    return alternatives


def normalize_ai_analysis_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Validates and normalizes the Intangibles JSON object for UI rendering."""
    src = raw if isinstance(raw, dict) else {}
    raw_scope = _coerce_optional_text(src.get("scope_assessment")).lower()
    scope_key = (raw_scope
                 if raw_scope in SCOPE_ASSESSMENTS else "feature_or_refactor")
    scope_meta = SCOPE_ASSESSMENTS[scope_key]

    raw_tradeoffs = src.get("key_tradeoffs")
    key_tradeoffs: list[str] = []
    if isinstance(raw_tradeoffs, list):
        key_tradeoffs = [
            x.strip()
            for x in raw_tradeoffs
            if isinstance(x, str) and x.strip()
        ][:4]
    elif isinstance(raw_tradeoffs, str) and raw_tradeoffs.strip():
        key_tradeoffs = [raw_tradeoffs.strip()]

    return {
        "scope_assessment":
            scope_key,
        "scope_label":
            scope_meta["label"],
        "scope_icon":
            scope_meta["icon"],
        "scope_tone":
            scope_meta["tone"],
        "bottom_line": (_coerce_optional_text(src.get("bottom_line")) or
                        _coerce_optional_text(src.get("summary"))),
        "in_your_own_words":
            _coerce_optional_text(src.get("in_your_own_words")),
        "underlying_problem":
            _coerce_optional_text(src.get("underlying_problem")),
        "chosen_solution":
            _coerce_optional_text(src.get("chosen_solution")),
        "blast_radius":
            _coerce_optional_text(src.get("blast_radius")),
        "state_machine_delta":
            _coerce_optional_text(src.get("state_machine_delta")),
        "key_tradeoffs":
            key_tradeoffs,
        "alternatives":
            _normalize_alternatives(src.get("alternatives")),
    }


def is_ready_ai_analysis_entry(entry: dict[str, Any] | None) -> bool:
    """Returns True when `entry` is ready and holds a dict `analysis` payload."""
    return (isinstance(entry, dict) and
            entry.get("analysis_status") == "ready" and
            isinstance(entry.get("analysis"), dict))


def normalize_persisted_ai_analysis_entry(
    raw: dict[str, Any],) -> dict[str, Any]:
    """Re-normalizes persisted cache entries for pre-upgrade payload compat.

    Malformed or missing `analysis` payloads downgrade a claimed `"ready"`
    status to `"not_analyzed"` so corrupt local cache entries cannot shadow
    valid shared entries or block subsequent `start_ai_analysis(..., force=False)`.
    """
    entry = dict(raw)
    analysis = entry.get("analysis")
    if isinstance(analysis, dict):
        entry["analysis"] = normalize_ai_analysis_payload(analysis)
    else:
        if analysis is not None:
            entry["analysis"] = None
        if entry.get("analysis_status") == "ready":
            entry["analysis_status"] = "not_analyzed"
    return entry


def build_ai_analysis_response_payload(
    cl_id: str,
    patch_set: int,
    entry: dict[str, Any] | None = None,
    *,
    shared_dir_configured: bool = False,
) -> dict[str, Any]:
    """Builds the normalized REST response dict for an AI analysis state entry."""
    if entry is None:
        return {
            "status": "ok",
            "cl": cl_id,
            "patch_set": patch_set,
            "analysis_status": "not_analyzed",
            "conversation_id": "",
            "analyzed_by": "",
            "shared": False,
            "analysis": None,
            "error": "",
        }
    return {
        "status": "ok",
        "cl": cl_id,
        "patch_set": patch_set,
        "analysis_status": str(entry.get("analysis_status") or "not_analyzed"),
        "conversation_id": str(entry.get("conversation_id") or "").strip(),
        "analyzed_by": str(entry.get("analyzed_by") or ""),
        "shared": bool(entry.get("shared") or shared_dir_configured),
        "updated_at": str(entry.get("updated_at") or ""),
        "analysis": entry.get("analysis"),
        "error": str(entry.get("error") or ""),
    }


__all__ = [
    "ALTERNATIVE_VERDICTS",
    "EXPECTED_ANALYSIS_KEYS",
    "MAX_ALTERNATIVES",
    "SCOPE_ASSESSMENTS",
    "build_ai_analysis_response_payload",
    "is_ready_ai_analysis_entry",
    "normalize_ai_analysis_payload",
    "normalize_persisted_ai_analysis_entry",
]
