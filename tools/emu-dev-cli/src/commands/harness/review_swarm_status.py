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

"""Live progress tracking and completed result discovery for Review Swarm runs.

Bridges `emu-dev-cli harness review-swarm` / `run_review_swarm_workflow.py` and the
Fast Gerrit Web UI (`commands.gerrit.ui_server`) via `review_swarm_status.json` plus
backwards-compatible fallback to `review_swarm_metrics.json` & `gerrit_review_payload.json`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import stat
from typing import Any

from commands.harness.formal_receipt_status import (
    FORMAL_PROOF_RECEIPT_FILENAME,
    attach_formal_receipt_fields,
    build_receipt_only_swarm_status,
    has_usable_revision_slug,
    is_contained_dir,
    is_hex_revision_slug,
    load_matching_formal_proof_receipt,
)
from commands.harness.ledger import get_harness_base_dir
from commands.harness.review_history import METRICS_REPORT_FILENAME
from commands.harness.review_targets import atomic_write_text
from core.actor_policy import (
    ActorPolicy,
    REVIEW_VERDICT_GERRIT_FILENAME,
    REVIEW_VERDICT_LOCAL_FILENAME,
    resolve_expected_review_verdict_filename,
)
from lib.formal.receipt_schema import sanitize_target_id
from lib.path_utils import read_json_dict

REVIEW_SWARM_SUBDIR: str = "review-swarm"
SWARM_STATUS_FILENAME: str = "review_swarm_status.json"
GERRIT_REVIEW_PAYLOAD_FILENAME: str = REVIEW_VERDICT_GERRIT_FILENAME
DIFF_MANIFEST_FILENAME: str = "diff_manifest.json"
ACTIVE_SWARM_STALE_SEC: float = 600.0
RECENT_PREP_PRESERVE_SEC: float = 180.0
INLINE_CATEGORY_PREFIX_RE: re.Pattern[str] = re.compile(r"^\[([^\]]+)\]\s*(.*)$", re.DOTALL)


def _utc_now(now_dt: datetime | None = None) -> datetime:
    """Returns timezone-aware UTC `now_dt` or current UTC clock."""
    return now_dt if now_dt is not None else datetime.now(timezone.utc)


def _parse_iso_utc(raw_value: Any) -> datetime | None:
    """Parses an ISO-8601 timestamp string into a UTC-aware `datetime`."""
    text = str(raw_value or "").strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _preserve_recent_started_at(
    status_path: Path, now: datetime, max_age_sec: float
) -> str | None:
    """Preserves `started_at` when an in-flight swarm was queued moments earlier."""
    existing = read_json_dict(status_path)
    if not existing or existing.get("state") != "running":
        return None
    started_dt = _parse_iso_utc(existing.get("started_at"))
    if started_dt is None:
        return None
    age_sec = max(0.0, (now - started_dt).total_seconds())
    return str(existing["started_at"]) if age_sec <= max_age_sec else None


def _write_running_swarm_status(
    output_dir: Path,
    target_manifest: dict[str, Any],
    specialists: list[dict[str, Any]],
    *,
    phase: str,
    agent_status: str,
    preserve_window_sec: float,
    preserve_phase: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Builds and atomically writes an active-phase `review_swarm_status.json`."""
    now = _utc_now()
    now_iso = now.isoformat()
    status_path = output_dir / SWARM_STATUS_FILENAME
    preserved_start = _preserve_recent_started_at(status_path, now, preserve_window_sec)
    effective_phase = preserve_phase if preserved_start and preserve_phase else phase
    status_doc: dict[str, Any] = {
        "state": "running",
        "phase": effective_phase,
        "target_type": str(target_manifest.get("target_type") or ""),
        "target_id": str(target_manifest.get("target_id") or ""),
        "current_revision": str(target_manifest.get("current_revision") or ""),
        "subject": str(target_manifest.get("subject") or ""),
        "round_number": int(target_manifest.get("round_number") or 1),
        "review_scope": str(target_manifest.get("review_scope") or "full"),
        "total_specialists": len(specialists),
        "completed_specialists": 0,
        "started_at": preserved_start or now_iso,
        "updated_at": now_iso,
        "agents": [
            {
                "specialist": str(spec.get("name") or ""),
                "role": str(spec.get("role") or ""),
                "model": str(spec.get("model") or ""),
                "status": agent_status,
                "duration_sec": None,
                "finding_count": None,
            }
            for spec in specialists
        ],
    }
    atomic_write_text(status_path, json.dumps(status_doc, indent=2, ensure_ascii=False) + "\n")
    return status_path, status_doc


def write_initial_swarm_status(
    output_dir: Path,
    target_manifest: dict[str, Any],
    specialists: list[dict[str, Any]],
    phase: str = "queued",
) -> Path:
    """Writes `review_swarm_status.json` when a Review Swarm bundle is prepared."""
    status_path, _ = _write_running_swarm_status(
        output_dir,
        target_manifest,
        specialists,
        phase=phase,
        agent_status="queued",
        preserve_window_sec=RECENT_PREP_PRESERVE_SEC,
        preserve_phase="preparing",
    )
    return status_path


def write_auditing_swarm_status(
    output_dir: Path,
    target_manifest: dict[str, Any],
    specialists: list[dict[str, Any]],
) -> dict[str, Any]:
    """Marks all specialists as `running` when Wave 1 parallel execution begins."""
    _, status_doc = _write_running_swarm_status(
        output_dir,
        target_manifest,
        specialists,
        phase="auditing",
        agent_status="running",
        preserve_window_sec=ACTIVE_SWARM_STALE_SEC,
    )
    return status_doc


def record_specialist_completion(
    output_dir: Path,
    status_doc: dict[str, Any],
    spec_output: dict[str, Any],
) -> None:
    """Updates `review_swarm_status.json` as each individual specialist completes."""
    spec_name = str(spec_output.get("specialist") or "")
    findings = spec_output.get("findings") or []
    raw_cnt = spec_output.get("finding_count")
    finding_count = int(raw_cnt if raw_cnt is not None else len(findings))
    for entry in status_doc.get("agents") or []:
        if entry.get("specialist") == spec_name:
            entry["status"] = "done"
            entry["duration_sec"] = spec_output.get("duration_sec")
            entry["finding_count"] = finding_count
    done_cnt = sum(1 for a in (status_doc.get("agents") or []) if a.get("status") == "done")
    status_doc["completed_specialists"] = done_cnt
    status_doc["updated_at"] = _utc_now().isoformat()
    atomic_write_text(
        output_dir / SWARM_STATUS_FILENAME,
        json.dumps(status_doc, indent=2, ensure_ascii=False) + "\n",
    )


def write_completed_swarm_status(
    output_dir: Path,
    status_doc: dict[str, Any],
    aggregated: dict[str, Any],
    metrics: dict[str, Any],
) -> None:
    """Persists final Wave 2 completion state, findings, and timing telemetry."""
    now_iso = _utc_now().isoformat()
    agents = [{**item, "status": "done"} for item in (metrics.get("agents") or [])]
    completed_doc = {
        **status_doc,
        "state": "completed",
        "phase": "completed",
        "completed_at": now_iso,
        "updated_at": now_iso,
        "total_specialists": len(agents),
        "completed_specialists": len(agents),
        "wall_clock_sec": metrics.get("wall_clock_sec", 0.0),
        "parallel_speedup": metrics.get("parallel_speedup", 1.0),
        "total_findings": int(aggregated.get("total_findings") or 0),
        "reuse_audit_line": str(aggregated.get("reuse_audit_line") or ""),
        "error_audit_line": str(aggregated.get("error_audit_line") or ""),
        "findings": list(aggregated.get("findings") or []),
        "agents": agents,
    }
    atomic_write_text(
        output_dir / SWARM_STATUS_FILENAME,
        json.dumps(completed_doc, indent=2, ensure_ascii=False) + "\n",
    )


def _extract_findings_from_gerrit_payload(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Extracts structured findings from a saved `gerrit_review_payload.json`."""
    if not payload or not isinstance(payload.get("comments"), dict):
        return []
    findings: list[dict[str, Any]] = []
    for file_path, items in payload["comments"].items():
        if not isinstance(items, list):
            continue
        for raw_item in items:
            if not isinstance(raw_item, dict):
                continue
            findings.append(_parse_single_payload_comment(str(file_path), raw_item))
    return findings


def _parse_single_payload_comment(file_path: str, raw_item: dict[str, Any]) -> dict[str, Any]:
    """Parses category, body text, and `Suggested fix:` from one Gerrit payload comment."""
    raw_msg = str(raw_item.get("message") or "").strip()
    body_part, _, fix_part = raw_msg.partition("\n\nSuggested fix:\n")
    cat_match = INLINE_CATEGORY_PREFIX_RE.match(body_part)
    category = cat_match.group(1) if cat_match else "review"
    clean_body = cat_match.group(2).strip() if cat_match else body_part
    return {
        "file": file_path,
        "line": int(raw_item.get("line") or 1),
        "category": category,
        "severity": "blocking" if raw_item.get("unresolved", True) else "warning",
        "message": clean_body,
        "suggested_fix": fix_part.strip(),
    }


def _latest_dir_mtime(swarm_dir: Path) -> float:
    """Returns the latest mtime across status, metrics, or manifest files in `swarm_dir`."""
    mtimes: list[float] = []
    for fname in (
        SWARM_STATUS_FILENAME,
        METRICS_REPORT_FILENAME,
        DIFF_MANIFEST_FILENAME,
        FORMAL_PROOF_RECEIPT_FILENAME,
    ):
        try:
            st = (swarm_dir / fname).lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            mtimes.append(st.st_mtime)
    return max(mtimes) if mtimes else swarm_dir.lstat().st_mtime


def _has_required_file(directory: Path, required_file: str | None) -> bool:
    """Returns True when `required_file` is unset or exists as a file inside `directory`."""
    if not required_file:
        return True
    candidate = directory / required_file
    return not candidate.is_symlink() and candidate.is_file()


def _doc_matches_cl_id(
    doc: dict[str, Any] | None, cl_id: str, *, require_explicit: bool = False
) -> bool:
    """Returns True when `doc` is not owned by a different CL `target_id`."""
    if not isinstance(doc, dict):
        return False
    raw_target = str(doc.get("target_id") or "").strip()
    if raw_target:
        return raw_target == cl_id
    return not require_explicit


def _legacy_dir_matches_revision(legacy_dir: Path, raw_rev: str) -> bool:
    """Returns True when `legacy_dir`'s status file explicitly records `raw_rev`."""
    status_doc = read_json_dict(legacy_dir / SWARM_STATUS_FILENAME)
    if not isinstance(status_doc, dict):
        return False
    recorded = str(status_doc.get("current_revision") or "").strip().lower()
    return bool(recorded) and recorded == raw_rev.lower()


def resolve_swarm_dir_for_cl(
    cl_number: str | int,
    current_revision: str = "",
    cache_root: Path | None = None,
    *,
    required_file: str | None = None,
) -> Path | None:
    """Finds the best-matching CL-scoped `review-swarm` directory for `cl_number`."""
    root = cache_root if cache_root is not None else (get_harness_base_dir() / REVIEW_SWARM_SUBDIR)
    if not root.is_dir():
        return None
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        return None
    safe_cl = sanitize_target_id(str(cl_number).strip())
    raw_rev = (current_revision or "").strip()
    if raw_rev:
        if not has_usable_revision_slug(raw_rev):
            return None
        candidate = root / f"{safe_cl}_{sanitize_target_id(raw_rev)}"
        if is_contained_dir(candidate, resolved_root) and _has_required_file(
            candidate, required_file
        ):
            return candidate
        # Accept legacy unversioned `{safe_cl}` only when its status records `raw_rev`.
        legacy = root / safe_cl
        if (
            is_contained_dir(legacy, resolved_root)
            and _has_required_file(legacy, required_file)
            and _legacy_dir_matches_revision(legacy, raw_rev)
        ):
            return legacy
        return None
    matches = [
        entry
        for entry in root.iterdir()
        if (entry.name == safe_cl or entry.name.startswith(f"{safe_cl}_"))
        and is_contained_dir(entry, resolved_root)
        and _has_required_file(entry, required_file)
    ]
    return max(matches, key=_latest_dir_mtime) if matches else None


def _resolve_verdict_file(
    swarm_dir: Path, actor_policy: ActorPolicy | None, allow_alternate: bool
) -> tuple[str, bool]:
    """Returns `(verdict_filename, exists)` for `actor_policy`, or the alternate verdict."""
    expected = resolve_expected_review_verdict_filename(actor_policy)
    has_expected = _has_required_file(swarm_dir, expected)
    if has_expected or not allow_alternate:
        return expected, has_expected
    alternate = (
        REVIEW_VERDICT_LOCAL_FILENAME
        if expected == REVIEW_VERDICT_GERRIT_FILENAME
        else REVIEW_VERDICT_GERRIT_FILENAME
    )
    if _has_required_file(swarm_dir, alternate):
        return alternate, True
    return expected, False


def _build_completed_fallback(
    swarm_dir: Path, cl_id: str, metrics: dict[str, Any], verdict_filename: str, has_payload: bool
) -> dict[str, Any]:
    """Reconstructs a normalized completed status dict from `review_swarm_metrics.json`."""
    payload = read_json_dict(swarm_dir / verdict_filename) if has_payload else None
    findings = _extract_findings_from_gerrit_payload(payload)
    agents = [{**item, "status": "done"} for item in (metrics.get("agents") or [])]
    return {
        "state": "completed",
        "phase": "completed",
        "target_id": str(metrics.get("target_id") or cl_id),
        "round_number": int(metrics.get("round_number") or 1),
        "review_scope": str(metrics.get("review_scope") or "full"),
        "completed_at": str(metrics.get("recorded_at") or ""),
        "total_specialists": len(agents),
        "completed_specialists": len(agents),
        "wall_clock_sec": metrics.get("wall_clock_sec", 0.0),
        "parallel_speedup": metrics.get("parallel_speedup", 1.0),
        "total_findings": len(findings),
        "findings": findings,
        "agents": agents,
        "verdict_filename": verdict_filename,
        "has_review_payload": has_payload,
    }


def read_cl_swarm_status(
    cl_number: str | int,
    current_revision: str = "",
    cache_root: Path | None = None,
    now_dt: datetime | None = None,
    *,
    actor_policy: ActorPolicy | None = None,
    allow_alternate: bool = False,
) -> dict[str, Any] | None:
    """Reads live or completed Review Swarm telemetry for `cl_number` from disk."""
    cl_id = str(cl_number).strip()
    root = cache_root if cache_root is not None else (get_harness_base_dir() / REVIEW_SWARM_SUBDIR)
    raw_rev = (current_revision or "").strip()
    sha_fallback = (
        root / sanitize_target_id(raw_rev)
        if is_hex_revision_slug(raw_rev)
        else None
    )
    swarm_dir = resolve_swarm_dir_for_cl(
        cl_id, current_revision=current_revision, cache_root=root
    )
    if swarm_dir is None:
        if sha_fallback is None:
            return None
        formal_receipt = load_matching_formal_proof_receipt(
            sha_fallback, root, raw_rev
        )
        if formal_receipt is not None:
            return build_receipt_only_swarm_status(
                cl_id, raw_rev, formal_receipt, has_review_payload=False
            )
        return None
    now = _utc_now(now_dt)
    raw_status = read_json_dict(swarm_dir / SWARM_STATUS_FILENAME)
    status_doc = raw_status if _doc_matches_cl_id(raw_status, cl_id) else None
    raw_metrics = read_json_dict(swarm_dir / METRICS_REPORT_FILENAME)
    metrics_doc = raw_metrics if _doc_matches_cl_id(raw_metrics, cl_id) else None
    verdict_filename, has_payload = _resolve_verdict_file(swarm_dir, actor_policy, allow_alternate)
    verdict = {"verdict_filename": verdict_filename, "has_review_payload": has_payload}
    formal_receipt = load_matching_formal_proof_receipt(
        swarm_dir, root, raw_rev, fallback_dir=sha_fallback
    )

    if status_doc and status_doc.get("state") == "running":
        started_dt = _parse_iso_utc(status_doc.get("started_at"))
        elapsed_sec = round(max(0.0, (now - started_dt).total_seconds()), 1) if started_dt else 0.0
        if elapsed_sec <= ACTIVE_SWARM_STALE_SEC:
            return attach_formal_receipt_fields(
                {**status_doc, "elapsed_sec": elapsed_sec, **verdict},
                formal_receipt,
            )
    if status_doc and status_doc.get("state") == "completed":
        return attach_formal_receipt_fields(
            {**status_doc, **verdict}, formal_receipt
        )
    if metrics_doc is not None:
        return attach_formal_receipt_fields(
            _build_completed_fallback(swarm_dir, cl_id, metrics_doc, verdict_filename, has_payload),
            formal_receipt,
        )
    if formal_receipt is not None:
        receipt_only = build_receipt_only_swarm_status(
            cl_id, raw_rev, formal_receipt, has_review_payload=has_payload
        )
        return {**receipt_only, "verdict_filename": verdict_filename}
    return None
