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
"""`CommitFileProvider`-backed and symlink-safe tree hydration helpers."""

from __future__ import annotations

from collections.abc import Callable
import glob
from pathlib import Path, PurePosixPath
from typing import Final, Literal

from lib.commit_file_provider import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    PathContainmentError,
    resolve_contained_worktree_path,
    validate_relative_repo_path,
)
from lib.worktree_fs_io import has_git_component

GOLDFISH_SUBPROJECT_PREFIX: Final[str] = "hardware/generic/goldfish"
REPO_MOUNT_PREFIXES: Final[tuple[str, ...]] = (
    "hardware/generic/goldfish/",
    "hardware/google/aemu/",
)
PAIRED_HEADER_MAX_LINES: Final[int] = 220
REFERENCED_HEADER_MAX_LINES: Final[int] = 120
REFERENCED_TYPES_SCAN_LINES: Final[int] = 250
MAX_REFERENCED_TYPE_HEADERS: Final[int] = 3
_WORKTREE_READ_ERROR_CODE: Final[str] = "WORKTREE_READ_ERROR"

BlobReadStatus = Literal["ok", "missing", "blocked", "unreadable"]


def require_commit_sha(
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
) -> str | None:
    """Validates `(commit_file_provider, commit_sha)` pairing fail-closed.

    Raises `ValueError` if an explicit `commit_sha` is supplied without a
    `commit_file_provider` (preventing silent live-disk reads), or if a
    `commit_file_provider` is supplied without a non-empty `str` `commit_sha`.
    """
    if commit_file_provider is None:
        if commit_sha is not None:
            raise ValueError(
                f"commit_file_provider must be provided when "
                f"commit_sha={commit_sha!r} is specified; pass a "
                "CommitFileProvider or omit commit_sha for live-disk fallback.")
        return None
    if not isinstance(commit_sha, str) or not commit_sha.strip():
        raise ValueError(
            "commit_sha must be a non-empty string when "
            f"commit_file_provider is provided, got {commit_sha!r}; pass a "
            "valid Git revision or commit SHA string.")
    return commit_sha.strip()


def candidate_repo_rel_paths(rel_path: str) -> tuple[str, ...]:
    """Returns validated direct, stripped, and mount-prefixed POSIX paths."""
    return tuple(cand for _, _, cand in _candidate_mount_paths(rel_path))


def join_posix_rel(parent: PurePosixPath, name: str) -> str:
    """Joins a `PurePosixPath` directory with a direct child name."""
    return name if str(parent) == "." else f"{parent.as_posix()}/{name}"


def resolve_repo_file(repo_root: Path, rel_path: str) -> Path | None:
    """Resolves `rel_path` strictly inside `repo_root` with mount prefixes."""
    for cand in candidate_repo_rel_paths(rel_path):
        try:
            _, full = resolve_contained_worktree_path(repo_root, cand)
        except PathContainmentError:
            continue
        if full.is_file():
            return full
    return None


def read_disk_file_text(file_path: Path) -> str | None:
    """Reads UTF-8 text from `file_path`, returning `None` on `OSError`."""
    try:
        return file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def read_provider_blob_status(
    provider: CommitFileProvider,
    commit_sha: str,
    rel_path: str,
) -> tuple[BlobReadStatus, str | None]:
    """Reads `rel_path` via `provider`, mapping soft read errors to status.

    Returns `("blocked", None)` for `.git` paths / `PathContainmentError`,
    `("unreadable", None)` for `BlobTooLargeError` or local
    `WORKTREE_READ_ERROR`, `("missing", None)` when absent, and `("ok", text)`
    otherwise. Non-`WORKTREE_READ_ERROR` `CommitFileProviderError` exceptions
    (e.g. `COMMIT_NOT_FOUND`, `LS_TREE_FAILED`, `CAT_FILE_TIMEOUT`) propagate.
    """
    if has_git_component(rel_path.split("/")):
        return ("blocked", None)
    try:
        text = provider.read_blob_text(commit_sha,
                                       rel_path,
                                       encoding_errors="replace")
    except PathContainmentError:
        return ("blocked", None)
    except BlobTooLargeError:
        return ("unreadable", None)
    except CommitFileProviderError as exc:
        if exc.error_code == _WORKTREE_READ_ERROR_CODE:
            return ("unreadable", None)
        raise
    if text is None:
        return ("missing", None)
    return ("ok", text)


def read_repo_file_text(
    repo_root: Path,
    rel_path: str,
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
) -> tuple[str, str] | None:
    """Reads `(resolved_rel_path, utf8_text)` from a commit or live disk."""
    sha = require_commit_sha(commit_file_provider, commit_sha)
    candidates = candidate_repo_rel_paths(rel_path)
    if commit_file_provider is not None and sha is not None:
        for cand in candidates:
            status, text = read_provider_blob_status(commit_file_provider, sha,
                                                     cand)
            if status == "ok" and text is not None:
                return (cand, text)
            if status == "unreadable":
                return None
        return None
    for cand in candidates:
        try:
            _, full = resolve_contained_worktree_path(repo_root, cand)
        except PathContainmentError:
            continue
        if full.is_file():
            text = read_disk_file_text(full)
            return None if text is None else (cand, text)
    return None


def _is_contained_dir(root_resolved: Path, candidate: Path) -> bool:
    if not candidate.is_dir():
        return False
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return False
    return resolved.is_relative_to(root_resolved)


def resolve_goldfish_root(repo_root: Path) -> Path | None:
    """Returns contained goldfish root directory at or under `repo_root`."""
    root_resolved = repo_root.resolve(strict=False)
    if _is_contained_dir(root_resolved, repo_root / "emulator"):
        return repo_root
    nested = repo_root / "hardware" / "generic" / "goldfish"
    if (_is_contained_dir(root_resolved, nested) and
            _is_contained_dir(root_resolved, nested / "emulator")):
        return nested
    return None


def resolve_goldfish_prefix(
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
) -> str | None:
    """Returns goldfish tree prefix (`''` or subproject path) inside a commit."""
    sha = require_commit_sha(commit_file_provider, commit_sha)
    if sha is None:
        raise ValueError("commit_file_provider must not be None.")
    nested_em = f"{GOLDFISH_SUBPROJECT_PREFIX}/emulator"
    if commit_file_provider.glob_nonempty_files(sha, "emulator/**"):
        return ""
    if commit_file_provider.glob_nonempty_files(sha, f"{nested_em}/**"):
        return GOLDFISH_SUBPROJECT_PREFIX
    # Empty-only goldfish trees (e.g. zero-byte stub headers) return no matches
    # from `glob_nonempty_files`; inspect tree paths so Stage 0 still flags them.
    view = commit_file_provider.build_tree_snapshot_view(sha)
    if any(p.startswith("emulator/") for p in view.paths):
        return ""
    if any(p.startswith(f"{nested_em}/") for p in view.paths):
        return GOLDFISH_SUBPROJECT_PREFIX
    return None


def bazel_input_exists(
    repo_root: Path,
    parent: PurePosixPath,
    src_name: str,
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
) -> bool:
    """Checks whether a sibling Bazel `srcs`/`hdrs` entry exists safely."""
    sha = require_commit_sha(commit_file_provider, commit_sha)
    if not src_name or "\\" in src_name or src_name in (".", ".."):
        return False
    rel = join_posix_rel(parent, src_name)
    try:
        if commit_file_provider is not None and sha is not None:
            return commit_file_provider.file_exists(sha, rel)
        _, full = resolve_contained_worktree_path(repo_root, rel)
    except PathContainmentError:
        return False
    return full.exists()


def _append_cached_header(
    rel: str,
    read_fn: Callable[[], str | None],
    text_cache: dict[str, str | None],
    loaded: list[tuple[str, str]],
) -> None:
    if rel not in text_cache:
        text_cache[rel] = read_fn()
    cached = text_cache[rel]
    if cached is not None:
        loaded.append((rel, cached))


def load_goldfish_headers(
    inc_rel: str,
    *,
    goldfish_root: Path | None,
    goldfish_prefix: str | None,
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
    text_cache: dict[str, str | None],
) -> tuple[bool, list[tuple[str, str]]]:
    """Loads matching non-empty `goldfish/...` headers with literal suffix check."""
    sha = require_commit_sha(commit_file_provider, commit_sha)
    if "\\" in inc_rel:
        return (False, [])
    try:
        clean_inc = validate_relative_repo_path(inc_rel)
    except PathContainmentError:
        return (False, [])
    # Match strictly on the literal `/include/<inc_rel>` suffix so glob
    # metacharacters inside untrusted `#include` text (`*.h`, `?.h`, `[...]`)
    # cannot match unrelated headers or trigger redundant wildcard expansion.
    suffix = f"/include/{clean_inc}"
    loaded: list[tuple[str, str]] = []
    if commit_file_provider is not None and sha is not None:
        base = f"{goldfish_prefix}/emulator" if goldfish_prefix else "emulator"
        matches = [
            m for m in commit_file_provider.glob_nonempty_files(
                sha, f"{base}/**/include/**") if m.endswith(suffix)
        ]
        for rel in matches:
            _append_cached_header(
                rel,
                lambda r=rel: read_provider_blob_status(commit_file_provider,
                                                        sha, r)[1],
                text_cache,
                loaded,
            )
        return (bool(matches), loaded)

    if goldfish_root is None:
        raise ValueError(
            "goldfish_root must be provided when commit_file_provider is None.")
    found = False
    escaped_inc = glob.escape(clean_inc)
    for cand in sorted(
            goldfish_root.glob(f"emulator/**/include/{escaped_inc}")):
        rel = cand.relative_to(goldfish_root).as_posix()
        if not rel.endswith(suffix):
            continue
        try:
            _, safe_path = resolve_contained_worktree_path(goldfish_root, rel)
            if not safe_path.is_file() or safe_path.stat().st_size == 0:
                continue
        except (PathContainmentError, OSError):
            continue
        found = True
        _append_cached_header(
            rel,
            lambda p=safe_path: read_disk_file_text(p),
            text_cache,
            loaded,
        )
    return (found, loaded)


def _candidate_mount_paths(
    rel_path: str,) -> tuple[tuple[str, str, str], ...]:
    """Returns `(transform_kind, prefix, candidate_path)` mount variants."""
    try:
        norm = validate_relative_repo_path(rel_path)
    except PathContainmentError:
        return ()
    out: list[tuple[str, str, str]] = [("direct", "", norm)]
    seen: set[str] = {norm}
    has_known_prefix = any(norm.startswith(p) for p in REPO_MOUNT_PREFIXES)
    for prefix in REPO_MOUNT_PREFIXES:
        if norm.startswith(prefix):
            kind = "strip"
            cand = norm[len(prefix):]
        elif has_known_prefix:
            continue
        else:
            kind = "add"
            cand = f"{prefix}{norm}"
        if cand and cand not in seen:
            out.append((kind, prefix, cand))
            seen.add(cand)
    return tuple(out)


def _apply_mount_transform(
    rel_path: str,
    kind: str,
    prefix: str,
) -> str | None:
    """Applies a matched `(kind, prefix)` mount transform to `rel_path`."""
    try:
        norm = validate_relative_repo_path(rel_path)
    except PathContainmentError:
        return None
    if has_git_component(norm.split("/")):
        return None
    if kind == "direct":
        return norm
    if kind == "strip":
        if not norm.startswith(prefix):
            return None
        stripped = norm[len(prefix):]
        return stripped or None
    if kind == "add":
        if any(norm.startswith(p) for p in REPO_MOUNT_PREFIXES):
            return None
        return f"{prefix}{norm}"
    return None


def read_commit_pre_post_texts(
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    pre_rel_path: str,
    post_rel_path: str,
) -> tuple[bool, str | None, str | None]:
    """Reads `(ok, pre_text, post_text)` from `<commit>~1` and `<commit>`.

    Uses the exact mount-prefix transform (`direct`, stripped, or prefixed via
    `REPO_MOUNT_PREFIXES`) that matched `pre_rel_path` when reading
    `post_rel_path`, so deleting a subproject file never resolves an unrelated
    identically named root file (or vice versa). Fails closed when an
    unprefixed path matches multiple mounted subprojects or either path escapes
    the repository / contains a `.git` segment.

    Short-circuits and returns `(True, pre_text, None)` without reading the
    post-image whenever `pre_text` is missing (`None`) or blank/whitespace-only
    after validating both `pre_rel_path` and `post_rel_path`. Returns
    `(False, None, None)` when `post_rel_path` cannot be mapped through
    `pre_rel_path`'s matched mount transform or on any
    `CommitFileProviderError`.
    """
    sha = require_commit_sha(commit_file_provider, commit_sha)
    if sha is None:
        return (False, None, None)
    candidates = _candidate_mount_paths(pre_rel_path)
    if not candidates or has_git_component(candidates[0][2].split("/")):
        return (False, None, None)
    try:
        post_norm = validate_relative_repo_path(post_rel_path)
    except PathContainmentError:
        return (False, None, None)
    if has_git_component(post_norm.split("/")):
        return (False, None, None)
    direct_kind, direct_prefix, direct_cand = candidates[0]
    try:
        pre_text = commit_file_provider.read_pre_image(
            sha, direct_cand, encoding_errors="replace")
    except CommitFileProviderError:
        return (False, None, None)
    matched_transform: tuple[str, str] | None = (
        (direct_kind, direct_prefix) if pre_text is not None else None)
    if matched_transform is None:
        hits: list[tuple[str, str, str]] = []
        for kind, prefix, cand in candidates[1:]:
            if kind == "strip" and post_norm.startswith(prefix):
                try:
                    if commit_file_provider.read_post_image(
                            sha, post_norm,
                            encoding_errors="replace") is not None:
                        return (True, None, None)
                except CommitFileProviderError:
                    return (False, None, None)
            try:
                cand_text = commit_file_provider.read_pre_image(
                    sha, cand, encoding_errors="replace")
            except CommitFileProviderError:
                return (False, None, None)
            if cand_text is not None:
                hits.append((kind, prefix, cand_text))
        if len(hits) > 1:
            return (False, None, None)
        if len(hits) == 1:
            matched_transform = (hits[0][0], hits[0][1])
            pre_text = hits[0][2]
    if not pre_text or not pre_text.strip() or matched_transform is None:
        return (True, pre_text, None)
    post_cand = _apply_mount_transform(post_norm, matched_transform[0],
                                       matched_transform[1])
    if post_cand is None:
        return (False, None, None)
    try:
        post_text = commit_file_provider.read_post_image(
            sha, post_cand, encoding_errors="replace")
    except CommitFileProviderError:
        return (False, None, None)
    return (True, pre_text, post_text)


__all__ = [
    "BlobReadStatus",
    "GOLDFISH_SUBPROJECT_PREFIX",
    "MAX_REFERENCED_TYPE_HEADERS",
    "PAIRED_HEADER_MAX_LINES",
    "REFERENCED_HEADER_MAX_LINES",
    "REFERENCED_TYPES_SCAN_LINES",
    "REPO_MOUNT_PREFIXES",
    "bazel_input_exists",
    "candidate_repo_rel_paths",
    "join_posix_rel",
    "load_goldfish_headers",
    "read_commit_pre_post_texts",
    "read_disk_file_text",
    "read_provider_blob_status",
    "read_repo_file_text",
    "require_commit_sha",
    "resolve_goldfish_prefix",
    "resolve_goldfish_root",
    "resolve_repo_file",
]
