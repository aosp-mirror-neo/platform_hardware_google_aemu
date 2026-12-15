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
"""Shared in-memory `CommitFileProvider` fake for hermetic unit tests."""

from __future__ import annotations

from collections.abc import Mapping

from lib.commit_file_provider import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    EncodingErrorMode,
    PathContainmentError,
    PrePostFilePair,
    TreeDiffEntry,
    glob_match_posix,
)
from lib.dependency_graph import TreeSnapshotView


class InMemoryCommitFileProvider(CommitFileProvider):
    """Lightweight in-memory `CommitFileProvider` supporting error injection."""

    def __init__(
        self,
        blobs: Mapping[str, str | None] | None = None,
        *,
        pre_blobs: Mapping[str, str | None] | None = None,
        empty_paths: frozenset[str] = frozenset(),
        too_large_paths: frozenset[str] = frozenset(),
        containment_paths: frozenset[str] = frozenset(),
        error_codes: Mapping[str, str] | None = None,
        pre_error_codes: Mapping[str, str] | None = None,
        pre_error: str | None = None,
        post_error: str | None = None,
    ) -> None:
        self._blobs = dict(blobs or {})
        self._pre_blobs = dict(pre_blobs or {})
        self._empty_paths = set(empty_paths)
        self._too_large = set(too_large_paths)
        self._containment = set(containment_paths)
        self._error_codes = dict(error_codes or {})
        self._pre_error_codes = dict(pre_error_codes or {})
        self._pre_error = pre_error
        self._post_error = post_error
        self.glob_calls: list[str] = []
        self.calls: list[tuple[str, str, str]] = []

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        del commit_sha
        if rel_path in self._containment:
            raise PathContainmentError(f"blocked: {rel_path}")
        if rel_path in self._empty_paths:
            return True
        return rel_path in self._blobs and self._blobs[rel_path] is not None

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        del commit_sha
        self.glob_calls.append(pattern)
        out: list[str] = []
        for path, text in self._blobs.items():
            if path in self._empty_paths:
                continue
            if (text or path in self._too_large or
                    path in self._error_codes) and glob_match_posix(
                        path, pattern):
                out.append(path)
        return tuple(sorted(out))

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        del commit_sha, max_bytes, encoding_errors
        if rel_path in self._containment:
            raise PathContainmentError(f"blocked: {rel_path}")
        if rel_path in self._error_codes:
            raise CommitFileProviderError(
                f"injected error for {rel_path}",
                error_code=self._error_codes[rel_path],
            )
        if self._post_error is not None:
            raise CommitFileProviderError("err", error_code=self._post_error)
        if rel_path in self._too_large:
            raise BlobTooLargeError(
                f"too large: {rel_path}",
                rel_path=rel_path,
                size_bytes=999,
                max_bytes=10,
            )
        if rel_path in self._empty_paths:
            return ""
        return self._blobs.get(rel_path)

    def read_pre_image(
        self,
        commit_sha: str,
        old_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        del max_bytes, encoding_errors
        self.calls.append(("pre", commit_sha, old_path))
        if old_path in self._pre_error_codes:
            raise CommitFileProviderError(
                f"injected pre-image error for {old_path}",
                error_code=self._pre_error_codes[old_path],
            )
        if self._pre_error is not None:
            raise CommitFileProviderError("err", error_code=self._pre_error)
        return self._pre_blobs.get(old_path)

    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        self.calls.append(("post", commit_sha, new_path))
        return self.read_blob_text(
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
        max_bytes: int | None = None,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> PrePostFilePair:
        del commit_sha, max_bytes, encoding_errors
        return PrePostFilePair(old_path, new_path, None, None, None, None)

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
        max_blob_bytes: int = 1024,
    ) -> TreeSnapshotView:
        del commit_sha, max_blob_bytes
        all_paths = frozenset(self._blobs.keys()) | frozenset(self._empty_paths)
        return TreeSnapshotView(
            paths=all_paths,
            blob_oids={p: "0" * 40 for p in all_paths},
            read_text_fn=lambda p: self._blobs.get(p),
        )


__all__ = ["InMemoryCommitFileProvider"]
