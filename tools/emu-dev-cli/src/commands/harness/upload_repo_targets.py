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
"""Fail-closed `.repo` project target discovery for `repo upload`."""

from __future__ import annotations

import errno
from pathlib import Path

from commands.harness.constants import (
    ERR_UPLOAD_INVALID_SUBMANIFEST,
    ERR_UPLOAD_REPO_MANIFEST_EMPTY,
    ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
)
from commands.harness.upload_range_common import (
    RepoProjectTarget,
    UploadRangeResolutionError,
    resolve_path_from_base,
)
from core.git_argv import ParsedRepoInvocation
from lib.git_ref_snapshot import (
    GitRefSnapshotError,
    RepoManifestError,
    RepoManifestSnapshot,
    find_longest_project_prefix,
    find_repo_workspace_root,
    load_repo_manifest_snapshot,
    rel_posix_under_workspace,
)


def active_manifest_paths(snap: RepoManifestSnapshot) -> tuple[str, ...]:
    """Returns authoritative sorted project rel-paths for `snap`.

    Once an XML manifest has been loaded (`snap.manifest_files` non-empty),
    `snap.projects` is authoritative so stale `.repo/project.list` entries do
    not resurrect projects dropped by `<remove-project>`.
    """
    if snap.manifest_files or snap.projects:
        return tuple(sorted(snap.projects.keys()))
    return tuple(sorted(snap.project_list_paths))


def _load_manifest_strict(
    ws_root: Path,
    *,
    error_code: str = ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
) -> RepoManifestSnapshot:
    try:
        return load_repo_manifest_snapshot(ws_root)
    except (RepoManifestError, GitRefSnapshotError) as exc:
        raise UploadRangeResolutionError(
            f"Failed to load '.repo' manifest under '{ws_root}': {exc}",
            error_code=error_code,
            remediation=(exc.remediation or
                         "Check `.repo/manifest.xml` and local manifests."),
            cause=exc,
        ) from exc


def _safe_resolve_path(path: Path, *, error_code: str) -> Path:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise UploadRangeResolutionError(
            f"Unable to resolve path '{path}': {exc}",
            error_code=error_code,
            remediation="Verify the path is valid and accessible.",
            cause=exc,
        ) from exc


def _safe_is_dir(
    path: Path,
    *,
    error_code: str,
    allow_name_too_long: bool = False,
) -> bool:
    try:
        return path.is_dir()
    except (OSError, RuntimeError, ValueError) as exc:
        if (allow_name_too_long and isinstance(exc, OSError) and
                exc.errno == errno.ENAMETOOLONG):
            return False
        raise UploadRangeResolutionError(
            f"Unable to inspect directory '{path}': {exc}",
            error_code=error_code,
            remediation="Pass a valid, accessible project directory path.",
            cause=exc,
        ) from exc


def _safe_find_repo_workspace_root(path: Path) -> Path | None:
    try:
        return find_repo_workspace_root(path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise UploadRangeResolutionError(
            f"Unable to inspect '.repo' workspace around '{path}': {exc}",
            error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
            remediation="Verify the path is valid and accessible.",
            cause=exc,
        ) from exc


def _resolve_contained_project_dir(
    snap: RepoManifestSnapshot,
    rel_path: str,
    raw_operand: str | None = None,
) -> Path:
    ws_res = _safe_resolve_path(snap.workspace_root,
                                error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)
    proj_dir = _safe_resolve_path(ws_res / rel_path,
                                  error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)
    if not proj_dir.is_relative_to(ws_res):
        op_clause = (f" (operand {raw_operand!r})"
                     if raw_operand is not None else "")
        raise UploadRangeResolutionError(
            f"Manifest project '{rel_path}'{op_clause} resolves to "
            f"'{proj_dir}', which escapes '.repo' workspace '{ws_res}'.",
            error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
            remediation=(
                "Replace escaping symlinks so manifest projects remain inside "
                "the '.repo' workspace."),
        )
    return proj_dir


def _resolve_submanifest_workspace(
    ws_root: Path | None,
    submanifest_path: str,
) -> RepoManifestSnapshot:
    raw = submanifest_path.strip()
    if not raw or "\x00" in raw:
        raise UploadRangeResolutionError(
            f"Invalid '--submanifest-path={submanifest_path!r}': expected a "
            "non-empty relative path without NUL bytes.",
            error_code=ERR_UPLOAD_INVALID_SUBMANIFEST,
            remediation=(
                "Pass a non-empty relative path without NUL bytes to "
                "'--submanifest-path'."),
        )
    if ws_root is None:
        raise UploadRangeResolutionError(
            f"Cannot resolve '--submanifest-path={submanifest_path}' without "
            "an enclosing '.repo' workspace.",
            error_code=ERR_UPLOAD_INVALID_SUBMANIFEST,
            remediation="Run inside a valid '.repo' checkout.",
        )
    ws_res = _safe_resolve_path(ws_root,
                                error_code=ERR_UPLOAD_INVALID_SUBMANIFEST)
    cand = resolve_path_from_base(raw, ws_res)
    if not cand.is_relative_to(ws_res):
        raise UploadRangeResolutionError(
            f"'--submanifest-path={submanifest_path}' escapes '.repo' "
            f"workspace '{ws_res}'.",
            error_code=ERR_UPLOAD_INVALID_SUBMANIFEST,
            remediation=(
                "Pass a submanifest path contained inside the repo workspace."),
        )
    sub_repo = cand / ".repo"
    sub_repo_res = _safe_resolve_path(sub_repo,
                                      error_code=ERR_UPLOAD_INVALID_SUBMANIFEST)
    if (not _safe_is_dir(sub_repo, error_code=ERR_UPLOAD_INVALID_SUBMANIFEST) or
            not sub_repo_res.is_relative_to(ws_res)):
        raise UploadRangeResolutionError(
            f"Submanifest '.repo' metadata at '{sub_repo}' is missing or "
            f"escapes '{ws_res}'.",
            error_code=ERR_UPLOAD_INVALID_SUBMANIFEST,
            remediation=(
                "Verify '--submanifest-path' points to a synced tree inside "
                "the workspace."),
        )
    return _load_manifest_strict(cand,
                                 error_code=ERR_UPLOAD_INVALID_SUBMANIFEST)


def _match_projects_by_name(
    snap: RepoManifestSnapshot,
    raw_name: str,
) -> list[str]:
    cleaned = raw_name.strip().replace("\\", "/").strip("/")
    if not cleaned:
        return []
    stripped = cleaned[:-4] if cleaned.endswith(".git") else cleaned
    if not stripped:
        return []
    return [
        rel for rel, pr in sorted(snap.projects.items())
        if (pr.name[:-4] if pr.name.endswith(".git") else pr.name) == stripped
    ]


def _checked_out_target(
    snap: RepoManifestSnapshot,
    rel_path: str,
    raw_operand: str,
) -> RepoProjectTarget:
    proj_dir = _resolve_contained_project_dir(snap, rel_path, raw_operand)
    if not _safe_is_dir(proj_dir, error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND):
        raise UploadRangeResolutionError(
            f"Manifest project '{rel_path}' (operand {raw_operand!r}) is not "
            f"checked out at '{proj_dir}'.",
            error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
            remediation="Run 'repo sync' or verify the project directory path.",
        )
    return RepoProjectTarget(proj_dir, snap, snap.projects.get(rel_path),
                             rel_path)


def _resolve_operand_in_manifest(
    snap: RepoManifestSnapshot,
    raw_proj: str,
    base_dir: Path,
) -> list[RepoProjectTarget]:
    active = active_manifest_paths(snap)
    if not active:
        raise UploadRangeResolutionError(
            f"No projects declared in '.repo' workspace "
            f"'{snap.workspace_root}'; cannot resolve operand {raw_proj!r}.",
            error_code=ERR_UPLOAD_REPO_MANIFEST_EMPTY,
            remediation="Verify `.repo/manifest.xml` or `.repo/project.list`.",
        )
    if "\x00" in raw_proj or not raw_proj.strip():
        raise UploadRangeResolutionError(
            f"Invalid empty or NUL-containing 'repo upload' project operand "
            f"{raw_proj!r}.",
            error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
            remediation="Pass a valid manifest project path or name.",
        )
    # Gather the union across cwd-relative dir, workspace-relative rel-path, and
    # manifest project name matches so ambiguous colliding operands cover all.
    matched_rels: list[str] = []
    cand = resolve_path_from_base(raw_proj.strip(), base_dir)
    if _safe_is_dir(cand,
                    error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
                    allow_name_too_long=True):
        rel = rel_posix_under_workspace(snap.workspace_root, cand)
        best = find_longest_project_prefix(rel, active) if rel else None
        if best is not None and best not in matched_rels:
            matched_rels.append(best)
    norm_key = raw_proj.strip().replace("\\", "/").strip("/")
    if norm_key in active and norm_key not in matched_rels:
        matched_rels.append(norm_key)
    for by_name in _match_projects_by_name(snap, raw_proj):
        if by_name not in matched_rels:
            matched_rels.append(by_name)
    if matched_rels:
        return [_checked_out_target(snap, r, raw_proj) for r in matched_rels]
    raise UploadRangeResolutionError(
        f"Unrecognized 'repo upload' project operand {raw_proj!r}: does not "
        f"match any project in '{snap.workspace_root}'.",
        error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
        remediation=(
            "Pass a valid '.repo' manifest project path or name (`repo list`)."
        ),
    )


def _resolve_standalone_operand(
    raw_proj: str,
    base_dir: Path,
    require_repo_manifest: bool,
    ws_cache: dict[Path, RepoManifestSnapshot],
) -> list[RepoProjectTarget]:
    if "\x00" in raw_proj or not raw_proj.strip():
        raise UploadRangeResolutionError(
            f"Invalid empty or NUL-containing 'repo upload' project operand "
            f"{raw_proj!r}.",
            error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
            remediation=(
                "Pass an existing project directory path or run inside a "
                "'.repo' checkout."),
        )
    cand = resolve_path_from_base(raw_proj.strip(), base_dir)
    if not _safe_is_dir(cand, error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND):
        raise UploadRangeResolutionError(
            f"Explicit 'repo upload' project {raw_proj!r} does not resolve to "
            f"a '.repo' manifest project or directory under '{base_dir}'.",
            error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
            remediation=(
                "Run inside a `.repo` checkout or pass an existing project "
                "path."),
        )
    other_ws = _safe_find_repo_workspace_root(cand)
    if other_ws is not None:
        snap = ws_cache.get(other_ws)
        if snap is None:
            snap = _load_manifest_strict(other_ws)
            ws_cache[other_ws] = snap
        return _resolve_operand_in_manifest(snap, str(cand), base_dir)
    if require_repo_manifest:
        raise UploadRangeResolutionError(
            f"Project operand {raw_proj!r} ('{cand}') is outside any '.repo' "
            "manifest workspace.",
            error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
            remediation="Run inside a `.repo`-managed checkout.",
        )
    return [RepoProjectTarget(cand, None, None, None)]


def _enumerate_manifest_wide(
    snap: RepoManifestSnapshot,) -> list[RepoProjectTarget]:
    active = active_manifest_paths(snap)
    if not active:
        raise UploadRangeResolutionError(
            f"No projects found in '.repo' workspace '{snap.workspace_root}'.",
            error_code=ERR_UPLOAD_REPO_MANIFEST_EMPTY,
            remediation="Verify `.repo/manifest.xml` or `.repo/project.list`.",
        )
    listed = frozenset(snap.project_list_paths)
    targets: list[RepoProjectTarget] = []
    for rel in active:
        proj_dir = _resolve_contained_project_dir(snap, rel)
        proj = snap.projects.get(rel)
        if _safe_is_dir(proj_dir, error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND):
            targets.append(RepoProjectTarget(proj_dir, snap, proj, rel))
            continue
        is_optional = proj is not None and ("notdefault" in proj.groups or
                                            (listed and rel not in listed))
        if not is_optional:
            raise UploadRangeResolutionError(
                f"Checked-out manifest project '{rel}' is missing at "
                f"'{proj_dir}'.",
                error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
                remediation=(
                    "Run 'repo sync' to restore missing project directories."),
            )
    if not targets:
        raise UploadRangeResolutionError(
            f"No checked-out projects found in '.repo' workspace "
            f"'{snap.workspace_root}'.",
            error_code=ERR_UPLOAD_REPO_MANIFEST_EMPTY,
            remediation="Run 'repo sync' or verify `.repo/manifest.xml`.",
        )
    return targets


def resolve_repo_upload_targets(
    parsed: ParsedRepoInvocation,
    base_dir: Path,
    *,
    manifest_snapshot: RepoManifestSnapshot | None = None,
    require_repo_manifest: bool = False,
) -> tuple[RepoProjectTarget, ...]:
    """Resolves deduplicated `repo upload` project directories (fail-closed)."""
    base_dir = _safe_resolve_path(base_dir,
                                  error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)
    base_ws = manifest_snapshot
    if parsed.submanifest_path is not None:
        root = (manifest_snapshot.workspace_root if manifest_snapshot
                is not None else _safe_find_repo_workspace_root(base_dir))
        base_ws = _resolve_submanifest_workspace(root, parsed.submanifest_path)
    elif base_ws is None:
        ws_root = _safe_find_repo_workspace_root(base_dir)
        if ws_root is not None:
            base_ws = _load_manifest_strict(ws_root)

    if not parsed.projects:
        if base_ws is not None:
            return tuple(_enumerate_manifest_wide(base_ws))
        if require_repo_manifest:
            raise UploadRangeResolutionError(
                f"No '.repo' workspace found enclosing '{base_dir}'.",
                error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
                remediation="Run inside a `.repo`-managed checkout.",
            )
        return (RepoProjectTarget(base_dir, None, None, None),)

    collected: list[RepoProjectTarget] = []
    ws_cache: dict[Path, RepoManifestSnapshot] = {}
    for raw_proj in parsed.projects:
        if base_ws is not None:
            collected.extend(
                _resolve_operand_in_manifest(base_ws, raw_proj, base_dir))
        else:
            collected.extend(
                _resolve_standalone_operand(raw_proj, base_dir,
                                            require_repo_manifest, ws_cache))
    seen: set[Path] = set()
    unique: list[RepoProjectTarget] = []
    for item in collected:
        key = _safe_resolve_path(item.repo_dir,
                                 error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return tuple(unique)


__all__ = [
    "active_manifest_paths",
    "resolve_repo_upload_targets",
]
