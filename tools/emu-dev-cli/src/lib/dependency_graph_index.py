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
"""Pure zero-I/O snapshot views, package-root index, and sibling index."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Final, Protocol, runtime_checkable

from lib.dependency_graph_parsers import (
    GO_EXTENSIONS,
    JVM_EXTENSIONS,
    PACKAGE_ROOT_MARKERS,
    is_test_filename,
    normalize_repo_path,
    parent_dir,
    path_suffix,
)

__PURE_ZERO_IO__: Final[bool] = True

MAX_PACKAGE_SIBLINGS: Final[int] = 64
DEP_CAP_EXCEEDED: Final[str] = "DEP_CAP_EXCEEDED"


def _read_none(_path: str) -> str | None:
    return None


@runtime_checkable
class TreeSnapshotViewProtocol(Protocol):
    """Abstract read-only snapshot of a repository tree at a single revision."""

    @property
    def paths(self) -> frozenset[str] | tuple[str, ...]:
        """Repository-relative POSIX file paths present in the snapshot."""

    @property
    def blob_oids(self) -> Mapping[str, str]:
        """Mapping from repo-relative POSIX path to Git blob OID."""

    def read_text_fn(self, path: str) -> str | None:
        """Returns UTF-8 text of `path` inside the snapshot, or `None`."""


@dataclass(frozen=True)
class TreeSnapshotView:
    """Immutable in-memory implementation of `TreeSnapshotViewProtocol`."""

    paths: frozenset[str]
    blob_oids: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))
    read_text_fn: Callable[[str], str | None] = _read_none

    def __post_init__(self) -> None:
        norm_paths = frozenset(normalize_repo_path(p) for p in self.paths if p)
        object.__setattr__(self, "paths", norm_paths)
        if isinstance(self.blob_oids, (dict, MappingProxyType)):
            norm_oids = {
                normalize_repo_path(k): str(v).lower()
                for k, v in self.blob_oids.items()
                if k
            }
            object.__setattr__(self, "blob_oids", MappingProxyType(norm_oids))
        elif (not isinstance(self.blob_oids, Mapping) or
              hasattr(self.blob_oids, "__setitem__")):
            raise TypeError(
                f"TreeSnapshotView.blob_oids must be a dict or read-only "
                f"Mapping, got {type(self.blob_oids).__name__}; pass a dict "
                "or wrap with MappingProxyType(...).")

    def read_text(self, path: str) -> str | None:
        """Reads text for normalized `path` using `read_text_fn`."""
        return self.read_text_fn(normalize_repo_path(path))

    @classmethod
    def from_texts(
        cls,
        files: Mapping[str, str],
        *,
        blob_oids: Mapping[str, str] | None = None,
    ) -> "TreeSnapshotView":
        """Builds a snapshot view from `{rel_path: text}` with auto OIDs."""
        normalized: dict[str, str] = {
            normalize_repo_path(k): v for k, v in files.items() if k
        }
        if blob_oids is None:
            oids = {
                k: hashlib.sha256(v.encode("utf-8")).hexdigest()
                for k, v in normalized.items()
            }
        else:
            oids = {
                normalize_repo_path(k): str(v).lower()
                for k, v in blob_oids.items()
                if k
            }
        frozen_texts = MappingProxyType(normalized)
        return cls(paths=frozenset(normalized.keys()),
                   blob_oids=oids,
                   read_text_fn=frozen_texts.get)


@dataclass(frozen=True)
class EnclosingPackageRootIndex:
    """Maps repo-relative paths to nearest ancestor package/subproject root."""

    package_roots: frozenset[str]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "package_roots",
            frozenset(
                normalize_repo_path(r) if r else ""
                for r in self.package_roots))

    @classmethod
    def from_paths(
        cls,
        paths: Iterable[str],
        *,
        markers: Sequence[str] = PACKAGE_ROOT_MARKERS,
    ) -> "EnclosingPackageRootIndex":
        """Builds an index of directories containing `markers`."""
        marker_set = frozenset(markers)
        roots: set[str] = set()
        for raw_path in paths:
            if not raw_path:
                continue
            norm = normalize_repo_path(raw_path)
            if PurePosixPath(norm).name in marker_set:
                roots.add(parent_dir(norm))
        return cls(package_roots=frozenset(roots))

    def ancestor_roots(self, importer_path: str) -> tuple[str, ...]:
        """Returns matching package roots nearest-first, ending in `""`."""
        cur = parent_dir(importer_path)
        found: list[str] = []
        while True:
            if cur in self.package_roots:
                found.append(cur)
            if not cur:
                break
            cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
        if "" not in found:
            found.append("")
        return tuple(found)

    def resolve(self, importer_path: str) -> str:
        """Returns the nearest enclosing package root (`""` for repo root)."""
        return self.ancestor_roots(importer_path)[0]


@dataclass(frozen=True)
class SiblingLookupResult:
    """Bounded same-directory non-test sibling query outcome."""

    directory: str
    siblings: tuple[str, ...]
    total_siblings: int
    cap_exceeded: bool
    all_siblings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "siblings", tuple(self.siblings))
        object.__setattr__(self, "all_siblings", tuple(self.all_siblings))


@dataclass(frozen=True)
class SameDirectoryPackageSiblings:
    """Indexes non-test `.kt`/`.java` and `.go` files by directory."""

    jvm_by_dir: Mapping[str, tuple[str, ...]]
    go_by_dir: Mapping[str, tuple[str, ...]]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "jvm_by_dir",
            MappingProxyType({
                k: tuple(v) for k, v in self.jvm_by_dir.items()
            }))
        object.__setattr__(
            self, "go_by_dir",
            MappingProxyType({
                k: tuple(v) for k, v in self.go_by_dir.items()
            }))

    @classmethod
    def from_paths(cls, paths: Iterable[str]) -> "SameDirectoryPackageSiblings":
        """Builds O(1) per-directory sorted tuples excluding test files."""
        jvm: dict[str, list[str]] = {}
        go: dict[str, list[str]] = {}
        for raw_path in paths:
            if not raw_path:
                continue
            norm = normalize_repo_path(raw_path)
            if is_test_filename(norm):
                continue
            ext = path_suffix(norm)
            d = parent_dir(norm)
            if ext in JVM_EXTENSIONS:
                jvm.setdefault(d, []).append(norm)
            elif ext in GO_EXTENSIONS:
                go.setdefault(d, []).append(norm)
        return cls(
            jvm_by_dir={
                k: tuple(sorted(v)) for k, v in jvm.items()
            },
            go_by_dir={
                k: tuple(sorted(v)) for k, v in go.items()
            },
        )

    def _slice_result(self, directory: str, members: tuple[str, ...],
                      max_package_siblings: int) -> SiblingLookupResult:
        if max_package_siblings < 0:
            raise ValueError(
                f"Invalid max_package_siblings={max_package_siblings!r}: "
                "expected an integer >= 0.")
        exceeded = len(members) > max_package_siblings
        bounded = members[:max_package_siblings] if exceeded else members
        return SiblingLookupResult(directory=directory,
                                   siblings=bounded,
                                   total_siblings=len(members),
                                   cap_exceeded=exceeded,
                                   all_siblings=members)

    def siblings_for(
        self,
        importer_path: str,
        *,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    ) -> SiblingLookupResult:
        """Returns same-directory non-test siblings excluding importer."""
        norm = normalize_repo_path(importer_path)
        ext = path_suffix(norm)
        d = parent_dir(norm)
        if ext in JVM_EXTENSIONS:
            raw = self.jvm_by_dir.get(d, ())
        elif ext in GO_EXTENSIONS:
            raw = self.go_by_dir.get(d, ())
        else:
            raw = ()
        others = tuple(p for p in raw if p != norm)
        return self._slice_result(d, others, max_package_siblings)

    def dir_files_for_jvm(
        self,
        directory: str,
        *,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    ) -> SiblingLookupResult:
        """Returns bounded non-test `.kt`/`.java` files in `directory`."""
        d = normalize_repo_path(directory) if directory else ""
        return self._slice_result(d, self.jvm_by_dir.get(d, ()),
                                  max_package_siblings)

    def dir_files_for_go(
        self,
        directory: str,
        *,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    ) -> SiblingLookupResult:
        """Returns bounded non-test `.go` files in `directory`."""
        d = normalize_repo_path(directory) if directory else ""
        return self._slice_result(d, self.go_by_dir.get(d, ()),
                                  max_package_siblings)


@dataclass(frozen=True)
class ImportResolution:
    """Result of resolving imports/includes/siblings for a single file."""

    targets: tuple[str, ...]
    capped_directories: tuple[str, ...] = ()
    capped_directory_entries: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", tuple(self.targets))
        object.__setattr__(self, "capped_directories",
                           tuple(self.capped_directories))
        object.__setattr__(
            self, "capped_directory_entries",
            MappingProxyType({
                k: tuple(v) for k, v in self.capped_directory_entries.items()
            }))


def prefix_root(root: str, sub: str) -> str:
    """Joins optional `root` directory prefix with `sub` path."""
    if not root:
        return sub
    return f"{root}/{sub}" if sub else root


def filter_in_pkg(candidates: Sequence[str], pkg_root: str) -> list[str]:
    """Prefers candidates under `pkg_root` when any match exists."""
    if not pkg_root:
        return list(candidates)
    pref = pkg_root + "/"
    scoped = [c for c in candidates if c == pkg_root or c.startswith(pref)]
    return scoped if scoped else list(candidates)


def index_dirs_by_leaf(dirs: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Groups POSIX directory paths by their trailing component name."""
    grouped: dict[str, list[str]] = {}
    for d in sorted(dirs):
        leaf = d.rsplit("/", 1)[-1] if d else ""
        grouped.setdefault(leaf, []).append(d)
    return {k: tuple(v) for k, v in grouped.items()}


def merge_capped_entries(
    dst: dict[str, tuple[str, ...]],
    src: Mapping[str, tuple[str, ...]],
) -> None:
    """Unions capped sibling tuples per directory without overwriting prior entries."""
    for directory, paths in src.items():
        existing = dst.get(directory, ())
        dst[directory] = tuple(sorted(set(existing) | set(paths)))


__all__ = [
    "DEP_CAP_EXCEEDED",
    "EnclosingPackageRootIndex",
    "ImportResolution",
    "MAX_PACKAGE_SIBLINGS",
    "SameDirectoryPackageSiblings",
    "SiblingLookupResult",
    "TreeSnapshotView",
    "TreeSnapshotViewProtocol",
    "filter_in_pkg",
    "index_dirs_by_leaf",
    "merge_capped_entries",
    "prefix_root",
]
