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
"""Recursive `.repo` manifest expansion and enclosing-dir lookup."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
from types import MappingProxyType
import xml.etree.ElementTree as ET

from lib.git_config_parser import load_git_config
from lib.repo_manifest_xml import (
    MAX_MANIFEST_FILES,
    MAX_MANIFEST_INCLUDE_DEPTH,
    MAX_MANIFEST_XML_BYTES,
    RepoDefault,
    RepoManifestError,
    RepoManifestSnapshot,
    RepoProject,
    RepoRemote,
    clean_branch_attr,
    ensure_contained_path,
    find_longest_project_prefix,
    normalize_rel_posix_path,
    parse_safe_manifest_xml,
    read_bytes_capped,
    rel_posix_under_workspace,
)


def _parse_groups(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(
        g.strip() for g in raw.replace(" ", ",").split(",") if g.strip())


def load_repo_project_list(
    workspace_root: Path | str,
    *,
    max_bytes: int = MAX_MANIFEST_XML_BYTES,
) -> tuple[str, ...]:
    """Reads `.repo/project.list` safely with containment and byte caps."""
    ws = Path(os.fspath(workspace_root)).expanduser().resolve(strict=False)
    repo_dir = ws / ".repo"
    list_file = repo_dir / "project.list"
    if not (list_file.exists() or list_file.is_symlink()):
        return ()
    resolved = ensure_contained_path(list_file, (repo_dir,),
                                     label="project.list")
    if not resolved.is_file():
        return ()
    raw_bytes = read_bytes_capped(resolved,
                                  max_bytes=max_bytes,
                                  label="project.list")
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise RepoManifestError(f"Invalid UTF-8 in {list_file}: {exc}",
                                error_code="MANIFEST_READ_ERROR",
                                cause=exc) from exc
    seen: set[str] = set()
    ordered: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        rel = normalize_rel_posix_path(stripped, label="project.list")
        if rel not in seen:
            seen.add(rel)
            ordered.append(rel)
    return tuple(ordered)


def _read_manifest_branch_from_config(repo_dir: Path) -> str | None:
    """Reads `[branch "default"] merge` using `load_git_config`."""
    cfg_path = repo_dir / "manifests.git" / "config"
    if not cfg_path.is_file():
        return None
    cfg = load_git_config(cfg_path)
    default_branch = cfg.branches.get("default")
    if default_branch is None or not default_branch.merge:
        return None
    return clean_branch_attr(default_branch.merge)


@dataclass
class _ManifestAccumulator:
    """Mutable builder accumulating expanded `.repo` manifest elements."""

    manifests_dir: Path
    max_bytes: int
    max_include_depth: int
    max_files: int
    remotes: dict[str, RepoRemote] = field(default_factory=dict)
    default: RepoDefault = field(default_factory=RepoDefault)
    projects: dict[str, RepoProject] = field(default_factory=dict)
    superproject_name: str | None = None
    superproject_revision: str | None = None
    loaded_files: list[Path] = field(default_factory=list)
    expansions: int = 0

    def expand_file(
        self,
        file_path: Path,
        allowed_roots: Sequence[Path],
        stack: tuple[Path, ...],
        depth: int,
        *,
        include_roots: Sequence[Path],
        is_override: bool = False,
    ) -> None:
        if depth > self.max_include_depth:
            raise RepoManifestError(
                f"Manifest <include> depth exceeded "
                f"{self.max_include_depth}: {file_path}.",
                error_code="MANIFEST_INCLUDE_DEPTH")
        resolved = ensure_contained_path(file_path,
                                         allowed_roots,
                                         label=str(file_path))
        if resolved in stack:
            chain = " -> ".join(str(p) for p in (*stack, resolved))
            raise RepoManifestError(
                f"Cyclic manifest <include> detected: {chain}.",
                error_code="MANIFEST_INCLUDE_CYCLE")
        self.expansions += 1
        if self.expansions > self.max_files:
            raise RepoManifestError(
                f"Expanded manifest file count exceeded limit "
                f"({self.max_files}).",
                error_code="MANIFEST_FILE_LIMIT")
        if not resolved.is_file():
            raise RepoManifestError(
                f"Missing manifest include file: {file_path}.",
                error_code="MANIFEST_INCLUDE_MISSING")
        raw = read_bytes_capped(resolved,
                                max_bytes=self.max_bytes,
                                label=str(file_path))
        root = parse_safe_manifest_xml(raw,
                                       source_label=str(file_path),
                                       max_bytes=self.max_bytes)
        self.loaded_files.append(resolved)
        next_stack = (*stack, resolved)
        self.apply_element(root,
                           source_path=resolved,
                           stack=next_stack,
                           depth=depth,
                           include_roots=include_roots,
                           is_override=is_override)

    def _resolve_include_target(
        self,
        inc_name: str,
        caller_path: Path,
        include_roots: Sequence[Path],
    ) -> Path:
        rel = normalize_rel_posix_path(inc_name,
                                       label="<include>",
                                       allow_parent_segments=True)
        caller_dir = caller_path.parent.resolve(strict=False)
        in_inc_root = any(
            caller_dir.is_relative_to(r.resolve(strict=False))
            for r in include_roots)
        candidate = self.manifests_dir / rel
        if in_inc_root:
            rel_cand = caller_dir / rel
            if rel_cand.exists() or rel_cand.is_symlink():
                return rel_cand
            if not candidate.exists() and not candidate.is_symlink():
                return rel_cand
        return candidate

    def apply_element(
        self,
        root: ET.Element,
        *,
        source_path: Path,
        stack: tuple[Path, ...],
        depth: int,
        include_roots: Sequence[Path],
        is_override: bool,
    ) -> None:
        src_label = str(source_path)
        for child in root:
            tag, attrib = child.tag, child.attrib
            if tag == "include":
                inc_name = (attrib.get("name") or "").strip()
                target = self._resolve_include_target(inc_name, source_path,
                                                      include_roots)
                manifests_res = self.manifests_dir.resolve(strict=False)
                child_roots = ((self.manifests_dir,) if target.resolve(
                    strict=False).is_relative_to(manifests_res) else
                               include_roots)
                self.expand_file(target,
                                 include_roots,
                                 stack,
                                 depth + 1,
                                 include_roots=child_roots,
                                 is_override=is_override)
            elif tag == "remote":
                r_name = (attrib.get("name") or "").strip()
                if r_name:
                    self.remotes[r_name] = RepoRemote(
                        name=r_name,
                        fetch=attrib.get("fetch"),
                        review=attrib.get("review"),
                        revision=attrib.get("revision"),
                        alias=attrib.get("alias"))
            elif tag == "default":
                cur = self.default
                self.default = RepoDefault(
                    remote=attrib.get("remote") or cur.remote,
                    revision=attrib.get("revision") or cur.revision,
                    dest_branch=attrib.get("dest-branch") or cur.dest_branch,
                    upstream=attrib.get("upstream") or cur.upstream,
                    sync_j=attrib.get("sync-j") or cur.sync_j)
            elif tag == "superproject":
                self.superproject_name = ((attrib.get("name") or "").strip() or
                                          None)
                self.superproject_revision = ((attrib.get("revision") or
                                               "").strip() or None)
            elif tag == "remove-project":
                self._remove_project(attrib)
            elif tag == "extend-project":
                self._extend_project(attrib, src_label)
            elif tag == "project":
                self._apply_project(attrib, src_label, is_override)

    def _remove_project(self, attrib: dict[str, str]) -> None:
        rm_name = (attrib.get("name") or "").strip()
        rm_raw = (attrib.get("path") or "").strip()
        rm_path = (normalize_rel_posix_path(rm_raw, label="remove-project")
                   if rm_raw else None)
        for key in [
                k for k, p in self.projects.items()
                if p.name == rm_name and (rm_path is None or k == rm_path)
        ]:
            del self.projects[key]

    def _extend_project(self, attrib: dict[str, str], src_label: str) -> None:
        ex_name = (attrib.get("name") or "").strip()
        ex_raw = (attrib.get("path") or "").strip()
        ex_path = (normalize_rel_posix_path(ex_raw, label="extend-project")
                   if ex_raw else None)
        new_groups = _parse_groups(attrib.get("groups"))
        for key, proj in list(self.projects.items()):
            if proj.name != ex_name or (ex_path and key != ex_path):
                continue
            merged = proj.groups + tuple(
                g for g in new_groups if g not in proj.groups)
            self.projects[key] = replace(
                proj,
                remote=attrib.get("remote") or proj.remote,
                revision=attrib.get("revision") or proj.revision,
                upstream=attrib.get("upstream") or proj.upstream,
                dest_branch=attrib.get("dest-branch") or proj.dest_branch,
                groups=merged,
                source_file=src_label)

    def _apply_project(
        self,
        attrib: dict[str, str],
        src_label: str,
        is_override: bool,
    ) -> None:
        p_name = (attrib.get("name") or "").strip()
        if not p_name:
            return
        raw_path = (attrib.get("path") or "").strip() or p_name
        rel_path = normalize_rel_posix_path(raw_path, label="project")
        existing = self.projects.get(rel_path)
        if is_override and existing is not None:
            self.projects[rel_path] = replace(
                existing,
                name=p_name,
                remote=attrib.get("remote") or existing.remote,
                revision=attrib.get("revision") or existing.revision,
                upstream=attrib.get("upstream") or existing.upstream,
                dest_branch=attrib.get("dest-branch") or existing.dest_branch,
                groups=_parse_groups(attrib.get("groups")) or existing.groups,
                clone_depth=attrib.get("clone-depth") or existing.clone_depth,
                source_file=src_label)
            return
        self.projects[rel_path] = RepoProject(
            name=p_name,
            path=rel_path,
            remote=attrib.get("remote"),
            revision=attrib.get("revision"),
            upstream=attrib.get("upstream"),
            dest_branch=attrib.get("dest-branch"),
            groups=_parse_groups(attrib.get("groups")),
            clone_depth=attrib.get("clone-depth"),
            source_file=src_label)


def load_repo_manifest_snapshot(
    workspace_root: Path | str,
    *,
    max_bytes: int = MAX_MANIFEST_XML_BYTES,
    max_include_depth: int = MAX_MANIFEST_INCLUDE_DEPTH,
    max_files: int = MAX_MANIFEST_FILES,
) -> RepoManifestSnapshot:
    """Expands `.repo/manifest.xml`, includes, `local_manifests`, override."""
    ws = Path(os.fspath(workspace_root)).expanduser().resolve(strict=False)
    repo_dir = ws / ".repo"
    manifests_dir = repo_dir / "manifests"
    local_dir = repo_dir / "local_manifests"
    exp_dir = repo_dir / "exp-superproject"
    project_list = load_repo_project_list(ws, max_bytes=max_bytes)
    acc = _ManifestAccumulator(manifests_dir=manifests_dir,
                               max_bytes=max_bytes,
                               max_include_depth=max_include_depth,
                               max_files=max_files)
    warnings: list[str] = []

    manifest_xml = repo_dir / "manifest.xml"
    if manifest_xml.exists() or manifest_xml.is_symlink():
        acc.expand_file(manifest_xml, (repo_dir,), (),
                        0,
                        include_roots=(manifests_dir,))
    else:
        warnings.append(f"Missing primary manifest: {manifest_xml}")

    if local_dir.is_dir():
        for entry in sorted(local_dir.iterdir(), key=lambda p: p.name):
            if entry.name.endswith(".xml"):
                acc.expand_file(entry, (local_dir,), (),
                                0,
                                include_roots=(local_dir, manifests_dir))

    override_xml = exp_dir / "superproject_override.xml"
    if override_xml.exists() or override_xml.is_symlink():
        acc.expand_file(override_xml, (exp_dir,), (),
                        0,
                        include_roots=(exp_dir, manifests_dir),
                        is_override=True)

    manifest_branch = _read_manifest_branch_from_config(repo_dir)
    if manifest_branch is None:
        manifest_branch = clean_branch_attr(acc.superproject_revision)

    return RepoManifestSnapshot(workspace_root=ws,
                                manifest_files=tuple(acc.loaded_files),
                                remotes=MappingProxyType(acc.remotes),
                                default=acc.default,
                                projects=MappingProxyType(acc.projects),
                                project_list_paths=project_list,
                                superproject_name=acc.superproject_name,
                                superproject_revision=acc.superproject_revision,
                                manifest_branch=manifest_branch,
                                warnings=tuple(warnings))


def resolve_enclosing_project_dir(
    workspace_root: Path | str,
    target_path: Path | str,
    *,
    snapshot: RepoManifestSnapshot | None = None,
) -> Path | None:
    """Resolves the enclosing `.repo` project directory for `target_path`."""
    ws = Path(os.fspath(workspace_root)).expanduser().resolve(strict=False)
    rel = rel_posix_under_workspace(ws, target_path)
    if not rel:
        return None
    candidates: set[str] = set()
    if snapshot is not None:
        candidates.update(snapshot.all_project_paths())
    else:
        candidates.update(load_repo_project_list(ws))
        if (ws / ".repo" / "manifest.xml").exists():
            candidates.update(
                load_repo_manifest_snapshot(ws).all_project_paths())
    best = find_longest_project_prefix(rel, candidates)
    return (ws / best) if best is not None else None


__all__ = [
    "load_repo_manifest_snapshot",
    "load_repo_project_list",
    "resolve_enclosing_project_dir",
]
