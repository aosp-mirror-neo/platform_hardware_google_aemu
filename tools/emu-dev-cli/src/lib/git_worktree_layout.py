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
"""Git worktree layout discovery, `packed-refs`, and loose ref scanning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Final, Literal

from lib.git_config_parser import GitConfigSnapshot, load_git_config
from lib.git_primitives import GitRefSnapshotError, is_commit_oid

DEFAULT_GIT_TIMEOUT_SEC: Final[float] = 30.0
MAX_LOOSE_REF_BYTES: Final[int] = 4096
MAX_PACKED_REFS_BYTES: Final[int] = 16 * 1024 * 1024
REFTABLE_INVALID_HEAD_MARKER: Final[str] = "ref: refs/heads/.invalid"
_MAX_SYMREF_DEPTH: Final[int] = 16

RefStorageFormat = Literal["files", "reftable"]


@dataclass(frozen=True)
class GitWorktreeLayout:
    """Resolved on-disk directory layout and ref backend of a Git repo."""

    gitdir: Path
    commondir: Path
    ref_storage_format: RefStorageFormat
    worktree_root: Path | None = None
    is_linked_worktree: bool = False
    is_bare: bool = False


def trace_symref_chain(
    start_ref: str,
    direct_refs: Mapping[str, str],
    symbolic_refs: Mapping[str, str],
) -> tuple[tuple[str, ...], str | None]:
    """Traces every hop of a symbolic ref chain; returns `(hops, oid)`."""
    current = start_ref
    visited: set[str] = set()
    hops: list[str] = []
    for _ in range(_MAX_SYMREF_DEPTH + 1):
        if current in visited:
            return tuple(hops), None
        visited.add(current)
        hops.append(current)
        if current in symbolic_refs:
            current = symbolic_refs[current]
            continue
        return tuple(hops), direct_refs.get(current)
    return tuple(hops), None


def resolve_symref_chain(
    start_ref: str,
    direct_refs: Mapping[str, str],
    symbolic_refs: Mapping[str, str],
) -> str | None:
    """Follows symbolic refs up to `_MAX_SYMREF_DEPTH`, rejecting cycles."""
    _, resolved = trace_symref_chain(start_ref, direct_refs, symbolic_refs)
    return resolved


def _read_text_wrapped(path: Path, *, error_code: str, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="strict")
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise GitRefSnapshotError(f"Unable to read {label} {path}: {exc}",
                                  error_code=error_code,
                                  cause=exc) from exc


def _read_gitdir_file(dot_git_file: Path) -> Path:
    """Parses a `.git` file `gitdir: <path>`, resolving relative to parent."""
    raw = _read_text_wrapped(dot_git_file,
                             error_code="INVALID_GIT_LAYOUT",
                             label=".git file")
    first_line = raw.splitlines()[0].strip() if raw.strip() else ""
    if not first_line.lower().startswith("gitdir:"):
        raise GitRefSnapshotError(
            f"Malformed .git file {dot_git_file}: expected 'gitdir:' prefix.",
            error_code="INVALID_GIT_LAYOUT")
    target_raw = first_line[len("gitdir:"):].strip()
    if not target_raw or "\x00" in target_raw:
        raise GitRefSnapshotError(f"Invalid gitdir target in {dot_git_file}.",
                                  error_code="INVALID_GIT_LAYOUT")
    target = Path(target_raw)
    if not target.is_absolute():
        target = dot_git_file.parent / target
    resolved = target.resolve(strict=False)
    if not resolved.is_dir():
        raise GitRefSnapshotError(
            f"Resolved gitdir does not exist: {resolved}.",
            error_code="INVALID_GIT_LAYOUT")
    return resolved


def _is_bare_git_dir(path: Path) -> bool:
    return ((path / "HEAD").is_file() and (path / "objects").is_dir() and
            ((path / "refs").is_dir() or (path / "reftable").is_dir()))


def _locate_gitdir(repo_path: Path | str) -> tuple[Path, Path | None, bool]:
    raw = os.fspath(repo_path)
    if "\x00" in raw:
        raise GitRefSnapshotError(
            f"Null byte in Git repository path: {repo_path!r}.",
            error_code="NOT_A_GIT_REPO")
    cur = Path(raw).expanduser().resolve(strict=False)
    if cur.is_file():
        cur = cur.parent
    if _is_bare_git_dir(cur):
        return cur, None, True
    search = cur
    while True:
        dot_git = search / ".git"
        if dot_git.is_dir():
            return dot_git.resolve(strict=False), search, False
        if dot_git.is_file():
            return _read_gitdir_file(dot_git), search, False
        parent = search.parent
        if parent == search:
            break
        search = parent
    raise GitRefSnapshotError(
        f"Path is not inside a Git repository: {repo_path}.",
        error_code="NOT_A_GIT_REPO")


def _resolve_commondir(gitdir: Path) -> tuple[Path, bool]:
    common_file = gitdir / "commondir"
    if not common_file.is_file():
        return gitdir, False
    raw = _read_text_wrapped(common_file,
                             error_code="INVALID_GIT_LAYOUT",
                             label="commondir file").strip()
    if not raw or "\x00" in raw:
        raise GitRefSnapshotError(f"Invalid commondir file: {common_file}.",
                                  error_code="INVALID_GIT_LAYOUT")
    target = Path(raw.splitlines()[0].strip())
    if not target.is_absolute():
        target = gitdir / target
    resolved = target.resolve(strict=False)
    if not resolved.is_dir():
        raise GitRefSnapshotError(
            f"Resolved commondir does not exist: {resolved}.",
            error_code="INVALID_GIT_LAYOUT")
    return resolved, resolved != gitdir.resolve(strict=False)


def read_head_raw(gitdir: Path) -> str:
    """Reads and strips the worktree-local `HEAD` file from `gitdir`."""
    head_file = gitdir / "HEAD"
    if not head_file.is_file():
        raise GitRefSnapshotError(f"Missing HEAD file in gitdir: {gitdir}.",
                                  error_code="MALFORMED_HEAD")
    return _read_text_wrapped(head_file,
                              error_code="MALFORMED_HEAD",
                              label="HEAD file").strip()


def discover_layout_with_config(
    repo_path: Path | str,) -> tuple[GitWorktreeLayout, GitConfigSnapshot, str]:
    """Resolves `(layout, config, head_raw)` reading disk config/HEAD once."""
    gitdir, worktree_root, is_bare = _locate_gitdir(repo_path)
    commondir, is_linked = _resolve_commondir(gitdir)
    # Pass `config.worktree` unconditionally; `load_git_config` checks
    # `extensions.worktreeConfig` so main worktrees are handled too.
    config = load_git_config(commondir / "config",
                             worktree_config_path=gitdir / "config.worktree")
    head_raw = read_head_raw(gitdir) if (gitdir / "HEAD").is_file() else ""
    is_reftable = ((commondir / "reftable").is_dir() or
                   (gitdir / "reftable").is_dir() or
                   config.extensions_ref_storage == "reftable" or
                   head_raw == REFTABLE_INVALID_HEAD_MARKER)
    fmt: RefStorageFormat = "reftable" if is_reftable else "files"
    layout = GitWorktreeLayout(gitdir=gitdir,
                               commondir=commondir,
                               ref_storage_format=fmt,
                               worktree_root=worktree_root,
                               is_linked_worktree=is_linked,
                               is_bare=is_bare)
    return layout, config, head_raw


def discover_worktree_layout(repo_path: Path | str) -> GitWorktreeLayout:
    """Discovers `gitdir`, `commondir`, and ref backend (`files`/`reftable`)."""
    layout, _, _ = discover_layout_with_config(repo_path)
    return layout


def parse_packed_refs_with_peeled(
    text: str,) -> tuple[dict[str, str], dict[str, str]]:
    """Parses `packed-refs` text into `(refs, peeled_tags)` mappings."""
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    last_ref: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line or line.startswith("#"):
            last_ref = None
            continue
        if line.startswith("^"):
            cand = line[1:].strip()
            if last_ref is not None and is_commit_oid(cand):
                peeled[last_ref] = cand.lower()
            last_ref = None
            continue
        parts = line.split(" ", 1)
        if len(parts) != 2:
            last_ref = None
            continue
        oid, ref_name = parts[0].strip(), parts[1].strip()
        if ref_name and is_commit_oid(oid):
            refs[ref_name] = oid.lower()
            last_ref = ref_name
        else:
            last_ref = None
    return refs, peeled


def parse_packed_refs_text(text: str) -> dict[str, str]:
    """Parses `packed-refs` text skipping `#` comments and `^` peeled tags."""
    refs, _ = parse_packed_refs_with_peeled(text)
    return refs


def read_packed_refs_file(
    packed_path: Path,
    *,
    max_bytes: int = MAX_PACKED_REFS_BYTES,
) -> tuple[dict[str, str], dict[str, str]]:
    """Safely reads & parses `commondir/packed-refs` with a byte cap."""
    if not packed_path.is_file():
        return {}, {}
    try:
        with packed_path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise GitRefSnapshotError(
            f"Unable to read packed-refs {packed_path}: {exc}",
            error_code="PACKED_REFS_READ_ERROR",
            cause=exc) from exc
    if len(raw) > max_bytes:
        raise GitRefSnapshotError(
            f"packed-refs exceeds maximum size ({max_bytes} bytes).",
            error_code="PACKED_REFS_TOO_LARGE")
    text = raw.decode("utf-8", errors="replace")
    return parse_packed_refs_with_peeled(text)


def scan_loose_refs(
    refs_dir: Path,
    *,
    direct_refs: dict[str, str],
    symbolic_refs: dict[str, str],
    loose_names: set[str],
    peeled_tags: dict[str, str] | None = None,
    max_ref_bytes: int = MAX_LOOSE_REF_BYTES,
) -> None:
    """Overlays loose ref files onto `direct_refs` / `symbolic_refs`."""
    if not refs_dir.is_dir():
        return
    refs_root_res = refs_dir.resolve(strict=False)
    for root_str, dirs, files in os.walk(refs_dir):
        dirs.sort()
        files.sort()
        root_path = Path(root_str)
        for fname in files:
            if fname.endswith(".lock"):
                continue
            fpath = root_path / fname
            if fpath.is_symlink():
                if not fpath.resolve(
                        strict=False).is_relative_to(refs_root_res):
                    continue
            try:
                with fpath.open("rb") as handle:
                    raw = handle.read(max_ref_bytes + 1)
                if len(raw) > max_ref_bytes:
                    continue
                text = raw.decode("utf-8", errors="strict").strip()
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            ref_name = f"refs/{fpath.relative_to(refs_dir).as_posix()}"
            if text.startswith("ref:"):
                target = text[4:].strip()
                if target:
                    symbolic_refs[ref_name] = target
                    direct_refs.pop(ref_name, None)
                    if peeled_tags is not None:
                        peeled_tags.pop(ref_name, None)
                    loose_names.add(ref_name)
            elif is_commit_oid(text):
                direct_refs[ref_name] = text.lower()
                symbolic_refs.pop(ref_name, None)
                if peeled_tags is not None:
                    peeled_tags.pop(ref_name, None)
                loose_names.add(ref_name)


__all__ = [
    "DEFAULT_GIT_TIMEOUT_SEC",
    "GitWorktreeLayout",
    "MAX_LOOSE_REF_BYTES",
    "MAX_PACKED_REFS_BYTES",
    "REFTABLE_INVALID_HEAD_MARKER",
    "RefStorageFormat",
    "discover_layout_with_config",
    "discover_worktree_layout",
    "parse_packed_refs_text",
    "parse_packed_refs_with_peeled",
    "read_head_raw",
    "read_packed_refs_file",
    "resolve_symref_chain",
    "scan_loose_refs",
    "trace_symref_chain",
]
