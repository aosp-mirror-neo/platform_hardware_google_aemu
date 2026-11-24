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
"""Pure zero-I/O 6-language `ImportSpecifierResolver` over tree snapshots."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Final

from lib.dependency_graph_index import (
    EnclosingPackageRootIndex,
    ImportResolution,
    MAX_PACKAGE_SIBLINGS,
    SameDirectoryPackageSiblings,
    TreeSnapshotViewProtocol,
    filter_in_pkg,
    index_dirs_by_leaf,
    merge_capped_entries,
    prefix_root,
)
from lib.dependency_graph_parsers import (
    COMPANION_HEADER_EXTENSIONS,
    CPP_EXTENSIONS,
    CPP_SOURCE_EXTENSIONS,
    GO_EXTENSIONS,
    JVM_EXTENSIONS,
    PYTHON_EXTENSIONS,
    PYTHON_PACKAGE_SEARCH_ROOTS,
    PythonImportSpec,
    TS_JS_EXTENSIONS,
    extract_cpp_includes,
    extract_go_imports,
    extract_jvm_imports,
    extract_python_imports,
    extract_ts_js_specifiers,
    join_repo_path,
    normalize_repo_path,
    parent_dir,
    parse_go_mod_module,
    path_suffix,
)

__PURE_ZERO_IO__: Final[bool] = True

_TS_REMAP_EXTS: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType({
    ".js": (".ts", ".tsx", ".d.ts", ".js"),
    ".jsx": (".tsx", ".ts", ".jsx"),
    ".mjs": (".mts", ".d.mts", ".mjs"),
    ".cjs": (".cts", ".d.cts", ".cjs"),
})
_TS_PROBE_EXTS: Final[tuple[str, ...]] = (".ts", ".tsx", ".d.ts", ".mts",
                                          ".cts", ".js", ".jsx", ".mjs", ".cjs")
_TS_INDEX_NAMES: Final[tuple[str,
                             ...]] = ("index.ts", "index.tsx", "index.d.ts",
                                      "index.mts", "index.js", "index.jsx")


class ImportSpecifierResolver:
    """O(1)-indexed 6-language import/include resolver over a tree snapshot."""

    def __init__(self, view: TreeSnapshotViewProtocol) -> None:
        self._view = view
        self._paths: frozenset[str] = frozenset(
            normalize_repo_path(p) for p in view.paths if p)
        self.package_roots = EnclosingPackageRootIndex.from_paths(self._paths)
        self.package_siblings = SameDirectoryPackageSiblings.from_paths(
            self._paths)
        self._include_suffix: dict[str, tuple[str, ...]] = {}
        self._jvm_by_stem: dict[str, tuple[str, ...]] = {}
        self._jvm_dirs_by_leaf: dict[str, tuple[str, ...]] = {}
        self._go_dirs_by_leaf: dict[str, tuple[str, ...]] = {}
        self._go_mod_dirs: frozenset[str] = frozenset()
        self._go_mod_cache: dict[str, str | None] = {}
        self._build_indexes()

    def _build_indexes(self) -> None:
        inc_tmp: dict[str, list[str]] = {}
        jvm_stem_tmp: dict[str, list[str]] = {}
        go_mods: set[str] = set()
        for path in sorted(self._paths):
            if PurePosixPath(path).name == "go.mod":
                go_mods.add(parent_dir(path))
            parts = path.split("/")
            for idx, seg in enumerate(parts[:-1]):
                if seg == "include":
                    suffix = "/".join(parts[idx + 1:])
                    if suffix:
                        inc_tmp.setdefault(suffix, []).append(path)
            ext = path_suffix(path)
            if ext in JVM_EXTENSIONS:
                stem = PurePosixPath(path).stem
                jvm_stem_tmp.setdefault(stem, []).append(path)
        self._include_suffix = {k: tuple(v) for k, v in inc_tmp.items()}
        self._jvm_by_stem = {k: tuple(v) for k, v in jvm_stem_tmp.items()}
        self._jvm_dirs_by_leaf = index_dirs_by_leaf(
            self.package_siblings.jvm_by_dir.keys())
        self._go_dirs_by_leaf = index_dirs_by_leaf(
            self.package_siblings.go_by_dir.keys())
        self._go_mod_dirs = frozenset(go_mods)

    def _probe_python_module(self, base: str) -> str | None:
        for cand in (f"{base}.py", f"{base}/__init__.py", f"{base}.pyi"):
            if cand in self._paths:
                return cand
        return None

    def _probe_bare_python(self, importer_path: str, dotted: str) -> str | None:
        if not dotted:
            return None
        spec_rel = dotted.replace(".", "/")
        for pkg_root in self.package_roots.ancestor_roots(importer_path):
            for root in PYTHON_PACKAGE_SEARCH_ROOTS:
                sub = spec_rel if root == "." else f"{root}/{spec_rel}"
                hit = self._probe_python_module(prefix_root(pkg_root, sub))
                if hit is not None:
                    return hit
        return None

    def resolve_python_import(self, importer_path: str,
                              spec: PythonImportSpec) -> tuple[str, ...]:
        """Resolves one Python `import`/`from` in `BUILD.bazel` order."""
        hits: list[str] = []
        if spec.level == 0:
            mod_hit = self._probe_bare_python(importer_path, spec.module)
            if mod_hit is not None:
                hits.append(mod_hit)
            for sym in spec.imported_names:
                sub_mod = f"{spec.module}.{sym}" if spec.module else sym
                sym_hit = self._probe_bare_python(importer_path, sub_mod)
                if sym_hit is not None and sym_hit not in hits:
                    hits.append(sym_hit)
            return tuple(hits)

        parts = [p for p in parent_dir(importer_path).split("/") if p]
        up_steps = spec.level - 1
        if up_steps > len(parts):
            return ()
        base_dir = "/".join(parts if up_steps == 0 else parts[:-up_steps])
        mod_rel = spec.module.replace(".", "/") if spec.module else ""
        target_base = prefix_root(base_dir, mod_rel)
        if spec.module:
            mod_hit = self._probe_python_module(target_base)
            if mod_hit is not None:
                hits.append(mod_hit)
        elif target_base:
            init_path = f"{target_base}/__init__.py"
            if (init_path in self._paths and
                    init_path != normalize_repo_path(importer_path)):
                hits.append(init_path)
        for sym in spec.imported_names:
            sym_hit = self._probe_python_module(prefix_root(target_base, sym))
            if sym_hit is not None and sym_hit not in hits:
                hits.append(sym_hit)
        return tuple(hits)

    def resolve_cpp_companions(self, importer_path: str) -> tuple[str, ...]:
        """Returns same-directory companion header(s) for a C/C++ source."""
        norm = normalize_repo_path(importer_path)
        if path_suffix(norm) not in CPP_SOURCE_EXTENSIONS:
            return ()
        stem = PurePosixPath(norm).stem
        base_dir = parent_dir(norm)
        return tuple(cand for ext in COMPANION_HEADER_EXTENSIONS
                     for cand in (prefix_root(base_dir, f"{stem}{ext}"),)
                     if cand != norm and cand in self._paths)

    def resolve_cpp_include(self, importer_path: str,
                            include_spec: str) -> tuple[str, ...]:
        """Resolves a quoted C/C++ `#include "<rel>"` path cleanly."""
        norm_spec = include_spec.replace("\\", "/").strip()
        if not norm_spec or "\x00" in norm_spec:
            return ()
        local = join_repo_path(parent_dir(importer_path), norm_spec)
        if local and local in self._paths:
            return (local,)
        roots = self.package_roots.ancestor_roots(importer_path)
        for pkg_root in roots:
            direct = join_repo_path(pkg_root, norm_spec)
            if direct and direct in self._paths:
                return (direct,)
            inc_sub = join_repo_path(prefix_root(pkg_root, "include"),
                                     norm_spec)
            if inc_sub and inc_sub in self._paths:
                return (inc_sub,)
        collapsed = join_repo_path("", norm_spec)
        if collapsed and collapsed in self._include_suffix:
            all_hits = self._include_suffix[collapsed]
            for pkg_root in roots:
                if pkg_root:
                    scoped = [
                        h for h in all_hits if h.startswith(pkg_root + "/")
                    ]
                    if scoped:
                        return tuple(scoped)
            return all_hits
        return ()

    def resolve_ts_js_specifier(self, importer_path: str,
                                spec: str) -> tuple[str, ...]:
        """Resolves relative `./` and `../` TS/JS import or export paths."""
        cleaned = spec.strip()
        if not (cleaned in (".", "..") or cleaned.startswith(
            ("./", "../", ".\\", "..\\"))):
            return ()
        is_dir_hint = (cleaned in (".", "..") or cleaned.endswith(
            ("/", "\\", "/.", "/..", "\\.", "\\..")))
        joined = join_repo_path(parent_dir(importer_path), cleaned)
        if joined is None:
            return ()
        if not is_dir_hint:
            ext = path_suffix(joined)
            if ext in _TS_REMAP_EXTS:
                stem_base = joined[:-len(ext)]
                for mapped in _TS_REMAP_EXTS[ext]:
                    cand = stem_base + mapped
                    if cand in self._paths:
                        return (cand,)
            if joined in self._paths:
                return (joined,)
            for probe in _TS_PROBE_EXTS:
                cand = joined + probe
                if cand in self._paths:
                    return (cand,)
        for idx_name in _TS_INDEX_NAMES:
            cand = prefix_root(joined, idx_name)
            if cand in self._paths:
                return (cand,)
        return ()

    def resolve_jvm_import(
        self,
        importer_path: str,
        import_spec: str,
        *,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    ) -> ImportResolution:
        """Resolves a Kotlin/Java `import` statement against the tree index."""
        cleaned = import_spec.strip().rstrip(";")
        if not cleaned:
            return ImportResolution(targets=())
        pkg_root = self.package_roots.resolve(importer_path)
        if cleaned.endswith(".*"):
            prefix = cleaned[:-2]
            wild = self._resolve_jvm_wildcard(prefix.replace(".", "/"),
                                              pkg_root, max_package_siblings)
            if wild.targets or wild.capped_directories:
                return wild
            cleaned = prefix
        parts = [seg for seg in cleaned.split(".") if seg]
        for end in range(len(parts), 0, -1):
            cands = self._jvm_by_stem.get(parts[end - 1], ())
            if not cands:
                continue
            rel_base = "/".join(parts[:end])
            matches = [
                c for c in cands
                if c in (f"{rel_base}.kt", f"{rel_base}.java") or c.endswith((
                    f"/{rel_base}.kt", f"/{rel_base}.java"))
            ]
            if matches:
                return ImportResolution(
                    targets=tuple(filter_in_pkg(matches, pkg_root)))
        if len(parts) >= 2:
            return self._resolve_jvm_wildcard(
                "/".join(parts[:-1]),
                pkg_root,
                max_package_siblings,
            )
        return ImportResolution(targets=())

    def _resolve_jvm_wildcard(self, pkg_slash: str, pkg_root: str,
                              max_package_siblings: int) -> ImportResolution:
        if not pkg_slash:
            return ImportResolution(targets=())
        leaf = pkg_slash.rsplit("/", 1)[-1]
        dirs = [
            d for d in self._jvm_dirs_by_leaf.get(leaf, ())
            if d == pkg_slash or d.endswith(f"/{pkg_slash}")
        ]
        targets, capped_dirs, capped_map = self._collect_dir_results(
            filter_in_pkg(dirs, pkg_root),
            is_go=False,
            max_package_siblings=max_package_siblings)
        return ImportResolution(targets=targets,
                                capped_directories=capped_dirs,
                                capped_directory_entries=capped_map)

    def _collect_dir_results(
        self,
        dirs: Sequence[str],
        *,
        is_go: bool,
        max_package_siblings: int,
    ) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, tuple[str, ...]]]:
        targets: list[str] = []
        capped_dirs: list[str] = []
        capped_map: dict[str, tuple[str, ...]] = {}
        lookup = (self.package_siblings.dir_files_for_go
                  if is_go else self.package_siblings.dir_files_for_jvm)
        for d in sorted(dirs):
            res = lookup(d, max_package_siblings=max_package_siblings)
            targets.extend(res.siblings)
            if res.cap_exceeded:
                capped_dirs.append(d)
                capped_map[d] = res.all_siblings
        return (tuple(sorted(set(targets))), tuple(sorted(capped_dirs)),
                capped_map)

    def _go_mod_module(self, mod_dir: str) -> str | None:
        if mod_dir not in self._go_mod_cache:
            text = self._view.read_text_fn(prefix_root(mod_dir, "go.mod"))
            self._go_mod_cache[mod_dir] = (parse_go_mod_module(text)
                                           if text else None)
        return self._go_mod_cache[mod_dir]

    def _match_go_directories(self, importer_path: str,
                              import_path: str) -> tuple[str, ...]:
        cleaned = import_path.strip().strip("/")
        if not cleaned:
            return ()
        go_dirs = self.package_siblings.go_by_dir
        cur = parent_dir(importer_path)
        while True:
            if cur in self._go_mod_dirs:
                mod = self._go_mod_module(cur)
                if mod and (cleaned == mod or cleaned.startswith(mod + "/")):
                    sub = cleaned[len(mod):].lstrip("/")
                    cand = prefix_root(cur, sub)
                    if cand in go_dirs:
                        return (cand,)
            if not cur:
                break
            cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
        for pkg_root in self.package_roots.ancestor_roots(importer_path):
            cand = prefix_root(pkg_root, cleaned)
            if cand in go_dirs:
                return (cand,)
            vendor_cand = prefix_root(pkg_root, f"vendor/{cleaned}")
            if vendor_cand in go_dirs:
                return (vendor_cand,)
        segs = cleaned.split("/")
        # Require >= 2 trailing segments on domain-prefixed fallback paths so
        # third-party imports like `github.com/pkg/errors` do not bind to an
        # unrelated internal `errors/` leaf directory.
        if "." in segs[0] and len(segs) >= 3:
            cands = self._go_dirs_by_leaf.get(segs[-1], ())
            for start in range(1, len(segs) - 1):
                tail = "/".join(segs[start:])
                hits = [d for d in cands if d == tail or d.endswith(f"/{tail}")]
                if hits:
                    pkg_root = self.package_roots.resolve(importer_path)
                    return tuple(sorted(filter_in_pkg(hits, pkg_root)))
        return ()

    def resolve_go_import(
        self,
        importer_path: str,
        import_path: str,
        *,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    ) -> ImportResolution:
        """Resolves a Go `import` path to non-test `.go` files in that pkg."""
        dirs = self._match_go_directories(importer_path, import_path)
        targets, capped_dirs, capped_map = self._collect_dir_results(
            dirs, is_go=True, max_package_siblings=max_package_siblings)
        return ImportResolution(targets=targets,
                                capped_directories=capped_dirs,
                                capped_directory_entries=capped_map)

    def resolve_direct_dependencies(
        self,
        importer_path: str,
        source_text: str | None,
        *,
        include_package_siblings: bool = False,
        max_package_siblings: int = MAX_PACKAGE_SIBLINGS,
    ) -> ImportResolution:
        """Resolves all direct dependencies of `importer_path` at one hop."""
        norm = normalize_repo_path(importer_path)
        ext = path_suffix(norm)
        targets: set[str] = set()
        capped_dirs: set[str] = set()
        capped_map: dict[str, tuple[str, ...]] = {}
        if ext in CPP_SOURCE_EXTENSIONS:
            targets.update(self.resolve_cpp_companions(norm))
        if source_text:
            self._collect_source_imports(norm, ext, source_text, targets,
                                         capped_dirs, capped_map,
                                         max_package_siblings)
        if include_package_siblings and ext in (JVM_EXTENSIONS | GO_EXTENSIONS):
            sib = self.package_siblings.siblings_for(
                norm, max_package_siblings=max_package_siblings)
            targets.update(sib.siblings)
            if sib.cap_exceeded:
                capped_dirs.add(sib.directory)
                merge_capped_entries(capped_map,
                                     {sib.directory: sib.all_siblings})
        targets.discard(norm)
        return ImportResolution(targets=tuple(sorted(targets)),
                                capped_directories=tuple(sorted(capped_dirs)),
                                capped_directory_entries=capped_map)

    def _collect_source_imports(
        self,
        norm: str,
        ext: str,
        source_text: str,
        targets: set[str],
        capped_dirs: set[str],
        capped_map: dict[str, tuple[str, ...]],
        max_package_siblings: int,
    ) -> None:
        if ext in PYTHON_EXTENSIONS:
            for py_spec in extract_python_imports(source_text):
                targets.update(self.resolve_python_import(norm, py_spec))
        elif ext in CPP_EXTENSIONS:
            for inc in extract_cpp_includes(source_text):
                targets.update(self.resolve_cpp_include(norm, inc))
        elif ext in TS_JS_EXTENSIONS:
            for ts_spec in extract_ts_js_specifiers(source_text):
                targets.update(self.resolve_ts_js_specifier(norm, ts_spec))
        elif ext in JVM_EXTENSIONS:
            for imp in extract_jvm_imports(source_text,
                                           is_kotlin=(ext == ".kt")):
                res = self.resolve_jvm_import(
                    norm, imp, max_package_siblings=max_package_siblings)
                targets.update(res.targets)
                capped_dirs.update(res.capped_directories)
                merge_capped_entries(capped_map, res.capped_directory_entries)
        elif ext in GO_EXTENSIONS:
            for imp in extract_go_imports(source_text):
                res = self.resolve_go_import(
                    norm, imp, max_package_siblings=max_package_siblings)
                targets.update(res.targets)
                capped_dirs.update(res.capped_directories)
                merge_capped_entries(capped_map, res.capped_directory_entries)


__all__ = ["ImportSpecifierResolver"]
