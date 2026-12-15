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
"""`repo upload` `.git/config` `[review]` auditing and target selection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from commands.harness.constants import (
    ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_REPO_BRANCH_NOT_FOUND,
    ERR_UPLOAD_SELF_REMOTE,
)
from commands.harness.upload_range_common import (
    RepoProjectTarget,
    UploadRangeResolutionError,
    map_snapshot_error,
    validate_push_options,
    validate_remote_mirror_config,
)
from core.actor_policy import ActorPolicy
from core.git_argv import ParsedRepoInvocation, validate_git_branch_name
from lib.git_ref_snapshot import (
    GitConfigSnapshot,
    GitRefSnapshot,
    GitRefSnapshotError,
    RepoManifestSnapshot,
    RepoProject,
    canonicalize_remote,
    is_self_remote_spec,
    strip_refs_heads,
)

_SAFE_FALSY_VALUES: frozenset[str] = frozenset({"", "0", "false", "no", "off"})
_REVIEW_LIST_KEYS: dict[str, tuple[str, bool]] = {
    "autocopy": ("cc", False),
    "autoreviewer": ("r", False),
    "uploadhashtags": ("hashtag", True),
    "uploadlabels": ("label", True),
}


@dataclass(frozen=True, slots=True)
class RepoReviewConfigAudit:
    """Audited active `[review]` config push options and `uploadtopic` state."""

    push_options: tuple[str, ...] = ()
    upload_topic: bool = False


def _is_falsy_bool_value(raw: str) -> bool:
    norm = raw.strip().lower()
    if raw and not norm:
        return False
    return norm in _SAFE_FALSY_VALUES


def _collect_review_list_options(
    raw: str,
    *,
    cfg_label: str,
    opt_key: str,
    skip_empty_items: bool,
) -> list[str]:
    if raw == "":
        return []
    if not raw.strip(" "):
        return [f"{opt_key}={raw}"]
    out: list[str] = []
    for piece in raw.split(","):
        item = piece.strip(" ")
        if "%" in item:
            raise UploadRangeResolutionError(
                f"Disallowed '%' delimiter in '.git/config' {cfg_label!r} "
                f"({raw!r}); remove Gerrit refspec option suffixes.",
                error_code=ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
                remediation=f"Remove '%' characters from {cfg_label!r}.",
            )
        if not item:
            if skip_empty_items:
                continue
            out.append(f"{opt_key}=")
            continue
        out.append(f"{opt_key}={item}")
    return out


def validate_repo_review_config(
    config: GitConfigSnapshot,
    actor_policy: ActorPolicy | None,
    *,
    no_emails: bool = False,
) -> RepoReviewConfigAudit:
    """Audits `.git/config` `[review "<url>"]` upload controls (fail-closed)."""
    opts: list[str] = []
    upload_topic = False
    for (sec, sub, key), vals in sorted(config.entries.items()):
        if sec != "review":
            continue
        cfg_label = f"review.{sub}.{key}" if sub else f"review.{key}"
        if key == "uploadtopic":
            for raw in vals:
                if not _is_falsy_bool_value(raw):
                    upload_topic = True
            continue
        if key == "uploadnotify":
            if no_emails:
                continue
            for raw in vals:
                if raw == "":
                    continue
                if "," in raw or "%" in raw:
                    raise UploadRangeResolutionError(
                        f"Disallowed ',' or '%' delimiter in '.git/config' "
                        f"{cfg_label!r} ({raw!r}).",
                        error_code=ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
                        remediation=(
                            f"Set {cfg_label!r} to 'NONE' or 'OWNER' without "
                            "delimiters."),
                    )
                opts.append(f"notify={raw}")
            continue
        spec = _REVIEW_LIST_KEYS.get(key)
        if spec is None:
            continue
        opt_key, skip_empty = spec
        for raw in vals:
            opts.extend(
                _collect_review_list_options(
                    raw,
                    cfg_label=cfg_label,
                    opt_key=opt_key,
                    skip_empty_items=skip_empty,
                ))
    if opts:
        validate_push_options(
            opts,
            actor_policy,
            context="Blocked disallowed '.git/config' [review] upload option",
        )
    return RepoReviewConfigAudit(push_options=tuple(opts),
                                 upload_topic=upload_topic)


def validate_branch_auto_options(
    branch_name: str,
    parsed: ParsedRepoInvocation,
    review_audit: RepoReviewConfigAudit,
    actor_policy: ActorPolicy | None,
) -> tuple[str, ...]:
    """Validates and synthesizes `topic=` / `hashtag=` from `branch_name`."""
    topic_active = (parsed.auto_topic or
                    review_audit.upload_topic) and parsed.topic is None
    hashtag_active = parsed.hashtag_branch
    if not topic_active and not hashtag_active:
        return ()
    if "," in branch_name or "%" in branch_name:
        raise UploadRangeResolutionError(
            f"Branch name {branch_name!r} contains disallowed Gerrit option "
            "delimiter ',' or '%' under '--topic-branch', '--hashtag-branch', "
            "or 'review.<url>.uploadtopic'.",
            error_code=ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
            remediation=(
                "Rename the local branch without ',' or '%', or disable "
                "branch-derived topic/hashtag upload flags."),
        )
    synth: list[str] = []
    if topic_active:
        synth.append(f"topic={branch_name}")
    if hashtag_active:
        synth.append(f"hashtag={branch_name}")
    validate_push_options(
        synth,
        actor_policy,
        context=f"Blocked disallowed branch-derived upload option for "
        f"{branch_name!r}",
    )
    return tuple(synth)


def normalize_branch_override(raw_branch: str) -> str:
    """Validates and strips optional `refs/heads/` from `--br`/`--branch`."""
    cleaned = raw_branch.strip()
    if cleaned.startswith("refs/heads/"):
        cleaned = cleaned[len("refs/heads/"):]
    if not cleaned or cleaned.startswith("-"):
        raise UploadRangeResolutionError(
            f"Invalid '--branch' value {raw_branch!r} in 'repo upload': "
            "expected a non-empty local branch name not starting with '-'.",
            error_code=ERR_UPLOAD_REPO_BRANCH_NOT_FOUND,
            remediation=(
                "Pass an existing local branch name to '--br'/'--branch'."),
        )
    err = validate_git_branch_name(cleaned, full_ref=raw_branch)
    if err:
        raise UploadRangeResolutionError(
            err,
            error_code=ERR_UPLOAD_REPO_BRANCH_NOT_FOUND,
            remediation=(
                "Pass an existing local branch name to '--br'/'--branch'."),
        )
    return cleaned


def _validate_merge_branch(
    raw_merge: str | None,
    branch_name: str,
    repo_dir: Path,
) -> str:
    merge_ref = (raw_merge or "").strip()
    if not merge_ref or (merge_ref.startswith("refs/") and
                         not merge_ref.startswith("refs/heads/")):
        raise UploadRangeResolutionError(
            f"Branch {branch_name!r} in '{repo_dir}' lacks a valid "
            f"'refs/heads/*' merge ref (got {merge_ref!r}).",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation=(
                "Set 'branch.<name>.merge' to 'refs/heads/<branch>' or pass "
                "'-D <dest-branch>'."),
        )
    return strip_refs_heads(merge_ref)


def _resolve_manifest_remote(
    manifest_project: RepoProject,
    manifest_snapshot: RepoManifestSnapshot | None,
    repo_dir: Path,
) -> str:
    """Returns the authoritative manifest remote name (preferring `alias`)."""
    raw_cand = (manifest_project.remote or
                (manifest_snapshot.default.remote
                 if manifest_snapshot is not None else None))
    cand = (raw_cand or "").strip()
    if not cand:
        raise UploadRangeResolutionError(
            f"Manifest project '{repo_dir}' declares no remote and "
            "no '<default remote=...>' entry.",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation=(
                "Configure a remote in `.repo/manifest.xml` for this project."),
        )
    if manifest_snapshot is not None:
        rem_obj = manifest_snapshot.resolve_remote(cand)
        if rem_obj and rem_obj.alias and rem_obj.alias.strip():
            return rem_obj.alias.strip()
    return cand


def _has_manifest_dest_branch(
    manifest_project: RepoProject,
    manifest_snapshot: RepoManifestSnapshot | None,
) -> bool:
    proj_dest = (manifest_project.dest_branch or "").strip()
    def_dest = ((manifest_snapshot.default.dest_branch or "").strip()
                if manifest_snapshot is not None else "")
    return bool(proj_dest or def_dest)


def resolve_branch_remote_and_dest(
    target: RepoProjectTarget,
    snap: GitRefSnapshot,
    branch_name: str,
    parsed_dest_branch: str | None,
) -> tuple[str, str | None]:
    """Resolves & validates `(remote_spec, dest_branch)` for one repo branch."""
    bcfg = snap.config.branches.get(branch_name)
    lo = snap.layout
    bcfg_remote = (bcfg.remote or "").strip() if bcfg is not None else ""
    if bcfg is not None and bcfg.remote is not None and not bcfg_remote:
        raise UploadRangeResolutionError(
            f"Empty or whitespace-only 'branch.{branch_name}.remote' "
            f"({bcfg.remote!r}) in '{target.repo_dir}'.",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation=(
                "Set 'branch.<name>.remote' to a valid external remote name."),
        )
    if bcfg_remote:
        if is_self_remote_spec(
                bcfg_remote,
                worktree_root=lo.worktree_root,
                gitdir=lo.gitdir,
                commondir=lo.commondir,
        ):
            raise UploadRangeResolutionError(
                f"Rejected local self-remote {bcfg_remote!r} on branch "
                f"{branch_name!r} in '{target.repo_dir}'.",
                error_code=ERR_UPLOAD_SELF_REMOTE,
                remediation="Track an external remote instead of '.'.",
            )
        validate_remote_mirror_config(snap.config, bcfg_remote)
        try:
            canon = canonicalize_remote(
                bcfg_remote,
                snap.config,
                head_branch=branch_name,
                is_push=True,
                worktree_root=lo.worktree_root,
                gitdir=lo.gitdir,
                commondir=lo.commondir,
            )
        except GitRefSnapshotError as exc:
            raise map_snapshot_error(
                exc,
                f"Invalid tracking remote {bcfg_remote!r} on branch "
                f"{branch_name!r} in '{target.repo_dir}'",
            ) from exc
        validate_remote_mirror_config(snap.config, canon.name)

    dest_branch = parsed_dest_branch
    if target.manifest_project is not None:
        manifest_remote = _resolve_manifest_remote(
            target.manifest_project,
            target.manifest_snapshot,
            target.repo_dir,
        )
        if bcfg_remote and bcfg_remote != manifest_remote:
            raise UploadRangeResolutionError(
                f"Branch {branch_name!r} in '{target.repo_dir}' tracks remote "
                f"{bcfg_remote!r}, which diverges from manifest remote "
                f"{manifest_remote!r}.",
                error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
                remediation=(
                    f"Set 'branch.{branch_name}.remote' to "
                    f"{manifest_remote!r} or start the branch via 'repo start'."
                ),
            )
        if (dest_branch is None and
                not _has_manifest_dest_branch(target.manifest_project,
                                              target.manifest_snapshot) and
                bcfg is not None and bcfg.merge is not None):
            dest_branch = _validate_merge_branch(bcfg.merge, branch_name,
                                                 target.repo_dir)
        return manifest_remote, dest_branch

    if not bcfg_remote:
        raise UploadRangeResolutionError(
            f"Cannot resolve target remote/branch for {branch_name!r} in "
            f"'{target.repo_dir}': no '.repo/manifest.xml' or external "
            "tracking remote.",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation=(
                "Configure 'branch.<name>.remote' or run inside a '.repo' "
                "manifest workspace."),
        )
    if dest_branch is None:
        assert bcfg is not None
        dest_branch = _validate_merge_branch(bcfg.merge, branch_name,
                                             target.repo_dir)
    return bcfg_remote, dest_branch


__all__ = [
    "RepoReviewConfigAudit",
    "normalize_branch_override",
    "resolve_branch_remote_and_dest",
    "validate_branch_auto_options",
    "validate_repo_review_config",
]
