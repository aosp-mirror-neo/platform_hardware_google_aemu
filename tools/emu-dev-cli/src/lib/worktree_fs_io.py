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
"""Filesystem containment, bounded hashing, and loose Git blob I/O helpers."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import hashlib
import os
from pathlib import Path
import stat
from typing import Final
import zlib

from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
    EncodingErrorMode,
    PathContainmentError,
)
from lib.commit_tree_index import (
    git_blob_oid_bytes,
    validate_relative_repo_path,
)
from lib.git_primitives import is_commit_oid
from lib.git_worktree_layout import GitWorktreeLayout

MAX_WORKTREE_SCAN_FILES: Final[int] = 200_000
_HASH_CHUNK_BYTES: Final[int] = 65_536
_LOOSE_HEADER_PAD_BYTES: Final[int] = 64


def has_git_component(parts: tuple[str, ...] | list[str]) -> bool:
    """Returns True if any path segment equals `.git` (case-insensitive)."""
    return any(part.lower() == ".git" for part in parts)


def _assert_resolved_inside(
    target: Path,
    root_resolved: Path,
    norm: str,
    *,
    via_symlink: bool,
) -> None:
    resolved = target.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        kind = "Symlink" if via_symlink else "Path"
        raise PathContainmentError(f"{kind} escapes workspace root: {norm!r}.")
    rel_parts = resolved.relative_to(root_resolved).parts
    if has_git_component(rel_parts):
        raise PathContainmentError(
            f"Access to internal Git metadata path is forbidden: {norm!r}.")


def resolve_contained_worktree_path(
    worktree_root: Path,
    rel_path: str,
) -> tuple[str, Path]:
    """Resolves `rel_path` strictly inside `worktree_root`, blocking escapes."""
    norm = validate_relative_repo_path(rel_path)
    if has_git_component(norm.split("/")):
        raise PathContainmentError(
            f"Access to internal Git metadata path is forbidden: {norm!r}.")
    root_resolved = worktree_root.resolve(strict=False)
    cur = worktree_root
    for segment in norm.split("/"):
        cur = cur / segment
        if cur.is_symlink():
            _assert_resolved_inside(cur, root_resolved, norm, via_symlink=True)
    _assert_resolved_inside(cur, root_resolved, norm, via_symlink=False)
    return norm, cur


def is_contained_worktree_symlink(worktree_root: Path, rel_path: str) -> bool:
    """Returns True if `rel_path` is a symlink whose parent stays inside `worktree_root`.

    Rejects `.git` path components and escaping parent directory symlinks, while
    still returning True for a leaf symlink whose target points outside `worktree_root`.
    """
    norm = validate_relative_repo_path(rel_path)
    if has_git_component(norm.split("/")):
        raise PathContainmentError(
            f"Access to internal Git metadata path is forbidden: {norm!r}.")
    if "/" in norm:
        parent_rel, leaf = norm.rsplit("/", 1)
        _, parent_path = resolve_contained_worktree_path(
            worktree_root, parent_rel)
        target = parent_path / leaf
    else:
        target = worktree_root / norm
    return target.is_symlink()


def read_bounded_worktree_bytes(
    file_path: Path,
    rel_path: str,
    *,
    max_bytes: int | None,
) -> bytes | None:
    """Reads `file_path` as bytes respecting `max_bytes`."""
    if max_bytes is not None and max_bytes < 0:
        raise ValueError(
            f"Invalid max_bytes={max_bytes!r}: expected an integer >= 0.")
    if not file_path.is_file():
        return None
    try:
        with file_path.open("rb") as handle:
            if max_bytes is None:
                return handle.read()
            raw = handle.read(max_bytes + 1)
            if len(raw) > max_bytes:
                size = file_path.stat().st_size
                raise BlobTooLargeError(
                    f"File {rel_path!r} is {size} bytes, exceeding limit "
                    f"of {max_bytes} bytes.",
                    rel_path=rel_path,
                    size_bytes=size,
                    max_bytes=max_bytes)
            return raw
    except BlobTooLargeError:
        raise
    except OSError as exc:
        raise CommitFileProviderError(
            f"Unable to read working-tree file {rel_path!r}: {exc}",
            error_code="WORKTREE_READ_ERROR",
            cause=exc) from exc


def decode_worktree_bytes(
    raw: bytes,
    rel_path: str,
    encoding_errors: EncodingErrorMode,
) -> str:
    """Decodes UTF-8 working-tree bytes with strict or replace error mode."""
    try:
        return raw.decode("utf-8", errors=encoding_errors)
    except UnicodeDecodeError as exc:
        raise CommitFileProviderError(
            f"Working-tree file {rel_path!r} is not valid UTF-8: {exc}",
            error_code="BLOB_DECODE_ERROR",
            remediation="Pass encoding_errors='replace' or inspect the "
            "binary file as raw bytes.",
            cause=exc) from exc


def read_contained_regular_text(
    worktree_root: Path,
    rel_path: str,
    *,
    max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
    encoding_errors: EncodingErrorMode = "replace",
) -> str | None:
    """Reads a contained non-symlink regular file as UTF-8 text, or `None`."""
    norm, file_path = resolve_contained_worktree_path(worktree_root, rel_path)
    try:
        st = file_path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    raw = read_bounded_worktree_bytes(file_path, norm, max_bytes=max_bytes)
    if raw is None:
        return None
    return decode_worktree_bytes(raw, norm, encoding_errors)


def _hash_bounded_file(
    file_path: Path,
    *,
    max_bytes: int,
    algo: str,
    git_framed: bool,
) -> str | None:
    if max_bytes < 0:
        return None
    try:
        size = file_path.stat().st_size
        if size > max_bytes:
            return None
        hasher = hashlib.sha256() if algo == "sha256" else hashlib.sha1()
        if git_framed:
            hasher.update(f"blob {size}\x00".encode("ascii"))
        total = 0
        with file_path.open("rb") as handle:
            while chunk := handle.read(_HASH_CHUNK_BYTES):
                total += len(chunk)
                if total > max_bytes:
                    return None
                hasher.update(chunk)
        if total != size:
            return None
        return hasher.hexdigest()
    except OSError:
        return None


def git_blob_oid_bounded_file(
    file_path: Path,
    *,
    max_bytes: int,
    object_format: str = "sha1",
) -> str | None:
    """Computes Git blob OID (`blob <len>\\0<bytes>`) if `<= max_bytes`."""
    return _hash_bounded_file(file_path,
                              max_bytes=max_bytes,
                              algo=object_format,
                              git_framed=True)


def sha256_bounded_file(file_path: Path, *, max_bytes: int) -> str | None:
    """Computes raw SHA-256 of `file_path` if regular and `<= max_bytes`."""
    return _hash_bounded_file(file_path,
                              max_bytes=max_bytes,
                              algo="sha256",
                              git_framed=False)


def iter_contained_worktree_files(
    worktree_root: Path,
    *,
    max_files: int = MAX_WORKTREE_SCAN_FILES,
) -> tuple[str, ...]:
    """Walks contained files under `worktree_root`, skipping `.git`.

    Unlike `git ls-files`, this fallback scans unignored and ignored files
    alike; raises `WORKTREE_SCAN_LIMIT_EXCEEDED` instead of truncating when
    more than `max_files` files exist.
    """
    if max_files < 0:
        raise ValueError(
            f"Invalid max_files={max_files!r}: expected an integer >= 0.")
    root_resolved = worktree_root.resolve(strict=False)
    found: list[str] = []
    for dir_str, dirs, files in os.walk(worktree_root, followlinks=False):
        cur_dir = Path(dir_str)
        dirs[:] = sorted(
            d for d in dirs
            if d.lower() != ".git" and not (cur_dir / d).is_symlink())
        for fname in sorted(files):
            if fname.lower() == ".git":
                continue
            fpath = cur_dir / fname
            if fpath.is_symlink():
                resolved = fpath.resolve(strict=False)
                if (not resolved.is_relative_to(root_resolved) or
                        has_git_component(
                            resolved.relative_to(root_resolved).parts)):
                    continue
            if not fpath.is_file():
                continue
            found.append(fpath.relative_to(worktree_root).as_posix())
            if len(found) > max_files:
                raise CommitFileProviderError(
                    f"Working tree exceeds {max_files} files; clean build "
                    "outputs or narrow scan scope.",
                    error_code="WORKTREE_SCAN_LIMIT_EXCEEDED")
    return tuple(found)


class LazyWorktreeOidMap(Mapping[str, str]):
    """Read-only lazy `Mapping` computing Git blob OIDs only on lookup."""

    def __init__(
        self,
        worktree_root: Path,
        files: frozenset[str],
        *,
        max_bytes: int,
        object_format: str,
    ) -> None:
        self._root = worktree_root
        self._files = files
        self._max_bytes = max_bytes
        self._object_format = object_format
        self._cache: dict[str, str | None] = {}

    @property
    def computed_count(self) -> int:
        """Number of paths hashed so far."""
        return len(self._cache)

    def _compute(self, key: str) -> str | None:
        if key not in self._cache:
            self._cache[key] = git_blob_oid_bounded_file(
                self._root / key,
                max_bytes=self._max_bytes,
                object_format=self._object_format)
        return self._cache[key]

    def __getitem__(self, key: str) -> str:
        if key not in self._files:
            raise KeyError(key)
        oid = self._compute(key)
        if oid is None:
            raise KeyError(key)
        return oid

    def __iter__(self) -> Iterator[str]:
        for key in sorted(self._files):
            if self._compute(key) is not None:
                yield key

    def __len__(self) -> int:
        return sum(1 for key in self._files if self._compute(key) is not None)


def detect_repo_object_format(layout: GitWorktreeLayout) -> str:
    """Returns `'sha256'` when `[extensions] objectFormat = sha256`."""
    from lib.git_config_parser import load_git_config
    from lib.git_primitives import GitRefSnapshotError
    cfg_path = layout.commondir / "config"
    if not cfg_path.is_file():
        return "sha1"
    wt_cfg = layout.gitdir / "config.worktree"
    try:
        snap = load_git_config(
            cfg_path, worktree_config_path=wt_cfg if wt_cfg.is_file() else None)
    except (OSError, GitRefSnapshotError):
        return "sha1"
    vals = snap.entries.get(("extensions", "", "objectformat"), ())
    fmt = "sha1"
    for val in vals:
        low = val.strip().lower()
        if low in ("sha1", "sha256"):
            fmt = low
    return fmt


def read_loose_blob_bytes(
    layout: GitWorktreeLayout,
    blob_oid: str,
    *,
    max_bytes: int | None = DEFAULT_MAX_BLOB_BYTES,
) -> bytes | None:
    """Reads and cryptographically verifies loose Git blob bytes."""
    oid = blob_oid.strip().lower()
    if not is_commit_oid(oid):
        return None
    obj_path = layout.commondir / "objects" / oid[:2] / oid[2:]
    if not obj_path.is_file():
        return None
    obj_fmt = "sha256" if len(oid) == 64 else "sha1"
    cap = None if max_bytes is None else max_bytes + _LOOSE_HEADER_PAD_BYTES
    try:
        if max_bytes is None:
            compressed = obj_path.read_bytes()
        else:
            assert cap is not None
            deflate_pad = 4096 + max_bytes // 1024
            with obj_path.open("rb") as fh:
                compressed = fh.read(cap + deflate_pad + 1)
    except OSError:
        return None
    try:
        decomp = zlib.decompressobj()
        raw = (decomp.decompress(compressed)
               if cap is None else decomp.decompress(compressed, cap + 1))
    except zlib.error:
        return None
    if cap is not None and (len(raw) > cap or decomp.unconsumed_tail):
        return None
    nul = raw.find(b"\x00")
    if nul == -1 or not raw[:nul].startswith(b"blob "):
        return None
    body = raw[nul + 1:]
    if raw[:nul] != f"blob {len(body)}".encode("ascii"):
        return None
    if git_blob_oid_bytes(body, object_format=obj_fmt) != oid:
        return None
    return body


def verify_and_decode_blob_text(
    stdout: str,
    rel_path: str,
    *,
    blob_oid: str | None,
    layout: GitWorktreeLayout,
    encoding_errors: EncodingErrorMode,
    max_bytes: int | None,
) -> str:
    """Decodes `git cat-file blob` output preserving CRLF and literal U+FFFD.

    `core.process.SubprocessRunner` runs with `text=True, encoding="utf-8",
    errors="replace"`, translating `\\r\\n`/`\\r` to `\\n` and mapping invalid
    bytes to `U+FFFD`. When `blob_oid` is supplied, this verifies loose objects
    (or OID-matching LF/CRLF byte re-encodings for packed objects) so CRLF
    line endings match `WorkingTreeFileProvider` and valid literal `U+FFFD`
    (`\\xef\\xbf\\xbd`) passes `strict` mode without false rejection.
    """
    if blob_oid and is_commit_oid(blob_oid):
        low_oid = blob_oid.lower()
        loose = read_loose_blob_bytes(layout, low_oid, max_bytes=max_bytes)
        if loose is not None:
            try:
                return loose.decode("utf-8", errors=encoding_errors)
            except UnicodeDecodeError as exc:
                raise CommitFileProviderError(
                    f"Blob {rel_path!r} contains invalid UTF-8 bytes: {exc}",
                    error_code="BLOB_DECODE_ERROR",
                    remediation="Pass encoding_errors='replace' or inspect "
                    "the binary file as raw bytes.",
                    cause=exc) from exc
        obj_fmt = "sha256" if len(low_oid) == 64 else "sha1"
        if git_blob_oid_bytes(stdout.encode("utf-8"),
                              object_format=obj_fmt) == low_oid:
            return stdout
        if "\n" in stdout:
            crlf_text = stdout.replace("\n", "\r\n")
            if git_blob_oid_bytes(crlf_text.encode("utf-8"),
                                  object_format=obj_fmt) == low_oid:
                return crlf_text
    if encoding_errors == "strict" and "\ufffd" in stdout:
        raise CommitFileProviderError(
            f"Blob {rel_path!r} contains invalid UTF-8 bytes.",
            error_code="BLOB_DECODE_ERROR",
            remediation="Pass encoding_errors='replace' or inspect the "
            "binary file as raw bytes.")
    return stdout


__all__ = [
    "LazyWorktreeOidMap",
    "MAX_WORKTREE_SCAN_FILES",
    "decode_worktree_bytes",
    "detect_repo_object_format",
    "git_blob_oid_bounded_file",
    "has_git_component",
    "is_contained_worktree_symlink",
    "iter_contained_worktree_files",
    "read_bounded_worktree_bytes",
    "read_contained_regular_text",
    "read_loose_blob_bytes",
    "resolve_contained_worktree_path",
    "sha256_bounded_file",
    "verify_and_decode_blob_text",
]
