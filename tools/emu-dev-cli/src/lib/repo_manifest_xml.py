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
"""Types, path safety helpers, and safe XML parser for `.repo` manifests."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
from typing import Final
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from core.errors import ExecutionError
from lib.git_primitives import is_commit_oid

MAX_MANIFEST_XML_BYTES: Final[int] = 4 * 1024 * 1024
MAX_MANIFEST_INCLUDE_DEPTH: Final[int] = 16
MAX_MANIFEST_FILES: Final[int] = 256

_WINDOWS_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")


class RepoManifestError(ExecutionError):
    """Raised when a `.repo` manifest is unsafe, malformed, or cyclic."""

    default_error_code = "REPO_MANIFEST_ERROR"


def clean_branch_attr(raw: str | None) -> str | None:
    """Normalizes a manifest branch attr, rejecting OIDs and non-branch refs."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or is_commit_oid(cleaned):
        return None
    if cleaned.startswith("refs/heads/"):
        branch = cleaned[len("refs/heads/"):]
        return branch if (branch and not is_commit_oid(branch)) else None
    if cleaned.startswith("refs/"):
        return None
    return cleaned


def normalize_rel_posix_path(
    raw: str,
    *,
    label: str,
    allow_parent_segments: bool = False,
) -> str:
    """Validates a relative POSIX path inside a checkout or manifest dir."""
    if "\x00" in raw:
        raise RepoManifestError(f"Null byte in {label} path {raw!r}.",
                                error_code="MANIFEST_PATH_ESCAPE")
    text = raw.strip().replace("\\", "/")
    if not text or text.startswith("/") or _WINDOWS_DRIVE_RE.match(text):
        raise RepoManifestError(
            f"Absolute path not permitted for {label}: {raw!r}.",
            error_code="MANIFEST_PATH_ESCAPE")
    parts: list[str] = []
    for part in PurePosixPath(text).parts:
        if part == ".." and not allow_parent_segments:
            raise RepoManifestError(
                f"Parent traversal '..' not permitted in {label}: {raw!r}.",
                error_code="MANIFEST_PATH_ESCAPE")
        parts.append(part)
    if not parts:
        raise RepoManifestError(f"Empty relative path for {label}: {raw!r}.",
                                error_code="MANIFEST_PATH_ESCAPE")
    return "/".join(parts)


def ensure_contained_path(
    candidate: Path,
    allowed_roots: Sequence[Path],
    *,
    label: str,
) -> Path:
    """Resolves `candidate` and confirms it stays within `allowed_roots`."""
    resolved = candidate.resolve(strict=False)
    for root in allowed_roots:
        if resolved.is_relative_to(root.resolve(strict=False)):
            return resolved
    roots_str = ", ".join(str(r) for r in allowed_roots)
    raise RepoManifestError(
        f"Manifest path {label!r} ({resolved}) escapes allowed root(s): "
        f"{roots_str}.",
        error_code="MANIFEST_INCLUDE_ESCAPE")


def read_bytes_capped(path: Path, *, max_bytes: int, label: str) -> bytes:
    """Reads up to `max_bytes` from a file, failing closed if oversized."""
    try:
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        raise RepoManifestError(f"Failed to read manifest file {label}: {exc}",
                                error_code="MANIFEST_READ_ERROR",
                                cause=exc) from exc
    if len(data) > max_bytes:
        raise RepoManifestError(
            f"Manifest XML {label} exceeds maximum size of {max_bytes} bytes.",
            error_code="MANIFEST_TOO_LARGE")
    return data


def parse_safe_manifest_xml(
    raw_bytes: bytes,
    *,
    source_label: str = "<manifest>",
    max_bytes: int = MAX_MANIFEST_XML_BYTES,
) -> ET.Element:
    """Parses `.repo` XML safely, rejecting DOCTYPE, ENTITY, XXE, and bombs."""
    if len(raw_bytes) > max_bytes:
        raise RepoManifestError(
            f"Manifest XML {source_label} exceeds maximum size of "
            f"{max_bytes} bytes.",
            error_code="MANIFEST_TOO_LARGE")
    # Layer-2 `layer2_lib` forbids non-stdlib dependencies such as defusedxml,
    # so run a stdlib expat pre-pass rejecting DOCTYPE/ENTITY/NOTATION before
    # handing bytes to ElementTree.
    checker = expat.ParserCreate()
    amp_fn = getattr(checker,
                     "SetBillionLaughsAttackProtectionMaximumAmplification",
                     None)
    if callable(amp_fn):
        amp_fn(1.0)

    def _reject(kind: str):

        def _handler(*_args: object, **_kwargs: object) -> None:
            raise RepoManifestError(
                f"Disallowed XML {kind} declaration in {source_label}.",
                error_code="MANIFEST_UNSAFE_XML")

        return _handler

    checker.StartDoctypeDeclHandler = _reject("DOCTYPE")
    checker.EntityDeclHandler = _reject("ENTITY")
    checker.UnparsedEntityDeclHandler = _reject("UNPARSED ENTITY")
    checker.NotationDeclHandler = _reject("NOTATION")
    checker.ExternalEntityRefHandler = lambda *_a: 0
    try:
        checker.Parse(raw_bytes, True)
        root = ET.fromstring(raw_bytes)
    except RepoManifestError:
        raise
    except (expat.ExpatError, ET.ParseError) as exc:
        raise RepoManifestError(
            f"Malformed manifest XML in {source_label}: {exc}",
            error_code="MANIFEST_PARSE_ERROR",
            cause=exc) from exc
    if root.tag != "manifest":
        raise RepoManifestError(
            f"Expected <manifest> root in {source_label}, got <{root.tag}>.",
            error_code="MANIFEST_PARSE_ERROR")
    return root


@dataclass(frozen=True)
class RepoRemote:
    """Immutable `<remote>` entry declared in a `.repo` manifest."""

    name: str
    fetch: str | None = None
    review: str | None = None
    revision: str | None = None
    alias: str | None = None


@dataclass(frozen=True)
class RepoDefault:
    """Immutable `<default>` attribute set in a `.repo` manifest."""

    remote: str | None = None
    revision: str | None = None
    dest_branch: str | None = None
    upstream: str | None = None
    sync_j: str | None = None


@dataclass(frozen=True)
class RepoProject:
    """Immutable `<project>` entry extracted from expanded `.repo` manifests."""

    name: str
    path: str
    remote: str | None = None
    revision: str | None = None
    upstream: str | None = None
    dest_branch: str | None = None
    groups: tuple[str, ...] = ()
    clone_depth: str | None = None
    source_file: str = ""


@dataclass(frozen=True)
class RepoManifestSnapshot:
    """Immutable snapshot of an expanded `.repo/` workspace manifest tree."""

    workspace_root: Path
    manifest_files: tuple[Path, ...]
    remotes: Mapping[str, RepoRemote]
    default: RepoDefault
    projects: Mapping[str, RepoProject]
    project_list_paths: tuple[str, ...] = ()
    superproject_name: str | None = None
    superproject_revision: str | None = None
    manifest_branch: str | None = None
    warnings: tuple[str, ...] = ()

    def project_by_path(self, rel_path: str) -> RepoProject | None:
        """Returns the exact project mapped at `rel_path`, if any."""
        norm = rel_path.strip().replace("\\", "/").strip("/")
        return self.projects.get(norm)

    def project_by_name(self, name: str) -> RepoProject | None:
        """Looks up a project by exact name (stripping optional `.git`)."""
        cleaned = name.strip().strip("/")
        if not cleaned:
            return None
        stripped = cleaned[:-4] if cleaned.endswith(".git") else cleaned
        for proj in self.projects.values():
            if proj.name == cleaned:
                return proj
        for proj in self.projects.values():
            p_norm = (proj.name[:-4]
                      if proj.name.endswith(".git") else proj.name)
            if p_norm == stripped:
                return proj
        return None

    def resolve_remote(self, remote_name: str | None) -> RepoRemote | None:
        """Returns `RepoRemote` matching `remote_name` or alias."""
        if not remote_name:
            return None
        direct = self.remotes.get(remote_name)
        if direct is not None:
            return direct
        for remote in self.remotes.values():
            if remote.alias == remote_name:
                return remote
        return None

    def all_project_paths(self) -> tuple[str, ...]:
        """Returns sorted unique checkout-relative project directory paths."""
        return tuple(sorted(set(self.project_list_paths) | set(self.projects)))


def select_manifest_target_branch(
    project: RepoProject,
    *,
    default: RepoDefault | None = None,
    remote: RepoRemote | None = None,
) -> str | None:
    """Selects branch strictly in `dest-branch -> upstream -> revision` order.

    Never treats a 40/64-hex commit SHA or a non-branch ref (`refs/tags/...`)
    as a branch name, and avoids falling through to `default`/`remote` when
    `project.revision` pins an OID or non-branch `refs/...` target.
    """
    for raw in (project.dest_branch, project.upstream, project.revision):
        branch = clean_branch_attr(raw)
        if branch is not None:
            return branch
    rev_clean = (project.revision or "").strip()
    if rev_clean and (is_commit_oid(rev_clean) or
                      rev_clean.startswith("refs/")):
        return None
    if default is not None:
        for raw in (default.dest_branch, default.upstream):
            branch = clean_branch_attr(raw)
            if branch is not None:
                return branch
    if remote is not None:
        branch = clean_branch_attr(remote.revision)
        if branch is not None:
            return branch
    if default is not None:
        return clean_branch_attr(default.revision)
    return None


def find_repo_workspace_root(start_path: Path | str) -> Path | None:
    """Walks ancestor directories of `start_path` looking for `.repo/`."""
    raw = os.fspath(start_path)
    if "\x00" in raw:
        return None
    candidate = Path(raw).expanduser().resolve(strict=False)
    if candidate.is_file():
        candidate = candidate.parent
    while True:
        if (candidate / ".repo").is_dir():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent


def discover_repo_project_from_commondir(
    commondir: Path | str,) -> tuple[Path, str] | None:
    """Recovers `(workspace_root, rel_path)` from a `.repo/projects/` dir."""
    resolved = Path(os.fspath(commondir)).resolve(strict=False)
    parts = resolved.parts
    for idx in range(len(parts) - 2, -1, -1):
        if parts[idx] == ".repo" and parts[idx + 1] == "projects":
            rel_parts = list(parts[idx + 2:])
            if not rel_parts:
                return None
            if rel_parts[-1].endswith(".git"):
                rel_parts[-1] = rel_parts[-1][:-4]
            if not rel_parts[-1]:
                return None
            ws_root = Path(*parts[:idx]) if idx > 0 else Path(parts[0])
            return ws_root, "/".join(rel_parts)
    return None


def rel_posix_under_workspace(
    workspace_root: Path,
    target_path: Path | str,
) -> str | None:
    """Normalizes `target_path` (abs/rel) enforcing workspace containment."""
    raw_str = os.fspath(target_path)
    if not raw_str or "\x00" in raw_str:
        return None
    norm_str = raw_str.replace("\\", "/")
    if _WINDOWS_DRIVE_RE.match(norm_str) and not os.path.isabs(raw_str):
        return None
    ws = workspace_root.resolve(strict=False)
    raw = Path(norm_str)
    candidate = raw if raw.is_absolute() else (ws / raw)
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(ws):
        return None
    rel = resolved.relative_to(ws).as_posix()
    return "" if rel == "." else rel.strip("/")


def find_longest_project_prefix(
    rel_path: str,
    candidates: Iterable[str],
) -> str | None:
    """Returns the longest POSIX project prefix enclosing `rel_path`."""
    best: str | None = None
    for proj_path in sorted(candidates):
        if rel_path == proj_path or rel_path.startswith(proj_path + "/"):
            if best is None or len(proj_path) > len(best):
                best = proj_path
    return best


def resolve_manifest_project_for_path(
    snapshot: RepoManifestSnapshot,
    target_path: Path | str,
) -> RepoProject | None:
    """Returns the longest-prefix enclosing `RepoProject` for `target_path`."""
    rel = rel_posix_under_workspace(snapshot.workspace_root, target_path)
    if not rel:
        return None
    best = find_longest_project_prefix(rel, snapshot.projects.keys())
    return snapshot.projects.get(best) if best is not None else None


__all__ = [
    "MAX_MANIFEST_FILES",
    "MAX_MANIFEST_INCLUDE_DEPTH",
    "MAX_MANIFEST_XML_BYTES",
    "RepoDefault",
    "RepoManifestError",
    "RepoManifestSnapshot",
    "RepoProject",
    "RepoRemote",
    "clean_branch_attr",
    "discover_repo_project_from_commondir",
    "ensure_contained_path",
    "find_longest_project_prefix",
    "find_repo_workspace_root",
    "normalize_rel_posix_path",
    "parse_safe_manifest_xml",
    "read_bytes_capped",
    "rel_posix_under_workspace",
    "resolve_manifest_project_for_path",
    "select_manifest_target_branch",
]
