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

"""Deterministic diff-boundary filtering, deduplication, and payload rendering."""

from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from commands.harness.review_gate_schema import (
    COMMIT_MSG_FILE,
    SEVERITY_RANK,
    normalize_line_map,
    normalize_repo_rel_path,
    parse_pos_line,
    resolve_repo_rel_path,
)
from lib.formal.stage0_ratchet_checks import anchor_stage0_ratchet_finding
from lib.formal.stage0_tree_checks import BAZEL_SYNTAX_ERROR_CODE

REUSE_SPECIALIST_NAME: str = "duplication-and-reuse-auditor"
ERROR_SPECIALIST_NAME: str = "error-messages-and-statusor-auditor"
SHORT_ID_DISPLAY_LEN: int = 12
GERRIT_COMMIT_MSG_HEADER_LINES: int = 6

SPECIALIST_FINDING_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "file": {"type": "string", "description": "Repository-relative file path or '/COMMIT_MSG'."},
        "line": {"type": "integer", "description": "1-based new-file line number inside the modified diff hunk."},
        "side": {"type": "string", "enum": ["REVISION", "PARENT"], "description": "Optional diff side ('PARENT' for removed lines)."},
        "category": {
            "type": "string",
            "description": "Short specialist category slug (e.g. 'commit-msg', 'reuse', 'modularity', 'control-flow', 'constants', 'unicode', 'error-message', 'statusor', 'concurrency').",
        },
        "severity": {"type": "string", "enum": ["blocking", "warning", "nit"]},
        "message": {"type": "string", "description": "Concise 1-3 sentence explanation of the concrete risk or standard violation."},
        "suggested_fix": {"type": "string", "description": "Concrete replacement snippet or actionable fix."},
    },
    "required": ["file", "line", "category", "severity", "message", "suggested_fix"],
}

SPECIALIST_OUTPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "specialist": {"type": "string"},
        "checked_count": {"type": "integer", "description": "Number of abstractions or error sites audited by this specialist."},
        "duplicate_count": {"type": "integer", "description": "Number of duplicate abstractions found (for duplication-and-reuse-auditor)."},
        "finding_count": {"type": "integer", "description": "Number of findings reported by this specialist."},
        "findings": {"type": "array", "items": SPECIALIST_FINDING_ITEM_SCHEMA},
    },
    "required": ["specialist", "checked_count", "duplicate_count", "finding_count", "findings"],
}


def normalize_finding_file(file_path: str) -> str:
    """Normalizes a finding file path, stripping at most one leading `a/` or `b/` prefix."""
    return normalize_repo_rel_path(file_path, strip_git_prefix=True)


def _normalize_raw_finding(
    raw_finding: Any,
    spec_name: str,
) -> Optional[Dict[str, Any]]:
    """Validates and normalizes a raw specialist finding dictionary."""
    if not isinstance(raw_finding, dict):
        return None
    norm_file = normalize_repo_rel_path(str(raw_finding.get("file") or ""))
    message = str(raw_finding.get("message") or "").strip()
    if not norm_file or not message:
        return None
    raw_line = raw_finding.get("line")
    if isinstance(raw_line, (bool, float)):
        return None
    line_num = (
        1
        if (norm_file == COMMIT_MSG_FILE and raw_line in (None, "", 0))
        else parse_pos_line(raw_line)
    )
    if line_num is None:
        return None
    normalized: Dict[str, Any] = {
        "file": norm_file,
        "line": line_num,
        "category": str(raw_finding.get("category") or spec_name or "review").strip(),
        "code": str(raw_finding.get("code") or "").strip(),
        "severity": str(raw_finding.get("severity") or "warning").strip().lower(),
        "specialist": spec_name,
        "message": message,
        "suggested_fix": str(raw_finding.get("suggested_fix") or "").strip(),
    }
    raw_side = str(raw_finding.get("side") or "").strip().upper()
    if norm_file != COMMIT_MSG_FILE and raw_side in ("PARENT", "REVISION"):
        normalized["side"] = raw_side
    if raw_finding.get("pre_existing") is True and normalized["severity"] == "warning":
        normalized["pre_existing"] = True
    return normalized


def _iter_normalized_findings(
    specialist_outputs: List[Dict[str, Any]],
) -> Iterator[Dict[str, Any]]:
    """Yields normalized findings across all specialist output dictionaries."""
    for output in specialist_outputs or []:
        if not isinstance(output, dict):
            continue
        spec_name = str(output.get("specialist") or "").strip()
        for raw_finding in output.get("findings") or []:
            normalized = _normalize_raw_finding(raw_finding, spec_name)
            if normalized is not None:
                yield normalized


def _summarize_audit_counts(
    specialist_outputs: List[Dict[str, Any]],
    accepted_findings: List[Dict[str, Any]],
) -> Tuple[str, str]:
    """Builds mandatory `Reuse audit` and `Error-message audit` summary lines."""
    reuse_checked = 0
    reuse_duplicates = 0
    error_sites_checked = 0
    error_findings_count = 0

    for output in specialist_outputs or []:
        if not isinstance(output, dict):
            continue
        spec_name = str(output.get("specialist") or "").strip()
        checked = max(0, int(output.get("checked_count") or 0))
        if spec_name == REUSE_SPECIALIST_NAME:
            reuse_checked += checked
            reuse_duplicates += max(0, int(output.get("duplicate_count") or 0))
        elif spec_name == ERROR_SPECIALIST_NAME:
            error_sites_checked += checked
            error_findings_count += max(0, int(output.get("finding_count") or 0))

    if reuse_duplicates == 0:
        reuse_duplicates = sum(
            1 for f in accepted_findings if f["specialist"] == REUSE_SPECIALIST_NAME
        )
    if error_findings_count == 0:
        error_findings_count = sum(
            1 for f in accepted_findings if f["specialist"] == ERROR_SPECIALIST_NAME
        )

    return (
        f"Reuse audit: {reuse_checked} abstractions checked, {reuse_duplicates} duplicates",
        f"Error-message audit: {error_sites_checked} sites checked, {error_findings_count} findings",
    )


def _render_metrics_markdown(metrics: Optional[Dict[str, Any]]) -> List[str]:
    """Formats per-specialist duration and count metrics as Markdown lines."""
    if not metrics:
        return []
    scope = metrics.get("review_scope", "full")
    round_num = metrics.get("round_number", 1)
    prev_id = metrics.get("previous_target_id") or ""
    suffix = f", interdiff from `{prev_id[:SHORT_ID_DISPLAY_LEN]}`)" if prev_id else ")"
    scope_desc = f"Round {round_num} ({scope}{suffix}"
    lines = [
        "## Swarm Telemetry & Agent Timing",
        "",
        f"- **Pass Mode**: {scope_desc}",
        f"- **Wall-Clock Duration**: `{metrics.get('wall_clock_sec', 0.0):.2f}s` "
        f"(cumulative agent time `{metrics.get('sum_agent_sec', 0.0):.2f}s`, "
        f"`{metrics.get('parallel_speedup', 1.0):.2f}x` speedup, "
        f"bottleneck `{metrics.get('bottleneck_specialist', 'none')}` at `{metrics.get('bottleneck_duration_sec', 0.0):.2f}s`)",
        "",
    ]
    agents = metrics.get("agents") or []
    if not agents:
        return lines
    lines.extend([
        "| Specialist | Model | Duration (s) | Checked | Findings |",
        "| :--- | :--- | :---: | :---: | :---: |",
    ])
    for item in agents:
        lines.append(
            f"| `{item.get('specialist', '')}` | `{item.get('model', '')}` | "
            f"{float(item.get('duration_sec', 0.0)):.2f} | "
            f"{int(item.get('checked_count', 0))} | {int(item.get('finding_count', 0))} |"
        )
    lines.append("")
    return lines


def _anchor_finding_to_diff(
    cand: Dict[str, Any],
    allowed: Dict[str, Set[int]],
    removed: Dict[str, Set[int]],
) -> bool:
    """Validates `cand` against diff allowlists and preserves/assigns `side`."""
    path = resolve_repo_rel_path(cand["file"], allowed, removed)
    cand["file"] = path
    line_num = cand["line"]
    post, pre = allowed.get(path) or set(), removed.get(path) or set()
    side = cand.get("side")
    is_stage0 = cand.get("specialist") == "stage0-deterministic"
    code = str(cand.get("code") or "")
    if side in ("PARENT", "REVISION"):
        if line_num in (pre if side == "PARENT" else post):
            return True
    elif line_num in post:
        return True
    if is_stage0 and code == BAZEL_SYNTAX_ERROR_CODE and (post or pre):
        cand["line"] = min(post or pre, key=lambda ln: (abs(ln - line_num), ln))
        if not post:
            cand["side"] = "PARENT"
        return True
    if is_stage0 and code.startswith("RATCHET_"):
        anchor_stage0_ratchet_finding(cand, path, post, pre)
        return True
    if side not in ("PARENT", "REVISION") and line_num in pre:
        cand["side"] = "PARENT"
        return True
    return False


def filter_and_aggregate_findings(
    specialist_outputs: List[Dict[str, Any]],
    changed_lines_by_file: Dict[str, Any],
    metrics: Optional[Dict[str, Any]] = None,
    removed_lines_by_file: Optional[Dict[str, Any]] = None,
    *,
    commit_msg_header_lines: int = GERRIT_COMMIT_MSG_HEADER_LINES,
    render_markdown: bool = True,
) -> Dict[str, Any]:
    """Filters findings to diff lines, attaches `side: "PARENT"`, and deduplicates.

    `removed_lines_by_file` admits pre-image line numbers (`side: "PARENT"`).
    Whole-file `stage0-deterministic` `STARLARK_SYNTAX_ERROR` findings stay
    blocking and anchor onto the nearest allowed line. `commit_msg_header_lines`
    shifts `/COMMIT_MSG` Gerrit comment lines (default `6` for single-parent CLs).
    """
    allowed = normalize_line_map(changed_lines_by_file, keep_empty=True)
    removed = normalize_line_map(removed_lines_by_file, keep_empty=True)
    accepted: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, str, int, str, str, str], int] = {}
    dropped_oob, dropped_dup = 0, 0

    for cand in _iter_normalized_findings(specialist_outputs):
        if cand["file"] != COMMIT_MSG_FILE and not _anchor_finding_to_diff(
            cand, allowed, removed
        ):
            dropped_oob += 1
            continue
        side = "PARENT" if cand.get("side") == "PARENT" else "REVISION"
        code = str(cand.get("code") or "").lower()
        is_ratchet = cand.get("specialist") == "stage0-deterministic" and code.startswith("ratchet_")
        key = (
            cand["file"], side, cand["line"], cand["category"].lower(),
            code, cand["message"] if is_ratchet else "",
        )
        if key in seen:
            dropped_dup += 1
            idx = seen[key]
            old_sev = accepted[idx].get("severity", "warning")
            new_sev = cand.get("severity", "warning")
            if SEVERITY_RANK.get(new_sev, 2) < SEVERITY_RANK.get(old_sev, 2):
                accepted[idx] = cand
            continue
        seen[key] = len(accepted)
        accepted.append(cand)

    accepted.sort(
        key=lambda f: (
            f["file"], f["line"], f.get("side") == "PARENT",
            f["category"].lower(), str(f.get("code") or "").lower(),
        )
    )
    blocking_count = sum(1 for item in accepted if item.get("severity") == "blocking")
    reuse_audit_line, error_audit_line = _summarize_audit_counts(specialist_outputs, accepted)
    markdown_report = (
        render_review_swarm_markdown(
            accepted, reuse_audit_line, error_audit_line,
            dropped_out_of_bounds=dropped_oob, dropped_duplicates=dropped_dup,
            metrics=metrics,
        )
        if render_markdown else ""
    )
    return {
        "findings": accepted, "total_findings": len(accepted),
        "blocking_count": blocking_count,
        "dropped_out_of_bounds": dropped_oob, "dropped_duplicates": dropped_dup,
        "reuse_audit_line": reuse_audit_line, "error_audit_line": error_audit_line,
        "markdown_report": markdown_report,
        "gerrit_review_payload": build_gerrit_review_payload(
            accepted, reuse_audit_line, error_audit_line,
            commit_msg_header_lines=commit_msg_header_lines,
        ),
    }


def render_review_swarm_markdown(
    findings: List[Dict[str, Any]],
    reuse_audit_line: str,
    error_audit_line: str,
    dropped_out_of_bounds: int = 0,
    dropped_duplicates: int = 0,
    metrics: Optional[Dict[str, Any]] = None,
) -> str:
    """Renders a high-signal Markdown code review report with mandatory audit summary lines."""
    lines: List[str] = [
        "# 8-Specialist Parallel Code-Review Swarm Report",
        "",
        f"- **{reuse_audit_line}**",
        f"- **{error_audit_line}**",
        f"- **Total Verified Diff-Bounded Findings**: {len(findings)} "
        f"(dropped {dropped_out_of_bounds} out-of-diff, {dropped_duplicates} duplicate)",
        "",
    ]
    lines.extend(_render_metrics_markdown(metrics))
    if not findings:
        lines.append("No blocking or high-signal findings detected in the modified lines.")
        return "\n".join(lines) + "\n"

    lines.append("## Inline Findings")
    lines.append("")
    for idx, item in enumerate(findings, start=1):
        lines.append(
            f"{idx}. **`{item['file']}:{item['line']}`** "
            f"[`{item['category']}` · `{item['severity']}`]: {item['message']}"
        )
        if item.get("suggested_fix"):
            lines.append(f"   - **Suggested fix**: `{item['suggested_fix']}`")
    lines.append("")
    return "\n".join(lines)


def build_gerrit_review_payload(
    findings: List[Dict[str, Any]],
    reuse_audit_line: str,
    error_audit_line: str,
    *,
    commit_msg_header_lines: int = GERRIT_COMMIT_MSG_HEADER_LINES,
) -> Dict[str, Any]:
    """Builds a Gerrit `ReviewInput` JSON payload with `notify: OWNER`.

    Sets `unresolved: True` for `blocking` findings, preserves `side: "PARENT"`
    for removed-line comments, and offsets `/COMMIT_MSG` line numbers by
    `commit_msg_header_lines` (default `GERRIT_COMMIT_MSG_HEADER_LINES = 6`).
    """
    header_offset = max(0, int(commit_msg_header_lines))
    comments_by_file: Dict[str, List[Dict[str, Any]]] = {}
    blocking_count = 0
    for item in findings:
        is_blocking = str(item.get("severity") or "blocking").strip().lower() == "blocking"
        if is_blocking:
            blocking_count += 1
        body = f"[{item['category']}] {item['message']}"
        if item.get("suggested_fix"):
            body += f"\n\nSuggested fix:\n{item['suggested_fix']}"
        gerrit_line = int(item["line"])
        if item["file"] == COMMIT_MSG_FILE:
            gerrit_line += header_offset
        comment: Dict[str, Any] = {
            "line": gerrit_line,
            "message": body,
            "unresolved": is_blocking,
        }
        if item["file"] != COMMIT_MSG_FILE and item.get("side") == "PARENT":
            comment["side"] = "PARENT"
        comments_by_file.setdefault(item["file"], []).append(comment)

    top_msg_lines = [
        f"8-Specialist Parallel Code-Review Swarm completed ({len(findings)} finding(s), {blocking_count} blocking).",
        "",
        reuse_audit_line,
        error_audit_line,
    ]
    payload: Dict[str, Any] = {
        "message": "\n".join(top_msg_lines),
        "notify": "OWNER",
        "comments": comments_by_file,
    }
    if findings:
        payload["labels"] = {"Code-Review": 0}
    return payload
