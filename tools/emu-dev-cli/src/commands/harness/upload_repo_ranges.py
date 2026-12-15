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
"""Fail-closed branch and commit-range enumeration for `repo upload`."""

from __future__ import annotations

from pathlib import Path

from commands.harness.constants import (
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_REPO_BRANCH_NOT_FOUND,
    ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
    ERR_UPLOAD_UNKNOWN_REPO_FLAG,
    ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
)
from commands.harness.upload_range_common import (
    RepoProjectTarget,
    ResolvedUploadRange,
    UploadRangeResolutionError,
    count_ahead_commits,
    map_snapshot_error,
    normalize_base_cwd,
    validate_git_push_config,
    validate_push_options,
    validate_remote_mirror_config,
)
from commands.harness.upload_repo_config import (
    RepoReviewConfigAudit,
    normalize_branch_override,
    resolve_branch_remote_and_dest,
    validate_branch_auto_options,
    validate_repo_review_config,
)
from commands.harness.upload_repo_targets import resolve_repo_upload_targets
from core.actor_policy import ActorPolicy
from core.git_argv import ParsedRepoInvocation
from core.process import ProcessRunner, SubprocessRunner
from lib.git_ref_snapshot import (
    DEFAULT_GIT_TIMEOUT_SEC,
    GitRefSnapshot,
    GitRefSnapshotError,
    RepoManifestError,
    RepoManifestSnapshot,
    load_git_ref_snapshot,
    resolve_remote_target_merge_base,
)


def _resolve_repo_branch_range(
    target: RepoProjectTarget,
    snap: GitRefSnapshot,
    branch_name: str,
    parsed: ParsedRepoInvocation,
    cfg_push_opts: tuple[str, ...],
    review_audit: RepoReviewConfigAudit,
    actor_policy: ActorPolicy | None,
    runner: ProcessRunner,
    timeout_sec: float,
) -> ResolvedUploadRange | None:
    branch_opts = validate_branch_auto_options(
        branch_name,
        parsed,
        review_audit,
        actor_policy,
    )
    remote_spec, dest_branch = resolve_branch_remote_and_dest(
        target,
        snap,
        branch_name,
        parsed.dest_branch,
    )
    validate_remote_mirror_config(snap.config, remote_spec)
    try:
        res = resolve_remote_target_merge_base(
            snap,
            remote_spec,
            None,
            f"refs/heads/{branch_name}",
            manifest_snapshot=target.manifest_snapshot,
            manifest_project=target.manifest_project,
            dest_branch=dest_branch,
            runner=runner,
            timeout_sec=timeout_sec,
        )
    except GitRefSnapshotError as exc:
        raise map_snapshot_error(
            exc,
            f"Failed to resolve 'repo upload' target for branch "
            f"{branch_name!r} in '{target.repo_dir}'",
        ) from exc
    except RepoManifestError as exc:
        raise UploadRangeResolutionError(
            f"Manifest error resolving 'repo upload' target for branch "
            f"{branch_name!r} in '{target.repo_dir}': {exc}",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation=exc.remediation,
            cause=exc,
        ) from exc
    validate_remote_mirror_config(snap.config, res.remote_name)
    if res.merge_base_oid == res.src_oid:
        return None
    count = count_ahead_commits(
        snap.layout.gitdir,
        res.merge_base_oid,
        res.src_oid,
        runner,
        timeout_sec,
        label=f"branch {branch_name!r} in '{target.repo_dir}'",
    )
    if count <= 0:
        return None
    root = (snap.layout.worktree_root or target.repo_dir).resolve(strict=False)
    dst = (f"refs/for/{res.target_branch}" if res.target_branch else
           (res.target_ref_name or res.remote_target_oid))
    return ResolvedUploadRange(
        repo_root=root,
        base_sha=res.merge_base_oid,
        tip_sha=res.src_oid,
        remote_name=res.remote_name or "",
        target_ref=dst,
        source_ref=f"refs/heads/{branch_name}",
        kind="repo_upload",
        target_branch=res.target_branch,
        remote_target_ref=res.target_ref_name,
        resolution_tier=res.resolution_tier,
        push_options=(
            *cfg_push_opts,
            *review_audit.push_options,
            *parsed.all_push_options,
            *branch_opts,
        ),
        is_dry_run=parsed.is_dry_run,
        bypasses_hooks=parsed.bypass_hooks,
        project_path=target.rel_path,
        expansion_source="repo_upload",
        ahead_count=count,
        resolution=res,
    )


def resolve_repo_upload_ranges(
    parsed: ParsedRepoInvocation,
    base_cwd: Path | str = ".",
    *,
    actor_policy: ActorPolicy | None = None,
    runner: ProcessRunner | None = None,
    timeout_sec: float = DEFAULT_GIT_TIMEOUT_SEC,
    manifest_snapshot: RepoManifestSnapshot | None = None,
    require_repo_manifest: bool = False,
) -> tuple[ResolvedUploadRange, ...]:
    """Enumerates verified `(repo_root, base..tip)` ranges for `repo upload`.

    Push options are always checked against `PushOptionPolicy`; passing
    `actor_policy=None` enforces fail-closed restricted mode.
    """
    if parsed.has_unknown_flag_or_alias:
        msg = (parsed.unknown_reasons[0] if parsed.unknown_reasons else
               "Unrecognized 'repo' flag or alias.")
        raise UploadRangeResolutionError(
            msg, error_code=ERR_UPLOAD_UNKNOWN_REPO_FLAG)
    if parsed.subcommand != "upload":
        raise UploadRangeResolutionError(
            f"Expected 'repo upload' invocation, got {parsed.subcommand!r}.",
            error_code=ERR_UPLOAD_UNSUPPORTED_SUBCOMMAND,
        )
    if parsed.is_help_or_query:
        return ()
    validate_push_options(
        parsed.all_push_options,
        actor_policy,
        context="Blocked disallowed 'repo upload' push option",
    )
    proc = runner or SubprocessRunner()
    base_dir = normalize_base_cwd(base_cwd)
    branch_ov = (normalize_branch_override(parsed.branch_override)
                 if parsed.branch_override is not None else None)
    targets = resolve_repo_upload_targets(
        parsed,
        base_dir,
        manifest_snapshot=manifest_snapshot,
        require_repo_manifest=require_repo_manifest,
    )
    ranges: list[ResolvedUploadRange] = []
    matched = 0
    for target in targets:
        try:
            snap = load_git_ref_snapshot(target.repo_dir,
                                         runner=proc,
                                         timeout_sec=timeout_sec)
        except GitRefSnapshotError as exc:
            raise UploadRangeResolutionError(
                f"Target project '{target.repo_dir}' is not a readable Git "
                f"repository: {exc}",
                error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
                remediation=exc.remediation,
                cause=exc,
            ) from exc
        if target.rel_path is not None and (snap.layout.worktree_root
                                            != target.repo_dir.resolve(
                                                strict=False)):
            raise UploadRangeResolutionError(
                f"Manifest project '{target.repo_dir}' has no own '.git' "
                "directory.",
                error_code=ERR_UPLOAD_REPO_PROJECT_NOT_FOUND,
                remediation=(
                    "Run 'repo sync' to restore this project's '.git' data."),
            )
        cfg_push_opts = validate_git_push_config(snap.config, actor_policy)
        review_audit = validate_repo_review_config(
            snap.config,
            actor_policy,
            no_emails=parsed.no_emails,
        )
        # Match AOSP `repo upload` (`_GatherOne`): `--cbr` wins over `--br`.
        if parsed.is_current_branch:
            if snap.is_unborn or snap.is_detached or not snap.head_branch:
                continue
            branches: tuple[str, ...] = (snap.head_branch,)
        elif branch_ov is not None:
            if branch_ov not in snap.heads_view:
                continue
            matched += 1
            branches = (branch_ov,)
        else:
            branches = tuple(name for name, _ in snap.iter_local_branches())
        for br in branches:
            item = _resolve_repo_branch_range(
                target,
                snap,
                br,
                parsed,
                cfg_push_opts,
                review_audit,
                actor_policy,
                proc,
                timeout_sec,
            )
            if item is not None:
                ranges.append(item)
    if (not parsed.is_current_branch and branch_ov is not None and
            matched == 0):
        raise UploadRangeResolutionError(
            f"Local branch {branch_ov!r} passed to '--br'/'--branch' was not "
            "found in any target project.",
            error_code=ERR_UPLOAD_REPO_BRANCH_NOT_FOUND,
        )
    return tuple(ranges)


__all__ = ["resolve_repo_upload_ranges"]
