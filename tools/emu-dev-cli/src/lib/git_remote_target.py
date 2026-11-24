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
"""Internal helpers for two-tier remote target & manifest context lookup."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from core.process import ProcessRunner
from lib.git_config_parser import is_self_remote_spec
from lib.git_primitives import (
    GitRefSnapshotError,
    UrlRewriteRule,
    is_commit_oid,
)
from lib.git_remote_resolver import (
    ResolvedRemote,
    canonicalize_remote,
    map_branch_to_tracking_ref,
    parse_target_branch_ref,
)
from lib.git_snapshot_loader import GitRefSnapshot
from lib.git_worktree_layout import GitWorktreeLayout
from lib.repo_manifest import load_repo_manifest_snapshot
from lib.repo_manifest_xml import (
    RepoManifestSnapshot,
    RepoProject,
    discover_repo_project_from_commondir,
    find_repo_workspace_root,
    resolve_manifest_project_for_path,
    select_manifest_target_branch,
)

ResolutionTier = Literal[
    "remote_tracking",
    "manifest_m_ref",
    "manifest_pinned_revision",
]


@dataclass(frozen=True)
class RemoteTargetResolution:
    """Verified two-tier remote target and `merge-base` commit range."""

    remote_name: str | None
    canonical_remote_url: str
    target_branch: str | None
    target_ref_name: str | None
    remote_target_oid: str
    resolution_tier: ResolutionTier
    src_rev: str
    src_oid: str
    merge_base_oid: str
    commit_range: str
    push_options: tuple[str, ...] = ()
    is_forced_src: bool = False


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


def auto_manifest_context(
    layout: GitWorktreeLayout,
    manifest_snapshot: RepoManifestSnapshot | None,
) -> tuple[RepoManifestSnapshot | None, RepoProject | None]:
    """Resolves `(manifest_snapshot, manifest_project)` from `layout`."""
    if manifest_snapshot is not None:
        if layout.worktree_root is not None:
            proj = resolve_manifest_project_for_path(manifest_snapshot,
                                                     layout.worktree_root)
            if proj is not None:
                return manifest_snapshot, proj
        discovered = probe_commondir_repo_project(layout.commondir)
        if discovered is not None:
            return manifest_snapshot, manifest_snapshot.project_by_path(
                discovered[1])
        if layout.commondir.name == ".git":
            proj = resolve_manifest_project_for_path(manifest_snapshot,
                                                     layout.commondir.parent)
            if proj is not None:
                return manifest_snapshot, proj
        return manifest_snapshot, None
    discovered = probe_commondir_repo_project(layout.commondir)
    if discovered is not None:
        ws_root, rel_path = discovered
        snap = load_repo_manifest_snapshot(ws_root)
        return snap, snap.project_by_path(rel_path)
    for start, target in ((layout.worktree_root, layout.worktree_root),
                          (layout.commondir, layout.commondir.parent)):
        if start is None or target is None:
            continue
        ws_opt = find_repo_workspace_root(start)
        if ws_opt is not None:
            snap = load_repo_manifest_snapshot(ws_opt)
            proj = resolve_manifest_project_for_path(snap, target)
            if proj is not None:
                return snap, proj
    return None, None


def verify_commit_oid(
    gitdir: Path,
    rev: str,
    runner: ProcessRunner,
    timeout_sec: float,
    *,
    error_code: str,
) -> str:
    """Verifies `rev` peels to an existing commit OID in `gitdir`."""
    res = runner.run([
        "git", "--git-dir",
        str(gitdir), "rev-parse", "--verify", "--quiet", "--end-of-options",
        f"{rev}^{{commit}}"
    ],
                     timeout_sec=timeout_sec)
    oid = res.stdout.strip()
    if res.returncode != 0 or not is_commit_oid(oid):
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise GitRefSnapshotError(
            f"Unable to verify commit OID for {rev!r} in {gitdir}: {err}",
            error_code=error_code,
            remediation=(
                "Fetch any missing objects or check that the referenced "
                "commit or branch exists in the local repository."
            ),
        )
    return oid.lower()


def parse_src_rev(src_rev: str | None) -> tuple[str, bool]:
    """Parses `src_rev`, stripping `+` force prefix and rejecting `-`/`^`."""
    raw_src = "HEAD" if src_rev is None else src_rev.strip()
    if not raw_src:
        raise GitRefSnapshotError("Empty source revision cannot be pushed.",
                                  error_code="INVALID_SRC_REV")
    if raw_src.startswith("^"):
        raise GitRefSnapshotError(
            f"Negative refspec source is not permitted: {raw_src!r}.",
            error_code="INVALID_SRC_REV")
    is_forced = raw_src.startswith("+")
    clean_src = raw_src[1:].strip() if is_forced else raw_src
    if not clean_src or clean_src.startswith("-"):
        raise GitRefSnapshotError(f"Invalid source revision: {raw_src!r}.",
                                  error_code="INVALID_SRC_REV")
    return clean_src, is_forced


def resolve_src_commit_oid(
    git_snapshot: GitRefSnapshot,
    clean_src: str,
    runner: ProcessRunner,
    timeout_sec: float,
) -> str:
    """Resolves `clean_src` to a verified commit OID (peeling tags)."""
    layout = git_snapshot.layout
    if is_commit_oid(clean_src):
        return verify_commit_oid(layout.gitdir,
                                 clean_src,
                                 runner,
                                 timeout_sec,
                                 error_code="INVALID_SRC_REV")
    tag_key: str | None = None
    if clean_src.startswith("refs/tags/"):
        tag_key = clean_src
    elif (clean_src not in git_snapshot.refs and
          f"refs/heads/{clean_src}" not in git_snapshot.refs and
          f"refs/remotes/{clean_src}" not in git_snapshot.refs and
          f"refs/tags/{clean_src}" in git_snapshot.refs):
        tag_key = f"refs/tags/{clean_src}"
    if tag_key is not None:
        peeled = git_snapshot.peeled_tags.get(tag_key)
        if peeled is not None:
            return peeled
        return verify_commit_oid(layout.gitdir,
                                 tag_key,
                                 runner,
                                 timeout_sec,
                                 error_code="INVALID_SRC_REV")
    resolved = git_snapshot.resolve_ref(clean_src)
    if resolved is not None:
        return resolved
    return verify_commit_oid(layout.gitdir,
                             clean_src,
                             runner,
                             timeout_sec,
                             error_code="INVALID_SRC_REV")


def select_effective_remote(
    git_snapshot: GitRefSnapshot,
    remote_spec: str | None,
    manifest_snapshot: RepoManifestSnapshot | None,
    manifest_project: RepoProject | None,
    *,
    active_branch: str | None,
    extra_instead_of: Sequence[UrlRewriteRule | tuple[str, str]],
    extra_push_instead_of: Sequence[UrlRewriteRule | tuple[str, str]],
) -> ResolvedRemote:
    """Canonicalizes push remote, mapping manifest `alias` when active."""
    layout = git_snapshot.layout
    cfg = git_snapshot.config
    eff_remote = remote_spec.strip() if remote_spec is not None else ""
    if not eff_remote:
        bcfg = cfg.branches.get(active_branch) if active_branch else None
        if bcfg and bcfg.remote and is_self_remote_spec(
                bcfg.remote,
                worktree_root=layout.worktree_root,
                gitdir=layout.gitdir,
                commondir=layout.commondir):
            eff_remote = bcfg.remote
        elif manifest_project is not None and not (
            (bcfg and
             (bcfg.push_remote or bcfg.remote)) or cfg.remote_push_default):
            cand = (manifest_project.remote or (manifest_snapshot.default.remote
                                                if manifest_snapshot else None))
            if cand and manifest_snapshot is not None:
                rem_obj = manifest_snapshot.resolve_remote(cand)
                if (rem_obj and rem_obj.alias and cand not in cfg.remotes and
                        rem_obj.alias in cfg.remotes):
                    cand = rem_obj.alias
            eff_remote = cand or ""
    return canonicalize_remote(eff_remote or None,
                               cfg,
                               head_branch=active_branch,
                               is_push=True,
                               worktree_root=layout.worktree_root,
                               gitdir=layout.gitdir,
                               commondir=layout.commondir,
                               extra_instead_of=extra_instead_of,
                               extra_push_instead_of=extra_push_instead_of)


def select_target_branch(
    dst_for_ref: str | None,
    dest_branch: str | None,
    manifest_snapshot: RepoManifestSnapshot | None,
    manifest_project: RepoProject | None,
) -> tuple[str | None, tuple[str, ...]]:
    """Extracts `(target_branch, push_options)` from ref, `--dest`, or XML."""
    clean_dst = dst_for_ref.strip() if dst_for_ref else ""
    clean_dest = dest_branch.strip() if dest_branch else ""
    if clean_dst:
        parsed = parse_target_branch_ref(clean_dst)
        return parsed.target_branch, parsed.push_options
    if clean_dest:
        return parse_target_branch_ref(clean_dest).target_branch, ()
    if manifest_project is not None:
        m_default = manifest_snapshot.default if manifest_snapshot else None
        rem_name = (manifest_project.remote or
                    (m_default.remote if m_default else None))
        rem_obj = (manifest_snapshot.resolve_remote(rem_name)
                   if manifest_snapshot else None)
        return select_manifest_target_branch(manifest_project,
                                             default=m_default,
                                             remote=rem_obj), ()
    return None, ()


def _all_hops_are_remote_tracking(hops: Sequence[str]) -> bool:
    return bool(hops) and all(h.startswith("refs/remotes/") for h in hops)


def resolve_tier_a_target(
    git_snapshot: GitRefSnapshot,
    remote: ResolvedRemote,
    target_branch: str | None,
) -> tuple[str, str, ResolutionTier] | None:
    """Resolves Tier (a) tracking ref validating every symref hop."""
    if not remote.name or not target_branch:
        return None
    tracking_ref = map_branch_to_tracking_ref(remote.name, target_branch,
                                              remote.fetch_refspecs)
    if not tracking_ref:
        return None
    hops, oid = git_snapshot.resolve_ref_trace(tracking_ref)
    if oid is None or not _all_hops_are_remote_tracking(hops):
        return None
    return oid.lower(), tracking_ref, "remote_tracking"


def resolve_tier_b_target(
    git_snapshot: GitRefSnapshot,
    remote: ResolvedRemote,
    target_branch: str | None,
    manifest_snapshot: RepoManifestSnapshot | None,
    manifest_project: RepoProject | None,
    runner: ProcessRunner,
    timeout_sec: float,
) -> tuple[str, str | None, ResolutionTier] | None:
    """Resolves Tier (b) verified `refs/remotes/m/` or pinned OID fallback."""
    if manifest_project is None:
        return None
    default_cfg = manifest_snapshot.default if manifest_snapshot else None
    proj_remote_name = (manifest_project.remote or
                        (default_cfg.remote if default_cfg else None))
    if not proj_remote_name:
        return None
    remote_obj = (manifest_snapshot.resolve_remote(proj_remote_name)
                  if manifest_snapshot else None)
    accepted_remotes = {proj_remote_name}
    if remote_obj and remote_obj.alias:
        accepted_remotes.add(remote_obj.alias)
    if not remote.name or remote.name not in accepted_remotes:
        return None
    proj_branch = select_manifest_target_branch(manifest_project,
                                                default=default_cfg,
                                                remote=remote_obj)
    if target_branch is not None:
        if proj_branch is None or target_branch != proj_branch:
            return None
    elif not is_commit_oid(manifest_project.revision):
        return None

    pinned_rev = (manifest_project.revision or "").strip().lower()
    is_pinned = is_commit_oid(pinned_rev)
    m_branch = manifest_snapshot.manifest_branch if manifest_snapshot else None
    if m_branch:
        m_ref = f"refs/remotes/m/{m_branch}"
        hops, m_oid = git_snapshot.resolve_ref_trace(m_ref)
        sym_safe = _all_hops_are_remote_tracking(hops)
        if sym_safe and len(hops) > 1 and target_branch is not None:
            leaf = hops[-1]
            expected_refs = {
                f"refs/remotes/{r}/{target_branch}" for r in accepted_remotes
            }
            mapped = map_branch_to_tracking_ref(remote.name, target_branch,
                                                remote.fetch_refspecs)
            if mapped:
                expected_refs.add(mapped)
            sym_safe = leaf in expected_refs
        if sym_safe and m_oid is not None and is_commit_oid(m_oid):
            m_low = m_oid.lower()
            if not is_pinned or m_low == pinned_rev:
                return m_low, m_ref, "manifest_m_ref"
    if is_pinned:
        oid = verify_commit_oid(git_snapshot.layout.gitdir,
                                pinned_rev,
                                runner,
                                timeout_sec,
                                error_code="PINNED_REVISION_NOT_FOUND")
        return oid, None, "manifest_pinned_revision"
    return None


def run_merge_base(
    gitdir: Path,
    target_oid: str,
    src_oid: str,
    runner: ProcessRunner,
    timeout_sec: float,
) -> str:
    """Executes `git merge-base <target_oid> <src_oid>` via `ProcessRunner`."""
    mb_res = runner.run(
        ["git", "--git-dir",
         str(gitdir), "merge-base", target_oid, src_oid],
        timeout_sec=timeout_sec)
    mb_oid = mb_res.stdout.strip()
    if mb_res.returncode != 0 or not is_commit_oid(mb_oid):
        err = mb_res.stderr.strip() or f"exit {mb_res.returncode}"
        raise GitRefSnapshotError(
            f"git merge-base failed between {target_oid[:12]} and "
            f"{src_oid[:12]}: {err}",
            error_code="MERGE_BASE_NOT_FOUND",
            remediation="Run 'git fetch --unshallow' or update remote refs.")
    return mb_oid.lower()


__all__ = [
    "RemoteTargetResolution",
    "ResolutionTier",
    "auto_manifest_context",
    "parse_src_rev",
    "probe_commondir_repo_project",
    "resolve_src_commit_oid",
    "resolve_tier_a_target",
    "resolve_tier_b_target",
    "run_merge_base",
    "select_effective_remote",
    "select_target_branch",
    "verify_commit_oid",
]
