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
"""CLI and workflow post-wave aggregation, Stage 2 wiring, and artifact I/O."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
from typing import Any, Final

from commands.harness.ledger import get_harness_base_dir
from commands.harness.review_aggregation import (
    filter_and_aggregate_findings,
    render_review_swarm_markdown,
)
from commands.harness.review_gate_diff import (
    extract_manifest_diff_text,
    resolve_manifest_removed_lines,
)
from commands.harness.review_gate_metrics import build_stage_funnel
from commands.harness.review_gate_verifier import (
    apply_verifier_to_specialist_outputs_with_counts,
    build_manifest_commit_provider,
    normalize_stage1_outputs,
)
from commands.harness.review_history import (
    build_wave_metrics,
    persist_iteration_and_metrics,
)
from commands.harness.review_swarm_artifacts import (
    REPORT_MD_FILENAME,
    write_review_swarm_verdict_artifacts,
)
from commands.harness.review_swarm_status import (
    GERRIT_REVIEW_PAYLOAD_FILENAME as GERRIT_PAYLOAD_FILENAME,
    REVIEW_SWARM_SUBDIR,
    write_completed_swarm_status,
)
from commands.harness.review_targets import build_swarm_target_dir_name
from core.actor_policy import (
    ActorPolicy,
    REVIEW_VERDICT_GERRIT_FILENAME,
    resolve_expected_review_verdict_filename,
)
from lib.formal.receipt_schema import sanitize_target_id
from lib.formal.stage0_tree_checks_candidates import (
    IndexedBlockingCandidate,
    index_specialist_output_candidates,
)

JSON_INDENT_SPACES: Final[int] = 2


def persist_cli_aggregated_artifacts(
    result_payload: dict[str, Any],
    manifest: dict[str, Any],
    raw_outputs: list[dict[str, Any]],
    aggregated: dict[str, Any],
    metrics: dict[str, Any],
    *,
    actor_policy: ActorPolicy | None = None,
) -> None:
    """Writes report/payload artifacts and persists round history and telemetry."""
    raw_out = result_payload.get("output_dir")
    if isinstance(raw_out, Path):
        out_dir_str = str(raw_out)
    elif isinstance(raw_out, str) and raw_out.strip():
        out_dir_str = raw_out
    else:
        raise ValueError(
            "Invalid output_dir in result_payload: expected a non-empty "
            f"directory path, got {raw_out!r}. Pass a valid output_dir string "
            "or Path and retry."
        )
    out_dir_path = Path(out_dir_str)
    verdict_filename = resolve_expected_review_verdict_filename(actor_policy)
    cache_root = get_harness_base_dir() / REVIEW_SWARM_SUBDIR
    safe_id = build_swarm_target_dir_name(
        str(result_payload.get("target_id") or "HEAD"),
        target_type=(
            result_payload.get("target_type") or manifest.get("target_type")
        ),
        current_revision=(
            result_payload.get("current_revision")
            or manifest.get("current_revision")
        ),
    )
    default_cache_out = cache_root / safe_id
    report_md_path, verdict_json_path, verdict_filename = (
        write_review_swarm_verdict_artifacts(
            out_dir_path,
            aggregated,
            verdict_filename=verdict_filename,
            mirror_dir=default_cache_out,
        )
    )

    metrics_path = persist_iteration_and_metrics(
        out_dir_path, cache_root, manifest, raw_outputs, aggregated, metrics)
    result_payload["report_md_path"] = str(report_md_path)
    result_payload["verdict_filename"] = verdict_filename
    result_payload["verdict_json_path"] = str(verdict_json_path)
    if verdict_filename == REVIEW_VERDICT_GERRIT_FILENAME:
        result_payload["gerrit_json_path"] = str(verdict_json_path)
    result_payload["metrics_path"] = str(metrics_path)


def attach_cli_aggregation(
    result_payload: dict[str, Any],
    agg_from: str,
    changed_lines: dict[str, Any],
    *,
    actor_policy: ActorPolicy | None = None,
) -> None:
    """Loads specialist outputs from `agg_from`, writes artifacts, and attaches results."""
    raw_outputs = json.loads(Path(agg_from).read_text(encoding="utf-8"))
    bad_desc = (type(raw_outputs).__name__
                if not isinstance(raw_outputs, list) else next(
                    (f"element[{i}] of type {type(v).__name__}"
                     for i, v in enumerate(raw_outputs)
                     if not isinstance(v, dict)),
                    None,
                ))
    if bad_desc is not None:
        raise ValueError(
            f"Invalid specialist outputs in '{agg_from}': expected a JSON array "
            f"of specialist result objects, got {bad_desc}. Write a top-level "
            "JSON list ('[...]') matching SPECIALIST_OUTPUT_SCHEMA and retry.")
    raw_manifest_path = str(result_payload.get("manifest_path") or "").strip()
    manifest_path = Path(raw_manifest_path) if raw_manifest_path else None
    if manifest_path is not None and manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(
                f"Invalid manifest in '{manifest_path}': expected a JSON "
                f"object, got {type(manifest).__name__}. Regenerate "
                "diff_manifest.json as a JSON object ('{...}') and retry."
            )
    else:
        manifest = result_payload
    wall_clock_sec = max(
        (float(item.get("duration_sec") or 0.0) for item in raw_outputs),
        default=0.0,
    )
    metrics = build_wave_metrics(manifest, raw_outputs, wall_clock_sec)
    removed = resolve_manifest_removed_lines(manifest)
    aggregated = filter_and_aggregate_findings(
        raw_outputs,
        changed_lines,
        metrics=metrics,
        removed_lines_by_file=removed,
    )
    if str(result_payload.get("output_dir") or "").strip():
        persist_cli_aggregated_artifacts(
            result_payload,
            manifest,
            raw_outputs,
            aggregated,
            metrics,
            actor_policy=actor_policy,
        )
    result_payload["aggregated"] = aggregated
    result_payload["summary"] = (
        f"Aggregated {aggregated['total_findings']} diff-bounded finding(s) | "
        f"{aggregated['reuse_audit_line']} | {aggregated['error_audit_line']}")


def prepare_stage2_candidates(
    manifest: Mapping[str, Any],
    stage0_outputs: list[dict[str, Any]],
    raw_results: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], tuple[IndexedBlockingCandidate, ...],
           dict[str, list[int]]]:
    """Normalizes Stage 1 outputs and returns `(normalized, candidates, removed)`."""
    removed_lines = resolve_manifest_removed_lines(manifest)
    normalized = normalize_stage1_outputs(
        list(stage0_outputs) + list(raw_results),
        manifest.get("changed_lines_by_file") or {},
        removed_lines_by_file=removed_lines,
    )
    return (
        normalized,
        index_specialist_output_candidates(normalized),
        removed_lines,
    )


def apply_manifest_stage2_verification(
    manifest: Mapping[str, Any],
    normalized_outputs: list[dict[str, Any]],
    verifier_result: dict[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Applies Stage 2 verifier decisions backed by the manifest's Git provider."""
    provider, commit_sha = build_manifest_commit_provider(manifest)
    return apply_verifier_to_specialist_outputs_with_counts(
        normalized_outputs,
        verifier_result,
        indexed_candidates=indexed_candidates,
        commit_file_provider=provider,
        commit_sha=commit_sha,
        diff_text=extract_manifest_diff_text(manifest),
    )


def finalize_swarm_wave(
    output_dir: Path,
    cache_root: Path,
    manifest: dict[str, Any],
    status_doc: dict[str, Any],
    stage0_outputs: list[dict[str, Any]],
    raw_results: list[dict[str, Any]],
    normalized_outputs: list[dict[str, Any]],
    aggregated: dict[str, Any],
    stage2_counts: Mapping[str, int],
    wall_clock_sec: float,
    *,
    verdict_filename: str | None = None,
    actor_policy: ActorPolicy | None = None,
) -> tuple[Path, Path, Path, dict[str, Any]]:
    """Renders markdown once with telemetry, writes artifacts, and records history."""
    final_funnel = build_stage_funnel(
        stage0_outputs=stage0_outputs,
        stage1_raw_outputs=raw_results,
        stage1_normalized_outputs=normalized_outputs,
        stage2_counts=stage2_counts,
        final_diff_bounded_blocking=int(aggregated.get("blocking_count") or 0),
    )
    metrics = build_wave_metrics(
        manifest, raw_results, wall_clock_sec, stage_funnel=final_funnel)
    aggregated["markdown_report"] = render_review_swarm_markdown(
        aggregated["findings"],
        aggregated["reuse_audit_line"],
        aggregated["error_audit_line"],
        dropped_out_of_bounds=aggregated["dropped_out_of_bounds"],
        dropped_duplicates=aggregated["dropped_duplicates"],
        metrics=metrics,
    )
    report_md_path, verdict_json_path, _ = write_review_swarm_verdict_artifacts(
        output_dir,
        aggregated,
        verdict_filename=verdict_filename,
        actor_policy=actor_policy,
    )
    metrics_path = persist_iteration_and_metrics(
        output_dir, cache_root, manifest, raw_results, aggregated, metrics)
    write_completed_swarm_status(output_dir, status_doc, aggregated, metrics)
    return report_md_path, verdict_json_path, metrics_path, metrics


__all__ = [
    "GERRIT_PAYLOAD_FILENAME",
    "JSON_INDENT_SPACES",
    "REPORT_MD_FILENAME",
    "apply_manifest_stage2_verification",
    "attach_cli_aggregation",
    "finalize_swarm_wave",
    "persist_cli_aggregated_artifacts",
    "prepare_stage2_candidates",
]
