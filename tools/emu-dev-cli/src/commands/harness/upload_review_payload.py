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
"""Cached review-swarm payload verification for pre-upload guardrails."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from commands.harness.upload_segment_checks import PRE_UPLOAD_GATE_PREFIX
from core.actor_policy import (
    ActorPolicy,
    resolve_expected_review_verdict_filename,
)


def format_run_workflow_call(
    script_path: str,
    workflow_args: Mapping[str, Any],
) -> str:
    """Formats the `run_workflow` tool call snippet for CLI output and gate diagnostics."""
    return (
        f"run_workflow(ScriptPath={json.dumps(script_path, ensure_ascii=False)}, "
        f"Args={json.dumps(dict(workflow_args), ensure_ascii=False)})"
    )


def read_review_payload_finding_count(
    payload_path: Path,
    target_id: str,
    script_path: str,
    workflow_args: Mapping[str, Any],
) -> Tuple[Optional[int], Optional[str]]:
    """Reads unresolved finding count, failing closed on invalid JSON."""
    try:
        review_payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        workflow_call = format_run_workflow_call(script_path, workflow_args)
        return (
            None,
            f"{PRE_UPLOAD_GATE_PREFIX}: Failed to read or parse "
            f"review-swarm payload '{payload_path}' for commit '{target_id}' "
            f"({exc}). Wait for `{workflow_call}` "
            "to complete or re-run it before uploading.",
        )
    if not isinstance(review_payload, dict):
        return (
            None,
            f"{PRE_UPLOAD_GATE_PREFIX}: Invalid review-swarm payload format "
            f"in '{payload_path}' for commit '{target_id}' (expected a JSON "
            f"object, got {type(review_payload).__name__}).",
        )
    comments_map = review_payload.get("comments")
    if comments_map is None:
        return 0, None
    bad_comments = (type(comments_map).__name__
                    if not isinstance(comments_map, dict) else next(
                        (f"key '{k}' with value type {type(v).__name__}"
                         for k, v in comments_map.items()
                         if not isinstance(v, list)), None))
    if bad_comments is not None:
        return (
            None,
            f"{PRE_UPLOAD_GATE_PREFIX}: Invalid 'comments' field in "
            f"'{payload_path}' for commit '{target_id}' (got {bad_comments}).",
        )
    blocking_count = 0
    for items in comments_map.values():
        for item in items:
            if not isinstance(item, dict):
                blocking_count += 1
                continue
            raw_sev = str(
                item.get("severity") or ("blocking" if item.get(
                    "unresolved", True) else "warning")).strip().lower()
            if raw_sev == "blocking":
                blocking_count += 1
    return blocking_count, None


def verify_cached_review_payload(
    bundle: Dict[str, Any],
    repo_dir: Path,
    *,
    allow_findings: bool,
    actor_policy: Optional[ActorPolicy] = None,
) -> Tuple[bool, str]:
    """Evaluates review-swarm payload status for a prepared commit bundle."""
    out_dir = Path(bundle["output_dir"])
    verdict_filename = resolve_expected_review_verdict_filename(actor_policy)
    payload_path = out_dir / verdict_filename
    script_path = bundle["workflow_script_path"]
    workflow_args = bundle["workflow_args"]
    target_id = bundle["target_id"]
    subject = bundle.get("subject") or ""
    if not payload_path.is_file():
        workflow_call = format_run_workflow_call(script_path, workflow_args)
        return (
            False,
            f"{PRE_UPLOAD_GATE_PREFIX}:\n"
            f"  Local commit '{target_id}' ({subject}) in '{repo_dir}' has not "
            "been audited by the 8-Specialist Parallel Code-Review Swarm "
            "before uploading to Gerrit.\n"
            f"  Auto-prepared 8-specialist review-swarm bundle at: "
            f"{out_dir} (script: {script_path})\n"
            f"Next step: Execute `{workflow_call}` "
            "(or `aemu_prepare_review_swarm`), fix and amend any findings on "
            "HEAD, and re-run the upload command.",
        )
    finding_count, parse_err = read_review_payload_finding_count(
        payload_path, target_id, script_path, workflow_args)
    if parse_err is not None:
        return False, parse_err
    if (finding_count or 0) > 0 and not allow_findings:
        report_path = out_dir / "review_swarm_report.md"
        return (
            False,
            f"{PRE_UPLOAD_GATE_PREFIX}:\n"
            f"  Local commit '{target_id}' ({subject}) has {finding_count} "
            f"unresolved review-swarm finding(s) in {report_path}.\n"
            "Next step: Address the findings, amend the commit, re-run the "
            "review-swarm on the amended HEAD commit, or set "
            "`AEMU_ALLOW_REVIEW_FINDINGS=1` under ADVISORY mode.",
        )
    return (
        True,
        f"Verified 8-Specialist Parallel Code-Review Swarm audit for HEAD "
        f"commit '{target_id}' (0 blocking findings)",
    )


__all__ = [
    "format_run_workflow_call",
    "read_review_payload_finding_count",
    "verify_cached_review_payload",
]
