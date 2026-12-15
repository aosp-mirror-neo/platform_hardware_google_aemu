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
"""`WorkingTreeFileProvider` backed by live disk reads and Git `HEAD` blobs."""

from __future__ import annotations

from pathlib import Path

from core.git import GitService
from core.process import ProcessRunner
from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    PathContainmentError,
    PrePostFilePair,
    TreeDiffEntry,
    WORKING_TREE_REF,
)
from lib.commit_tree_index import (
    git_blob_oid_bytes,
    glob_match_posix,
    validate_git_ref,
    validate_relative_repo_path,
)
from lib.dependency_graph import TreeSnapshotView
from lib.git_blob_provider import GitBlobCommitFileProvider
from lib.git_worktree_layout import (
    DEFAULT_GIT_TIMEOUT_SEC,
    GitWorktreeLayout,
)
from lib.worktree_fs_io import (
    LazyWorktreeOidMap,
    MAX_WORKTREE_SCAN_FILES,
    decode_worktree_bytes,
    git_blob_oid_bounded_file,
    is_contained_worktree_symlink,
    iter_contained_worktree_files,
    read_bounded_worktree_bytes,
    resolve_contained_worktree_path,
    sha256_bounded_file,
)


class WorkingTreeFileProvider(CommitFileProvider):
    """Reads uncommitted post-images from disk, `HEAD` pre-images from Git."""

    def __init__(
        self,
        repo_path: Path | str,
        *,
        runner: ProcessRunner | None = None,
        git_service: GitService | None = None,
        layout: GitWorktreeLayout | None = None,
        timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
        base_ref: str = "HEAD",
        max_scan_files: int = MAX_WORKTREE_SCAN_FILES,
    ) -> None:
        self._git = GitBlobCommitFileProvider(repo_path,
                                              runner=runner,
                                              git_service=git_service,
                                              layout=layout,
                                              timeout_sec=timeout_sec)
        wt_root = self._git.layout.worktree_root
        if wt_root is None:
            raise CommitFileProviderError(
                f"WorkingTreeFileProvider requires a non-bare repository with "
                f"a working tree (gitdir={self._git.layout.gitdir!s}).",
                error_code="BARE_REPOSITORY",
                remediation="Use GitBlobCommitFileProvider for bare "
                "repositories or pass a worktree checkout path.")
        if max_scan_files < 0:
            raise ValueError(f"Invalid max_scan_files={max_scan_files!r}: "
                             "expected an integer >= 0.")
        self._worktree_root: Path = wt_root.resolve(strict=False)
        self._base_ref: str = validate_git_ref(base_ref, label="base ref")
        self._max_scan_files: int = max_scan_files

    @property
    def worktree_root(self) -> Path:
        """Returns the resolved working-tree root directory."""
        return self._worktree_root

    @property
    def git_provider(self) -> GitBlobCommitFileProvider:
        """Returns the underlying `GitBlobCommitFileProvider`."""
        return self._git

    def has_base_commit(self) -> bool:
        """Returns True when `base_ref` resolves to a commit (False on unborn `HEAD`)."""
        if self._git.object_exists(f"{self._base_ref}^{{commit}}"):
            return True
        if self._base_ref == "HEAD" and self._git.is_symbolic_head_unborn():
            return False
        raise CommitFileProviderError(
            f"Base reference {self._base_ref!r} does not resolve to a commit.",
            error_code="COMMIT_NOT_FOUND",
            remediation="Verify base_ref exists or create an initial commit.")

    def is_symbolic_head_unborn(self) -> bool:
        """Returns True if `HEAD` is a symbolic ref with no commits yet."""
        return self._git.is_symbolic_head_unborn()

    def _list_worktree_files(self) -> tuple[str, ...]:
        raw = self._git.list_worktree_ls_files_z(self._worktree_root)
        if raw is None:
            return iter_contained_worktree_files(
                self._worktree_root, max_files=self._max_scan_files)
        found: list[str] = []
        seen: set[str] = set()
        for entry in raw.split("\x00"):
            if not entry or entry in seen:
                continue
            seen.add(entry)
            try:
                norm, full = resolve_contained_worktree_path(
                    self._worktree_root, entry)
            except PathContainmentError:
                continue
            if not full.is_file():
                continue
            found.append(norm)
            if len(found) > self._max_scan_files:
                raise CommitFileProviderError(
                    f"Working tree exceeds {self._max_scan_files} files; "
                    "clean build outputs or narrow scan scope.",
                    error_code="WORKTREE_SCAN_LIMIT_EXCEEDED")
        return tuple(sorted(found))

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        """Checks live disk for `WORKTREE`, or Git blob index for SHAs."""
        if commit_sha != WORKING_TREE_REF:
            return self._git.file_exists(commit_sha, rel_path)
        _, full = resolve_contained_worktree_path(self._worktree_root,
                                                  rel_path)
        return full.is_file()

    def is_symlink(self, commit_sha: str, rel_path: str) -> bool:
        """Checks symlink status on disk (`WORKTREE`) or mode `120000` for SHAs."""
        if commit_sha != WORKING_TREE_REF:
            norm = validate_relative_repo_path(rel_path)
            entry = self._git.get_tree_index(commit_sha).get(norm)
            return entry is not None and entry.mode == "120000"
        return is_contained_worktree_symlink(self._worktree_root, rel_path)

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        """Globs live disk for `WORKTREE`, or Git blob index for SHAs."""
        if commit_sha != WORKING_TREE_REF:
            return self._git.glob_nonempty_files(commit_sha, pattern)
        matches: list[str] = []
        for rel in self._list_worktree_files():
            if not glob_match_posix(rel, pattern):
                continue
            try:
                if (self._worktree_root / rel).stat().st_size > 0:
                    matches.append(rel)
            except OSError:
                continue
        return tuple(sorted(matches))

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads live disk for `WORKTREE`, or Git blob for commit SHAs."""
        if commit_sha != WORKING_TREE_REF:
            return self._git.read_blob_text(commit_sha,
                                            rel_path,
                                            max_bytes=max_bytes,
                                            encoding_errors=encoding_errors)
        norm, full = resolve_contained_worktree_path(self._worktree_root,
                                                     rel_path)
        raw = read_bounded_worktree_bytes(full, norm, max_bytes=max_bytes)
        if raw is None:
            return None
        return decode_worktree_bytes(raw, norm, encoding_errors)

    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads post-image from live disk (`WORKTREE`) or commit blob."""
        return self.read_blob_text(commit_sha,
                                   new_path,
                                   max_bytes=max_bytes,
                                   encoding_errors=encoding_errors)

    def read_pre_image(
        self,
        commit_sha: str,
        old_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads `HEAD:<old_path>` Git blob for `WORKTREE` (empty if unborn)."""
        if commit_sha != WORKING_TREE_REF:
            return self._git.read_pre_image(commit_sha,
                                            old_path,
                                            max_bytes=max_bytes,
                                            encoding_errors=encoding_errors)
        validate_relative_repo_path(old_path)
        if not self.has_base_commit():
            return ""
        return self._git.read_blob_text(self._base_ref,
                                        old_path,
                                        max_bytes=max_bytes,
                                        encoding_errors=encoding_errors)

    def read_file_pair(
        self,
        commit_sha: str,
        *,
        old_path: str | None,
        new_path: str | None,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> PrePostFilePair:
        """Pairs `HEAD` Git-blob pre-image with live-disk post-image."""
        if commit_sha != WORKING_TREE_REF:
            return self._git.read_file_pair(commit_sha,
                                            old_path=old_path,
                                            new_path=new_path,
                                            max_bytes=max_bytes,
                                            encoding_errors=encoding_errors)
        has_head = self.has_base_commit()
        norm_old = (validate_relative_repo_path(old_path)
                    if old_path is not None else None)
        pre_text, pre_oid = None, None
        if norm_old is not None:
            if not has_head:
                pre_text = ""
            else:
                pre_text = self._git.read_blob_text(
                    self._base_ref,
                    norm_old,
                    max_bytes=max_bytes,
                    encoding_errors=encoding_errors)
                if pre_text is not None:
                    base_oid = self._git.resolve_commit_oid(self._base_ref)
                    pre_oid = self._git.lookup_single_blob_oid(
                        base_oid, norm_old)
        norm_new, post_text, post_oid = None, None, None
        if new_path is not None:
            norm_new, full = resolve_contained_worktree_path(
                self._worktree_root, new_path)
            raw = read_bounded_worktree_bytes(full,
                                              norm_new,
                                              max_bytes=max_bytes)
            if raw is not None:
                post_text = decode_worktree_bytes(raw, norm_new,
                                                  encoding_errors)
                post_oid = git_blob_oid_bytes(
                    raw, object_format=self._git.object_format)
        return PrePostFilePair(old_path=norm_old,
                               new_path=norm_new,
                               pre_text=pre_text,
                               post_text=post_text,
                               pre_blob_oid=pre_oid,
                               post_blob_oid=post_oid,
                               is_root_commit=not has_head)

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        """Delegates two-tree diffs to Git (`WORKING_TREE_REF` unsupported)."""
        return self._git.diff_trees(tree_a,
                                    tree_b,
                                    detect_renames=detect_renames,
                                    detect_copies=detect_copies)

    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> TreeSnapshotView:
        """Builds a live disk `TreeSnapshotView` for `WORKTREE` or a SHA."""
        if max_blob_bytes < 0:
            raise ValueError(f"Invalid max_blob_bytes={max_blob_bytes!r}: "
                             "expected an integer >= 0.")
        if commit_sha != WORKING_TREE_REF:
            return self._git.build_tree_snapshot_view(
                commit_sha, max_blob_bytes=max_blob_bytes)
        files = frozenset(self._list_worktree_files())
        oids = LazyWorktreeOidMap(self._worktree_root,
                                  files,
                                  max_bytes=max_blob_bytes,
                                  object_format=self._git.object_format)

        def _read_text(rel_path: str) -> str | None:
            try:
                return self.read_blob_text(WORKING_TREE_REF,
                                           rel_path,
                                           max_bytes=max_blob_bytes,
                                           encoding_errors="replace")
            except (PathContainmentError, BlobTooLargeError,
                    CommitFileProviderError):
                return None

        return TreeSnapshotView(paths=files,
                                blob_oids=oids,
                                read_text_fn=_read_text)


__all__ = [
    "LazyWorktreeOidMap",
    "WorkingTreeFileProvider",
    "decode_worktree_bytes",
    "git_blob_oid_bounded_file",
    "iter_contained_worktree_files",
    "read_bounded_worktree_bytes",
    "resolve_contained_worktree_path",
    "sha256_bounded_file",
]
