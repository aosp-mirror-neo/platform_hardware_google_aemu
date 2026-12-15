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
"""In-memory `CommitFileProvider` stub with fault and glob injection."""

from __future__ import annotations

from collections.abc import Mapping

from lib.commit_file_provider import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    EncodingErrorMode,
    PrePostFilePair,
    TreeDiffEntry,
)
from lib.dependency_graph import TreeSnapshotView


class StubCommitFileProvider(CommitFileProvider):
    """In-memory `CommitFileProvider` supporting fault & glob injection."""

    def __init__(
        self,
        *,
        pre_blobs: Mapping[str, str | None] | None = None,
        post_blobs: Mapping[str, str | None] | None = None,
        dep_paths: frozenset[str] = frozenset(),
        too_large_paths: frozenset[str] = frozenset(),
        error_paths: frozenset[str] = frozenset(),
        glob_map: Mapping[str, tuple[str, ...]] | None = None,
        dep_error: bool = False,
        glob_error: bool = False,
    ) -> None:
        self._pre = dict(pre_blobs or {})
        self._post = dict(post_blobs or {})
        self._deps = dep_paths
        self._too_large = too_large_paths
        self._errors = error_paths
        self._glob_map = dict(glob_map or {})
        self._dep_error = dep_error
        self._glob_error = glob_error
        self.read_calls = 0

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        del commit_sha
        return rel_path in self._post and self._post[rel_path] is not None

    def glob_nonempty_files(self, commit_sha: str, p: str) -> tuple[str, ...]:
        del commit_sha
        if self._glob_error:
            raise CommitFileProviderError(
                f"glob failed: {p}",
                error_code="GLOB_ERROR",
            )
        return self._glob_map.get(p, ())

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        del commit_sha, max_bytes, encoding_errors
        return self._post.get(rel_path)

    def read_pre_image(
        self,
        commit_sha: str,
        old_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        del commit_sha, max_bytes, encoding_errors
        self.read_calls += 1
        if old_path in self._too_large:
            raise BlobTooLargeError(
                f"{old_path} > limit",
                rel_path=old_path,
                size_bytes=2_000_000,
                max_bytes=1_048_576,
            )
        if old_path in self._errors:
            raise CommitFileProviderError(
                f"read error: {old_path}",
                error_code="WORKTREE_READ_ERROR",
            )
        return self._pre.get(old_path)

    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        del commit_sha, max_bytes, encoding_errors
        self.read_calls += 1
        if new_path in self._too_large:
            raise BlobTooLargeError(
                f"{new_path} > limit",
                rel_path=new_path,
                size_bytes=2_000_000,
                max_bytes=1_048_576,
            )
        if new_path in self._errors:
            raise CommitFileProviderError(
                f"read error: {new_path}",
                error_code="WORKTREE_READ_ERROR",
            )
        return self._post.get(new_path)

    def read_file_pair(
        self,
        commit_sha: str,
        *,
        old_path: str | None,
        new_path: str | None,
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> PrePostFilePair:
        del commit_sha, max_bytes, encoding_errors
        return PrePostFilePair(
            old_path=old_path,
            new_path=new_path,
            pre_text=self._pre.get(old_path) if old_path else None,
            post_text=self._post.get(new_path) if new_path else None,
            pre_blob_oid=None,
            post_blob_oid=None,
        )

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        del tree_a, tree_b, detect_renames, detect_copies
        return ()

    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = 1_048_576,
    ) -> TreeSnapshotView:
        del commit_sha, max_blob_bytes
        paths = frozenset(self._post.keys() | self._pre.keys())
        return TreeSnapshotView(paths, {}, lambda p: self._post.get(p))

    def stateful_dependency_paths(
        self,
        commit_sha: str,
        seed_paths: object,
        *,
        max_hops: int = 3,
        max_package_siblings: int = 64,
        include_cap_marker: bool = True,
        max_blob_bytes: int = 1_048_576,
    ) -> frozenset[str]:
        del commit_sha, seed_paths, max_hops, max_package_siblings
        del include_cap_marker, max_blob_bytes
        if self._dep_error:
            raise CommitFileProviderError(
                "dep graph probe failed",
                error_code="DEP_GRAPH_ERROR",
            )
        return self._deps


__all__ = ("StubCommitFileProvider",)
