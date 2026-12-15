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

"""Gate v2 enhancements for Review Swarm: Stage 0 checks, context hydration, and Stage 2 verifier.

Implements the 3-stage architecture validated on the 13-week Gerrit review benchmark:
  - Stage 0 (`run_deterministic_stage0`): zero-token deterministic checks for commit tags,
    `cc_binary_with_manifest`, `BUILD.bazel` syntax/missing inputs, raw `std::fstream`,
    missing `goldfish/...` headers, undeclared `goldfish_*` C symbols, unlinked test skips
    (`UNLINKED_TEST_SKIP`), test sleep advisories (`TEST_SLEEP_ADVISORY`), and monotonic AST
    ratchet diffs (`RATCHET_*`) via `GitBlobCommitFileProvider` on local `git_commit` targets.
  - Stage 1 Context Hydration (`build_enclosing_file_context`) and Severity Normalization
    (`normalize_stage1_outputs`): provides fair per-file enclosing source windows and paired
    headers so specialists do not hallucinate missing guards, and caps style/hygiene categories
    at `warning`/`nit`.
  - Stage 2 Refutation Verifier (`build_refutation_verifier_prompt`, `apply_verifier_decisions`):
    verifies candidate `blocking` findings against enclosing source context before they can block
    a Gerrit upload.

Delegates schema/pre-image verification to `review_gate_schema`, `stage_funnel`
and telemetry contracts to `review_gate_metrics`, unified diff slicing and span
counting to `review_gate_diff`, Stage 1->2 normalization and verifier execution
to `review_gate_verifier`, and diff-bounded payload rendering to
`review_aggregation`.
"""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
from typing import Any, Final

from commands.harness.review_gate_diff import (
    count_code_lines_changed,
    extract_diff_spans_map,
    extract_manifest_diff_text,
    filter_unified_diff_to_lines,
    incremental_changed_lines,
    resolve_manifest_removed_lines,
)
from commands.harness.review_gate_schema import (
    BLOCKING_CAPABLE_CATEGORIES as BLOCKING_CAPABLE_CATEGORIES,
    BLOCKING_CAPABLE_SPECIALISTS as BLOCKING_CAPABLE_SPECIALISTS,
    CODE_REVIEW_EXTENSIONS as CODE_REVIEW_EXTENSIONS,
    COMMIT_MSG_FILE,
    NEAR_HUNK_SNAP_DISTANCE as NEAR_HUNK_SNAP_DISTANCE,
    SEVERITY_RANK as SEVERITY_RANK,
    VERIFIER_SCHEMA as VERIFIER_SCHEMA,
    normalize_line_map,
    normalize_repo_rel_path,
)
from commands.harness.review_gate_verifier import (
    MAX_VERIFIER_CANDIDATES as MAX_VERIFIER_CANDIDATES,
    apply_verifier_decisions as apply_verifier_decisions,
    apply_verifier_to_specialist_outputs as apply_verifier_to_specialist_outputs,
    build_refutation_verifier_prompt as build_refutation_verifier_prompt,
    collect_blocking_candidates as collect_blocking_candidates,
    normalize_stage1_outputs as normalize_stage1_outputs,
    open_manifest_commit_provider,
)
from commands.harness.review_targets import parse_unified_diff_hunk_entries
from lib.commit_dialect_inputs import (
    expand_repo_path,
    first_repo_path,
    normalize_optional_dialect,
    optional_nonblank_str,
    resolve_dialect_input,
    select_target_repo_path,
)
from lib.commit_dialects import (
    CommitDialect,
    DEFAULT_COMMIT_DIALECT,
    DialectSpec,
    audit_commit_message,
)
from lib.commit_file_provider import (
    CommitFileProvider,
    PrePostFilePair,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal.skip_sleep_masking import extract_unified_diff_context_lines
from lib.formal.stage0_ratchet_checks import run_stage0_ratchet_checks
from lib.formal.stage0_tree_checks import (
    BAZEL_SYNTAX_ERROR_CODE,
    append_companion_headers,
    check_bazel_file_stage0,
    check_cpp_file_stage0,
    read_repo_file_text,
    require_commit_sha,
)
from lib.formal.stage0_tree_checks_candidates import (
    IndexedBlockingCandidate as IndexedBlockingCandidate,
    index_blocking_candidates as index_blocking_candidates,
    index_specialist_output_candidates as index_specialist_output_candidates,
)

CONTEXT_WINDOW_RADIUS: int = 45
MAX_ENCLOSING_CHARS_PER_FILE: int = 12000
MAX_ENCLOSING_TOTAL_CHARS: int = 48000
LITE_SWARM_MAX_CODE_LINES: int = 30

_STAGE0_BLOCKING_COMMIT_CODES: Final[frozenset[str]] = frozenset({
    "FORBIDDEN_TRAILER",
    "FORBIDDEN_COLON_TRAILER",
    "INVALID_ORIGINAL_AUTHOR",
    "MISPLACED_ORIGINAL_AUTHOR",
    "BANNED_CODENAME",
})
_UNAVAILABLE_PROVIDER_SHA: Final[str] = "<unavailable>"


class _UnavailableCommitProvider(CommitFileProvider):
    """Empty null-object sentinel disabling live-disk reads after `RATCHET_PROVIDER_ERROR`."""

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        return False

    def glob_nonempty_files(self, commit_sha: str, pattern: str) -> tuple[str, ...]:
        return ()

    def read_blob_text(self, commit_sha: str, rel_path: str, **_kw: Any) -> str | None:
        return None

    def read_pre_image(self, commit_sha: str, old_path: str, **_kw: Any) -> str | None:
        return None

    def read_post_image(self, commit_sha: str, new_path: str, **_kw: Any) -> str | None:
        return None

    def read_file_pair(
        self, commit_sha: str, *, old_path: str | None, new_path: str | None, **_kw: Any,
    ) -> PrePostFilePair:
        return PrePostFilePair(old_path, new_path, None, None, None, None)

    def diff_trees(self, tree_a: str, tree_b: str, **_kw: Any) -> tuple[TreeDiffEntry, ...]:
        return ()

    def build_tree_snapshot_view(self, commit_sha: str, **_kw: Any) -> TreeSnapshotView:
        return TreeSnapshotView(paths=frozenset())


def resolve_manifest_commit_dialect(
    target_manifest: Mapping[str, Any],
    repo_dir: str | Path = ".",
) -> DialectSpec:
    """Resolves the target's `DialectSpec` from manifest metadata and repo path.

    Precedence: explicit `commit_dialect` or `dialect` (blank strings are
    ignored), `project_name` (or `project` unless bare local `git_commit` folder
    basename), `rel_path`, `repo_dir` (remote `gerrit_cl` targets ignore
    relative current-dir `repo_dir` fallbacks to avoid leaking shell CWD), then
    `DEFAULT_COMMIT_DIALECT`.

    Raises:
        TypeError: If an explicit `commit_dialect`/`dialect` has an invalid type.
        ValueError: If an explicit dialect string is unknown, or if a consulted
            repository path cannot be expanded or resolved.
    """
    explicit_dialect = next(
        (
            norm
            for key in ("commit_dialect", "dialect")
            if (norm := normalize_optional_dialect(target_manifest.get(key)))
            is not None
        ),
        None,
    )
    project_name = optional_nonblank_str(target_manifest.get("project_name"))
    if project_name is None:
        raw_proj = optional_nonblank_str(target_manifest.get("project"))
        if raw_proj is not None and (
            target_manifest.get("target_type") != "git_commit" or "/" in raw_proj
        ):
            project_name = raw_proj

    repo_root = select_target_repo_path(
        target_manifest.get("repo_dir"),
        repo_dir,
        isolate_cwd=(target_manifest.get("target_type") == "gerrit_cl"),
    )

    spec, _ = resolve_dialect_input(
        explicit_dialect,
        repo_root=repo_root,
        project_name=project_name,
        rel_path=target_manifest.get("rel_path"),
    )
    return spec


def _resolve_manifest_repo_root(
    target_manifest: Mapping[str, Any],
    repo_dir: str | Path = ".",
) -> Path:
    """Resolves effective local repo root (`manifest.repo_dir`, `repo_dir`, or `.`)."""
    cand = first_repo_path(target_manifest.get("repo_dir"), repo_dir) or "."
    return expand_repo_path(cand, resolve=True)


def _resolve_provider_commit_sha(
    target_manifest: Mapping[str, Any],
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
) -> str | None:
    """Resolves `commit_sha` for `CommitFileProvider` calls; `None` on disk."""
    if commit_file_provider is None:
        return require_commit_sha(None, commit_sha)
    raw_sha = (
        commit_sha
        if commit_sha is not None
        else (
            target_manifest.get("commit_sha")
            or target_manifest.get("current_revision")
        )
    )
    return require_commit_sha(commit_file_provider, raw_sha)


def _check_commit_message_stage0(
    commit_message: str,
    *,
    dialect: CommitDialect | DialectSpec | str = DEFAULT_COMMIT_DIALECT,
) -> list[dict[str, Any]]:
    """Checks `commit_message` via `lib.commit_dialects`.

    Blank/whitespace string `dialect` values fall back to `DEFAULT_COMMIT_DIALECT`.
    """
    if not commit_message.strip():
        return []
    spec, _ = resolve_dialect_input(dialect)
    result = audit_commit_message(
        commit_message,
        dialect=spec,
        check_imperative=False,
    )
    return [
        {
            "file": "COMMIT_MSG",
            "line": issue.line or 1,
            "severity": (
                "blocking"
                if issue.code in _STAGE0_BLOCKING_COMMIT_CODES
                else "warning"
            ),
            "category": "commit",
            "code": issue.code,
            "message": issue.message,
            "suggested_fix": issue.remediation,
        }
        for issue in result.issues
    ]


def run_deterministic_stage0(
    target_manifest: dict[str, Any],
    repo_dir: str | Path = ".",
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> list[dict[str, Any]]:
    """Runs fast, zero-token deterministic checks on the diff and commit message."""
    auto_errors: list[dict[str, Any]] = []
    if commit_file_provider is None and commit_sha is None:
        auto_prov, auto_sha, prov_err = open_manifest_commit_provider(
            target_manifest
        )
        if prov_err is not None:
            auto_errors.append({
                "file": COMMIT_MSG_FILE,
                "line": 1,
                "severity": "blocking",
                "category": "architecture",
                "code": "RATCHET_PROVIDER_ERROR",
                "message": (
                    "Failed to open commit file provider for Stage 0 monotonic "
                    f"ratchet comparison: {prov_err}"
                ),
                "suggested_fix": (
                    "Verify `repo_dir` points to a valid git repository "
                    "containing the target commit SHA."
                ),
            })
            # Prevent downstream Bazel/C++/test checks from falling back to
            # unrelated working-tree files on disk while still running diff-only
            # checks such as `UNLINKED_TEST_SKIP` and raw `std::fstream`.
            commit_file_provider = _UnavailableCommitProvider()
            commit_sha = _UNAVAILABLE_PROVIDER_SHA
        elif auto_prov is not None and auto_sha is not None:
            commit_file_provider = auto_prov
            commit_sha = auto_sha
    effective_sha = _resolve_provider_commit_sha(
        target_manifest, commit_file_provider, commit_sha
    )
    repo_root = _resolve_manifest_repo_root(target_manifest, repo_dir)
    commit_msg = str(target_manifest.get("commit_message") or "")
    commit_spec = resolve_manifest_commit_dialect(target_manifest, repo_dir=repo_dir)
    diff_text = extract_manifest_diff_text(target_manifest)
    allowed_map = incremental_changed_lines(target_manifest)
    removed_resolved = resolve_manifest_removed_lines(target_manifest)
    if allowed_map is not None:
        active_diff = filter_unified_diff_to_lines(
            diff_text,
            allowed_map,
            removed_lines_by_file=removed_resolved,
        )
    else:
        active_diff = diff_text
    hunk_entries = parse_unified_diff_hunk_entries(active_diff)
    context_lines_by_file = extract_unified_diff_context_lines(active_diff)
    removed_map = (
        normalize_line_map(removed_resolved, keep_empty=True)
        if removed_resolved
        else None
    )

    findings = _check_commit_message_stage0(commit_msg, dialect=commit_spec)
    findings.extend(auto_errors)
    for file_path, entries in hunk_entries.items():
        if file_path.endswith(("BUILD.bazel", "BUILD")):
            bazel_findings = check_bazel_file_stage0(
                file_path,
                entries,
                repo_root,
                commit_file_provider=commit_file_provider,
                commit_sha=effective_sha,
            )
            if allowed_map is not None:
                ok_lines = allowed_map.get(
                    normalize_repo_rel_path(file_path, strip_git_prefix=False),
                    set(),
                )
                bazel_findings = [
                    f for f in bazel_findings
                    if f.get("line") in ok_lines
                    or f.get("code") == BAZEL_SYNTAX_ERROR_CODE
                ]
            findings.extend(bazel_findings)
        if file_path.endswith((".cc", ".cpp", ".h", ".hpp", ".c")):
            cpp_findings = check_cpp_file_stage0(
                file_path,
                entries,
                repo_root,
                commit_file_provider=commit_file_provider,
                commit_sha=effective_sha,
            )
            if allowed_map is not None:
                ok_lines = allowed_map.get(
                    normalize_repo_rel_path(file_path, strip_git_prefix=False),
                    set(),
                )
                cpp_findings = [f for f in cpp_findings if f.get("line") in ok_lines]
            findings.extend(cpp_findings)

    findings.extend(
        run_stage0_ratchet_checks(
            hunk_entries,
            repo_root,
            commit_file_provider=commit_file_provider,
            commit_sha=effective_sha,
            allowed_lines_map=allowed_map,
            context_lines_by_file=context_lines_by_file,
            removed_lines_by_file=removed_map,
        )
    )

    return [
        {
            "specialist": "stage0-deterministic",
            "role": "Stage 0 Deterministic Gate",
            "model": "deterministic",
            "checked_count": len(hunk_entries) + (1 if commit_msg.strip() else 0),
            "duplicate_count": 0,
            "finding_count": len(findings),
            "findings": findings,
            "duration_sec": 0.01,
        }
    ]


def _merge_line_windows(
    modified_lines: list[int],
    total_lines: int,
    radius: int = CONTEXT_WINDOW_RADIUS,
) -> list[tuple[int, int]]:
    """Merges `[ln - radius, ln + radius]` intervals around `modified_lines`."""
    windows: list[tuple[int, int]] = []
    for ln in modified_lines:
        start = max(1, ln - radius)
        end = min(total_lines, ln + radius)
        if windows and start <= windows[-1][1] + 5:
            windows[-1] = (windows[-1][0], max(windows[-1][1], end))
        else:
            windows.append((start, end))
    return windows


def build_enclosing_file_context(
    target_manifest: dict[str, Any],
    repo_dir: str | Path = ".",
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> str:
    """Extracts line-numbered enclosing context around modified hunks for each changed file."""
    effective_sha = _resolve_provider_commit_sha(
        target_manifest, commit_file_provider, commit_sha
    )
    repo_root = _resolve_manifest_repo_root(target_manifest, repo_dir)
    diff_text = extract_manifest_diff_text(target_manifest)
    allowed_map = incremental_changed_lines(target_manifest)
    if allowed_map is not None:
        raw_removed = target_manifest.get("removed_lines_by_file")
        scoped_diff = filter_unified_diff_to_lines(
            diff_text, allowed_map, removed_lines_by_file=raw_removed,
        )
        rem_map = normalize_line_map(raw_removed)
        scoped_spans = extract_diff_spans_map(scoped_diff)
        hunk_entries: dict[str, list[tuple[int, str]]] = {}
        for path, entries in parse_unified_diff_hunk_entries(scoped_diff).items():
            norm_path = normalize_repo_rel_path(path, strip_git_prefix=False)
            span = scoped_spans.get(norm_path)
            old_p = (
                span.old_path
                if span is not None and span.old_path != norm_path
                and span.old_path not in scoped_spans
                else None
            )
            ok = allowed_map.get(norm_path) or set()
            if old_p:
                ok = ok | (allowed_map.get(old_p) or set())
            has_rem = bool(rem_map.get(norm_path) or (old_p and rem_map.get(old_p)))
            kept = [
                (ln, txt) for ln, txt in entries
                if ln in ok or (has_rem and txt.startswith(("-", "@@")))
            ]
            if kept:
                hunk_entries[path] = kept
    else:
        hunk_entries = parse_unified_diff_hunk_entries(diff_text)
    if not hunk_entries:
        return "(no changed files)"

    sections: list[str] = []
    total_chars = 0
    num_files = max(1, len(hunk_entries))
    per_file_budget = min(
        MAX_ENCLOSING_CHARS_PER_FILE,
        max(3000, MAX_ENCLOSING_TOTAL_CHARS // num_files),
    )

    for file_path, entries in hunk_entries.items():
        if total_chars >= MAX_ENCLOSING_TOTAL_CHARS:
            break
        loaded = read_repo_file_text(
            repo_root,
            file_path,
            commit_file_provider=commit_file_provider,
            commit_sha=effective_sha,
        )
        if loaded is None:
            continue
        resolved_rel, content = loaded
        file_lines = content.splitlines()
        if not file_lines:
            continue

        mod_lines = sorted({
            min(ln, len(file_lines))
            if txt.startswith(("-", "@@")) and ln == len(file_lines) + 1
            else ln
            for ln, txt in entries
            if 1 <= ln <= len(file_lines)
            or (txt.startswith(("-", "@@")) and ln == len(file_lines) + 1)
        })
        if not mod_lines:
            continue
        mod_set = set(mod_lines)
        windows = _merge_line_windows(mod_lines, len(file_lines))

        file_snippets: list[str] = []
        file_chars = 0
        for start, end in windows:
            numbered = [
                f"{'+' if ln in mod_set else ' '} {ln:4d}: {file_lines[ln - 1]}"
                for ln in range(start, end + 1)
            ]
            block = (
                f"--- {file_path} (lines {start}..{end} of {len(file_lines)}) ---\n"
                + "\n".join(numbered)
            )
            if file_chars + len(block) > per_file_budget and file_snippets:
                break
            file_snippets.append(block)
            file_chars += len(block)

        if file_snippets:
            section_text = (
                f"### Enclosing File Context: `{file_path}`\n"
                + "\n\n".join(file_snippets)
            )
            sections.append(section_text)
            total_chars += len(section_text)
            append_companion_headers(
                file_path,
                None,
                file_lines,
                sections,
                repo_root=repo_root,
                resolved_rel_path=resolved_rel,
                commit_file_provider=commit_file_provider,
                commit_sha=effective_sha,
            )

    return "\n\n".join(sections) if sections else "(enclosing file context unavailable)"


def classify_review_risk_tier(
    target_manifest: dict[str, Any],
    repo_dir: str | Path = ".",
    force_full: bool = False,
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> dict[str, Any]:
    """Classifies a change into `stage0_blocked`, `stage0_only`, `lite`, or `full` risk tiers.

    - `stage0_blocked`: Stage 0 deterministic checks found >=1 `blocking` defect (0 LLM tokens).
    - `stage0_only`: 0 code lines changed (docs, configs, OWNERS, or BUILD.bazel passing Stage 0),
      or `code_lines_changed <= AEMU_STAGE0_ONLY_MAX_CODE_LINES` (0 LLM tokens).
    - `lite`: 1..`LITE_SWARM_MAX_CODE_LINES` (30) modified code lines; runs fast `flash` wave.
    - `full`: >`LITE_SWARM_MAX_CODE_LINES` modified code lines or `force_full=True`.
    """
    stage0_outputs = run_deterministic_stage0(
        target_manifest,
        repo_dir=repo_dir,
        commit_file_provider=commit_file_provider,
        commit_sha=commit_sha,
    )
    stage0_findings = stage0_outputs[0].get("findings") or []
    stage0_blocking = sum(1 for f in stage0_findings if f.get("severity") == "blocking")

    changed_map = target_manifest.get("changed_lines_by_file") or {}
    code_files, code_lines_changed = count_code_lines_changed(
        extract_manifest_diff_text(target_manifest),
        changed_map,
        CODE_REVIEW_EXTENSIONS,
        is_incremental=(target_manifest.get("review_scope") == "incremental"),
        removed_lines_by_file=target_manifest.get("removed_lines_by_file"),
    )

    try:
        stage0_max_code_lines = max(
            0, int(os.environ.get("AEMU_STAGE0_ONLY_MAX_CODE_LINES", "0"))
        )
    except ValueError:
        stage0_max_code_lines = 0

    if force_full:
        risk_tier = "full"
    elif code_lines_changed <= stage0_max_code_lines:
        risk_tier = "stage0_blocked" if stage0_blocking > 0 else "stage0_only"
    elif code_lines_changed <= LITE_SWARM_MAX_CODE_LINES:
        risk_tier = "lite"
    else:
        risk_tier = "full"

    return {
        "risk_tier": risk_tier,
        "code_files": code_files,
        "code_lines_changed": code_lines_changed,
        "stage0_blocking_count": stage0_blocking,
        "stage0_outputs": stage0_outputs,
    }


__all__ = [
    "BLOCKING_CAPABLE_CATEGORIES",
    "BLOCKING_CAPABLE_SPECIALISTS",
    "CODE_REVIEW_EXTENSIONS",
    "CONTEXT_WINDOW_RADIUS",
    "IndexedBlockingCandidate",
    "LITE_SWARM_MAX_CODE_LINES",
    "MAX_ENCLOSING_CHARS_PER_FILE",
    "MAX_ENCLOSING_TOTAL_CHARS",
    "MAX_VERIFIER_CANDIDATES",
    "NEAR_HUNK_SNAP_DISTANCE",
    "SEVERITY_RANK",
    "VERIFIER_SCHEMA",
    "apply_verifier_decisions",
    "apply_verifier_to_specialist_outputs",
    "build_enclosing_file_context",
    "build_refutation_verifier_prompt",
    "classify_review_risk_tier",
    "collect_blocking_candidates",
    "index_blocking_candidates",
    "index_specialist_output_candidates",
    "normalize_stage1_outputs",
    "resolve_manifest_commit_dialect",
    "run_deterministic_stage0",
]
