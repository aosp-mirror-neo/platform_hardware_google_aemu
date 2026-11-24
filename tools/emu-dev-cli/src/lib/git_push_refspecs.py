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
"""Expansion of omitted, shorthand, and explicit `git push` refspecs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from lib.git_config_parser import GitConfigSnapshot, is_self_remote_spec
from lib.git_primitives import (
    GitRefSnapshotError,
    UrlRewriteRule,
    strip_refs_heads,
)
from lib.git_remote_resolver import (
    ResolvedRemote,
    canonicalize_remote,
    parse_target_branch_ref,
)

PushExpansionSource = Literal[
    "explicit",
    "remote_push_config",
    "push_default_matching",
    "push_default_current",
    "push_default_upstream",
    "push_default_simple",
]

VALID_PUSH_DEFAULTS: Final[frozenset[str]] = frozenset({
    "nothing",
    "matching",
    "current",
    "upstream",
    "tracking",
    "simple",
})


@dataclass(frozen=True)
class ExpandedPushRefspec:
    """Expanded form of omitted, shorthand, or explicit push refspec."""

    raw: str
    src_ref: str
    dst_ref: str
    is_forced: bool = False
    is_negative: bool = False
    is_delete: bool = False
    is_colonless: bool = False
    is_matching: bool = False
    is_gerrit_for: bool = False
    canonical_target_branch: str | None = None
    push_options: tuple[str, ...] = ()
    expansion_source: PushExpansionSource = "explicit"


def _normalize_delete_dst(dst: str) -> tuple[str, str | None]:
    dst_norm = dst.strip()
    if dst_norm.startswith("refs/heads/"):
        branch = strip_refs_heads(dst_norm)
        if not branch:
            raise GitRefSnapshotError(
                f"Incomplete delete refspec destination: {dst!r}.",
                error_code="INVALID_REFSPEC")
        return dst_norm, branch
    if dst_norm.startswith("refs/"):
        if dst_norm == "refs/":
            raise GitRefSnapshotError(
                f"Incomplete delete refspec destination: {dst!r}.",
                error_code="INVALID_REFSPEC")
        return dst_norm, None
    return f"refs/heads/{dst_norm}", dst_norm


def _parse_single_push_refspec(
    raw: str,
    *,
    head_branch: str | None,
    expansion_source: PushExpansionSource,
) -> ExpandedPushRefspec:
    token = raw.strip()
    if not token:
        raise GitRefSnapshotError("Empty push refspec token is not permitted.",
                                  error_code="INVALID_REFSPEC")
    if token.startswith("^"):
        pattern = token[1:].strip()
        if not pattern:
            raise GitRefSnapshotError(
                "Negative push refspec '^' requires a target ref pattern.",
                error_code="INVALID_REFSPEC")
        return ExpandedPushRefspec(raw=token,
                                   src_ref=pattern,
                                   dst_ref="",
                                   is_negative=True,
                                   expansion_source=expansion_source)
    is_forced = token.startswith("+")
    body = token[1:].strip() if is_forced else token
    if not body:
        raise GitRefSnapshotError(f"Incomplete push refspec: {raw!r}.",
                                  error_code="INVALID_REFSPEC")
    if body == ":":
        return ExpandedPushRefspec(raw=token,
                                   src_ref="",
                                   dst_ref="",
                                   is_forced=is_forced,
                                   is_matching=True,
                                   expansion_source=expansion_source)
    if ":" in body:
        src, dst = body.split(":", 1)
        src_clean = src.strip()
        dst_norm = dst.strip()
        if not src_clean:
            norm_dst, del_branch = _normalize_delete_dst(dst_norm)
            return ExpandedPushRefspec(raw=token,
                                       src_ref="",
                                       dst_ref=norm_dst,
                                       is_forced=is_forced,
                                       is_delete=True,
                                       canonical_target_branch=del_branch,
                                       expansion_source=expansion_source)
        if not dst_norm:
            raise GitRefSnapshotError(
                f"Push refspec missing destination after ':': {raw!r}.",
                error_code="INVALID_REFSPEC")
        is_for = dst_norm.startswith("refs/for/")
        canon_branch: str | None = None
        opts: tuple[str, ...] = ()
        if (is_for or not dst_norm.startswith("refs/") or
                dst_norm.startswith("refs/heads/")):
            parsed = parse_target_branch_ref(dst_norm)
            canon_branch = parsed.target_branch
            opts = parsed.push_options
            if not is_for and not dst_norm.startswith("refs/"):
                dst_norm = f"refs/heads/{canon_branch}"
        return ExpandedPushRefspec(raw=token,
                                   src_ref=src_clean,
                                   dst_ref=dst_norm,
                                   is_forced=is_forced,
                                   is_gerrit_for=is_for,
                                   canonical_target_branch=canon_branch,
                                   push_options=opts,
                                   expansion_source=expansion_source)
    # Per `git push <remote> HEAD`, colonless HEAD always targets the same
    # branch name (`refs/heads/<head_branch>`), independent of `push.default`.
    if body == "HEAD":
        if not head_branch:
            raise GitRefSnapshotError(
                "Cannot expand colonless 'HEAD' push refspec while detached.",
                error_code="DETACHED_HEAD_PUSH_NO_REFSPEC")
        ref_full = f"refs/heads/{head_branch}"
        return ExpandedPushRefspec(raw=token,
                                   src_ref=ref_full,
                                   dst_ref=ref_full,
                                   is_forced=is_forced,
                                   is_colonless=True,
                                   canonical_target_branch=head_branch,
                                   expansion_source=expansion_source)
    if body.startswith("refs/"):
        b_name = (strip_refs_heads(body)
                  if body.startswith("refs/heads/") else None)
        return ExpandedPushRefspec(raw=token,
                                   src_ref=body,
                                   dst_ref=body,
                                   is_forced=is_forced,
                                   is_colonless=True,
                                   canonical_target_branch=b_name,
                                   expansion_source=expansion_source)
    return ExpandedPushRefspec(raw=token,
                               src_ref=body,
                               dst_ref=f"refs/heads/{body}",
                               is_forced=is_forced,
                               is_colonless=True,
                               canonical_target_branch=body,
                               expansion_source=expansion_source)


def expand_push_refspecs(
    config: GitConfigSnapshot,
    *,
    head_branch: str | None = None,
    remote_spec: str | None = None,
    raw_refspecs: Sequence[str] = (),
    worktree_root: Path | None = None,
    gitdir: Path | None = None,
    commondir: Path | None = None,
    extra_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
    extra_push_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
) -> tuple[ResolvedRemote, tuple[ExpandedPushRefspec, ...]]:
    """Expands omitted, shorthand, or explicit `git push` refspecs."""
    remote = canonicalize_remote(remote_spec,
                                 config,
                                 head_branch=head_branch,
                                 is_push=True,
                                 worktree_root=worktree_root,
                                 gitdir=gitdir,
                                 commondir=commondir,
                                 extra_instead_of=extra_instead_of,
                                 extra_push_instead_of=extra_push_instead_of)
    if raw_refspecs:
        return remote, tuple(
            _parse_single_push_refspec(
                s, head_branch=head_branch, expansion_source="explicit")
            for s in raw_refspecs)
    # Apply `remote.<name>.push` only when the caller named a remote directly,
    # never when pushing to a literal URL matched via URL canonicalization.
    if remote.is_named_remote and remote.push_refspecs:
        return remote, tuple(
            _parse_single_push_refspec(s,
                                       head_branch=head_branch,
                                       expansion_source="remote_push_config")
            for s in remote.push_refspecs)
    push_default = config.push_default or "simple"
    if push_default not in VALID_PUSH_DEFAULTS:
        raise GitRefSnapshotError(
            f"Unsupported push.default value: {push_default!r}.",
            error_code="INVALID_PUSH_DEFAULT")
    if push_default == "nothing":
        raise GitRefSnapshotError(
            "push.default is 'nothing'; an explicit refspec is required.",
            error_code="PUSH_DEFAULT_NOTHING")
    if push_default == "matching":
        return remote, (ExpandedPushRefspec(
            raw=":",
            src_ref="",
            dst_ref="",
            is_matching=True,
            expansion_source="push_default_matching"),)
    if not head_branch:
        raise GitRefSnapshotError(
            "Cannot expand omitted push refspec while HEAD is detached.",
            error_code="DETACHED_HEAD_PUSH_NO_REFSPEC")
    bcfg = config.branches.get(head_branch)
    src_full = f"refs/heads/{head_branch}"
    if push_default == "current":
        return remote, (ExpandedPushRefspec(
            raw=f"{src_full}:{src_full}",
            src_ref=src_full,
            dst_ref=src_full,
            canonical_target_branch=head_branch,
            expansion_source="push_default_current"),)
    if bcfg and bcfg.remote and is_self_remote_spec(bcfg.remote,
                                                    worktree_root=worktree_root,
                                                    gitdir=gitdir,
                                                    commondir=commondir):
        raise GitRefSnapshotError(
            f"Branch {head_branch!r} tracks local self-remote "
            f"{bcfg.remote!r}.",
            error_code="SELF_REMOTE_REJECTED")
    fetch_remote = (bcfg.remote if (bcfg and bcfg.remote) else
                    ("origin" if "origin" in config.remotes else None))
    is_triangular = (not remote.is_named_remote or bool(
        fetch_remote and remote.name and fetch_remote != remote.name))
    if push_default in ("upstream", "tracking"):
        if is_triangular:
            raise GitRefSnapshotError(
                f"Cannot push {head_branch!r} to remote {remote.raw_spec!r} "
                f"under triangular push.default={push_default!r}.",
                error_code="TRIANGULAR_UPSTREAM_ERROR")
        if not bcfg or not bcfg.merge:
            raise GitRefSnapshotError(
                f"Branch {head_branch!r} has no configured upstream merge ref.",
                error_code="MISSING_UPSTREAM_CONFIG")
        raw_merge = bcfg.merge
        if raw_merge.startswith("refs/heads/"):
            dst_ref = raw_merge
            canon_branch: str | None = raw_merge[len("refs/heads/"):] or None
        elif raw_merge.startswith("refs/"):
            dst_ref = raw_merge
            canon_branch = None
        else:
            dst_ref = f"refs/heads/{raw_merge}"
            canon_branch = raw_merge
        return remote, (ExpandedPushRefspec(
            raw=f"{src_full}:{dst_ref}",
            src_ref=src_full,
            dst_ref=dst_ref,
            canonical_target_branch=canon_branch,
            expansion_source="push_default_upstream"),)
    if not is_triangular and not config.push_auto_setup_remote:
        if not bcfg or not bcfg.merge:
            raise GitRefSnapshotError(
                f"Branch {head_branch!r} has no upstream for "
                "push.default=simple.",
                error_code="MISSING_UPSTREAM_CONFIG")
        if bcfg.merge != src_full:
            raise GitRefSnapshotError(
                f"Upstream {bcfg.merge!r} mismatches branch {head_branch!r} "
                "under push.default=simple.",
                error_code="SIMPLE_UPSTREAM_MISMATCH")
    return remote, (ExpandedPushRefspec(
        raw=f"{src_full}:{src_full}",
        src_ref=src_full,
        dst_ref=src_full,
        canonical_target_branch=head_branch,
        expansion_source="push_default_simple"),)


__all__ = [
    "ExpandedPushRefspec",
    "PushExpansionSource",
    "VALID_PUSH_DEFAULTS",
    "expand_push_refspecs",
]
