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
"""Formal-spec hygiene adapter for `gerrit stack pre-upload`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from commands.gerrit.stack.diff_lines import parse_tolerant_diff_spans
from commands.gerrit.stack.pre_upload_types import ChangedFile
from core.git import GitService
from lib.commit_file_provider import (
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    GitBlobCommitFileProvider,
    TreeDiffEntry,
    TreeDiffStatus,
    WORKING_TREE_REF,
    WorkingTreeFileProvider,
    validate_relative_repo_path,
)
from lib.formal.anchors import FileDiffLineSpans
from lib.formal.manifest import (
    FormalHygieneProvider,
    FormalSpecHygieneResult,
    check_formal_spec_hygiene,
    stanza_mentions_formal_path,
)

_UNBORN_REF = "__UNBORN_HEAD__"
_PROVIDER_BASE_REF = "__BASE__"


def span_to_tree_diff_entry(span: FileDiffLineSpans) -> TreeDiffEntry:
    """Converts a parsed `FileDiffLineSpans` into a `TreeDiffEntry`."""
    status: TreeDiffStatus = (
        "A" if span.is_addition else "D" if span.is_deletion else
        "R" if span.is_rename else "C" if span.is_copy else "M")
    return TreeDiffEntry(
        status,
        span.old_path,
        span.new_path,
        None,
        None,
        span.old_mode,
        span.new_mode,
    )


def _build_diff_entries(
    spans: tuple[FileDiffLineSpans, ...],
    files: Sequence[ChangedFile],
    fallback_entry_fn: Callable[[ChangedFile], TreeDiffEntry],
) -> tuple[TreeDiffEntry, ...]:
    entries: list[TreeDiffEntry] = []
    seen: set[str] = set()
    # Coalesce split D+A stanzas (emitted by `git diff` on typechanges such as
    # symlink <-> regular file) into one `"T"` entry matching `git diff-tree`.
    added_paths = {s.new_path for s in spans if s.is_addition and s.new_path}
    deleted_by_path = {
        s.old_path: s for s in spans if s.is_deletion and s.old_path
    }
    coalesced: set[str] = set()
    for span in spans:
        if span.is_deletion and span.old_path in added_paths:
            continue
        if span.is_addition and span.new_path in deleted_by_path:
            path = span.new_path
            del_span = deleted_by_path[path]
            if path not in coalesced:
                coalesced.add(path)
                entries.append(
                    TreeDiffEntry(
                        "T",
                        path,
                        path,
                        None,
                        None,
                        del_span.old_mode,
                        span.new_mode,
                    ))
        else:
            entries.append(span_to_tree_diff_entry(span))
        seen.update(p for p in (span.old_path, span.new_path) if p)
    for f in files:
        if f.path not in seen:
            entries.append(fallback_entry_fn(f))
    return tuple(entries)


class _WorkingTreeDiffProvider:
    """Bridges `WorkingTreeFileProvider` and parsed diff spans to `FormalHygieneProvider`."""

    def __init__(
        self,
        wt: WorkingTreeFileProvider,
        has_head: bool,
        spans: tuple[FileDiffLineSpans, ...],
        files: Sequence[ChangedFile],
    ) -> None:
        self._wt = wt
        self._has_head = has_head
        self._spans = spans
        self._files = tuple(files)

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        del tree_a, tree_b, detect_renames, detect_copies
        entries = _build_diff_entries(self._spans, self._files,
                                      self._entry_for_file)
        # `git diff` omits mode headers on modified or 100%-renamed symlinks;
        # probe disk when `new_mode` is empty so mode `120000` is still
        # surfaced to spec hygiene.
        return tuple(
            TreeDiffEntry(
                e.status,
                e.old_path,
                e.new_path,
                e.old_blob_oid,
                e.new_blob_oid,
                old_mode=e.old_mode,
                new_mode="120000",
                similarity=e.similarity,
            ) if e.new_path is not None and not e.new_mode
            and self._wt.is_symlink(WORKING_TREE_REF, e.new_path) else e
            for e in entries)

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        if commit_sha == _UNBORN_REF:
            return None
        return self._wt.read_blob_text(
            commit_sha,
            rel_path,
            max_bytes=max_bytes,
            encoding_errors=encoding_errors,
        )

    def _entry_for_file(self, f: ChangedFile) -> TreeDiffEntry:
        rel = validate_relative_repo_path(f.path)
        in_head = self._has_head and self._wt.file_exists("HEAD", rel)
        if self._wt.is_symlink(WORKING_TREE_REF, rel):
            status: TreeDiffStatus = "M" if in_head else "A"
            return TreeDiffEntry(status,
                                 rel if in_head else None,
                                 rel,
                                 None,
                                 None,
                                 new_mode="120000")
        on_disk = self._wt.file_exists(WORKING_TREE_REF, rel)
        if in_head and not on_disk:
            return TreeDiffEntry("D", rel, None, None, None)
        if not in_head and on_disk:
            return TreeDiffEntry("A", None, rel, None, None, new_mode="100644")
        return TreeDiffEntry("M", rel, rel, None, None)


def run_formal_spec_hygiene(
    *,
    commit: str,
    repo_root: Path | None,
    diff_text: str,
    files: Sequence[ChangedFile],
    diff_spans: tuple[FileDiffLineSpans, ...] | None = None,
    provider: FormalHygieneProvider | None = None,
    git_service: GitService | None = None,
) -> FormalSpecHygieneResult:
    """Runs `check_formal_spec_hygiene` on committed or working-tree targets."""
    if provider is not None:
        return check_formal_spec_hygiene(
            provider,
            _PROVIDER_BASE_REF,
            commit or WORKING_TREE_REF,
        )
    if repo_root is None:
        raise ValueError(
            "repo_root or an explicit FormalHygieneProvider is required.")
    if commit:
        git_provider = GitBlobCommitFileProvider(
            repo_root, git_service=git_service)
        info, base_oid = git_provider.resolve_first_parent_base(commit)
        return check_formal_spec_hygiene(
            git_provider,
            base_oid,
            info.commit_sha,
        )
    wt = WorkingTreeFileProvider(repo_root, git_service=git_service)
    has_head = wt.has_base_commit()
    spans = (diff_spans if diff_spans is not None else
             parse_tolerant_diff_spans(
                 diff_text,
                 is_protected_stanza=stanza_mentions_formal_path,
             ))
    return check_formal_spec_hygiene(
        _WorkingTreeDiffProvider(wt, has_head, spans, files),
        "HEAD" if has_head else _UNBORN_REF,
        WORKING_TREE_REF,
    )


__all__ = [
    "run_formal_spec_hygiene",
    "span_to_tree_diff_entry",
    "stanza_mentions_formal_path",
]
