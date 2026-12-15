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

"""Per-CL iteration feedback history and per-agent timing metrics for Review Swarm."""

from collections.abc import Mapping
from datetime import datetime, timezone
import difflib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from commands.harness.review_aggregation import SHORT_ID_DISPLAY_LEN
from commands.harness.review_gate_diff import (
    compute_removed_lines_delta,
    extract_all_removed_lines,
    extract_diff_spans_map,
    extract_manifest_diff_text,
    filter_unified_diff_to_lines,
)
from commands.harness.review_gate_metrics import (
    DURATION_ROUND_DIGITS as DURATION_ROUND_DIGITS,
    SPEEDUP_ROUND_DIGITS as SPEEDUP_ROUND_DIGITS,
    build_wave_metrics_record,
    finalize_metrics_record,
)
from commands.harness.review_gate_schema import (
    COMMIT_MSG_FILE,
    parse_pos_line,
    resolve_repo_rel_path,
)
from commands.harness.review_targets import (
    atomic_write_text,
    parse_unified_diff_hunk_entries,
    serialize_changed_lines,
)
from lib.formal.anchors import FileDiffLineSpans
from lib.formal.receipt_schema import sanitize_target_id
from lib.gerrit_api import COMMIT_CHANGE_ID_RE

HISTORY_SUBDIR: str = "history"
METRICS_JSONL_FILENAME: str = "metrics.jsonl"
METRICS_REPORT_FILENAME: str = "review_swarm_metrics.json"
INCREMENTAL_PASS_MODEL: str = "flash"
MAX_STORED_ITERATIONS: int = 10
RECENT_METRICS_DEFAULT_LIMIT: int = 5
JSONL_FILE_MODE: int = 0o644


def extract_change_key(target_manifest: Dict[str, Any]) -> str:
    """Derives a stable cross-patchset cache key from `Change-Id` or CL number."""
    commit_msg = str(target_manifest.get("commit_message") or "")
    cid_match = COMMIT_CHANGE_ID_RE.search(commit_msg)
    if cid_match:
        return cid_match.group(1)
    target_type = str(target_manifest.get("target_type") or "commit")
    target_id = str(target_manifest.get("target_id") or "HEAD")
    return f"{sanitize_target_id(target_type)}_{sanitize_target_id(target_id)}"


def load_iteration_history(change_key: str, cache_root: Path) -> Dict[str, Any]:
    """Loads persisted pass-by-pass specialist feedback for `change_key`."""
    history_path = cache_root / HISTORY_SUBDIR / f"{change_key}.json"
    if not history_path.is_file():
        return {"change_key": change_key, "iterations": []}
    try:
        parsed = json.loads(history_path.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return {"change_key": change_key, "iterations": []}
    if not isinstance(parsed, dict) or not isinstance(parsed.get("iterations"), list):
        return {"change_key": change_key, "iterations": []}
    return parsed


def _diff_single_file_entries(
    path: str,
    prev_list: List[Tuple[int, str]],
    curr_list: List[Tuple[int, str]],
) -> Tuple[Set[int], str]:
    """Computes modified Commit-N line numbers and an interdiff snippet for one file."""
    matcher = difflib.SequenceMatcher(
        None,
        [op for _, op in prev_list],
        [op for _, op in curr_list],
        autojunk=False,
    )
    touched_lines: Set[int] = set()
    snippet_lines: List[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        snippet_lines.extend(f"- [prev] {prev_list[i][1]}" for i in range(i1, i2))
        snippet_lines.extend(
            f"+ [L{curr_list[j][0]}] {curr_list[j][1]}" for j in range(j1, j2)
        )
        touched_lines.update(curr_list[j][0] for j in range(j1, j2))
        if tag == "delete" and curr_list:
            anchor_idx = min(j1, len(curr_list) - 1)
            touched_lines.add(curr_list[anchor_idx][0])
    if not snippet_lines:
        return touched_lines, ""
    return touched_lines, f"--- prev/{path}\n+++ curr/{path}\n" + "\n".join(snippet_lines)


def _resolve_shifted_finding_line(
    file_path: str,
    old_line: int,
    prev_entries: Dict[str, List[Tuple[int, str]]],
    curr_entries: Dict[str, List[Tuple[int, str]]],
    curr_path: Optional[str] = None,
) -> Optional[int]:
    """Maps a prior finding line number forward across line shifts in `curr_entries`."""
    curr_list = curr_entries.get(curr_path or file_path) or []
    curr_map = dict(curr_list)
    prev_raw = dict(prev_entries.get(file_path) or []).get(old_line)
    if not prev_raw:
        return old_line if old_line in curr_map else None
    if curr_map.get(old_line) == prev_raw:
        return old_line
    for curr_ln, curr_raw in curr_list:
        if curr_raw == prev_raw:
            return curr_ln
    return None


def _iter_prior_feedback_items(prev_entry: Mapping[str, Any]) -> List[Dict[str, Any]]:
    feedback_map = prev_entry.get("specialist_feedback") or {}
    if not isinstance(feedback_map, Mapping):
        return []
    return [
        item
        for findings in feedback_map.values() if isinstance(findings, list)
        for item in findings if isinstance(item, dict)
    ]


def _collect_prior_unresolved_lines(
    prev_entry: Dict[str, Any],
    prev_entries: Dict[str, List[Tuple[int, str]]],
    curr_entries: Dict[str, List[Tuple[int, str]]],
) -> Dict[str, Set[int]]:
    """Collects still-present post-image lines that had findings in the prior pass."""
    mapped: Dict[str, Set[int]] = {}
    for item in _iter_prior_feedback_items(prev_entry):
        if str(item.get("side") or "").strip().upper() == "PARENT":
            continue
        norm_path = resolve_repo_rel_path(str(item.get("file") or ""), prev_entries, curr_entries)
        ln = parse_pos_line(item.get("line"))
        if not norm_path or norm_path == COMMIT_MSG_FILE or ln is None:
            continue
        resolved = _resolve_shifted_finding_line(norm_path, ln, prev_entries, curr_entries)
        if resolved is not None:
            mapped.setdefault(norm_path, set()).add(resolved)
    return mapped


def _matching_deletion_hunk_lines(
    span: FileDiffLineSpans,
    anchor: int,
) -> Set[int]:
    """Returns `pre_removed_lines` from the hunk(s) anchored at `anchor`."""
    exact: Set[int] = set()
    trailing: Set[int] = set()
    for hunk in span.hunks:
        if not hunk.pre_removed_lines:
            continue
        if hunk.new_count == 0:
            if anchor == max(1, hunk.new_start):
                exact.update(hunk.pre_removed_lines)
        elif hunk.new_start <= anchor < hunk.new_start + hunk.new_count:
            exact.update(hunk.pre_removed_lines)
        elif anchor == hunk.new_start + hunk.new_count:
            trailing.update(hunk.pre_removed_lines)
    return exact or trailing


def _collect_prior_unresolved_parent_lines(
    prev_entry: Mapping[str, Any],
    full_diff: str,
    prev_entries: Optional[Dict[str, List[Tuple[int, str]]]] = None,
    curr_entries: Optional[Dict[str, List[Tuple[int, str]]]] = None,
) -> Dict[str, Set[int]]:
    """Retains still-removed parent-image lines for prior unresolved findings."""
    spans = extract_diff_spans_map(full_diff)
    if not spans:
        return {}
    old_to_canon = {
        sp.old_path: path for path, sp in spans.items()
        if sp.old_path and sp.old_path != path and sp.old_path not in spans
    }
    p_entries = (
        parse_unified_diff_hunk_entries(str(prev_entry.get("full_diff_text") or ""))
        if prev_entries is None else prev_entries
    )
    c_entries = (
        parse_unified_diff_hunk_entries(full_diff)
        if curr_entries is None else curr_entries
    )
    mapped: Dict[str, Set[int]] = {}
    for item in _iter_prior_feedback_items(prev_entry):
        norm_path = resolve_repo_rel_path(str(item.get("file") or ""), spans, old_to_canon)
        ln = parse_pos_line(item.get("line"))
        if not norm_path or norm_path == COMMIT_MSG_FILE or ln is None:
            continue
        canon = old_to_canon.get(norm_path, norm_path)
        span = spans.get(canon)
        if span is None:
            continue
        is_parent = str(item.get("side") or "").strip().upper() == "PARENT"
        if (is_parent or span.is_deletion) and ln in span.pre_removed_lines:
            mapped.setdefault(canon, set()).add(ln)
            continue
        if is_parent or span.is_deletion or not span.pre_removed_lines:
            continue
        prev_key = canon if canon in p_entries else norm_path
        resolved = _resolve_shifted_finding_line(
            prev_key, ln, p_entries, c_entries, curr_path=canon
        )
        if resolved is None or resolved in span.post_added_lines:
            continue
        if any(cln == resolved and txt.startswith("-") for cln, txt in c_entries.get(canon) or ()):
            hunk_removed = _matching_deletion_hunk_lines(span, resolved)
            if hunk_removed:
                mapped.setdefault(canon, set()).update(hunk_removed)
    return mapped


def _select_prior_baseline(
    iterations: List[Dict[str, Any]],
    current_key_tuple: Tuple[str, str],
) -> Optional[Dict[str, Any]]:
    """Selects the most recent iteration preceding `current_key_tuple`."""
    for entry in reversed(iterations):
        entry_tuple = (str(entry.get("target_id") or ""), str(entry.get("current_revision") or ""))
        if entry_tuple != current_key_tuple:
            return entry
    return None


def _compute_interdiff_summary(
    prev_entry: Dict[str, Any],
    full_diff: str,
) -> Tuple[Dict[str, List[int]], str]:
    """Computes effective allowlist lines and unified interdiff text from `prev_entry`."""
    prev_entries = parse_unified_diff_hunk_entries(str(prev_entry.get("full_diff_text") or ""))
    curr_entries = parse_unified_diff_hunk_entries(full_diff)
    effective_lines = _collect_prior_unresolved_lines(prev_entry, prev_entries, curr_entries)
    interdiff_blocks: List[str] = []
    for path in sorted(set(prev_entries) | set(curr_entries)):
        touched, snippet = _diff_single_file_entries(
            path, prev_entries.get(path) or [], curr_entries.get(path) or []
        )
        if touched:
            effective_lines.setdefault(path, set()).update(touched)
        if snippet:
            interdiff_blocks.append(snippet)
    prev_short = str(prev_entry.get("target_id") or "")[:SHORT_ID_DISPLAY_LEN]
    interdiff_text = (
        "\n\n".join(interdiff_blocks)
        if interdiff_blocks
        else f"(No code diff lines changed relative to previous pass {prev_short}.)"
    )
    return serialize_changed_lines(effective_lines), interdiff_text


def apply_incremental_history(
    target_manifest: Dict[str, Any],
    cache_root: Path,
    force_full: bool = False,
) -> Dict[str, Any]:
    """Enriches `target_manifest` with round metadata, interdiff, and prior feedback."""
    enriched = dict(target_manifest)
    change_key = extract_change_key(enriched)
    full_diff = extract_manifest_diff_text(enriched)
    enriched["change_key"] = change_key
    enriched["full_diff_text"] = full_diff

    history = load_iteration_history(change_key, cache_root)
    curr_tuple = (str(enriched.get("target_id") or ""), str(enriched.get("current_revision") or ""))
    prev_entry = None if force_full else _select_prior_baseline(history["iterations"], curr_tuple)
    if prev_entry is None:
        enriched["round_number"] = 1
        enriched["review_scope"] = "full"
        enriched["prior_specialist_feedback"] = {}
        if enriched.get("removed_lines_by_file") is None:
            all_removed = extract_all_removed_lines(full_diff)
            if all_removed:
                enriched["removed_lines_by_file"] = all_removed
        return enriched

    changed_map, interdiff_text = _compute_interdiff_summary(prev_entry, full_diff)
    prev_full_diff = str(prev_entry.get("full_diff_text") or "")
    removed_map = compute_removed_lines_delta(prev_full_diff, full_diff)
    for path, lines in _collect_prior_unresolved_parent_lines(prev_entry, full_diff).items():
        removed_map[path] = sorted(set(removed_map.get(path) or ()) | lines)
    scoped_diff = filter_unified_diff_to_lines(
        full_diff, changed_map, removed_lines_by_file=removed_map
    )
    enriched["round_number"] = int(prev_entry.get("round_number") or 1) + 1
    enriched["review_scope"] = "incremental"
    enriched["previous_target_id"] = str(prev_entry.get("target_id") or "")
    enriched["commit_msg_changed"] = str(prev_entry.get("commit_message") or "") != str(
        enriched.get("commit_message") or ""
    )
    enriched["prior_specialist_feedback"] = prev_entry.get("specialist_feedback") or {}
    enriched["changed_lines_by_file"] = changed_map
    enriched["removed_lines_by_file"] = removed_map
    enriched["interdiff_text"] = interdiff_text
    enriched["diff_text"] = scoped_diff
    return enriched


def build_wave_metrics(
    manifest: Dict[str, Any],
    raw_results: List[Dict[str, Any]],
    wall_clock_sec: float,
    *,
    stage_funnel: Optional[Mapping[str, Any]] = None,
    verified_mode: Optional[str] = None,
    would_block_under_enforce: Optional[bool] = None,
) -> Dict[str, Any]:
    """Builds structured per-agent timing and count metrics for a completed swarm run."""
    return build_wave_metrics_record(
        manifest,
        raw_results,
        wall_clock_sec,
        recorded_at=datetime.now(timezone.utc).isoformat(),
        change_key=str(manifest.get("change_key") or extract_change_key(manifest)),
        stage_funnel=stage_funnel,
        verified_mode=verified_mode,
        would_block_under_enforce=would_block_under_enforce,
    )


def _append_metrics_jsonl(jsonl_path: Path, line_text: str) -> None:
    """Appends one UTF-8 JSON line to `jsonl_path` in a single atomic `O_APPEND` write."""
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    payload_bytes = line_text.encode("utf-8")
    fd = os.open(str(jsonl_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, JSONL_FILE_MODE)
    try:
        os.write(fd, payload_bytes)
    finally:
        os.close(fd)


def _extract_accepted_specialist_feedback(
    raw_results: List[Dict[str, Any]],
    aggregated: Dict[str, Any],
) -> Dict[str, List[Dict[str, Any]]]:
    """Groups diff-accepted normalized findings by specialist for future passes."""
    specialist_feedback: Dict[str, List[Dict[str, Any]]] = {
        spec_name: []
        for res in raw_results
        if isinstance(res, dict) and (spec_name := str(res.get("specialist") or "").strip())
    }
    for finding in aggregated.get("findings") or []:
        spec_name = str(finding.get("specialist") or "").strip()
        if spec_name:
            specialist_feedback.setdefault(spec_name, []).append(finding)
    return specialist_feedback


def persist_iteration_and_metrics(
    output_dir: Path,
    cache_root: Path,
    manifest: Dict[str, Any],
    raw_results: List[Dict[str, Any]],
    aggregated: Dict[str, Any],
    metrics: Dict[str, Any],
    *,
    would_block_override: Optional[bool] = None,
) -> Path:
    """Atomically writes per-run metrics, JSONL telemetry, and per-CL feedback history."""
    record = finalize_metrics_record(
        manifest,
        raw_results,
        aggregated,
        metrics,
        would_block_override=would_block_override,
    )
    metrics_path = output_dir / METRICS_REPORT_FILENAME
    atomic_write_text(metrics_path, json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    _append_metrics_jsonl(
        cache_root / METRICS_JSONL_FILENAME,
        json.dumps(record, ensure_ascii=False) + "\n",
    )

    change_key = str(manifest.get("change_key") or extract_change_key(manifest))
    history = load_iteration_history(change_key, cache_root)
    curr_tuple = (str(manifest.get("target_id") or ""), str(manifest.get("current_revision") or ""))
    prior_entries = [
        item
        for item in history["iterations"]
        if (str(item.get("target_id") or ""), str(item.get("current_revision") or "")) != curr_tuple
    ]
    prior_entries.append({
        "recorded_at": metrics["recorded_at"],
        "round_number": int(manifest.get("round_number") or 1),
        "target_id": str(manifest.get("target_id") or ""),
        "current_revision": str(manifest.get("current_revision") or ""),
        "commit_message": str(manifest.get("commit_message") or ""),
        "full_diff_text": extract_manifest_diff_text(manifest),
        "total_findings": int(aggregated.get("total_findings") or 0),
        "wall_clock_sec": metrics["wall_clock_sec"],
        "specialist_feedback": _extract_accepted_specialist_feedback(raw_results, aggregated),
    })
    history["iterations"] = prior_entries[-MAX_STORED_ITERATIONS:]
    history_path = cache_root / HISTORY_SUBDIR / f"{change_key}.json"
    atomic_write_text(history_path, json.dumps(history, indent=2, ensure_ascii=False) + "\n")
    return metrics_path


def load_recent_swarm_metrics(
    cache_root: Path,
    limit: int = RECENT_METRICS_DEFAULT_LIMIT,
) -> List[Dict[str, Any]]:
    """Loads up to `limit` most recent swarm metric entries from `metrics.jsonl`."""
    jsonl_path = cache_root / METRICS_JSONL_FILENAME
    if not jsonl_path.is_file():
        return []
    raw_lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: List[Dict[str, Any]] = []
    for line in raw_lines[-max(1, limit) :]:
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
    return entries
