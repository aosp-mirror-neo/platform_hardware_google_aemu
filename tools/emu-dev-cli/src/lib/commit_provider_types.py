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
"""Pure zero-I/O exceptions, immutable data types, and provider ABC."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Literal

from lib.dependency_graph import (
    DependencyGraphResult,
    MAX_DEP_HOPS,
    MAX_PACKAGE_SIBLINGS,
    TreeSnapshotView,
    dependency_tree_digest as calc_dep_digest,
    resolve_dependency_graph as calc_dep_graph,
    stateful_dependency_paths as calc_dep_paths,
)
from lib.git_primitives import GitRefSnapshotError

__PURE_ZERO_IO__: Final[bool] = True

DEFAULT_MAX_BLOB_BYTES: Final[int] = 16 * 1024 * 1024
DEFAULT_BLOB_CACHE_ENTRIES: Final[int] = 1024
WORKING_TREE_REF: Final[str] = "WORKTREE"

EncodingErrorMode = Literal["replace", "strict"]
TreeDiffStatus = Literal["A", "M", "D", "R", "C", "T"]


class CommitFileProviderError(GitRefSnapshotError):
    """Base exception for commit-blob and working-tree file access errors."""

    default_error_code = "COMMIT_FILE_PROVIDER_ERROR"


class ShallowHistoryBoundaryError(CommitFileProviderError):
    """Raised when parent history stops at a shallow-clone graft boundary."""

    default_error_code = "SHALLOW_HISTORY_BOUNDARY"

    def __init__(
        self,
        message: str,
        *,
        commit_sha: str,
        missing_parent_sha: str | None = None,
        remediation: str | None = None,
        cause: BaseException | None = None,
    ) -> None:
        default_fix = (
            "Run 'git fetch --unshallow' (or deepen the clone) so the parent "
            "commit object is available locally.")
        details: dict[str, str] = {"commit_sha": commit_sha}
        if missing_parent_sha:
            details["missing_parent_sha"] = missing_parent_sha
        super().__init__(message,
                         remediation=remediation or default_fix,
                         details=details,
                         cause=cause)
        self.commit_sha: str = commit_sha
        self.missing_parent_sha: str | None = missing_parent_sha


class MergeCommitInChainError(CommitFileProviderError):
    """Raised when a commit chain contains a multi-parent merge commit."""

    default_error_code = "MERGE_COMMIT_IN_CHAIN"

    def __init__(
        self,
        message: str,
        *,
        commit_sha: str,
        parents: tuple[str, ...],
        remediation: str | None = None,
    ) -> None:
        default_fix = (
            "Linearize history with 'git rebase' so each commit in the range "
            "has at most one parent.")
        super().__init__(
            message,
            remediation=remediation or default_fix,
            details={
                "commit_sha": commit_sha,
                "parents": list(parents)
            },
        )
        self.commit_sha: str = commit_sha
        self.parents: tuple[str, ...] = tuple(parents)


class PathContainmentError(CommitFileProviderError):
    """Raised when a relative path attempts to escape the repository root."""

    default_error_code = "PATH_OUTSIDE_WORKSPACE"

    def __init__(
        self,
        message: str,
        *,
        remediation: str | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        default_fix = (
            "Pass a repository-relative path inside the working tree without "
            "'..' segments, '.git' components, or escaping symlinks.")
        super().__init__(
            message,
            remediation=remediation or default_fix,
            details=details,
        )


class BlobTooLargeError(CommitFileProviderError):
    """Raised when a file or blob exceeds the configured byte cap."""

    default_error_code = "BLOB_TOO_LARGE"

    def __init__(
        self,
        message: str,
        *,
        rel_path: str,
        size_bytes: int,
        max_bytes: int,
    ) -> None:
        super().__init__(
            message,
            remediation=(
                "Pass a larger byte cap or inspect the object size before "
                "loading its text."),
            details={
                "rel_path": rel_path,
                "size_bytes": size_bytes,
                "max_bytes": max_bytes,
            },
        )
        self.rel_path: str = rel_path
        self.size_bytes: int = size_bytes
        self.max_bytes: int = max_bytes


@dataclass(frozen=True)
class TreeEntry:
    """Single entry returned by `git ls-tree -r -l -z`."""

    path: str
    mode: str
    object_type: str
    blob_oid: str
    size_bytes: int | None = None


@dataclass(frozen=True)
class CommitParentsInfo:
    """Immutable parent-chain metadata for one commit."""

    commit_sha: str
    parents: tuple[str, ...]
    is_shallow_graft: bool
    is_root_commit: bool
    raw_parent_headers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "parents", tuple(self.parents))
        object.__setattr__(self, "raw_parent_headers",
                           tuple(self.raw_parent_headers))


@dataclass(frozen=True)
class TreeDiffEntry:
    """Single entry from symmetric `git diff-tree --raw -z` comparison."""

    status: TreeDiffStatus
    old_path: str | None
    new_path: str | None
    old_blob_oid: str | None
    new_blob_oid: str | None
    old_mode: str = ""
    new_mode: str = ""
    similarity: int | None = None

    @property
    def path(self) -> str:
        """Returns canonical affected path (`new_path` or `old_path`)."""
        return (self.new_path if self.new_path is not None else
                (self.old_path or ""))


@dataclass(frozen=True)
class PrePostFilePair:
    """Immutable pre- and post-image snapshot of one changed file."""

    old_path: str | None
    new_path: str | None
    pre_text: str | None
    post_text: str | None
    pre_blob_oid: str | None
    post_blob_oid: str | None
    is_root_commit: bool = False


class CommitFileProvider(ABC):
    """Abstract interface for reading commit blobs, trees, and dependencies."""

    @abstractmethod
    def file_exists(self, commit_sha: str, rel_path: str) -> bool:
        """Returns True when `rel_path` exists as a file in `commit_sha`."""

    @abstractmethod
    def glob_nonempty_files(self, commit_sha: str,
                            pattern: str) -> tuple[str, ...]:
        """Returns sorted non-empty files matching `pattern` in `commit_sha`."""

    @abstractmethod
    def read_blob_text(
        self,
        commit_sha: str,
        rel_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads UTF-8 text of `rel_path` in `commit_sha`, or `None`."""

    @abstractmethod
    def read_pre_image(
        self,
        commit_sha: str,
        old_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads pre-image `<commit>~1:<old_path>` (empty for root commit)."""

    @abstractmethod
    def read_post_image(
        self,
        commit_sha: str,
        new_path: str,
        *,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> str | None:
        """Reads post-image `<commit>:<new_path>`, or `None` if deleted."""

    @abstractmethod
    def read_file_pair(
        self,
        commit_sha: str,
        *,
        old_path: str | None,
        new_path: str | None,
        max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
        encoding_errors: EncodingErrorMode = "replace",
    ) -> PrePostFilePair:
        """Reads paired `(pre_text, post_text)` across renames/deletions."""

    @abstractmethod
    def diff_trees(
        self,
        tree_a: str,
        tree_b: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        """Returns symmetric diff entries from `tree_a` to `tree_b`."""

    @abstractmethod
    def build_tree_snapshot_view(
        self,
        commit_sha: str,
        *,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> TreeSnapshotView:
        """Returns a `TreeSnapshotView` for pure `dependency_graph` lookups."""

    def resolve_dependency_graph(
        self,
        commit_sha: str,
        seed_paths: Iterable[str],
        *,
        max_hops: int = MAX_DEP_HOPS,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> DependencyGraphResult:
        """Delegates full dependency graph computation to `dependency_graph`."""
        view = self.build_tree_snapshot_view(commit_sha,
                                             max_blob_bytes=max_blob_bytes)
        return calc_dep_graph(view,
                              seed_paths,
                              max_hops=max_hops,
                              max_package_siblings=max_package_siblings)

    def stateful_dependency_paths(
        self,
        commit_sha: str,
        seed_paths: Iterable[str],
        *,
        max_hops: int = MAX_DEP_HOPS,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
        include_cap_marker: bool = True,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> frozenset[str]:
        """Returns bounded transitive dependency paths (plus cap marker)."""
        view = self.build_tree_snapshot_view(commit_sha,
                                             max_blob_bytes=max_blob_bytes)
        return calc_dep_paths(view,
                              seed_paths,
                              max_hops=max_hops,
                              max_package_siblings=max_package_siblings,
                              include_cap_marker=include_cap_marker)

    def dependency_tree_digest(
        self,
        commit_sha: str,
        seed_paths: Iterable[str],
        *,
        max_hops: int = MAX_DEP_HOPS,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
        max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    ) -> str:
        """Computes a deterministic 64-hex SHA-256 dependency tree digest."""
        view = self.build_tree_snapshot_view(commit_sha,
                                             max_blob_bytes=max_blob_bytes)
        return calc_dep_digest(view,
                               seed_paths,
                               max_hops=max_hops,
                               max_package_siblings=max_package_siblings)


__all__ = [
    "BlobTooLargeError",
    "CommitFileProvider",
    "CommitFileProviderError",
    "CommitParentsInfo",
    "DEFAULT_BLOB_CACHE_ENTRIES",
    "DEFAULT_MAX_BLOB_BYTES",
    "EncodingErrorMode",
    "MergeCommitInChainError",
    "PathContainmentError",
    "PrePostFilePair",
    "ShallowHistoryBoundaryError",
    "TreeDiffEntry",
    "TreeDiffStatus",
    "TreeEntry",
    "WORKING_TREE_REF",
]
