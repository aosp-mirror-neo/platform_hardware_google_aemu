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
"""Layer-2 `ProcessRunner`-backed Git commit blob and working-tree facade."""

from __future__ import annotations

from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    CommitParentsInfo,
    DEFAULT_BLOB_CACHE_ENTRIES,
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    MergeCommitInChainError,
    PathContainmentError,
    PrePostFilePair,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
    TreeDiffStatus,
    TreeEntry,
    WORKING_TREE_REF,
)
from lib.commit_tree_index import (
    TreeIndex,
    git_blob_oid_bytes,
    glob_match_posix,
    is_null_oid,
    parse_commit_parent_headers,
    parse_diff_tree_z,
    parse_ls_tree_z,
    parse_rev_list_parents,
    parse_shallow_file_text,
    validate_git_ref,
    validate_relative_repo_path,
)
from lib.git_blob_io import resolve_empty_tree_oid
from lib.git_blob_provider import (
    GitBlobCommitFileProvider,
    read_shallow_oids,
)
from lib.git_primitives import (
    EMPTY_TREE_SHA1,
    EMPTY_TREE_SHA256,
    empty_tree_oid,
)
from lib.working_tree_file_provider import (
    WorkingTreeFileProvider,
    git_blob_oid_bounded_file,
    resolve_contained_worktree_path,
    sha256_bounded_file,
)

__all__ = [
    "BlobTooLargeError",
    "CommitFileProvider",
    "CommitFileProviderError",
    "CommitParentsInfo",
    "DEFAULT_BLOB_CACHE_ENTRIES",
    "DEFAULT_MAX_BLOB_BYTES",
    "EMPTY_TREE_SHA1",
    "EMPTY_TREE_SHA256",
    "EncodingErrorMode",
    "GitBlobCommitFileProvider",
    "MergeCommitInChainError",
    "PathContainmentError",
    "PrePostFilePair",
    "ShallowHistoryBoundaryError",
    "TreeDiffEntry",
    "TreeDiffStatus",
    "TreeEntry",
    "TreeIndex",
    "WORKING_TREE_REF",
    "WorkingTreeFileProvider",
    "empty_tree_oid",
    "git_blob_oid_bounded_file",
    "git_blob_oid_bytes",
    "glob_match_posix",
    "is_null_oid",
    "parse_commit_parent_headers",
    "parse_diff_tree_z",
    "parse_ls_tree_z",
    "parse_rev_list_parents",
    "parse_shallow_file_text",
    "read_shallow_oids",
    "resolve_empty_tree_oid",
    "resolve_contained_worktree_path",
    "sha256_bounded_file",
    "validate_git_ref",
    "validate_relative_repo_path",
]
