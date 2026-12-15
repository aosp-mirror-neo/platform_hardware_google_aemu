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
"""Shared upload-range models, path helpers, rev-list counter, and config policy."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from commands.harness.constants import (
    ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
    ERR_UPLOAD_PROHIBITED_PUSH_MODE,
    ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
    ERR_UPLOAD_SELF_REMOTE,
)
from core.actor_policy import ActorPolicy
from core.errors import ExecutionError
from core.git_argv import DEFAULT_PUSH_OPTION_POLICY
from core.process import ProcessRunner
from lib.git_ref_snapshot import (
    GitConfigSnapshot,
    GitRefSnapshotError,
    RemoteTargetResolution,
    RepoManifestSnapshot,
    RepoProject,
    ResolutionTier,
)

UploadRangeKind = Literal["git_push", "repo_upload"]

# Explicit fail-closed allowlists of safe falsy Git config values; any non-zero
# numeric (`2`, `-1`, `01`, `0x1`, `+1`, `1k`) or unrecognized token fails closed.
_SAFE_FALSY_GIT_CONFIG_VALUES: frozenset[str] = frozenset({
    "",
    "0",
    "false",
    "no",
    "off",
})
_SAFE_RECURSE_SUBMODULES_VALUES: frozenset[str] = (_SAFE_FALSY_GIT_CONFIG_VALUES
                                                   | frozenset({"check"}))


class UploadRangeResolutionError(ExecutionError):
    """Raised when an upload target or commit range cannot be resolved safely."""

    default_error_code = ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED


@dataclass(frozen=True, slots=True)
class ResolvedUploadRange:
    """Verified `(repo_root, base_sha..tip_sha)` range for one upload target."""

    repo_root: Path
    base_sha: str
    tip_sha: str
    remote_name: str
    target_ref: str
    source_ref: str
    kind: UploadRangeKind
    target_branch: str | None = None
    remote_target_ref: str | None = None
    resolution_tier: ResolutionTier | None = None
    push_options: tuple[str, ...] = ()
    is_forced: bool = False
    is_dry_run: bool = False
    bypasses_hooks: bool = False
    project_path: str | None = None
    expansion_source: str = "explicit"
    ahead_count: int = 0
    resolution: RemoteTargetResolution | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "push_options", tuple(self.push_options))

    @property
    def commit_range(self) -> str:
        """Returns Git two-dot commit range `<base_sha>..<tip_sha>`."""
        return f"{self.base_sha}..{self.tip_sha}"


@dataclass(frozen=True, slots=True)
class RepoProjectTarget:
    """Resolved on-disk Git project targeted by `repo upload`."""

    repo_dir: Path
    manifest_snapshot: RepoManifestSnapshot | None
    manifest_project: RepoProject | None
    rel_path: str | None


def resolve_path_from_base(raw_path: str | Path, base_dir: Path) -> Path:
    """Resolves `raw_path` relative to `base_dir` unless already absolute.

    Never invokes `.expanduser()` so already-lexed literal operands starting
    with `~` remain anchored under `base_dir`, matching `git(1)` and `repo(1)`.
    """
    try:
        candidate = Path(raw_path)
        target = (candidate if candidate.is_absolute() else
                  (base_dir / candidate))
        return target.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise UploadRangeResolutionError(
            f"Unable to resolve path {str(raw_path)!r} from '{base_dir}': "
            f"{exc}",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            cause=exc,
        ) from exc


def normalize_base_cwd(base_cwd: Path | str) -> Path:
    """Normalizes `base_cwd` to a resolved `Path`."""
    try:
        raw = base_cwd if isinstance(base_cwd, Path) else Path(base_cwd or ".")
        return raw.expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise UploadRangeResolutionError(
            f"Unable to resolve base directory {str(base_cwd)!r}: {exc}",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            cause=exc,
        ) from exc


def map_snapshot_error(
    exc: GitRefSnapshotError,
    context: str,
) -> UploadRangeResolutionError:
    """Converts a `GitRefSnapshotError` into `UploadRangeResolutionError`."""
    code = (ERR_UPLOAD_SELF_REMOTE if exc.error_code == "SELF_REMOTE_REJECTED"
            else ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED)
    return UploadRangeResolutionError(
        f"{context}: {exc}",
        error_code=code,
        remediation=exc.remediation,
        cause=exc,
    )


def count_ahead_commits(
    gitdir: Path,
    base_sha: str,
    tip_sha: str,
    runner: ProcessRunner,
    timeout_sec: float,
    *,
    label: str,
) -> int:
    """Counts commits in `base_sha..tip_sha` via `ProcessRunner`."""
    if base_sha == tip_sha:
        return 0
    proc = runner.run(
        [
            "git",
            "--git-dir",
            str(gitdir),
            "rev-list",
            "--count",
            f"{base_sha}..{tip_sha}",
        ],
        timeout_sec=timeout_sec,
    )
    raw = proc.stdout.strip()
    if proc.returncode != 0 or not raw.isascii() or not raw.isdigit():
        err = (f"unexpected non-numeric count output {raw!r}"
               if proc.returncode == 0 else
               (proc.stderr.strip() or f"exit {proc.returncode}"))
        raise UploadRangeResolutionError(
            f"Unable to count commits in '{base_sha[:12]}..{tip_sha[:12]}' "
            f"for {label}: {err}.",
            error_code=ERR_UPLOAD_REMOTE_TARGET_UNRESOLVED,
            remediation="Verify repository objects are intact and retry.",
        )
    return int(raw)


def validate_push_options(
    options: Sequence[str],
    actor_policy: ActorPolicy | None,
    *,
    context: str,
) -> None:
    """Validates Gerrit push options against `PushOptionPolicy`.

    Treats `actor_policy=None` as fail-closed restricted mode
    (`can_mutate_remote=False`).
    """
    if not options:
        return
    can_mut = bool(actor_policy is not None and actor_policy.can_mutate_remote)
    dec = DEFAULT_PUSH_OPTION_POLICY.evaluate(options,
                                              can_mutate_remote=can_mut)
    if not dec.allowed:
        raise UploadRangeResolutionError(
            f"{context}: {dec.reasons[0]}",
            error_code=ERR_UPLOAD_DISALLOWED_PUSH_OPTION,
            remediation=
            "Remove disallowed Gerrit push options before uploading.",
        )


def _is_safe_config_value(
    raw: str | None,
    allowed: frozenset[str],
) -> bool:
    if raw is None:
        return True
    norm = raw.strip().lower()
    if raw and not norm:
        return False
    return norm in allowed


def validate_git_push_config(
    config: GitConfigSnapshot,
    actor_policy: ActorPolicy | None,
) -> tuple[str, ...]:
    """Validates `.git/config` `[push]` & `[includeIf]` controls.

    Rejects unexpanded `[includeIf]` stanzas, applies Git empty-string reset
    semantics to `push.pushOption`, checks remaining options against
    `PushOptionPolicy` (`None` fails closed as restricted mode), and rejects
    any non-falsy `push.followTags` or non-safe `push.recurseSubmodules`.
    """
    if any(sec == "includeif" and key == "path" and any(vals)
           for (sec, _sub, key), vals in config.entries.items()):
        raise UploadRangeResolutionError(
            "Unexpanded '[includeIf]' stanza inside repository '.git/config' "
            "cannot be safely audited; failing closed.",
            error_code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
            remediation=("Replace conditional '[includeIf]' entries with "
                         "explicit repo config or unconditional '[include]'."),
        )
    active_opts: list[str] = []
    for val in config.get_all("push", "pushoption"):
        if val == "":
            active_opts.clear()
        else:
            active_opts.append(val)
    if active_opts:
        validate_push_options(
            active_opts,
            actor_policy,
            context="Blocked disallowed '.git/config' push.pushOption",
        )
    raw_follow_tags = config.get("push", "followtags")
    if not _is_safe_config_value(raw_follow_tags,
                                 _SAFE_FALSY_GIT_CONFIG_VALUES):
        raise UploadRangeResolutionError(
            f"Prohibited '.git/config' 'push.followTags={raw_follow_tags!r}' "
            "may push tags outside 'refs/for/'.",
            error_code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
            remediation="Unset 'push.followTags' or set it to 'false'.",
        )
    raw_sub_mode = config.get("push", "recursesubmodules")
    if not _is_safe_config_value(raw_sub_mode, _SAFE_RECURSE_SUBMODULES_VALUES):
        raise UploadRangeResolutionError(
            f"Prohibited '.git/config' 'push.recurseSubmodules="
            f"{raw_sub_mode!r}' may push unreviewed submodule commits.",
            error_code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
            remediation="Set 'push.recurseSubmodules' to 'check' or 'no'.",
        )
    return tuple(active_opts)


def validate_remote_mirror_config(
    config: GitConfigSnapshot,
    remote_name: str | None,
) -> None:
    """Rejects unsafe `remote.<name>.mirror` and `remote.<name>.receivepack`."""
    if not remote_name or remote_name not in config.remotes:
        return
    raw_mirror = config.get("remote", "mirror", subsection=remote_name)
    if not _is_safe_config_value(raw_mirror, _SAFE_FALSY_GIT_CONFIG_VALUES):
        raise UploadRangeResolutionError(
            f"Prohibited '.git/config' 'remote.{remote_name}.mirror="
            f"{raw_mirror!r}' mirrors or deletes refs outside 'refs/for/'.",
            error_code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
            remediation=f"Unset 'remote.{remote_name}.mirror' before pushing.",
        )
    for raw_recv in config.get_all("remote",
                                   "receivepack",
                                   subsection=remote_name):
        if raw_recv.strip() != "git-receive-pack":
            raise UploadRangeResolutionError(
                f"Prohibited '.git/config' 'remote.{remote_name}.receivepack="
                f"{raw_recv!r}' invokes an arbitrary remote helper command.",
                error_code=ERR_UPLOAD_PROHIBITED_PUSH_MODE,
                remediation=(f"Unset 'remote.{remote_name}.receivepack' "
                             "before pushing."),
            )


__all__ = [
    "RepoProjectTarget",
    "ResolvedUploadRange",
    "UploadRangeKind",
    "UploadRangeResolutionError",
    "count_ahead_commits",
    "map_snapshot_error",
    "normalize_base_cwd",
    "resolve_path_from_base",
    "validate_git_push_config",
    "validate_push_options",
    "validate_remote_mirror_config",
]
