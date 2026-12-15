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
"""Pure zero-I/O diff synthesis, root hygiene, and boundary checks."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
import difflib
from typing import Final, Literal

from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    PrePostFilePair,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal.anchor_primitives import (
    UNSET,
    UnsetType,
    normalize_relative_path,
    require_int,
    split_blob_lines,
)
from lib.formal.diff_spans import parse_unified_diff
from lib.formal.receipt_schema import (
    MIN_BOUNDARY_REASON_LEN,
    ReceiptValidationIssue,
    normalize_git_oid,
    normalize_optional_git_oid,
)
from lib.formal.red_green_types import RedGreenPhase, RedGreenStatus
from lib.formal.red_green_verdict import RedGreenVerdict
from lib.formal.state_surface_paths import is_test_path
from lib.formal.upload_gate_chain import (
    is_regular_blob_mode,
    list_commit_diff_entries,
    object_format_for_provider,
    resolve_single_parent_oid,
)
from lib.formal.upload_gate_results import CommitBoundaryCheckResult
from lib.git_primitives import empty_tree_oid

__PURE_ZERO_IO__: Final[bool] = True

_UNSAFE_QUOTE_CHARS: Final[frozenset[str]] = frozenset(
    {'"', "\\", "\t", "\r", "\n", "\x07", "\x08", "\x0c", "\x0b"})


def quote_git_diff_path(path_with_prefix: str) -> str:
    """C-quotes a Git diff path when it contains unsafe chars or delimiters."""
    # Quote paths containing " b/" or " and " so diff_hunk_parser cannot
    # mis-split `diff --git a/... b/...` or `Binary files ... and ... differ`.
    needs_quote = (any(
        ch in _UNSAFE_QUOTE_CHARS or ord(ch) < 0x20 for ch in path_with_prefix)
                   or (" b/" in path_with_prefix) or
                   (" and " in path_with_prefix))
    if not needs_quote:
        return path_with_prefix
    escapes = {"\\": "\\\\", '"': '\\"', "\t": "\\t", "\n": "\\n", "\r": "\\r"}
    parts: list[str] = ['"']
    for ch in path_with_prefix:
        if ch in escapes:
            parts.append(escapes[ch])
        elif ord(ch) < 0x20:
            parts.append(f"\\{ord(ch):03o}")
        else:
            parts.append(ch)
    parts.append('"')
    return "".join(parts)


class RootHygieneProviderAdapter(CommitFileProvider):
    """Lightweight wrapper supplying an empty tree OID for root commits."""

    def __init__(self, inner: CommitFileProvider, empty_oid: str) -> None:
        self._inner = inner
        self._empty_oid = empty_oid

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        if commit_sha == self._empty_oid:
            return False
        return self._inner.file_exists(commit_sha, rel_path)

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        if commit_sha == self._empty_oid:
            return ()
        return self._inner.glob_nonempty_files(commit_sha, pattern)

    def read_blob_text(self, commit_sha: str, rel_path: str, *,
                       max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
                       encoding_errors: EncodingErrorMode = "replace") -> str | None:
        if commit_sha == self._empty_oid:
            return None
        return self._inner.read_blob_text(
            commit_sha, rel_path, max_bytes=max_bytes,
            encoding_errors=encoding_errors)

    def read_pre_image(self, commit_sha: str, old_path: str, *,
                       max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
                       encoding_errors: EncodingErrorMode = "replace") -> str | None:
        return self._inner.read_pre_image(
            commit_sha, old_path, max_bytes=max_bytes,
            encoding_errors=encoding_errors)

    def read_post_image(self, commit_sha: str, new_path: str, *,
                        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
                        encoding_errors: EncodingErrorMode = "replace") -> str | None:
        return self._inner.read_post_image(
            commit_sha, new_path, max_bytes=max_bytes,
            encoding_errors=encoding_errors)

    def read_file_pair(self, commit_sha: str, *, old_path: str | None = None,
                       new_path: str | None = None,
                       max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
                       encoding_errors: EncodingErrorMode = "replace") -> PrePostFilePair:
        return self._inner.read_file_pair(
            commit_sha, old_path=old_path, new_path=new_path,
            max_bytes=max_bytes, encoding_errors=encoding_errors)

    def diff_trees(self, tree_a: str, tree_b: str, *,
                   detect_renames: bool = True,
                   detect_copies: bool = False) -> tuple[TreeDiffEntry, ...]:
        if tree_a == self._empty_oid:
            return list_commit_diff_entries(
                self._inner, tree_b, None, detect_renames=detect_renames)
        return self._inner.diff_trees(
            tree_a, tree_b, detect_renames=detect_renames,
            detect_copies=detect_copies)

    def build_tree_snapshot_view(self, commit_sha: str, *,
                                 max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES
                                 ) -> TreeSnapshotView:
        if commit_sha == self._empty_oid:
            return TreeSnapshotView(frozenset())
        return self._inner.build_tree_snapshot_view(
            commit_sha, max_blob_bytes=max_blob_bytes)


def make_hygiene_target(
    provider: CommitFileProvider,
    commit_sha: str,
    parent_sha: str | None,
) -> tuple[CommitFileProvider, str]:
    """Returns `(provider_for_hygiene, base_tree_ref)` supporting root commits."""
    if parent_sha is not None:
        return provider, parent_sha
    empty_oid = empty_tree_oid(object_format_for_provider(provider, commit_sha))
    return RootHygieneProviderAdapter(provider, empty_oid), empty_oid


def _read_optional_text_for_diff(
    provider: CommitFileProvider,
    commit_sha: str | None,
    rel_path: str | None,
    max_bytes: int,
) -> tuple[str | None, bool]:
    """Reads text safely; returns `(text_or_none, is_binary_or_unreadable)`."""
    if commit_sha is None or rel_path is None:
        return "", False
    try:
        text = provider.read_blob_text(commit_sha,
                                       rel_path,
                                       max_bytes=max_bytes)
    except (BlobTooLargeError, CommitFileProviderError):
        return None, True
    if text is None:
        return "", False
    if "\x00" in text:
        return None, True
    return text, False


def _format_single_entry_diff(
    entry: TreeDiffEntry,
    provider: CommitFileProvider,
    base_sha: str | None,
    head_sha: str,
    *,
    max_bytes: int,
) -> str:
    """Formats one `TreeDiffEntry` as a `-U0` unified diff section."""
    old_p, new_p = entry.old_path, entry.new_path
    hdr_old = quote_git_diff_path(f"a/{old_p or new_p}")
    hdr_new = quote_git_diff_path(f"b/{new_p or old_p}")
    lines = [f"diff --git {hdr_old} {hdr_new}"]
    if entry.status == "A":
        lines.append(f"new file mode {entry.new_mode or '100644'}")
    elif entry.status == "D":
        lines.append(f"deleted file mode {entry.old_mode or '100644'}")
    elif entry.status in ("R", "C") and old_p and new_p:
        sim = 100 if entry.similarity is None else entry.similarity
        verb = "rename" if entry.status == "R" else "copy"
        lines.extend((
            f"similarity index {sim}%",
            f"{verb} from {quote_git_diff_path(old_p)}",
            f"{verb} to {quote_git_diff_path(new_p)}",
        ))
    elif (entry.status == "M" and entry.old_mode and entry.new_mode and
          entry.old_mode != entry.new_mode):
        lines.extend((f"old mode {entry.old_mode}",
                      f"new mode {entry.new_mode}"))
    non_reg = ((old_p is not None and
                not is_regular_blob_mode(entry.old_mode)) or
               (new_p is not None and not is_regular_blob_mode(entry.new_mode)))
    old_txt, old_bad = _read_optional_text_for_diff(provider, base_sha, old_p,
                                                    max_bytes)
    new_txt, new_bad = _read_optional_text_for_diff(provider, head_sha, new_p,
                                                    max_bytes)
    from_lbl = ("/dev/null"
                if old_p is None else quote_git_diff_path(f"a/{old_p}"))
    to_lbl = ("/dev/null"
              if new_p is None else quote_git_diff_path(f"b/{new_p}"))
    if non_reg or old_bad or new_bad:
        lines.append(f"Binary files {from_lbl} and {to_lbl} differ")
        return "\n".join(lines) + "\n"
    old_lines = [ln + "\n" for ln in split_blob_lines(old_txt or "")]
    new_lines = [ln + "\n" for ln in split_blob_lines(new_txt or "")]
    if old_lines == new_lines:
        return "\n".join(lines) + "\n"
    raw_hunks = list(
        difflib.unified_diff(old_lines,
                             new_lines,
                             fromfile=from_lbl,
                             tofile=to_lbl,
                             n=0,
                             lineterm="\n"))
    if not raw_hunks:
        return "\n".join(lines) + "\n"
    lines.extend((f"--- {from_lbl}", f"+++ {to_lbl}"))
    lines.extend(h.rstrip("\n") for h in raw_hunks[2:])
    return "\n".join(lines) + "\n"


def synthesize_unified_diff(
    provider: CommitFileProvider,
    base_sha: str | None,
    head_sha: str,
    entries: Sequence[TreeDiffEntry],
    *,
    max_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    only_paths: Iterable[str] | None = None,
) -> str:
    """Synthesizes a deterministic `-U0` unified diff matching `diff_spans`."""
    filter_set = (None if only_paths is None else frozenset(
        normalize_relative_path(p, label="only_paths") for p in only_paths))
    # Match `entry.old_path` as well as `entry.path` for `-M` renames so
    # path-filtered diffs (e.g. Partition (ii) screening of a stateful `.py`
    # renamed to `.md`) still emit the rename hunk when filtered by `old_path`.
    chunks = [
        _format_single_entry_diff(entry,
                                  provider,
                                  base_sha,
                                  head_sha,
                                  max_bytes=max_bytes)
        for entry in entries
        if (filter_set is None or entry.path in filter_set or
            (entry.status == "R" and entry.old_path is not None and
             entry.old_path in filter_set))
    ]
    return "".join(chunks)


def _find_added_test_delta_files(
    provider: CommitFileProvider,
    parent_sha: str | None,
    commit_sha: str,
    entries: Sequence[TreeDiffEntry],
) -> list[str]:
    """Returns touched test files that actually add or update test lines."""
    candidates = sorted({
        entry.path
        for entry in entries
        if entry.new_path is not None and is_test_path(entry.new_path)
    })
    if not candidates:
        return []
    raw = synthesize_unified_diff(provider,
                                  parent_sha,
                                  commit_sha,
                                  entries,
                                  only_paths=candidates)
    spans = parse_unified_diff(raw) if raw.strip() else {}
    return sorted(
        fp for fp in candidates
        if fp in spans and bool(spans[fp].post_added_lines))


def verify_commit_boundary_preconditions(
    provider: CommitFileProvider,
    commit_sha: str,
    *,
    parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET,
    diff_entries: Sequence[TreeDiffEntry] | None = None,
    red_green_verdict: RedGreenVerdict | None = None,
    boundary_reason: str | None = None,
    min_boundary_reason_len: int = MIN_BOUNDARY_REASON_LEN,
    detect_renames: bool = True,
) -> CommitBoundaryCheckResult:
    """Checks single-commit `parent(C)..C` `inconclusive_boundary` evidence."""
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    min_len = require_int(min_boundary_reason_len,
                          label="min_boundary_reason_len",
                          minimum=1)
    eff_parent = (resolve_single_parent_oid(provider, clean_sha)
                  if isinstance(parent_sha, UnsetType) else
                  normalize_optional_git_oid(parent_sha, label="parent_sha"))
    entries = (list_commit_diff_entries(
        provider, clean_sha, eff_parent, detect_renames=detect_renames)
               if diff_entries is None else tuple(diff_entries))
    test_files = _find_added_test_delta_files(provider, eff_parent, clean_sha,
                                              entries)
    has_test_delta = bool(test_files)
    issues: list[ReceiptValidationIssue] = []
    if boundary_reason is not None:
        reason_clean = boundary_reason.strip()
        if len(reason_clean) < min_len:
            issues.append(
                ReceiptValidationIssue(
                    code="BOUNDARY_REASON_TOO_SHORT",
                    message=(f"Boundary reason length {len(reason_clean)} < "
                             f"minimum {min_len}."),
                    remediation=(f"Provide a boundary justification of at "
                                 f"least {min_len} characters.")))
    verdict_bound = False
    ev_sha: str | None = None
    if red_green_verdict is not None:
        if not isinstance(red_green_verdict, RedGreenVerdict):
            issues.append(
                ReceiptValidationIssue(
                    code="INVALID_RED_GREEN_VERDICT",
                    message=(f"Expected RedGreenVerdict, got "
                             f"{type(red_green_verdict).__name__}."),
                    remediation="Pass a validated RedGreenVerdict object."))
        elif red_green_verdict.commit_sha != clean_sha:
            issues.append(
                ReceiptValidationIssue(
                    code="BOUNDARY_VERDICT_SHA_MISMATCH",
                    message=(f"RedGreenVerdict commit_sha "
                             f"{red_green_verdict.commit_sha!r} != "
                             f"{clean_sha!r}."),
                    remediation="Re-run non-cached test verification against "
                    "the exact candidate commit SHA."))
        elif (not red_green_verdict.passed or
              red_green_verdict.phase is not RedGreenPhase.GREEN or
              red_green_verdict.status is not RedGreenStatus.GREEN_CONFIRMED):
            issues.append(
                ReceiptValidationIssue(
                    code="BOUNDARY_VERDICT_NOT_GREEN",
                    message=(f"RedGreenVerdict for {clean_sha[:12]} is not "
                             f"GREEN_CONFIRMED (phase="
                             f"{red_green_verdict.phase.value!r}, status="
                             f"{red_green_verdict.status.value!r})."),
                    remediation="Run and pass a GREEN verification step for "
                    "this exact commit SHA."))
        else:
            verdict_bound, ev_sha = True, clean_sha
    if not has_test_delta and not verdict_bound:
        issues.append(
            ReceiptValidationIssue(
                code="MISSING_BOUNDARY_EVIDENCE",
                message=(f"Single-commit diff for {clean_sha[:12]} has no "
                         "test-file delta and no commit-bound GREEN "
                         "RedGreenVerdict."),
                remediation="Add a unit test delta in parent(C)..C or attach "
                "a non-cached GREEN RedGreenVerdict pinned to this exact SHA."))
    return CommitBoundaryCheckResult(
        commit_sha=clean_sha, parent_sha=eff_parent, passed=not issues,
        has_test_delta=has_test_delta, test_delta_files=tuple(test_files),
        red_green_verdict_bound=verdict_bound,
        boundary_evidence_commit_sha=ev_sha, issues=tuple(issues))


__all__ = [
    "RootHygieneProviderAdapter",
    "make_hygiene_target",
    "quote_git_diff_path",
    "synthesize_unified_diff",
    "verify_commit_boundary_preconditions",
]
