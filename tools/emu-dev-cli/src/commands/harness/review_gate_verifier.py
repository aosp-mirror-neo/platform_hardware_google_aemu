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
"""Stage 1->2 normalization, refutation verifier prompt, and pre-image checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import logging
from pathlib import Path
from typing import Any, Final

from commands.harness.review_gate_diff import (
    extract_manifest_diff_text,
    filter_unified_diff_to_lines,
    incremental_changed_lines,
)
from commands.harness.review_gate_schema import (
    BLOCKING_CAPABLE_CATEGORIES,
    BLOCKING_CAPABLE_SPECIALISTS,
    COMMIT_MSG_FILE,
    NEAR_HUNK_SNAP_DISTANCE,
    REFUTATION_VERIFIER_HEADER,
    SEVERITY_RANK,
    normalize_line_map,
    normalize_repo_rel_path,
    parse_pos_line,
    resolve_repo_rel_path,
    verify_pre_existing_evidence,
)
from lib.commit_dialect_inputs import optional_repo_path
from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    GitBlobCommitFileProvider,
)
from lib.formal.anchors import (
    FileDiffLineSpans,
    FormalGateError,
    parse_unified_diff_list,
)
from lib.git_primitives import GitRefSnapshotError
from lib.formal.stage0_tree_checks import (
    REPO_MOUNT_PREFIXES,
    read_commit_pre_post_texts,
    require_commit_sha,
)
from lib.formal.stage0_tree_checks_candidates import (
    DEFAULT_MAX_VERIFIER_CANDIDATES,
    IndexedBlockingCandidate,
    PreExistingVerifier,
    apply_decisions_to_findings_with_counts,
    apply_decisions_to_specialist_outputs_with_counts,
    build_verifier_candidate_payload,
    index_blocking_candidates,
)

LOGGER = logging.getLogger(__name__)
MAX_VERIFIER_CANDIDATES: int = DEFAULT_MAX_VERIFIER_CANDIDATES
MAX_VERIFIER_DIFF_CHARS: Final[int] = 45_000


def normalize_stage1_outputs(
    raw_results: list[dict[str, Any]],
    changed_lines_by_file: Mapping[str, Any],
    *,
    removed_lines_by_file: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Normalizes Stage 1 findings: caps advisory severity, snaps near lines, strips `pre_existing`."""
    post_map = normalize_line_map(changed_lines_by_file, keep_empty=True)
    pre_map = normalize_line_map(removed_lines_by_file, keep_empty=True)
    normalized_results: list[dict[str, Any]] = []
    for res in raw_results:
        spec_name = str(res.get("specialist") or "")
        spec_can_block = spec_name in BLOCKING_CAPABLE_SPECIALISTS
        cleaned_findings: list[dict[str, Any]] = []
        for raw_f in res.get("findings") or []:
            if not isinstance(raw_f, dict):
                continue
            finding = dict(raw_f)
            finding.pop("pre_existing", None)
            sev = str(finding.get("severity") or "warning").lower().strip()
            cat = str(finding.get("category") or "complexity").lower().strip()
            if sev == "blocking" and not (
                spec_name == "stage0-deterministic" or
                (spec_can_block and cat in BLOCKING_CAPABLE_CATEGORIES)):
                sev = "warning"
            finding["severity"] = sev
            finding["category"] = cat
            raw_path = str(finding.get("file") or "")
            fpath = resolve_repo_rel_path(raw_path, post_map, pre_map)
            if fpath and fpath != raw_path and fpath != COMMIT_MSG_FILE:
                finding["file"] = fpath
            line_num = parse_pos_line(finding.get("line")) or 0
            valid_lines = post_map.get(fpath, set())
            removed_lines = pre_map.get(fpath, set())
            is_parent = str(finding.get("side") or "").strip().upper() == "PARENT"
            if (not is_parent and line_num >= 1 and fpath != COMMIT_MSG_FILE and
                    valid_lines and line_num not in valid_lines and
                    line_num not in removed_lines):
                nearest = min(
                    valid_lines, key=lambda ln: (abs(ln - line_num), ln))
                if abs(nearest - line_num) <= NEAR_HUNK_SNAP_DISTANCE:
                    finding["line"] = nearest
            cleaned_findings.append(finding)
        cleaned_findings.sort(
            key=lambda item: SEVERITY_RANK.get(str(item.get("severity", "nit")), 3))
        normalized_results.append({**res, "findings": cleaned_findings})
    return normalized_results


def open_manifest_commit_provider(
    manifest: Mapping[str, Any],
) -> tuple[CommitFileProvider | None, str | None, str | None]:
    """Opens a `GitBlobCommitFileProvider` for local `git_commit` manifests.

    Returns `(provider, sha, error_message)`. When the target is not a local
    `git_commit` or omits `repo_dir`/`commit_sha`, returns `(None, None, None)`.
    """
    if manifest.get("target_type") != "git_commit":
        return None, None, None
    repo_path = optional_repo_path(manifest.get("repo_dir"))
    rev_sha = str(
        manifest.get("commit_sha") or manifest.get("current_revision") or ""
    ).strip()
    if not (repo_path and rev_sha):
        return None, None, None
    try:
        provider = GitBlobCommitFileProvider(Path(repo_path))
        return provider, provider.resolve_commit_oid(rev_sha), None
    except (CommitFileProviderError, GitRefSnapshotError, OSError,
            ValueError) as exc:
        return None, None, str(exc)


def build_manifest_commit_provider(
    manifest: Mapping[str, Any],
) -> tuple[CommitFileProvider | None, str | None]:
    """Opens a `GitBlobCommitFileProvider` for local `git_commit` manifests.

    Logs and returns `(None, None)` on error so Stage 2 fails closed against
    `downgrade_pre_existing` claims without aborting the swarm wave.
    """
    provider, rev_sha, err = open_manifest_commit_provider(manifest)
    if err is not None:
        raw_repo = optional_repo_path(manifest.get("repo_dir"))
        LOGGER.warning(
            "Unable to open GitBlobCommitFileProvider for repo %r rev %r "
            "(%s); `downgrade_pre_existing` will fail closed.",
            str(raw_repo) if raw_repo is not None else "",
            str(
                manifest.get("commit_sha")
                or manifest.get("current_revision")
                or ""
            ).strip(),
            err,
        )
    return provider, rev_sha


def make_pre_existing_verifier(
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
    old_path_by_file: Mapping[str, str | None] | None,
    diff_text: str | None,
) -> PreExistingVerifier | None:
    """Builds a fail-closed `<commit>~1` pre-image check callback.

    Rejects `side == "PARENT"` findings and deletion-anchor coordinates on
    surviving modified files so deleted lines are never validated against the
    shifted post-image neighbor line.

    Raises:
        ValueError: If only one of `commit_file_provider` / `commit_sha` is set.
    """
    sha = require_commit_sha(commit_file_provider, commit_sha)
    if commit_file_provider is None or sha is None:
        return None
    parsed_spans: tuple[FileDiffLineSpans, ...] = ()
    spans_by_file: dict[str, FileDiffLineSpans] = {}
    duplicate_paths: set[str] = set()
    if diff_text and diff_text.strip():
        try:
            parsed_spans = parse_unified_diff_list(diff_text, strict=False)
        except FormalGateError as exc:
            LOGGER.warning(
                "Unparseable diff_text in make_pre_existing_verifier (%s); "
                "`downgrade_pre_existing` will fail closed.",
                exc,
            )
            return lambda _finding, _item: False
        if not parsed_spans:
            LOGGER.warning(
                "Non-empty diff_text yielded no file spans in "
                "make_pre_existing_verifier; `downgrade_pre_existing` fails closed."
            )
            return lambda _finding, _item: False
        for span in parsed_spans:
            key = span.canonical_path
            if key in spans_by_file:
                duplicate_paths.add(key)
            else:
                spans_by_file[key] = span
    base_map: dict[str, str | None] = {
        path: span.old_path for path, span in spans_by_file.items()
    }
    for key, val in (old_path_by_file or {}).items():
        norm_key = normalize_repo_rel_path(str(key), strip_git_prefix=False)
        if not norm_key:
            continue
        if val is None:
            base_map[norm_key] = None
        else:
            norm_val = normalize_repo_rel_path(str(val), strip_git_prefix=False)
            base_map[norm_key] = norm_val or None
    copy_pairs = {
        (span.canonical_path, span.old_path)
        for span in parsed_spans if span.is_copy and span.old_path
    }
    retired_old_map: dict[str, None] = {
        old: None
        for new, old in base_map.items()
        if old and old != new and old not in base_map and
        (new, old) not in copy_pairs
    }
    for span in parsed_spans:
        if (not span.is_copy and span.old_path and
                span.old_path != span.canonical_path and
                span.old_path not in base_map):
            retired_old_map[span.old_path] = None
    known_keys = set(base_map) | set(spans_by_file) | set(retired_old_map)

    def _resolve_with_mount(raw_path: str) -> tuple[str | None, str]:
        norm = resolve_repo_rel_path(
            raw_path, base_map, spans_by_file, retired_old_map)
        if not norm or norm == COMMIT_MSG_FILE or norm in known_keys:
            return norm, ""
        for prefix in REPO_MOUNT_PREFIXES:
            if norm.startswith(prefix):
                cand = norm[len(prefix):]
                return (cand, prefix) if cand and cand in known_keys else (norm, "")
        matches = [
            f"{prefix}{norm}" for prefix in REPO_MOUNT_PREFIXES
            if f"{prefix}{norm}" in known_keys
        ]
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            return None, ""
        return norm, ""

    def _verify(finding: Mapping[str, Any], item: Mapping[str, Any]) -> bool:
        if str(finding.get("side") or "").strip().upper() == "PARENT":
            return False
        raw_ln = finding.get("line")
        if isinstance(raw_ln, bool) or not isinstance(raw_ln, int):
            return False
        norm_file, stripped_prefix = _resolve_with_mount(
            str(finding.get("file") or ""))
        if not norm_file or norm_file == COMMIT_MSG_FILE:
            return False
        if norm_file in duplicate_paths or norm_file in retired_old_map:
            return False
        span = spans_by_file.get(norm_file)
        if (span is not None and not span.is_deletion and
                span.pre_removed_lines and raw_ln not in span.post_added_lines):
            return False
        pre_rel = base_map.get(norm_file, norm_file)
        if pre_rel is None:
            return False
        if stripped_prefix:
            io_pre = (pre_rel if pre_rel.startswith(REPO_MOUNT_PREFIXES)
                      else f"{stripped_prefix}{pre_rel}")
            io_post = f"{stripped_prefix}{norm_file}"
        else:
            io_pre, io_post = pre_rel, norm_file
        ok, pre_text, post_text = read_commit_pre_post_texts(
            commit_file_provider, sha, io_pre, io_post)
        if not ok:
            return False
        return verify_pre_existing_evidence(
            pre_text,
            post_text,
            raw_ln,
            file_path=norm_file,
            pre_file_path=pre_rel,
            pre_image_line=item.get("pre_image_line"),
            pre_image_snippet=item.get("pre_image_snippet"),
        )

    return _verify


def collect_blocking_candidates(
    stage1_findings: list[dict[str, Any]],
    *,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
) -> list[dict[str, Any]]:
    """Returns up to `max_candidates` un-reordered LLM `blocking` findings."""
    indexed = index_blocking_candidates(stage1_findings,
                                        max_candidates=max_candidates)
    return [dict(rec.finding) for rec in indexed]


def build_refutation_verifier_prompt(
    target_manifest: dict[str, Any],
    blocking_candidates: Sequence[Mapping[str, Any] | IndexedBlockingCandidate],
    enclosing_context: str,
) -> str:
    """Builds the Stage 2 Refutation Verifier prompt to audit candidate `blocking` findings."""
    candidates_json = json.dumps(
        build_verifier_candidate_payload(blocking_candidates),
        indent=2,
        ensure_ascii=False,
    )
    diff_text = extract_manifest_diff_text(target_manifest)
    allowed_map = incremental_changed_lines(target_manifest)
    if allowed_map is not None:
        diff_text = filter_unified_diff_to_lines(
            diff_text,
            allowed_map,
            removed_lines_by_file=target_manifest.get("removed_lines_by_file"),
        )
    if len(diff_text) > MAX_VERIFIER_DIFF_CHARS:
        diff_text = (diff_text[:MAX_VERIFIER_DIFF_CHARS] +
                     "\n... [diff truncated] ...")
    return (
        f"{REFUTATION_VERIFIER_HEADER}"
        f"### Candidate Blocking Findings\n```json\n{candidates_json}\n```\n\n"
        f"### Enclosing File Context\n```text\n{enclosing_context}\n```\n\n"
        f"### Unified Diff\n```diff\n{diff_text}\n```\n")


def apply_verifier_decisions_with_counts(
    stage0_findings: list[dict[str, Any]],
    stage1_findings: list[dict[str, Any]],
    verifier_result: dict[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    old_path_by_file: Mapping[str, str | None] | None = None,
    diff_text: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Applies Stage 2 decisions and returns `(resolved_findings, stage2_counts)`.

    Overflow `blocking` candidates stay `keep_blocking`. `downgrade_pre_existing`
    fails closed unless verified against `<commit>~1` using
    `(commit_file_provider, commit_sha)`. Explicit `old_path_by_file` entries
    override rename/addition mappings parsed from `diff_text`.

    Raises:
        ValueError: If only one of `commit_file_provider` / `commit_sha` is set.
    """
    pre_verifier = make_pre_existing_verifier(commit_file_provider, commit_sha,
                                              old_path_by_file, diff_text)
    return apply_decisions_to_findings_with_counts(
        stage0_findings,
        stage1_findings,
        verifier_result,
        indexed_candidates=indexed_candidates,
        max_candidates=max_candidates,
        pre_existing_verifier=pre_verifier,
    )


def apply_verifier_decisions(
    stage0_findings: list[dict[str, Any]],
    stage1_findings: list[dict[str, Any]],
    verifier_result: dict[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    old_path_by_file: Mapping[str, str | None] | None = None,
    diff_text: str | None = None,
) -> list[dict[str, Any]]:
    """Applies Stage 2 decisions keyed by `origin_ordinal`; overflow stays blocking."""
    resolved, _ = apply_verifier_decisions_with_counts(
        stage0_findings, stage1_findings, verifier_result,
        indexed_candidates=indexed_candidates, max_candidates=max_candidates,
        commit_file_provider=commit_file_provider, commit_sha=commit_sha,
        old_path_by_file=old_path_by_file, diff_text=diff_text,
    )
    return resolved


def apply_verifier_to_specialist_outputs_with_counts(
    specialist_outputs: list[dict[str, Any]],
    verifier_result: dict[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    old_path_by_file: Mapping[str, str | None] | None = None,
    diff_text: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Applies Stage 2 decisions to specialist outputs, returning `(outputs, counts)`.

    `stage0-deterministic` outputs pass through untouched. Overflow `blocking`
    candidates stay `keep_blocking`. `downgrade_pre_existing` fails closed
    unless verified against `<commit>~1` using `(commit_file_provider, commit_sha)`.

    Raises:
        ValueError: If only one of `commit_file_provider` / `commit_sha` is set.
    """
    pre_verifier = make_pre_existing_verifier(commit_file_provider, commit_sha,
                                              old_path_by_file, diff_text)
    return apply_decisions_to_specialist_outputs_with_counts(
        specialist_outputs,
        verifier_result,
        indexed_candidates=indexed_candidates,
        max_candidates=max_candidates,
        pre_existing_verifier=pre_verifier,
    )


def apply_verifier_to_specialist_outputs(
    specialist_outputs: list[dict[str, Any]],
    verifier_result: dict[str, Any] | None,
    *,
    indexed_candidates: Sequence[IndexedBlockingCandidate] | None = None,
    max_candidates: int = MAX_VERIFIER_CANDIDATES,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    old_path_by_file: Mapping[str, str | None] | None = None,
    diff_text: str | None = None,
) -> list[dict[str, Any]]:
    """Applies Stage 2 decisions to specialist outputs; overflow stays blocking."""
    resolved, _ = apply_verifier_to_specialist_outputs_with_counts(
        specialist_outputs, verifier_result,
        indexed_candidates=indexed_candidates, max_candidates=max_candidates,
        commit_file_provider=commit_file_provider, commit_sha=commit_sha,
        old_path_by_file=old_path_by_file, diff_text=diff_text,
    )
    return resolved


__all__ = [
    "MAX_VERIFIER_CANDIDATES",
    "MAX_VERIFIER_DIFF_CHARS",
    "apply_verifier_decisions",
    "apply_verifier_decisions_with_counts",
    "apply_verifier_to_specialist_outputs",
    "apply_verifier_to_specialist_outputs_with_counts",
    "build_manifest_commit_provider",
    "build_refutation_verifier_prompt",
    "collect_blocking_candidates",
    "make_pre_existing_verifier",
    "normalize_stage1_outputs",
    "open_manifest_commit_provider",
]
