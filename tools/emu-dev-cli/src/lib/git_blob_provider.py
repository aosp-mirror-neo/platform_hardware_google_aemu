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
"""`ProcessRunner`-backed Git commit blob and lazy `ls-tree` provider."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path

from core.git import GitService
from core.process import ProcessResult, ProcessRunner
from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    CommitParentsInfo,
    DEFAULT_BLOB_CACHE_ENTRIES,
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    PrePostFilePair,
    TreeDiffEntry,
)
from lib.commit_tree_index import (
    TreeIndex,
    validate_git_ref,
    validate_relative_repo_path,
)
from lib.dependency_graph import TreeSnapshotView
from lib.git_blob_io import (
    GitRunnerFn,
    load_tree_index_via_git,
    lookup_blob_oid_at_ref,
    make_git_runner,
    read_indexed_blob_text,
    read_uncached_blob_text,
    resolve_commit_oid_via_git,
    resolve_empty_tree_oid,
)
from lib.git_commit_history import (
    check_unborn_head,
    inspect_commit_parents,
    read_shallow_oids,
    require_linear_parent,
    resolve_first_parent,
    run_diff_root_commit,
    run_diff_trees,
    verify_linear_parent_chain,
)
from lib.git_primitives import is_commit_oid
from lib.git_worktree_layout import (
    DEFAULT_GIT_TIMEOUT_SEC,
    GitWorktreeLayout,
    discover_worktree_layout,
)
from lib.worktree_fs_io import detect_repo_object_format


class GitBlobCommitFileProvider(CommitFileProvider):
    """`ProcessRunner`-backed Git commit blob and lazy `ls-tree` provider."""

    def __init__(
        self,
        repo_path: Path | str,
        *,
        runner: ProcessRunner | None = None,
        git_service: GitService | None = None,
        layout: GitWorktreeLayout | None = None,
        timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
        blob_cache_size: int = DEFAULT_BLOB_CACHE_ENTRIES,
    ) -> None:
        self._layout: GitWorktreeLayout = (layout if layout is not None else
                                           discover_worktree_layout(repo_path))
        self._timeout_sec: float = float(timeout_sec)
        self._exec_git: GitRunnerFn = make_git_runner(
            runner=runner,
            git_service=git_service,
            timeout_sec=self._timeout_sec,
        )
        self._blob_cache_size: int = max(0, int(blob_cache_size))
        self._tree_cache: dict[str, TreeIndex] = {}
        self._parents_cache: dict[str, CommitParentsInfo] = {}
        self._blob_cache: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._object_format: str | None = None

    @property
    def layout(self) -> GitWorktreeLayout:
        """Returns the discovered `GitWorktreeLayout`."""
        return self._layout

    @property
    def object_format(self) -> str:
        """Returns repository object hash format (`'sha1'` or `'sha256'`)."""
        if self._object_format is None:
            self._object_format = detect_repo_object_format(self._layout)
        return self._object_format

    def is_symbolic_head_unborn(self) -> bool:
        """Returns True if `HEAD` is a symbolic ref with no commits yet."""
        return check_unborn_head(self._run_git)

    def clear_caches(self) -> None:
        """Clears cached tree indexes, parent metadata, and blob texts."""
        self._tree_cache.clear()
        self._parents_cache.clear()
        self._blob_cache.clear()

    def _run_git(self, git_args: Sequence[str]) -> ProcessResult:
        return self._exec_git([
            "-c", "core.quotePath=false", "--git-dir",
            str(self._layout.gitdir), *git_args
        ])

    def list_worktree_ls_files_z(self, worktree_root: Path) -> str | None:
        """Runs `git ls-files -z --cached --others --exclude-standard`."""
        res = self._exec_git([
            "-C", str(worktree_root), "-c", "core.quotePath=false",
            "--git-dir", str(self._layout.gitdir), "--work-tree",
            str(worktree_root), "ls-files", "-z", "--cached", "--others",
            "--exclude-standard"
        ])
        return res.stdout if res.ok else None

    def object_exists(self, object_ref: str) -> bool:
        """Returns True if `object_ref` resolves to a local Git object."""
        ref = validate_git_ref(object_ref, label="object ref")
        return self._run_git(["cat-file", "-e", ref]).ok

    def resolve_commit_oid(self, ref: str) -> str:
        """Resolves a revision string to its canonical lowercase commit OID."""
        cleaned = validate_git_ref(ref)
        return resolve_commit_oid_via_git(
            self._run_git, self.object_exists, cleaned)

    def get_commit_parents(self, commit_sha: str) -> CommitParentsInfo:
        """Returns parent OIDs plus root vs shallow-graft classification."""
        return inspect_commit_parents(self._layout, self._run_git, commit_sha,
                                      self._parents_cache)

    def resolve_first_parent_base(
        self,
        commit_sha: str,
    ) -> tuple[CommitParentsInfo, str]:
        """Resolves `(info, first_parent_or_empty_tree_oid)` checking shallow grafts."""
        info, parent_oid = resolve_first_parent(
            self._layout,
            self._run_git,
            self.object_exists,
            commit_sha,
            self._parents_cache,
        )
        base_oid = (parent_oid if parent_oid is not None else
                    resolve_empty_tree_oid(
                        self._layout.worktree_root or self._layout.gitdir,
                        object_format=self.object_format,
                    ))
        return info, base_oid

    def assert_linear_parent_chain(
        self,
        base_sha: str | None,
        tip_sha: str,
    ) -> tuple[str, ...]:
        """Checks `base_sha..tip_sha` has no merge commits or shallow grafts."""
        return verify_linear_parent_chain(
            self._layout,
            self._run_git,
            self.object_exists,
            base_sha,
            tip_sha,
            self._parents_cache,
        )

    def get_tree_index(self, tree_ref: str) -> TreeIndex:
        """Lazily loads and caches `git ls-tree -r -l -z <tree_ref>`.

        Symbolic refs (e.g. `HEAD` or branch names) remain cached under their
        original ref name until `clear_caches()` is called.
        """
        ref = validate_git_ref(tree_ref, label="tree or commit")
        key = ref.lower() if is_commit_oid(ref) else ref
        if key not in self._tree_cache:
            self._tree_cache[key] = load_tree_index_via_git(self._run_git, ref)
        return self._tree_cache[key]

    def is_tree_cached(self, tree_ref: str) -> bool:
        """Returns True if `tree_ref`'s `ls-tree` index is already hydrated."""
        ref = validate_git_ref(tree_ref, label="tree or commit")
        key = ref.lower() if is_commit_oid(ref) else ref
        return key in self._tree_cache

    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        """Checks file existence strictly against `commit_sha`'s Git tree."""
        return self.get_tree_index(commit_sha).has_path(
            validate_relative_repo_path(rel_path))

    def get_blob_oid(self, commit_sha: str, rel_path: str) -> str | None:
        """Returns the blob OID of `rel_path` in `commit_sha`, or `None`."""
        return self.get_tree_index(commit_sha).blob_oids.get(
            validate_relative_repo_path(rel_path))

    def get_blob_size(self, commit_sha: str, rel_path: str) -> int | None:
        """Returns the byte size of `rel_path` in `commit_sha`, or `None`."""
        return self.get_tree_index(commit_sha).size_of(
            validate_relative_repo_path(rel_path))

    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        """Returns sorted non-empty blobs matching `pattern` in `commit_sha`."""
        return self.get_tree_index(commit_sha).glob_nonempty_files(pattern)

    def _cache_put(self, key: tuple[str, str], text: str) -> None:
        if self._blob_cache_size <= 0:
            return
        self._blob_cache[key] = text
        self._blob_cache.move_to_end(key)
        while len(self._blob_cache) > self._blob_cache_size:
            self._blob_cache.popitem(last=False)

    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads a blob from `commit_sha:rel_path` via `git cat-file`."""
        if max_bytes is not None and max_bytes < 0:
            raise ValueError(
                f"Invalid max_bytes={max_bytes!r}: expected an integer >= 0.")
        ref = validate_git_ref(commit_sha, label="commit")
        norm = validate_relative_repo_path(rel_path)
        key = ref.lower() if is_commit_oid(ref) else ref
        if key in self._tree_cache:
            return self._read_indexed_blob(self._tree_cache[key], norm,
                                           max_bytes, encoding_errors)
        return read_uncached_blob_text(
            self._layout,
            self._run_git,
            self.lookup_single_blob_oid,
            ref,
            norm,
            max_bytes=max_bytes,
            encoding_errors=encoding_errors,
        )

    def _read_indexed_blob(
        self,
        tree_index: TreeIndex,
        norm: str,
        max_bytes: int | None,
        encoding_errors: EncodingErrorMode,
    ) -> str | None:
        entry = tree_index.get(norm)
        if entry is None or entry.object_type != "blob":
            return None
        if (max_bytes is not None and entry.size_bytes is not None and
                entry.size_bytes > max_bytes):
            raise BlobTooLargeError(
                f"Blob {norm!r} is {entry.size_bytes} bytes, exceeding "
                f"limit of {max_bytes} bytes.",
                rel_path=norm,
                size_bytes=entry.size_bytes,
                max_bytes=max_bytes)
        cache_key = (entry.blob_oid, encoding_errors)
        if cache_key in self._blob_cache:
            self._blob_cache.move_to_end(cache_key)
            return self._blob_cache[cache_key]
        text = read_indexed_blob_text(
            self._layout,
            self._run_git,
            entry.blob_oid,
            norm,
            max_bytes=max_bytes,
            encoding_errors=encoding_errors,
            timeout_sec=self._timeout_sec,
        )
        self._cache_put(cache_key, text)
        return text

    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads `<commit_sha>:<new_path>`, or `None` when deleted/absent."""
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
        """Reads `<commit>~1:<old_path>`, empty string for root commit."""
        validate_relative_repo_path(old_path)
        _, parent_oid = require_linear_parent(
            self._layout,
            self._run_git,
            self.object_exists,
            commit_sha,
            self._parents_cache,
        )
        if parent_oid is None:
            return ""
        return self.read_blob_text(parent_oid,
                                   old_path,
                                   max_bytes=max_bytes,
                                   encoding_errors=encoding_errors)

    def lookup_single_blob_oid(self, commit_oid: str,
                               norm_path: str) -> str | None:
        """Resolves a single path's blob OID without hydrating `ls-tree`."""
        ref = validate_git_ref(commit_oid, label="commit")
        clean = validate_relative_repo_path(norm_path)
        key = ref.lower() if is_commit_oid(ref) else ref
        if key in self._tree_cache:
            return self._tree_cache[key].blob_oids.get(clean)
        return lookup_blob_oid_at_ref(self._run_git, ref, clean)

    def _read_side_text_and_oid(
        self,
        commit_oid: str,
        norm_path: str,
        max_bytes: int | None,
        encoding_errors: EncodingErrorMode,
    ) -> tuple[str | None, str | None]:
        text = self.read_blob_text(commit_oid,
                                   norm_path,
                                   max_bytes=max_bytes,
                                   encoding_errors=encoding_errors)
        oid = (self.lookup_single_blob_oid(commit_oid, norm_path)
               if text is not None else None)
        return text, oid

    def read_file_pair(
        self,
        commit_sha: str,
        *,
        old_path: str | None,
        new_path: str | None,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> PrePostFilePair:
        """Reads pre- and post-images across adds, renames, edits, deletes."""
        info, parent_oid = require_linear_parent(
            self._layout,
            self._run_git,
            self.object_exists,
            commit_sha,
            self._parents_cache,
        )
        norm_old = (validate_relative_repo_path(old_path)
                    if old_path is not None else None)
        norm_new = (validate_relative_repo_path(new_path)
                    if new_path is not None else None)
        pre_text, pre_oid = None, None
        if norm_old is not None:
            if parent_oid is None:
                pre_text = ""
            else:
                pre_text, pre_oid = self._read_side_text_and_oid(
                    parent_oid, norm_old, max_bytes, encoding_errors)
        post_text, post_oid = (
            self._read_side_text_and_oid(info.commit_sha, norm_new, max_bytes,
                                         encoding_errors)
            if norm_new is not None else (None, None)
        )
        return PrePostFilePair(old_path=norm_old,
                               new_path=norm_new,
                               pre_text=pre_text,
                               post_text=post_text,
                               pre_blob_oid=pre_oid,
                               post_blob_oid=post_oid,
                               is_root_commit=info.is_root_commit)

    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        """Computes a symmetric raw diff between `tree_a` and `tree_b`."""
        return run_diff_trees(self._run_git,
                              tree_a,
                              tree_b,
                              detect_renames=detect_renames,
                              detect_copies=detect_copies)

    def diff_commit(
        self,
        commit_sha: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        """Returns entries changed in a single non-merge commit."""
        info, parent_oid = require_linear_parent(
            self._layout,
            self._run_git,
            self.object_exists,
            commit_sha,
            self._parents_cache,
        )
        if parent_oid is not None:
            return run_diff_trees(self._run_git,
                                  parent_oid,
                                  info.commit_sha,
                                  detect_renames=detect_renames,
                                  detect_copies=detect_copies)
        return run_diff_root_commit(self._run_git,
                                    info.commit_sha,
                                    detect_renames=detect_renames,
                                    detect_copies=detect_copies)

    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> TreeSnapshotView:
        """Builds a `TreeSnapshotView` pinned to the hydrated `TreeIndex`."""
        if max_blob_bytes < 0:
            raise ValueError(
                f"Invalid max_blob_bytes={max_blob_bytes!r}: expected an integer >= 0.")
        idx = self.get_tree_index(commit_sha)

        def _read_text(rel_path: str) -> str | None:
            try:
                norm = validate_relative_repo_path(rel_path)
                return self._read_indexed_blob(idx, norm, max_blob_bytes,
                                               "replace")
            except (BlobTooLargeError, CommitFileProviderError):
                return None

        return TreeSnapshotView(paths=idx.paths,
                                blob_oids=idx.blob_oids,
                                read_text_fn=_read_text)


__all__ = ["GitBlobCommitFileProvider", "read_shallow_oids"]
