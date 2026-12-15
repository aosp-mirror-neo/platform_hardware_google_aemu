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
"""Pure zero-I/O fail-closed commit formal spec hygiene adapter."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Final

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    PrePostFilePair,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView
from lib.formal.anchor_primitives import (
    FormalGateError,
    normalize_path_map,
    normalize_relative_path,
)
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_spans import parse_unified_diff_list
from lib.formal.gate_v2_result_types import CommitBoundaryEvidence
from lib.formal.manifest import (
    FORMAL_SPEC_EXTENSIONS,
    FORMAL_SPEC_FILENAMES,
    VERIFICATION_MANIFEST_PATH,
    check_formal_spec_hygiene,
    normalize_manifest_path,
)
from lib.formal.receipt_primitives import normalize_git_oid
from lib.formal.spec_hygiene import (
    FormalHygieneViolation,
    FormalSpecHygieneResult,
)
from lib.formal.state_surface_types import StateSurfaceVerdict
from lib.git_primitives import empty_tree_oid

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _is_formal_or_manifest_path(raw_path: str) -> bool:
    norm = normalize_relative_path(raw_path, label="root_tree_path")
    posix = PurePosixPath(norm)
    if (posix.name.lower() in FORMAL_SPEC_FILENAMES
            or posix.suffix.lower() in FORMAL_SPEC_EXTENSIONS):
        return True
    return normalize_manifest_path(norm) == VERIFICATION_MANIFEST_PATH


class _RootSnapshotHygieneProvider(CommitFileProvider):
    """Read-only `CommitFileProvider` proxy over a root `TreeSnapshotView`."""

    def __init__(
        self,
        delegate: CommitFileProvider,
        empty_oid: str,
        commit_sha: str,
        snapshot: TreeSnapshotView,
    ) -> None:
        self._delegate = delegate
        self._empty_oid = empty_oid
        self._commit_sha = commit_sha
        self._snapshot = snapshot

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        if commit_sha == self._empty_oid:
            return False
        return self._delegate.file_exists(commit_sha, rel_path)

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        if commit_sha == self._empty_oid:
            return ()
        return self._delegate.glob_nonempty_files(commit_sha, pattern)

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        if commit_sha == self._empty_oid:
            return None
        return self._delegate.read_blob_text(
            commit_sha,
            rel_path,
            max_bytes=max_bytes,
            encoding_errors=encoding_errors,
        )

    def read_pre_image(
        self,
        commit_sha: str,
        old_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        return self._delegate.read_pre_image(
            commit_sha,
            old_path,
            max_bytes=max_bytes,
            encoding_errors=encoding_errors,
        )

    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        return self._delegate.read_post_image(
            commit_sha,
            new_path,
            max_bytes=max_bytes,
            encoding_errors=encoding_errors,
        )

    def read_file_pair(
        self,
        commit_sha: str,
        *,
        old_path: str | None,
        new_path: str | None,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> PrePostFilePair:
        return self._delegate.read_file_pair(
            commit_sha,
            old_path=old_path,
            new_path=new_path,
            max_bytes=max_bytes,
            encoding_errors=encoding_errors,
        )

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        del detect_renames, detect_copies
        if tree_a == self._empty_oid and tree_b == self._commit_sha:
            return tuple(
                TreeDiffEntry("A", None, p, None,
                              self._snapshot.blob_oids.get(p), "", "100644")
                for p in sorted(self._snapshot.paths))
        return self._delegate.diff_trees(tree_a, tree_b)

    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> TreeSnapshotView:
        return self._delegate.build_tree_snapshot_view(
            commit_sha,
            max_blob_bytes=max_blob_bytes,
        )


def _hygiene_error(message: str) -> FormalSpecHygieneResult:
    return FormalSpecHygieneResult(
        ok=False,
        violation_details=(FormalHygieneViolation(path="", message=message), ),
    )


def _screen_root_snapshot(
    provider: CommitFileProvider,
    empty_oid: str,
    commit_sha: str,
) -> FormalSpecHygieneResult:
    """Screens a root commit via `build_tree_snapshot_view` fail-closed."""
    try:
        snap = provider.build_tree_snapshot_view(commit_sha)
    except CommitFileProviderError as exc:
        return _hygiene_error(
            f"Spec hygiene verification failed for root commit "
            f"{commit_sha[:12]}: {exc}"
        )
    try:
        has_formal = any(
            _is_formal_or_manifest_path(p) for p in sorted(snap.paths))
    except ValueError as exc:
        return _hygiene_error(
            f"Invalid path while screening root commit {commit_sha[:12]}: "
            f"{exc}"
        )
    if not has_formal:
        return FormalSpecHygieneResult(ok=True)
    proxy = _RootSnapshotHygieneProvider(provider, empty_oid, commit_sha, snap)
    try:
        return check_formal_spec_hygiene(proxy, empty_oid, commit_sha)
    except CommitFileProviderError as exc:
        return _hygiene_error(
            f"Spec hygiene verification failed for root commit "
            f"{commit_sha[:12]}: {exc}"
        )


def run_commit_spec_hygiene(
    provider: CommitFileProvider,
    parent_sha: str | None,
    commit_sha: str,
    *,
    is_root: bool,
) -> FormalSpecHygieneResult:
    """Verifies formal spec hygiene fail-closed for normal and root commits."""
    if parent_sha is not None:
        try:
            return check_formal_spec_hygiene(provider, parent_sha, commit_sha)
        except CommitFileProviderError as exc:
            return _hygiene_error(
                f"Spec hygiene verification failed for "
                f"{parent_sha[:12]}..{commit_sha[:12]}: {exc}"
            )
    if not is_root:
        return _hygiene_error(
            f"Spec hygiene verification failed for {commit_sha[:12]}: "
            "parent_sha is unavailable and commit is not verified as root."
        )
    fmt = getattr(provider, "object_format", "sha1")
    empty_oid = empty_tree_oid(fmt)
    try:
        return check_formal_spec_hygiene(provider, empty_oid, commit_sha)
    except CommitFileProviderError:
        return _screen_root_snapshot(provider, empty_oid, commit_sha)


def merge_spans_by_path(
    diff_text: str,
    diffs_by_file: Mapping[str, FileDiffLineSpans] | None,
) -> dict[str, FileDiffLineSpans]:
    """Resolves canonical per-path `FileDiffLineSpans` from map or diff."""
    if diffs_by_file is not None:
        return dict(normalize_path_map(diffs_by_file, label="diffs_by_file"))
    if not diff_text.strip():
        return {}
    spans = parse_unified_diff_list(diff_text, strict=True)
    return {span.canonical_path: span for span in spans}


def validate_state_surface_coverage(
    *,
    clean_sha: str,
    ss_verdict: StateSurfaceVerdict,
    boundary_ev: CommitBoundaryEvidence,
) -> None:
    """Fails closed when `ss_verdict` mismatches commit SHA or omits changes."""
    if ss_verdict.commit_sha is not None:
        try:
            ss_sha = normalize_git_oid(
                ss_verdict.commit_sha,
                label="state_surface_verdict.commit_sha",
            )
        except ValueError as exc:
            raise FormalGateError(
                f"Invalid StateSurfaceVerdict.commit_sha: {exc}",
                error_code="STATE_SURFACE_COMMIT_MISMATCH",
                remediation="Generate StateSurfaceVerdict for exact commit.",
                cause=exc,
            ) from exc
        if ss_sha != clean_sha:
            raise FormalGateError(
                f"StateSurfaceVerdict commit_sha {ss_sha[:12]} != target "
                f"commit {clean_sha[:12]}.",
                error_code="STATE_SURFACE_COMMIT_MISMATCH",
                remediation="Generate StateSurfaceVerdict for exact commit.",
            )
    covered_paths: set[str] = set()
    for dec in ss_verdict.file_decisions:
        covered_paths.add(dec.rel_path)
        if dec.old_path is not None:
            covered_paths.add(dec.old_path)
    missing = sorted(
        set(boundary_ev.single_commit_changed_files) - covered_paths)
    if missing:
        raise FormalGateError(
            f"StateSurfaceVerdict omits {len(missing)} changed file(s) from "
            f"commit {clean_sha[:12]}: {missing[:5]}.",
            error_code="INCOMPLETE_DIFF_COVERAGE",
            remediation="Provide the complete single-commit unified diff for "
            "parent(C_i)..C_i.",
        )


__all__ = [
    "merge_spans_by_path",
    "run_commit_spec_hygiene",
    "validate_state_surface_coverage",
]
