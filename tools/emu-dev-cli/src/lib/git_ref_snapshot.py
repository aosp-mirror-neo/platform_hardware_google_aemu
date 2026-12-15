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
"""Layer-2 Git ref snapshot, `.repo` topology, and merge-base facade."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from core.process import ProcessRunner, SubprocessRunner
from lib.git_config_parser import (
    GitBranchConfig,
    GitConfigSnapshot,
    GitRemoteConfig,
    extract_project_name_from_url,
    is_self_remote_spec,
    load_git_config,
    parse_git_config_text,
    rewrite_url_for_push,
)
from lib.git_primitives import (
    GitRefSnapshotError,
    UrlRewriteRule,
    is_commit_oid,
    rewrite_url_instead_of,
    strip_refs_heads,
)
from lib.git_push_refspecs import (
    ExpandedPushRefspec,
    PushExpansionSource,
    expand_push_refspecs,
)
from lib.git_remote_resolver import (
    ParsedGerritTarget,
    ParsedTargetBranchRef,
    ResolvedRemote,
    canonicalize_remote,
    map_branch_to_tracking_ref,
    parse_gerrit_for_ref,
    parse_target_branch_ref,
)
from lib.git_remote_target import (
    RemoteTargetResolution,
    ResolutionTier,
    auto_manifest_context,
    parse_src_rev,
    resolve_src_commit_oid,
    resolve_tier_a_target,
    resolve_tier_b_target,
    run_merge_base,
    select_effective_remote,
    select_target_branch,
)
from lib.git_snapshot_loader import GitRefSnapshot, load_git_ref_snapshot
from lib.git_worktree_layout import (
    DEFAULT_GIT_TIMEOUT_SEC,
    GitWorktreeLayout,
    REFTABLE_INVALID_HEAD_MARKER,
    RefStorageFormat,
    discover_layout_with_config,
    discover_worktree_layout,
    parse_packed_refs_text,
    read_gitdir_file,
    recover_worktree_root,
    resolve_gitdir_backref,
)
from lib.repo_manifest import (
    load_repo_manifest_snapshot,
    load_repo_project_list,
    resolve_enclosing_project_dir,
)
from lib.repo_manifest_xml import (
    RepoDefault,
    RepoManifestError,
    RepoManifestSnapshot,
    RepoProject,
    RepoRemote,
    discover_repo_project_from_commondir,
    find_longest_project_prefix,
    find_repo_workspace_root,
    parse_safe_manifest_xml,
    rel_posix_under_workspace,
    resolve_manifest_project_for_path,
    select_manifest_target_branch,
)


@dataclass(frozen=True)
class AheadBranchInfo:
    """Summary of a local branch with commits ahead of its remote target."""

    branch_name: str
    resolution: RemoteTargetResolution
    ahead_count: int


def resolve_remote_target_merge_base(
    git_snapshot: GitRefSnapshot,
    remote_spec: str | None,
    dst_for_ref: str | None,
    src_rev: str | None = "HEAD",
    *,
    manifest_snapshot: RepoManifestSnapshot | None = None,
    manifest_project: RepoProject | None = None,
    dest_branch: str | None = None,
    runner: ProcessRunner | None = None,
    timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
    extra_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
    extra_push_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
) -> RemoteTargetResolution:
    """Two-tier remote target & `merge-base(<target>, <src>)` resolver.

    Never trusts mutable local `@{upstream}`. Evaluates:
      (a) `refs/remotes/<remote>/<branch>` via `remote.<name>.fetch`
      (b) verified `refs/remotes/m/<manifest_branch>` or pinned 40/64-hex
          `project.revision` OID when remote & branch match the manifest.
    """
    proc = runner or SubprocessRunner()
    layout = git_snapshot.layout
    has_remote = bool(remote_spec and remote_spec.strip())
    has_dst = bool(dst_for_ref and dst_for_ref.strip())
    has_dest = bool(dest_branch and dest_branch.strip())

    m_snap, m_proj = manifest_snapshot, manifest_project
    if (m_proj is None and
        (not has_remote or
         (not has_dst and not has_dest) or m_snap is not None)):
        m_snap, m_proj = auto_manifest_context(layout, m_snap)

    clean_src, is_forced = parse_src_rev(src_rev)
    active_branch = git_snapshot.head_branch
    if clean_src.startswith("refs/heads/"):
        active_branch = strip_refs_heads(clean_src)
    elif clean_src in git_snapshot.heads_view:
        active_branch = clean_src

    remote = select_effective_remote(
        git_snapshot,
        remote_spec,
        m_snap,
        m_proj,
        active_branch=active_branch,
        extra_instead_of=extra_instead_of,
        extra_push_instead_of=extra_push_instead_of)
    target_branch, push_options = select_target_branch(dst_for_ref, dest_branch,
                                                       m_snap, m_proj)
    src_oid = resolve_src_commit_oid(git_snapshot, clean_src, proc, timeout_sec)

    resolved = resolve_tier_a_target(git_snapshot, remote, target_branch)
    if resolved is None:
        if m_proj is None and m_snap is None:
            m_snap, m_proj = auto_manifest_context(layout, None)
        resolved = resolve_tier_b_target(git_snapshot, remote, target_branch,
                                         m_snap, m_proj, proc, timeout_sec)
    if resolved is None:
        raise GitRefSnapshotError(
            f"Unable to resolve verified remote target OID for remote="
            f"{remote.raw_spec!r}, branch={target_branch!r}.",
            error_code="REMOTE_TARGET_NOT_FOUND",
            remediation="Fetch the tracking branch or sync the .repo manifest.")

    target_oid, target_ref_name, tier = resolved
    mb_low = run_merge_base(layout.gitdir, target_oid, src_oid, proc,
                            timeout_sec)
    return RemoteTargetResolution(remote_name=remote.name,
                                  canonical_remote_url=remote.canonical_url,
                                  target_branch=target_branch,
                                  target_ref_name=target_ref_name,
                                  remote_target_oid=target_oid,
                                  resolution_tier=tier,
                                  src_rev=clean_src,
                                  src_oid=src_oid,
                                  merge_base_oid=mb_low,
                                  commit_range=f"{mb_low}..{src_oid}",
                                  push_options=push_options,
                                  is_forced_src=is_forced)


def lookup_gerrit_project_name(
    repo_path: Path | str,
    *,
    manifest_snapshot: RepoManifestSnapshot | None = None,
    remote_name: str | None = None,
) -> str | None:
    """Resolves a repo's Gerrit project name via manifest, config, or URL."""
    layout, config, _ = discover_layout_with_config(repo_path)
    _, proj = auto_manifest_context(layout, manifest_snapshot)
    if proj is not None and proj.name:
        return proj.name
    candidates: list[GitRemoteConfig] = []
    if remote_name is not None:
        explicit = config.remotes.get(remote_name)
        if explicit is None:
            return None
        candidates.append(explicit)
    else:
        for pref in ("goog", "aosp", "origin"):
            if pref in config.remotes:
                candidates.append(config.remotes[pref])
        for rem in config.remotes.values():
            if rem not in candidates:
                candidates.append(rem)
    for rem in candidates:
        if rem.projectname and rem.projectname.strip():
            return rem.projectname.strip()
        if rem.url:
            rewritten = rewrite_url_instead_of(rem.url, config.url_instead_of)
            extracted = extract_project_name_from_url(rewritten)
            if extracted:
                return extracted
    return None


def list_ahead_branches(
    git_snapshot: GitRefSnapshot,
    *,
    remote_spec: str | None = None,
    dest_branch: str | None = None,
    manifest_snapshot: RepoManifestSnapshot | None = None,
    manifest_project: RepoProject | None = None,
    runner: ProcessRunner | None = None,
    timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
) -> tuple[AheadBranchInfo, ...]:
    """Lists local `refs/heads/*` branches strictly ahead of remote target."""
    proc = runner or SubprocessRunner()
    m_snap, m_proj = manifest_snapshot, manifest_project
    if m_proj is None:
        m_snap, m_proj = auto_manifest_context(git_snapshot.layout, m_snap)
    ahead: list[AheadBranchInfo] = []
    for branch_name, _ in git_snapshot.iter_local_branches():
        res = resolve_remote_target_merge_base(git_snapshot,
                                               remote_spec,
                                               None,
                                               f"refs/heads/{branch_name}",
                                               manifest_snapshot=m_snap,
                                               manifest_project=m_proj,
                                               dest_branch=dest_branch,
                                               runner=proc,
                                               timeout_sec=timeout_sec)
        if res.merge_base_oid == res.src_oid:
            continue
        cnt = proc.run([
            "git", "--git-dir",
            str(git_snapshot.layout.gitdir), "rev-list", "--count",
            res.commit_range
        ],
                       timeout_sec=timeout_sec)
        raw_count = cnt.stdout.strip()
        if cnt.returncode != 0 or not raw_count.isdigit():
            err = cnt.stderr.strip() or f"exit {cnt.returncode}"
            raise GitRefSnapshotError(
                f"git rev-list --count failed for {branch_name!r}: {err}",
                error_code="REV_LIST_FAILED")
        count = int(raw_count)
        if count > 0:
            ahead.append(
                AheadBranchInfo(branch_name=branch_name,
                                resolution=res,
                                ahead_count=count))
    return tuple(ahead)


__all__ = [
    "AheadBranchInfo",
    "DEFAULT_GIT_TIMEOUT_SEC",
    "ExpandedPushRefspec",
    "GitBranchConfig",
    "GitConfigSnapshot",
    "GitRefSnapshot",
    "GitRefSnapshotError",
    "GitRemoteConfig",
    "GitWorktreeLayout",
    "ParsedGerritTarget",
    "ParsedTargetBranchRef",
    "PushExpansionSource",
    "REFTABLE_INVALID_HEAD_MARKER",
    "RefStorageFormat",
    "RemoteTargetResolution",
    "RepoDefault",
    "RepoManifestError",
    "RepoManifestSnapshot",
    "RepoProject",
    "RepoRemote",
    "ResolutionTier",
    "ResolvedRemote",
    "UrlRewriteRule",
    "canonicalize_remote",
    "discover_repo_project_from_commondir",
    "discover_worktree_layout",
    "expand_push_refspecs",
    "extract_project_name_from_url",
    "find_longest_project_prefix",
    "find_repo_workspace_root",
    "is_commit_oid",
    "is_self_remote_spec",
    "list_ahead_branches",
    "load_git_config",
    "load_git_ref_snapshot",
    "load_repo_manifest_snapshot",
    "load_repo_project_list",
    "lookup_gerrit_project_name",
    "map_branch_to_tracking_ref",
    "parse_gerrit_for_ref",
    "parse_git_config_text",
    "parse_packed_refs_text",
    "parse_safe_manifest_xml",
    "parse_target_branch_ref",
    "read_gitdir_file",
    "recover_worktree_root",
    "rel_posix_under_workspace",
    "resolve_enclosing_project_dir",
    "resolve_gitdir_backref",
    "resolve_manifest_project_for_path",
    "resolve_remote_target_merge_base",
    "rewrite_url_for_push",
    "rewrite_url_instead_of",
    "select_manifest_target_branch",
    "strip_refs_heads",
]
