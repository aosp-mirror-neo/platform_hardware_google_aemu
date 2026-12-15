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
from lib.git_primitives import GitRefSnapshotError
from lib.git_ref_files import (
    MAX_LOOSE_REF_BYTES,
    MAX_PACKED_REFS_BYTES,
    parse_packed_refs_text,
    parse_packed_refs_with_peeled,
    read_packed_refs_file,
    scan_loose_refs,
)
from lib.repo_manifest_xml import discover_repo_project_from_commondir

DEFAULT_GIT_TIMEOUT_SEC: Final[float] = 30.0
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


def read_gitdir_file(dot_git_file: Path) -> Path:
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


def resolve_gitdir_backref(gitdir: Path) -> Path | None:
    """Resolves a linked worktree root after bidirectional backref check."""
    gd_res = gitdir.resolve(strict=False)
    backref = gd_res / "gitdir"
    if not backref.is_file():
        return None
    try:
        raw_target = backref.read_text(encoding="utf-8",
                                       errors="strict").strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if (not raw_target or "\x00" in raw_target or "\n" in raw_target or
            "\r" in raw_target):
        return None
    try:
        raw_path = Path(raw_target)
        wt_dot_git = (raw_path if raw_path.is_absolute() else
                      (gd_res / raw_path)).resolve(strict=False)
        if (wt_dot_git.name != ".git" or not wt_dot_git.is_file() or
                not wt_dot_git.parent.is_dir()):
            return None
        if read_gitdir_file(wt_dot_git) == gd_res:
            return wt_dot_git.parent.resolve(strict=False)
    except (GitRefSnapshotError, OSError, RuntimeError, ValueError):
        return None
    return None


def probe_commondir_repo_project(commondir: Path,) -> tuple[Path, str] | None:
    """Recovers `(workspace_root, rel_path)` via `commondir` or symlink."""
    direct = discover_repo_project_from_commondir(commondir)
    if direct is not None:
        return direct
    for entry_name in ("config", "refs"):
        entry = commondir / entry_name
        if entry.is_symlink():
            target = entry.resolve(strict=False)
            found = discover_repo_project_from_commondir(target.parent)
            if found is not None:
                return found
    return None


def _dot_git_matches_gitdir(
    dot_git: Path,
    gd_res: Path,
    common_res: Path,
) -> bool:
    """Verifies bidirectional `.git` or shared `objects/` linkage to gitdir."""
    try:
        if dot_git.is_file():
            return read_gitdir_file(dot_git) == gd_res
        if not dot_git.is_dir():
            return False
        if dot_git.resolve(strict=False) == gd_res:
            return True
        cand_obj = dot_git / "objects"
        gd_obj = gd_res / "objects"
        if cand_obj.is_dir() and gd_obj.is_dir():
            cand_res = cand_obj.resolve(strict=False)
            if cand_res in (
                    gd_obj.resolve(strict=False),
                (common_res / "objects").resolve(strict=False),
            ):
                return True
    except (GitRefSnapshotError, OSError, RuntimeError, ValueError):
        return False
    return False


def _is_bare_config(layout: GitWorktreeLayout) -> bool:
    try:
        cfg = load_git_config(
            layout.commondir / "config",
            worktree_config_path=layout.gitdir / "config.worktree",
        )
    except (GitRefSnapshotError, OSError):
        return False
    return cfg.core_bare


def recover_worktree_root(
    layout: GitWorktreeLayout,
    override_gitdir: Path | None = None,
) -> Path:
    """Recovers the verified working-tree root (or bare gitdir) for `layout`."""
    if layout.worktree_root is not None:
        return layout.worktree_root.resolve(strict=False)
    if override_gitdir is None:
        return layout.gitdir.resolve(strict=False)
    gd_res = override_gitdir.resolve(strict=False)
    if gd_res.name == ".git" and not _is_bare_config(layout):
        return gd_res.parent.resolve(strict=False)
    if not layout.is_linked_worktree:
        discovered = probe_commondir_repo_project(layout.commondir)
        if discovered is not None:
            cand = (discovered[0] / discovered[1]).resolve(strict=False)
            common_res = layout.commondir.resolve(strict=False)
            if cand.is_dir() and _dot_git_matches_gitdir(
                    cand / ".git", gd_res, common_res):
                return cand
    else:
        backref_root = resolve_gitdir_backref(gd_res)
        if backref_root is not None:
            return backref_root
    return layout.gitdir.resolve(strict=False)


def _is_bare_git_dir(path: Path) -> bool:
    return (not (path / ".git").exists() and (path / "HEAD").is_file() and
            (path / "objects").is_dir() and ((path / "refs").is_dir() or
                                             (path / "reftable").is_dir()))


def _is_linked_worktree_git_dir(path: Path) -> bool:
    return (not (path / ".git").exists() and (path / "HEAD").is_file() and
            (path / "commondir").is_file())


def _has_valid_linked_commondir(commondir: Path, is_linked: bool) -> bool:
    return (is_linked and (commondir / "objects").is_dir() and
            ((commondir / "refs").is_dir() or
             (commondir / "reftable").is_dir()))


def _is_validated_linked_worktree_git_dir(path: Path) -> bool:
    if not _is_linked_worktree_git_dir(path):
        return False
    try:
        commondir, is_linked = _resolve_commondir(path)
    except GitRefSnapshotError:
        return False
    return _has_valid_linked_commondir(commondir, is_linked)


def _find_enclosing_dot_git(start: Path) -> tuple[Path, Path] | None:
    search = start
    while True:
        dot_git = search / ".git"
        if dot_git.is_dir() or dot_git.is_file():
            return dot_git, search
        parent = search.parent
        if parent == search:
            return None
        search = parent


def _locate_gitdir(repo_path: Path | str) -> tuple[Path, Path | None, bool]:
    raw = os.fspath(repo_path)
    if "\x00" in raw:
        raise GitRefSnapshotError(
            f"Null byte in Git repository path: {repo_path!r}.",
            error_code="NOT_A_GIT_REPO")
    cur = Path(raw).expanduser().resolve(strict=False)
    if cur.is_file():
        cur = cur.parent
    enclosing = _find_enclosing_dot_git(cur)
    if enclosing is not None:
        dot_git, worktree = enclosing
        inside_dot_git = (dot_git.is_dir() and
                          cur.is_relative_to(dot_git.resolve(strict=False)))
        if not inside_dot_git:
            if _is_bare_git_dir(cur):
                return cur, None, True
            if _is_validated_linked_worktree_git_dir(cur):
                return cur, None, False
            if dot_git.is_dir():
                return dot_git.resolve(strict=False), worktree, False
            return read_gitdir_file(dot_git), worktree, False
    if _is_bare_git_dir(cur):
        return cur, None, True
    if _is_linked_worktree_git_dir(cur):
        return cur, None, False
    if enclosing is not None:
        dot_git, worktree = enclosing
        if dot_git.is_dir():
            return dot_git.resolve(strict=False), worktree, False
        return read_gitdir_file(dot_git), worktree, False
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
    if (worktree_root is None and not is_bare and
            not _has_valid_linked_commondir(commondir, is_linked)):
        raise GitRefSnapshotError(
            f"Invalid linked worktree commondir {commondir} for {gitdir}: "
            "expected a distinct directory containing 'objects/' and "
            "'refs/' or 'reftable/'.",
            error_code="INVALID_GIT_LAYOUT",
            remediation=(
                "Verify the worktree's 'commondir' file points to the main "
                "repository's '.git' directory."),
        )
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
    "probe_commondir_repo_project",
    "read_gitdir_file",
    "read_head_raw",
    "read_packed_refs_file",
    "recover_worktree_root",
    "resolve_gitdir_backref",
    "resolve_symref_chain",
    "scan_loose_refs",
    "trace_symref_chain",
]
