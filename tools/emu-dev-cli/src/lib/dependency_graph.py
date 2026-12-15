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
"""Pure zero-I/O cross-language dependency graph and tree digest facade.

Computes bounded (`MAX_DEP_HOPS = 3`), cycle-safe dependency closures and
deterministic SHA-256 tree digests strictly over `TreeSnapshotView` objects
with zero filesystem or subprocess I/O.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
from types import MappingProxyType
from typing import Final, Protocol

from lib.dependency_graph_parsers import (
    COMPANION_HEADER_EXTENSIONS,
    CPP_EXTENSIONS,
    CPP_HEADER_EXTENSIONS,
    CPP_SOURCE_EXTENSIONS,
    GO_EXTENSIONS,
    JVM_EXTENSIONS,
    PACKAGE_ROOT_MARKERS,
    PYTHON_EXTENSIONS,
    PYTHON_PACKAGE_SEARCH_ROOTS,
    PythonImportSpec,
    TS_JS_EXTENSIONS,
    extract_cpp_includes,
    extract_go_imports,
    extract_jvm_imports,
    extract_python_imports,
    extract_ts_js_specifiers,
    is_test_filename,
    join_repo_path,
    normalize_repo_path,
    parent_dir,
    parse_go_mod_module,
    path_suffix,
    strip_clike_comments,
)
from lib.dependency_graph_index import (
    DEP_CAP_EXCEEDED,
    EnclosingPackageRootIndex,
    ImportResolution,
    MAX_PACKAGE_SIBLINGS,
    SameDirectoryPackageSiblings,
    SiblingLookupResult,
    TreeSnapshotView,
    TreeSnapshotViewProtocol,
    merge_capped_entries,
)
from lib.dependency_graph_resolver import ImportSpecifierResolver

__PURE_ZERO_IO__: Final[bool] = True

MAX_DEP_HOPS: Final[int] = 3
_DIGEST_FORMAT_HEADER: Final[str] = "emu-dep-tree-v1"


@dataclass(frozen=True)
class DependencyGraphResult:
    """Immutable transitive dependency closure result over a tree snapshot."""

    seed_paths: tuple[str, ...]
    dependency_paths: tuple[str, ...]
    all_paths: tuple[str, ...]
    markers: frozenset[str] = frozenset()
    capped_directories: tuple[str, ...] = ()
    capped_sibling_paths: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({}))
    unreadable_paths: tuple[str, ...] = ()
    cross_imported_seeds: tuple[str, ...] = ()
    hop_depths: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({}))
    max_hops: int = MAX_DEP_HOPS
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS

    def __post_init__(self) -> None:
        object.__setattr__(self, "seed_paths", tuple(self.seed_paths))
        object.__setattr__(self, "dependency_paths",
                           tuple(self.dependency_paths))
        object.__setattr__(self, "all_paths", tuple(self.all_paths))
        object.__setattr__(self, "markers", frozenset(self.markers))
        object.__setattr__(self, "capped_directories",
                           tuple(self.capped_directories))
        object.__setattr__(
            self, "capped_sibling_paths",
            MappingProxyType({
                k: tuple(v) for k, v in self.capped_sibling_paths.items()
            }))
        object.__setattr__(self, "unreadable_paths",
                           tuple(self.unreadable_paths))
        object.__setattr__(self, "cross_imported_seeds",
                           tuple(self.cross_imported_seeds))
        object.__setattr__(self, "hop_depths",
                           MappingProxyType(dict(self.hop_depths)))

    @property
    def dep_cap_exceeded(self) -> bool:
        """Returns True if any package sibling group exceeded the cap."""
        return DEP_CAP_EXCEEDED in self.markers

    @property
    def paths_with_markers(self) -> frozenset[str]:
        """Returns dependency paths unioned with emitted fail-closed markers."""
        return frozenset(self.dependency_paths) | self.markers


@dataclass(frozen=True)
class DependencyDigestResult:
    """Deterministic SHA-256 digest paired with the underlying closure."""

    digest: str
    dep_cap_exceeded: bool
    graph: DependencyGraphResult

    @property
    def tagged_digest(self) -> str:
        """Returns `DEP_CAP_EXCEEDED:<digest>` when capped, else `<digest>`."""
        if self.dep_cap_exceeded:
            return f"{DEP_CAP_EXCEEDED}:{self.digest}"
        return self.digest


def _normalize_seeds(seed_paths: Iterable[str]) -> tuple[str, ...]:
    unique: set[str] = set()
    for raw in seed_paths:
        if not raw:
            continue
        norm = normalize_repo_path(raw)
        if norm:
            unique.add(norm)
    return tuple(sorted(unique))


def _snapshot_path_set(view: TreeSnapshotViewProtocol) -> frozenset[str]:
    return frozenset(normalize_repo_path(p) for p in view.paths if p)


class _DigestHasher(Protocol):
    """Minimal protocol replacing private `hashlib._Hash` annotation."""

    def update(self, data: bytes, /) -> None:
        """Feeds `data` bytes into the running digest."""


def _lookup_blob_oid(view: TreeSnapshotViewProtocol,
                     rel_path: str) -> str | None:
    """Queries `view.blob_oids` lazily without iterating unrelated keys."""
    oid = view.blob_oids.get(rel_path)
    return str(oid).lower() if oid is not None else None


def resolve_dependency_graph(
    view: TreeSnapshotViewProtocol,
    seed_paths: Iterable[str],
    *,
    max_hops: int = MAX_DEP_HOPS,
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    resolver: ImportSpecifierResolver | None = None,
) -> DependencyGraphResult:
    """Runs bounded cycle-safe transitive BFS (`MAX_DEP_HOPS = 3`).

    At `depth == 0` (hop 1), same-directory non-test `.kt`/`.java`/`.go`
    package siblings are expanded alongside explicit imports and companions.
    Any sibling directory exceeding `max_package_siblings` emits the fail-closed
    `DEP_CAP_EXCEEDED` marker in `result.markers`.
    """
    if max_hops < 0:
        raise ValueError(
            f"Invalid max_hops={max_hops!r}: expected an integer >= 0.")
    if max_package_siblings < 0:
        raise ValueError(
            f"Invalid max_package_siblings={max_package_siblings!r}: "
            "expected an integer >= 0.")
    seeds = _normalize_seeds(seed_paths)
    seed_set = frozenset(seeds)
    if not seeds or max_hops == 0:
        existing_set = _snapshot_path_set(view)
        existing_seeds = tuple(p for p in seeds if p in existing_set)
        return DependencyGraphResult(
            seed_paths=seeds,
            dependency_paths=(),
            all_paths=existing_seeds,
            hop_depths={p: 0 for p in seeds},
            max_hops=max_hops,
            max_package_siblings=max_package_siblings,
        )

    active_resolver = resolver or ImportSpecifierResolver(view)
    existing_set = _snapshot_path_set(view)
    text_cache: dict[str, str | None] = {}
    unreadable: set[str] = set()
    visited: set[str] = set(seeds)
    hop_depths: dict[str, int] = {p: 0 for p in seeds}
    deps: set[str] = set()
    cross_seeds: set[str] = set()
    capped_dirs: set[str] = set()
    capped_entries: dict[str, tuple[str, ...]] = {}
    queue: deque[tuple[str, int]] = deque((p, 0) for p in seeds)

    while queue:
        cur_path, depth = queue.popleft()
        source_text: str | None = None
        if cur_path in existing_set:
            if cur_path not in text_cache:
                text_cache[cur_path] = view.read_text_fn(cur_path)
            source_text = text_cache[cur_path]
            if source_text is None:
                unreadable.add(cur_path)
        res = active_resolver.resolve_direct_dependencies(
            cur_path,
            source_text,
            include_package_siblings=(depth == 0 and cur_path in existing_set),
            max_package_siblings=max_package_siblings,
        )
        capped_dirs.update(res.capped_directories)
        merge_capped_entries(capped_entries, res.capped_directory_entries)
        next_depth = depth + 1
        for target in res.targets:
            if target in seed_set and target != cur_path:
                cross_seeds.add(target)
            if target in visited:
                continue
            visited.add(target)
            hop_depths[target] = next_depth
            if target not in seed_set:
                deps.add(target)
            if next_depth < max_hops:
                queue.append((target, next_depth))

    markers = (frozenset({DEP_CAP_EXCEEDED}) if capped_dirs else frozenset())
    existing_seeds = {p for p in seeds if p in existing_set}
    return DependencyGraphResult(
        seed_paths=seeds,
        dependency_paths=tuple(sorted(deps)),
        all_paths=tuple(sorted(existing_seeds | deps)),
        markers=markers,
        capped_directories=tuple(sorted(capped_dirs)),
        capped_sibling_paths=capped_entries,
        unreadable_paths=tuple(sorted(unreadable)),
        cross_imported_seeds=tuple(sorted(cross_seeds)),
        hop_depths=hop_depths,
        max_hops=max_hops,
        max_package_siblings=max_package_siblings,
    )


def stateful_dependency_paths(
    view: TreeSnapshotViewProtocol,
    seed_paths: Iterable[str],
    *,
    max_hops: int = MAX_DEP_HOPS,
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    include_cap_marker: bool = True,
    resolver: ImportSpecifierResolver | None = None,
) -> frozenset[str]:
    """Returns bounded dependency paths (plus `DEP_CAP_EXCEEDED` if capped)."""
    graph = resolve_dependency_graph(
        view,
        seed_paths,
        max_hops=max_hops,
        max_package_siblings=max_package_siblings,
        resolver=resolver,
    )
    if include_cap_marker:
        return graph.paths_with_markers
    return frozenset(graph.dependency_paths)


def _hash_entry_identity(
    hasher: _DigestHasher,
    tag: str,
    rel_path: str,
    view: TreeSnapshotViewProtocol,
    text_hash_cache: dict[str, str],
) -> None:
    """Feeds NUL-delimited identity record for `rel_path` into `hasher`."""
    oid = _lookup_blob_oid(view, rel_path)
    if oid is not None:
        ident = f"oid:{oid}"
    elif rel_path in text_hash_cache:
        ident = text_hash_cache[rel_path]
    else:
        text = view.read_text_fn(rel_path)
        if text is None:
            ident = "missing"
        else:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            ident = f"text:{digest}"
        text_hash_cache[rel_path] = ident
    hasher.update(f"{tag}\x00{rel_path}\x00{ident}\x00".encode("utf-8"))


def dependency_tree_digest_info(
    view: TreeSnapshotViewProtocol,
    seed_paths: Iterable[str],
    *,
    max_hops: int = MAX_DEP_HOPS,
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    resolver: ImportSpecifierResolver | None = None,
) -> DependencyDigestResult:
    """Computes a NUL-framed SHA-256 digest & metadata for `seed_paths`.

    Single-seed blobs are excluded by name so callers track the seed's own
    blob OID separately; multi-seed cross-imported seeds are hashed by content
    (`seed_dep`) so mutations inside an actively imported seed invalidate the
    digest. When `blob_oids` omits a path, falls back to hashing `read_text_fn`.
    """
    graph = resolve_dependency_graph(
        view,
        seed_paths,
        max_hops=max_hops,
        max_package_siblings=max_package_siblings,
        resolver=resolver,
    )
    text_hash_cache: dict[str, str] = {}
    hasher = hashlib.sha256()
    hasher.update(
        (f"{_DIGEST_FORMAT_HEADER}\x00max_hops={max_hops}\x00"
         f"max_package_siblings={max_package_siblings}\x00").encode("utf-8"))
    for seed in graph.seed_paths:
        hasher.update(f"seed\x00{seed}\x00".encode("utf-8"))
    for seed_dep in graph.cross_imported_seeds:
        _hash_entry_identity(hasher, "seed_dep", seed_dep, view,
                             text_hash_cache)
    for dep in graph.dependency_paths:
        _hash_entry_identity(hasher, "dep", dep, view, text_hash_cache)
    for bad in graph.unreadable_paths:
        hasher.update(f"unreadable\x00{bad}\x00".encode("utf-8"))
    if graph.dep_cap_exceeded:
        hasher.update(f"marker\x00{DEP_CAP_EXCEEDED}\x00".encode("utf-8"))
        for capped_dir in graph.capped_directories:
            entries = graph.capped_sibling_paths.get(capped_dir, ())
            hasher.update(
                f"capped_dir\x00{capped_dir}\x00{len(entries)}\x00".encode(
                    "utf-8"))
            for sibling in entries:
                _hash_entry_identity(hasher, "capped_sibling", sibling, view,
                                     text_hash_cache)
    return DependencyDigestResult(digest=hasher.hexdigest(),
                                  dep_cap_exceeded=graph.dep_cap_exceeded,
                                  graph=graph)


def dependency_tree_digest(
    view: TreeSnapshotViewProtocol,
    seed_paths: Iterable[str],
    *,
    max_hops: int = MAX_DEP_HOPS,
    max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    resolver: ImportSpecifierResolver | None = None,
) -> str:
    """Computes a deterministic 64-hex SHA-256 digest of the dependency tree."""
    return dependency_tree_digest_info(
        view,
        seed_paths,
        max_hops=max_hops,
        max_package_siblings=max_package_siblings,
        resolver=resolver,
    ).digest


__all__ = [
    "COMPANION_HEADER_EXTENSIONS",
    "CPP_EXTENSIONS",
    "CPP_HEADER_EXTENSIONS",
    "CPP_SOURCE_EXTENSIONS",
    "DEP_CAP_EXCEEDED",
    "DependencyDigestResult",
    "DependencyGraphResult",
    "EnclosingPackageRootIndex",
    "GO_EXTENSIONS",
    "ImportResolution",
    "ImportSpecifierResolver",
    "JVM_EXTENSIONS",
    "MAX_DEP_HOPS",
    "MAX_PACKAGE_SIBLINGS",
    "PACKAGE_ROOT_MARKERS",
    "PYTHON_EXTENSIONS",
    "PYTHON_PACKAGE_SEARCH_ROOTS",
    "PythonImportSpec",
    "SameDirectoryPackageSiblings",
    "SiblingLookupResult",
    "TS_JS_EXTENSIONS",
    "TreeSnapshotView",
    "TreeSnapshotViewProtocol",
    "dependency_tree_digest",
    "dependency_tree_digest_info",
    "extract_cpp_includes",
    "extract_go_imports",
    "extract_jvm_imports",
    "extract_python_imports",
    "extract_ts_js_specifiers",
    "is_test_filename",
    "join_repo_path",
    "normalize_repo_path",
    "parent_dir",
    "parse_go_mod_module",
    "path_suffix",
    "resolve_dependency_graph",
    "stateful_dependency_paths",
    "strip_clike_comments",
]
