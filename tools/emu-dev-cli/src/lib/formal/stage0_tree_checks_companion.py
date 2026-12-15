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
"""Companion header hydration for Stage 1 enclosing file context."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
import re
from typing import Final

from lib.commit_file_provider import (
    CommitFileProvider,
    PathContainmentError,
    resolve_contained_worktree_path,
    validate_relative_repo_path,
)
from lib.formal.stage0_tree_checks_io import (
    MAX_REFERENCED_TYPE_HEADERS,
    PAIRED_HEADER_MAX_LINES,
    REFERENCED_HEADER_MAX_LINES,
    REFERENCED_TYPES_SCAN_LINES,
    join_posix_rel,
    read_disk_file_text,
    read_provider_blob_status,
    require_commit_sha,
)

_REFERENCED_TYPES_RE: Final[re.Pattern[str]] = re.compile(
    r"<([A-Z][A-Za-z0-9_]+)>")
_CAMEL_BOUNDARY_RE: Final[re.Pattern[str]] = re.compile(r"(?<!^)(?=[A-Z])")

_SiblingReader = Callable[[str], tuple[bool, str | None]]


def _read_contained_disk_header(
    contain_root: Path,
    rel_path: str,
) -> tuple[bool, str | None]:
    try:
        _, safe = resolve_contained_worktree_path(contain_root, rel_path)
    except PathContainmentError:
        return (False, None)
    if not safe.is_file():
        return (False, None)
    return (True, read_disk_file_text(safe))


def _read_disk_companion(
    full_path: Path,
    hdr_name: str,
    repo_root: Path | None,
) -> tuple[bool, str | None]:
    cand_dir = full_path.parent
    if repo_root is None:
        return _read_contained_disk_header(cand_dir, hdr_name)
    try:
        parent_rel = cand_dir.resolve(strict=False).relative_to(
            repo_root.resolve(strict=False))
    except ValueError:
        return (False, None)
    rel_arg = join_posix_rel(PurePosixPath(parent_rel.as_posix()), hdr_name)
    return _read_contained_disk_header(repo_root, rel_arg)


def _read_provider_companion(
    provider: CommitFileProvider,
    commit_sha: str,
    parent_posix: PurePosixPath,
    hdr_name: str,
) -> tuple[bool, str | None]:
    rel = join_posix_rel(parent_posix, hdr_name)
    status, text = read_provider_blob_status(provider, commit_sha, rel)
    if status == "ok":
        return (True, text)
    if status == "unreadable":
        return (True, None)
    return (False, None)


def _make_companion_reader(
    file_path: str,
    full_path: Path | None,
    repo_root: Path | None,
    resolved_rel_path: str | None,
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
) -> tuple[str, _SiblingReader] | None:
    """Returns `(stem_name, sibling_reader)` for the active backend mode."""
    if commit_file_provider is not None and commit_sha is not None:
        try:
            posix = PurePosixPath(
                validate_relative_repo_path(resolved_rel_path or file_path))
        except PathContainmentError:
            return None
        parent_posix = posix.parent
        return posix.stem, (lambda name: _read_provider_companion(
            commit_file_provider, commit_sha, parent_posix, name))
    if (full_path is None and repo_root is not None and
            resolved_rel_path is not None):
        try:
            posix = PurePosixPath(
                validate_relative_repo_path(resolved_rel_path))
        except PathContainmentError:
            return None
        parent_posix = posix.parent
        return posix.stem, (lambda name: _read_contained_disk_header(
            repo_root, join_posix_rel(parent_posix, name)))
    if full_path is not None:
        return full_path.stem, (
            lambda name: _read_disk_companion(full_path, name, repo_root))
    return None


def _format_numbered_lines(text: str, max_lines: int) -> tuple[int, str]:
    shown = text.splitlines()[:max_lines]
    body = "\n".join(f"   {idx}: {line}" for idx, line in enumerate(shown, 1))
    return (len(shown), body)


def append_companion_headers(
    file_path: str,
    full_path: Path | None,
    file_lines: Sequence[str],
    sections: list[str],
    *,
    repo_root: Path | None = None,
    resolved_rel_path: str | None = None,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> None:
    """Appends paired `.h`/`.hpp` and referenced headers in place to `sections`.

    Resolves sibling headers from `(commit_file_provider, commit_sha)` when a
    provider is supplied, from `(repo_root, resolved_rel_path)` when using
    relative disk resolution, or from `full_path` for legacy callers. Breaks
    out of the paired-header lookup without falling back to `.hpp` when `.h`
    exists on disk (`OSError`/`WORKTREE_READ_ERROR`) or exceeds `max_bytes`
    (`BlobTooLargeError`). Raises `ValueError` if `commit_file_provider` and
    `commit_sha` mismatch.
    """
    sha = require_commit_sha(commit_file_provider, commit_sha)
    if not file_path.endswith((".cc", ".cpp")):
        return
    ctx = _make_companion_reader(file_path, full_path, repo_root,
                                 resolved_rel_path, commit_file_provider, sha)
    if ctx is None:
        return
    stem_name, read_sibling = ctx

    for hdr_ext in (".h", ".hpp"):
        hdr_name = f"{stem_name}{hdr_ext}"
        present, hdr_text = read_sibling(hdr_name)
        if not present:
            continue
        if hdr_text is not None:
            shown, body = _format_numbered_lines(hdr_text,
                                                 PAIRED_HEADER_MAX_LINES)
            sections.append(
                f"### Paired Header `{hdr_name}` (first {shown} lines)\n{body}")
        break

    referenced_types = set(
        _REFERENCED_TYPES_RE.findall("\n".join(
            file_lines[:REFERENCED_TYPES_SCAN_LINES])))
    for type_name in sorted(referenced_types)[:MAX_REFERENCED_TYPE_HEADERS]:
        snake = _CAMEL_BOUNDARY_RE.sub("_", type_name).lower()
        if snake == stem_name:
            continue
        cand_name = f"{snake}.h"
        _, ch_text = read_sibling(cand_name)
        if ch_text is not None:
            _, body = _format_numbered_lines(ch_text,
                                             REFERENCED_HEADER_MAX_LINES)
            sections.append(f"### Referenced Type Header `{cand_name}`\n{body}")


__all__ = ["append_companion_headers"]
