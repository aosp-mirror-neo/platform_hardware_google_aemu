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
"""Pure zero-I/O `stage_funnel` telemetry, `verified_mode`, and metrics helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from lib.formal.anchors import PROOF_MODE_PRECEDENCE
from lib.formal.stage0_tree_checks_candidates import (
    STAGE2_COUNT_KEY_BY_ACTION,
    require_non_neg_int,
)

__PURE_ZERO_IO__: Final[bool] = True

DURATION_ROUND_DIGITS: Final[int] = 3
SPEEDUP_ROUND_DIGITS: Final[int] = 2
DEFAULT_VERIFIED_MODE: Final[str] = "advisory_unverified"
VALID_VERIFIED_MODES: Final[frozenset[str]] = frozenset(PROOF_MODE_PRECEDENCE)
STAGE_FUNNEL_KEYS: Final[tuple[str, ...]] = (
    "stage0_blocking",
    "stage1_raw_blocking",
    "stage1_normalized_blocking",
    STAGE2_COUNT_KEY_BY_ACTION["keep_blocking"],
    STAGE2_COUNT_KEY_BY_ACTION["downgrade_warning"],
    STAGE2_COUNT_KEY_BY_ACTION["downgrade_pre_existing"],
    STAGE2_COUNT_KEY_BY_ACTION["drop"],
    "final_diff_bounded_blocking",
)


def validate_verified_mode(
    mode: Any,
    *,
    default: str = DEFAULT_VERIFIED_MODE,
) -> str:
    """Validates a closed 6-value `verified_mode` string against `ProofMode`."""
    candidate = default if mode is None else mode
    if not isinstance(candidate, str) or candidate not in VALID_VERIFIED_MODES:
        valid = ", ".join(sorted(VALID_VERIFIED_MODES))
        raise ValueError(
            f"Invalid verified_mode={candidate!r}: expected one of ({valid}).")
    return candidate


def normalize_stage_funnel(raw: Mapping[str, Any] | None) -> dict[str, int]:
    """Validates and returns a canonical 8-key `stage_funnel` counter dict."""
    if raw is None:
        return {key: 0 for key in STAGE_FUNNEL_KEYS}
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"stage_funnel must be a Mapping or None, got {type(raw).__name__}."
        )
    return {
        key: require_non_neg_int(raw.get(key, 0), f"stage_funnel[{key!r}]")
        for key in STAGE_FUNNEL_KEYS
    }


def count_blocking_findings(
    outputs: Sequence[Mapping[str, Any]],
    *,
    include_stage0: bool = True,
    only_stage0: bool = False,
) -> int:
    """Counts `severity == 'blocking'` findings across specialist outputs."""
    total = 0
    for output in outputs or ():
        if not isinstance(output, Mapping):
            continue
        is_stage0 = str(output.get("specialist") or
                        "") == "stage0-deterministic"
        if only_stage0 and not is_stage0:
            continue
        if not include_stage0 and is_stage0:
            continue
        for item in output.get("findings") or ():
            if not isinstance(item, Mapping):
                continue
            if str(item.get("severity") or "").strip().lower() == "blocking":
                total += 1
    return total


def build_stage_funnel(
    *,
    stage0_outputs: Sequence[Mapping[str, Any]] = (),
    stage1_raw_outputs: Sequence[Mapping[str, Any]] = (),
    stage1_normalized_outputs: Sequence[Mapping[str, Any]] = (),
    stage2_counts: Mapping[str, Any] | None = None,
    final_diff_bounded_blocking: int = 0,
) -> dict[str, int]:
    """Builds the per-stage blocking recall funnel record for `metrics.jsonl`."""
    if stage2_counts is None:
        s2: Mapping[str, Any] = {}
    elif not isinstance(stage2_counts, Mapping):
        raise TypeError("stage2_counts must be a Mapping or None, got "
                        f"{type(stage2_counts).__name__}.")
    else:
        s2 = stage2_counts
    payload: dict[str, Any] = {
        "stage0_blocking":
            count_blocking_findings(stage0_outputs, only_stage0=True),
        "stage1_raw_blocking":
            count_blocking_findings(stage1_raw_outputs, include_stage0=False),
        "stage1_normalized_blocking":
            count_blocking_findings(stage1_normalized_outputs,
                                    include_stage0=False),
        "final_diff_bounded_blocking":
            final_diff_bounded_blocking,
    }
    for key in STAGE2_COUNT_KEY_BY_ACTION.values():
        payload[key] = s2.get(key, 0)
    return normalize_stage_funnel(payload)


def default_stage_funnel(
    raw_results: Sequence[Mapping[str, Any]],
    final_blocking: int | None = None,
) -> dict[str, int]:
    """Derives baseline `stage_funnel` counters from raw specialist outputs.

    Leaves `final_diff_bounded_blocking` at `0` unless `final_blocking` is
    explicitly supplied so tentative pre-filter findings are never mistaken for
    verified diff-bounded blocks.
    """
    s0_blk = count_blocking_findings(raw_results, only_stage0=True)
    s1_blk = count_blocking_findings(raw_results, include_stage0=False)
    fin: Any = 0 if final_blocking is None else final_blocking
    return normalize_stage_funnel({
        "stage0_blocking": s0_blk,
        "stage1_raw_blocking": s1_blk,
        "stage1_normalized_blocking": s1_blk,
        "final_diff_bounded_blocking": fin,
    })


def require_optional_bool(value: Any, name: str) -> bool | None:
    """Validates an optional strict boolean (`None` allowed)."""
    if value is None:
        return None
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}.")
    return value


def finalize_metrics_record(
    manifest: Mapping[str, Any],
    raw_results: Sequence[Mapping[str, Any]],
    aggregated: Mapping[str, Any],
    metrics: Mapping[str, Any],
    *,
    would_block_override: bool | None = None,
) -> dict[str, Any]:
    """Stamps `stage_funnel`, `verified_mode`, and `would_block_under_enforce`.

    Active blocking defects (`stage0_blocking > 0` or `blocking_count > 0`)
    always produce `would_block_under_enforce=True`. When neither is blocking,
    an explicit `would_block_override` controls the outcome; otherwise any
    caller-supplied `True` on `metrics` or `manifest` is preserved.
    """
    record = dict(metrics)
    agg_blocking = max(0, int(aggregated.get("blocking_count") or 0))
    raw_funnel = record.get("stage_funnel")
    if raw_funnel is not None:
        funnel = normalize_stage_funnel(raw_funnel)
        funnel["final_diff_bounded_blocking"] = agg_blocking
    else:
        funnel = default_stage_funnel(raw_results, final_blocking=agg_blocking)
    record["stage_funnel"] = funnel
    mode_val = record.get("verified_mode")
    if mode_val is None:
        mode_val = manifest.get("verified_mode")
    record["verified_mode"] = validate_verified_mode(mode_val)
    override = require_optional_bool(would_block_override,
                                     "would_block_override")
    cur_block = require_optional_bool(record.get("would_block_under_enforce"),
                                      "would_block_under_enforce")
    manifest_block = require_optional_bool(
        manifest.get("would_block_under_enforce"), "would_block_under_enforce")
    now_blocking = funnel["stage0_blocking"] > 0 or agg_blocking > 0
    if override is not None:
        record["would_block_under_enforce"] = bool(now_blocking or override)
    else:
        record["would_block_under_enforce"] = bool(now_blocking or
                                                   cur_block is True or
                                                   manifest_block is True)
    return record


def build_wave_metrics_record(
    manifest: Mapping[str, Any],
    raw_results: Sequence[Mapping[str, Any]],
    wall_clock_sec: float,
    *,
    recorded_at: str,
    change_key: str,
    stage_funnel: Mapping[str, Any] | None = None,
    verified_mode: str | None = None,
    would_block_under_enforce: bool | None = None,
) -> dict[str, Any]:
    """Builds a pure structured metrics record for a completed swarm wave."""
    agent_metrics: list[dict[str, Any]] = []
    for item in raw_results:
        findings = item.get("findings") or ()
        blocking_cnt = sum(
            1 for f in findings if isinstance(f, Mapping) and
            str(f.get("severity") or "").strip().lower() == "blocking")
        raw_cnt = item.get("finding_count")
        agent_metrics.append({
            "specialist": str(item.get("specialist") or ""),
            "role": str(item.get("role") or ""),
            "model": str(item.get("model") or ""),
            "duration_sec":
                round(float(item.get("duration_sec") or 0.0),
                      DURATION_ROUND_DIGITS),
            "checked_count": int(item.get("checked_count") or 0),
            "duplicate_count": int(item.get("duplicate_count") or 0),
            "finding_count":
                int(raw_cnt if raw_cnt is not None else len(findings)),
            "blocking_count": blocking_cnt,
        })
    sum_sec = round(
        sum(a["duration_sec"] for a in agent_metrics), DURATION_ROUND_DIGITS)
    wall = round(max(0.0, float(wall_clock_sec)), DURATION_ROUND_DIGITS)
    slowest = max(agent_metrics, key=lambda a: a["duration_sec"], default=None)
    speedup = round(sum_sec / wall, SPEEDUP_ROUND_DIGITS) if wall > 0 else 1.0
    funnel = (normalize_stage_funnel(stage_funnel) if stage_funnel is not None
              else default_stage_funnel(raw_results))
    mode = validate_verified_mode(
        verified_mode if verified_mode is not None else manifest.get(
            "verified_mode"))
    manifest_block = require_optional_bool(
        manifest.get("would_block_under_enforce"), "would_block_under_enforce")
    kwarg_block = require_optional_bool(
        would_block_under_enforce, "would_block_under_enforce")
    explicit_block = manifest_block if kwarg_block is None else kwarg_block
    default_block = (funnel["stage0_blocking"] > 0 or
                     funnel["final_diff_bounded_blocking"] > 0)
    return {
        "recorded_at": recorded_at,
        "change_key": change_key,
        "target_type": str(manifest.get("target_type") or ""),
        "target_id": str(manifest.get("target_id") or ""),
        "round_number": int(manifest.get("round_number") or 1),
        "review_scope": str(manifest.get("review_scope") or "full"),
        "previous_target_id": str(manifest.get("previous_target_id") or ""),
        "wall_clock_sec": wall,
        "sum_agent_sec": sum_sec,
        "parallel_speedup": speedup,
        "bottleneck_specialist": slowest["specialist"] if slowest else "none",
        "bottleneck_duration_sec": slowest["duration_sec"] if slowest else 0.0,
        "verified_mode": mode,
        "would_block_under_enforce": bool(default_block or explicit_block),
        "stage_funnel": funnel,
        "agents": agent_metrics,
    }


__all__ = [
    "DEFAULT_VERIFIED_MODE",
    "DURATION_ROUND_DIGITS",
    "SPEEDUP_ROUND_DIGITS",
    "STAGE_FUNNEL_KEYS",
    "VALID_VERIFIED_MODES",
    "build_stage_funnel",
    "build_wave_metrics_record",
    "count_blocking_findings",
    "default_stage_funnel",
    "finalize_metrics_record",
    "normalize_stage_funnel",
    "require_optional_bool",
    "validate_verified_mode",
]
