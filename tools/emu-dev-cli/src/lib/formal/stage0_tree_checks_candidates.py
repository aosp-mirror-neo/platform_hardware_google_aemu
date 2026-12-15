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
"""Pure zero-I/O origin-keyed Stage 2 blocking candidate indexing helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

__PURE_ZERO_IO__: Final[bool] = True

DEFAULT_MAX_VERIFIER_CANDIDATES: Final[int] = 12
VERIFIER_DECISION_ACTIONS: Final[tuple[str, ...]] = (
    "keep_blocking",
    "downgrade_warning",
    "downgrade_pre_existing",
    "drop",
)
STAGE2_COUNT_KEY_BY_ACTION: Final[Mapping[str, str]] = MappingProxyType({
    "drop": "stage2_dropped",
    "downgrade_pre_existing": "stage2_downgraded_pre_existing",
    "downgrade_warning": "stage2_downgraded_warning",
    "keep_blocking": "stage2_kept_blocking",
})
_ACTION_STRICTNESS: Final[Mapping[str, int]] = MappingProxyType({
    "drop": 0,
    "downgrade_pre_existing": 1,
    "downgrade_warning": 2,
    "keep_blocking": 3,
})
PreExistingVerifier = Callable[[Mapping[str, Any], Mapping[str, Any]], bool]


def require_non_neg_int(value: Any, name: str) -> int:
    """Validates that `value` is a strict non-negative integer (`not bool`)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}.")
    return value


def _finding_to_prompt_dict(
    candidate_index: int,
    finding: Mapping[str, Any],
) -> dict[str, Any]:
    return dict(
        candidate_index=candidate_index,
        specialist=finding.get("specialist"),
        file=finding.get("file"),
        line=finding.get("line"),
        category=finding.get("category"),
        message=finding.get("message"),
        suggested_fix=finding.get("suggested_fix"),
    )


def _copy_without_pre_existing(finding: Mapping[str, Any]) -> dict[str, Any]:
    copied = dict(finding)
    copied.pop("pre_existing", None)
    return copied


def _apply_decision_to_finding(
    finding: Mapping[str, Any],
    action: str,
) -> dict[str, Any] | None:
    if action == "drop":
        return None
    if action == "downgrade_pre_existing":
        return {**finding, "severity": "warning", "pre_existing": True}
    copied = _copy_without_pre_existing(finding)
    if action == "downgrade_warning":
        copied["severity"] = "warning"
    return copied


def _new_stage2_counts() -> dict[str, int]:
    return {key: 0 for key in STAGE2_COUNT_KEY_BY_ACTION.values()}


def _increment_stage2_count(counts: dict[str, int], action: str) -> None:
    key = STAGE2_COUNT_KEY_BY_ACTION.get(action, "stage2_kept_blocking")
    counts[key] = counts.get(key, 0) + 1


@dataclass(frozen=True)
class IndexedBlockingCandidate:
    """Immutable Stage 2 verifier candidate keyed by its origin ordinal."""

    origin_ordinal: int
    candidate_index: int
    finding: Mapping[str, Any]

    def __post_init__(self) -> None:
        require_non_neg_int(self.origin_ordinal, "origin_ordinal")
        require_non_neg_int(self.candidate_index, "candidate_index")
        if not isinstance(self.finding, Mapping):
            raise TypeError(
                f"finding must be a Mapping, got {type(self.finding).__name__}."
            )
        object.__setattr__(self, "finding",
                           MappingProxyType(dict(self.finding)))

    def to_prompt_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable prompt entry for the Stage 2 verifier."""
        return _finding_to_prompt_dict(self.candidate_index, self.finding)


def index_blocking_candidates(
    stage1_findings: Sequence[Mapping[str, Any]],
    *,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    priority_key: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[IndexedBlockingCandidate, ...]:
    """Indexes up to `max_candidates` non-stage0 `blocking` findings."""
    cap = require_non_neg_int(max_candidates, "max_candidates")
    origin_items: list[tuple[int, Mapping[str, Any]]] = []
    ordinal = 0
    for finding in stage1_findings:
        if not isinstance(finding, Mapping):
            continue
        if finding.get("specialist") == "stage0-deterministic":
            continue
        if finding.get("severity") != "blocking":
            continue
        origin_items.append((ordinal, finding))
        ordinal += 1
    if priority_key is not None:
        origin_items.sort(key=lambda pair: priority_key(pair[1]))
    return tuple(
        IndexedBlockingCandidate(
            origin_ordinal=orig_ord,
            candidate_index=cand_idx,
            finding=finding,
        ) for cand_idx, (orig_ord, finding) in enumerate(origin_items[:cap]))


def index_specialist_output_candidates(
    specialist_outputs: Sequence[Mapping[str, Any]],
    *,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    priority_key: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[IndexedBlockingCandidate, ...]:
    """Flattens non-stage0 specialist outputs and indexes blocking findings."""
    flat: list[dict[str, Any]] = []
    for output in specialist_outputs:
        spec_name = str(output.get("specialist") or "")
        if spec_name == "stage0-deterministic":
            continue
        for raw_f in output.get("findings") or []:
            if isinstance(raw_f, Mapping):
                flat.append({**raw_f, "specialist": spec_name})
    return index_blocking_candidates(
        flat,
        max_candidates=max_candidates,
        priority_key=priority_key,
    )


def map_verifier_decisions_by_origin(
    verifier_result: Mapping[str, Any] | None,
    candidates: Sequence[IndexedBlockingCandidate],
    *,
    pre_existing_verifier: PreExistingVerifier | None = None,
    verify_pre_existing: bool = True,
) -> dict[int, tuple[str, str]]:
    """Maps verifier decisions conservatively by `origin_ordinal`.

    Unknown `candidate_index` values (including overflow indices beyond the
    audited slice) and booleans are ignored. Duplicate entries for the same
    `candidate_index` resolve to the strictest action (`keep_blocking` >
    `downgrade_warning` > `downgrade_pre_existing` > `drop`), normalizing
    unknown actions to `keep_blocking`.

    By default (`verify_pre_existing=True`), `downgrade_pre_existing` claims
    fail closed to `keep_blocking` unless `pre_existing_verifier` returns
    `True`. Pass `verify_pre_existing=False` only when explicitly requesting
    unverified raw decision mapping.
    """
    cand_by_index: dict[int, IndexedBlockingCandidate] = {}
    seen_origins: set[int] = set()
    for rec in candidates:
        if rec.candidate_index in cand_by_index:
            raise ValueError(
                f"Duplicate candidate_index {rec.candidate_index} in "
                "indexed candidates.")
        if rec.origin_ordinal in seen_origins:
            raise ValueError(
                f"Duplicate origin_ordinal {rec.origin_ordinal} in "
                "indexed candidates.")
        cand_by_index[rec.candidate_index] = rec
        seen_origins.add(rec.origin_ordinal)

    decisions_by_origin: dict[int, tuple[str, str]] = {}
    if not isinstance(verifier_result, Mapping):
        return decisions_by_origin
    raw_decisions = verifier_result.get("decisions")
    if not isinstance(raw_decisions, Sequence) or isinstance(
            raw_decisions, (str, bytes)):
        return decisions_by_origin
    for item in raw_decisions:
        if not isinstance(item, Mapping):
            continue
        raw_idx = item.get("candidate_index")
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
            continue
        rec = cand_by_index.get(raw_idx)
        if rec is None:
            continue
        raw_action = str(item.get("action") or "keep_blocking")
        action = (raw_action
                  if raw_action in _ACTION_STRICTNESS else "keep_blocking")
        if verify_pre_existing and action == "downgrade_pre_existing":
            verified = (pre_existing_verifier is not None and
                        bool(pre_existing_verifier(rec.finding, item)))
            if not verified:
                action = "keep_blocking"
        reason = str(item.get("reason") or "")
        prev = decisions_by_origin.get(rec.origin_ordinal)
        if (prev is None or
                _ACTION_STRICTNESS[action] > _ACTION_STRICTNESS[prev[0]]):
            decisions_by_origin[rec.origin_ordinal] = (action, reason)
    return decisions_by_origin


def build_verifier_candidate_payload(
    blocking_candidates: Sequence[Mapping[str, Any] | IndexedBlockingCandidate],
) -> list[dict[str, Any]]:
    """Formats candidate findings or indexed records for verifier JSON prompt."""
    return [
        item.to_prompt_dict() if isinstance(item, IndexedBlockingCandidate) else
        _finding_to_prompt_dict(idx, item)
        for idx, item in enumerate(blocking_candidates)
    ]


def apply_decisions_to_findings_with_counts(
    stage0_findings: Sequence[Mapping[str, Any]],
    stage1_findings: Sequence[Mapping[str, Any]],
    verifier_result: Mapping[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    pre_existing_verifier: PreExistingVerifier | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Applies verifier decisions to flat findings and returns `(findings, counts)`.

    Stage 0 findings pass through unchanged. Stage 1 non-`blocking` findings
    are copied with any unverified `pre_existing` key stripped. Overflow
    `blocking` candidates beyond `max_candidates` (or absent from
    `indexed_candidates`) remain `keep_blocking` and increment
    `stage2_kept_blocking`. Any `downgrade_pre_existing` decision without a
    `pre_existing_verifier` callback returning `True` fails closed to
    `keep_blocking`.

    Returns:
        A 2-tuple `(resolved_findings, stage2_counts)` where `stage2_counts`
        is a fresh dict keyed by the 4 `STAGE2_COUNT_KEY_BY_ACTION` values.
    """
    candidates = (tuple(indexed_candidates) if indexed_candidates is not None
                  else index_blocking_candidates(stage1_findings,
                                                 max_candidates=max_candidates))
    decisions = map_verifier_decisions_by_origin(
        verifier_result,
        candidates,
        pre_existing_verifier=pre_existing_verifier,
        verify_pre_existing=True,
    )
    counts = _new_stage2_counts()
    out: list[dict[str, Any]] = [
        f if isinstance(f, dict) else dict(f) for f in stage0_findings
    ]
    origin_ordinal = 0
    for finding in stage1_findings:
        if not isinstance(finding, Mapping):
            continue
        if finding.get("specialist") == "stage0-deterministic":
            continue
        if finding.get("severity") != "blocking":
            out.append(_copy_without_pre_existing(finding))
            continue
        action, _ = decisions.get(origin_ordinal, ("keep_blocking", ""))
        origin_ordinal += 1
        _increment_stage2_count(counts, action)
        updated = _apply_decision_to_finding(finding, action)
        if updated is not None:
            out.append(updated)
    return out, counts


def apply_decisions_to_findings(
    stage0_findings: Sequence[Mapping[str, Any]],
    stage1_findings: Sequence[Mapping[str, Any]],
    verifier_result: Mapping[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    pre_existing_verifier: PreExistingVerifier | None = None,
) -> list[dict[str, Any]]:
    """Applies verifier decisions to flat findings, keeping overflow blocking.

    See `apply_decisions_to_findings_with_counts` for the full overflow and
    fail-closed `downgrade_pre_existing` verification contract.
    """
    resolved, _ = apply_decisions_to_findings_with_counts(
        stage0_findings,
        stage1_findings,
        verifier_result,
        indexed_candidates=indexed_candidates,
        max_candidates=max_candidates,
        pre_existing_verifier=pre_existing_verifier,
    )
    return resolved


def apply_decisions_to_specialist_outputs_with_counts(
    specialist_outputs: Sequence[Mapping[str, Any]],
    verifier_result: Mapping[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    pre_existing_verifier: PreExistingVerifier | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Applies verifier decisions per specialist output and returns `(outputs, counts)`.

    `stage0-deterministic` outputs pass through untouched. Stage 1
    non-`blocking` findings are copied with any unverified `pre_existing` key
    stripped. Overflow `blocking` candidates beyond `max_candidates` (or
    absent from `indexed_candidates`) remain `keep_blocking` and increment
    `stage2_kept_blocking`. Any `downgrade_pre_existing` decision without a
    `pre_existing_verifier` callback returning `True` fails closed to
    `keep_blocking`.

    Returns:
        A 2-tuple `(resolved_outputs, stage2_counts)` where `stage2_counts`
        is a fresh dict keyed by the 4 `STAGE2_COUNT_KEY_BY_ACTION` values.
    """
    candidates = (tuple(indexed_candidates) if indexed_candidates is not None
                  else index_specialist_output_candidates(
                      specialist_outputs, max_candidates=max_candidates))
    decisions = map_verifier_decisions_by_origin(
        verifier_result,
        candidates,
        pre_existing_verifier=pre_existing_verifier,
        verify_pre_existing=True,
    )
    counts = _new_stage2_counts()
    updated: list[dict[str, Any]] = []
    origin_ordinal = 0
    for output in specialist_outputs:
        if str(output.get("specialist") or "") == "stage0-deterministic":
            updated.append(output if isinstance(output, dict) else dict(output))
            continue
        new_findings: list[dict[str, Any]] = []
        for raw_f in output.get("findings") or []:
            if not isinstance(raw_f, Mapping):
                continue
            if raw_f.get("severity") != "blocking":
                new_findings.append(_copy_without_pre_existing(raw_f))
                continue
            action, _ = decisions.get(origin_ordinal, ("keep_blocking", ""))
            origin_ordinal += 1
            _increment_stage2_count(counts, action)
            resolved = _apply_decision_to_finding(raw_f, action)
            if resolved is not None:
                new_findings.append(resolved)
        updated.append({
            **output,
            "finding_count": len(new_findings),
            "findings": new_findings,
        })
    return updated, counts


def apply_decisions_to_specialist_outputs(
    specialist_outputs: Sequence[Mapping[str, Any]],
    verifier_result: Mapping[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = DEFAULT_MAX_VERIFIER_CANDIDATES,
    pre_existing_verifier: PreExistingVerifier | None = None,
) -> list[dict[str, Any]]:
    """Applies verifier decisions per specialist output, keyed by origin.

    See `apply_decisions_to_specialist_outputs_with_counts` for the full
    overflow and fail-closed `downgrade_pre_existing` verification contract.
    """
    resolved, _ = apply_decisions_to_specialist_outputs_with_counts(
        specialist_outputs,
        verifier_result,
        indexed_candidates=indexed_candidates,
        max_candidates=max_candidates,
        pre_existing_verifier=pre_existing_verifier,
    )
    return resolved


__all__ = [
    "DEFAULT_MAX_VERIFIER_CANDIDATES",
    "IndexedBlockingCandidate",
    "PreExistingVerifier",
    "STAGE2_COUNT_KEY_BY_ACTION",
    "VERIFIER_DECISION_ACTIONS",
    "apply_decisions_to_findings",
    "apply_decisions_to_findings_with_counts",
    "apply_decisions_to_specialist_outputs",
    "apply_decisions_to_specialist_outputs_with_counts",
    "build_verifier_candidate_payload",
    "index_blocking_candidates",
    "index_specialist_output_candidates",
    "map_verifier_decisions_by_origin",
    "require_non_neg_int",
]
