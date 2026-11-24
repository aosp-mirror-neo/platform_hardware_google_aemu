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
"""Remote canonicalization, refspec mapping, and target-branch ref parsing."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import posixpath

from lib.git_config_parser import (
    GitConfigSnapshot,
    is_self_remote_spec,
    rewrite_url_for_push,
)
from lib.git_primitives import (
    GitRefSnapshotError,
    UrlRewriteRule,
    is_commit_oid,
    rewrite_url_instead_of,
    strip_refs_heads,
)


@dataclass(frozen=True)
class ResolvedRemote:
    """Canonicalized remote target resolved against `.git/config`."""

    name: str | None
    raw_spec: str
    raw_url: str
    canonical_url: str
    fetch_refspecs: tuple[str, ...] = ()
    push_refspecs: tuple[str, ...] = ()
    projectname: str | None = None
    is_named_remote: bool = False


@dataclass(frozen=True)
class ParsedTargetBranchRef:
    """Parsed destination branch and options for a Gerrit or branch ref."""

    raw_dst: str
    target_branch: str
    push_options: tuple[str, ...] = ()
    is_gerrit_for: bool = False


ParsedGerritTarget = ParsedTargetBranchRef


def _normalize_url_key(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    return cleaned[:-4] if cleaned.endswith(".git") else cleaned


def _candidate_url_keys(
    raw_url: str,
    config: GitConfigSnapshot,
    *,
    extra_instead_of: Sequence[UrlRewriteRule | tuple[str, str]],
    extra_push_instead_of: Sequence[UrlRewriteRule | tuple[str, str]],
    allow_push_instead_of: bool,
) -> set[str]:
    instead_rules = (*config.url_instead_of, *extra_instead_of)
    keys = {
        _normalize_url_key(raw_url),
        _normalize_url_key(rewrite_url_instead_of(raw_url, instead_rules)),
    }
    if allow_push_instead_of:
        push_rewritten = rewrite_url_for_push(
            raw_url,
            config,
            extra_instead_of=extra_instead_of,
            extra_push_instead_of=extra_push_instead_of)
        keys.add(_normalize_url_key(push_rewritten))
    return {k for k in keys if k}


def canonicalize_remote(
    remote_spec: str | None,
    config: GitConfigSnapshot,
    *,
    head_branch: str | None = None,
    is_push: bool = True,
    worktree_root: Path | None = None,
    gitdir: Path | None = None,
    commondir: Path | None = None,
    extra_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
    extra_push_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
) -> ResolvedRemote:
    """Canonicalizes a remote name/URL against `.git/config`, rejecting `.`."""
    spec = (remote_spec or "").strip()
    if not spec:
        bcfg = config.branches.get(head_branch) if head_branch else None
        if is_push and bcfg and bcfg.push_remote:
            spec = bcfg.push_remote.strip()
        elif is_push and config.remote_push_default:
            spec = config.remote_push_default.strip()
        elif bcfg and bcfg.remote:
            spec = bcfg.remote.strip()
        elif "origin" in config.remotes:
            spec = "origin"
        else:
            raise GitRefSnapshotError(
                "Unable to determine default Git remote from .git/config.",
                error_code="REMOTE_NOT_CONFIGURED",
                remediation="Pass a remote name or set branch.<name>.remote.")

    instead_rules = (*config.url_instead_of, *extra_instead_of)

    def _reject_self(value: str, label: str) -> None:
        if is_self_remote_spec(value,
                               worktree_root=worktree_root,
                               gitdir=gitdir,
                               commondir=commondir):
            raise GitRefSnapshotError(
                f"Rejected local self-remote {label}: {value!r}.",
                error_code="SELF_REMOTE_REJECTED",
                remediation="Use a configured external remote instead of '.'.")

    def _rewrite_url(url: str, *, use_push_instead_of: bool) -> str:
        if use_push_instead_of:
            return rewrite_url_for_push(
                url,
                config,
                extra_instead_of=extra_instead_of,
                extra_push_instead_of=extra_push_instead_of)
        return rewrite_url_instead_of(url, instead_rules)

    def _validate_remote_urls(rem_name: str) -> tuple[str, str]:
        rem = config.remotes[rem_name]
        # Validate ALL configured `url` and `pushurl` values against self-push.
        for u in rem.urls:
            _reject_self(u, f"remote.{rem_name}.url")
            _reject_self(_rewrite_url(u, use_push_instead_of=False),
                         f"remote.{rem_name}.url rewritten")
            if is_push:
                _reject_self(_rewrite_url(u, use_push_instead_of=True),
                             f"remote.{rem_name}.url push-rewritten")
        for pu in rem.push_urls:
            _reject_self(pu, f"remote.{rem_name}.pushurl")
            # Per git remote.c, explicit pushurl ignores `pushInsteadOf`!
            _reject_self(_rewrite_url(pu, use_push_instead_of=False),
                         f"remote.{rem_name}.pushurl rewritten")
        if is_push and rem.push_urls:
            raw_last = rem.push_urls[-1]
            return raw_last, _rewrite_url(raw_last, use_push_instead_of=False)
        raw_last = rem.url or ""
        if not raw_last:
            return "", ""
        return raw_last, _rewrite_url(raw_last, use_push_instead_of=is_push)

    norm_spec = posixpath.normpath(spec.strip().replace("\\", "/")).lower()
    if norm_spec in (".", ".git"):
        _reject_self(spec, "spec")
    if spec in config.remotes:
        rem = config.remotes[spec]
        raw_url, canonical = _validate_remote_urls(spec)
        return ResolvedRemote(name=rem.name,
                              raw_spec=spec,
                              raw_url=raw_url,
                              canonical_url=canonical,
                              fetch_refspecs=rem.fetch_refspecs,
                              push_refspecs=rem.push_refspecs,
                              projectname=rem.projectname,
                              is_named_remote=True)
    _reject_self(spec, "spec")

    rewritten = _rewrite_url(spec, use_push_instead_of=is_push)
    _reject_self(rewritten, "rewritten URL")
    _reject_self(_rewrite_url(spec, use_push_instead_of=False), "insteadOf URL")
    spec_keys = _candidate_url_keys(spec,
                                    config,
                                    extra_instead_of=extra_instead_of,
                                    extra_push_instead_of=extra_push_instead_of,
                                    allow_push_instead_of=is_push)
    for rem_name, rem in config.remotes.items():
        url_match = any(
            spec_keys &
            _candidate_url_keys(u,
                                config,
                                extra_instead_of=extra_instead_of,
                                extra_push_instead_of=extra_push_instead_of,
                                allow_push_instead_of=True) for u in rem.urls)
        push_match = any(
            spec_keys &
            _candidate_url_keys(pu,
                                config,
                                extra_instead_of=extra_instead_of,
                                extra_push_instead_of=extra_push_instead_of,
                                allow_push_instead_of=False)
            for pu in rem.push_urls)
        if url_match or push_match:
            _validate_remote_urls(rem_name)
            return ResolvedRemote(name=rem_name,
                                  raw_spec=spec,
                                  raw_url=spec,
                                  canonical_url=rewritten,
                                  fetch_refspecs=rem.fetch_refspecs,
                                  push_refspecs=rem.push_refspecs,
                                  projectname=rem.projectname,
                                  is_named_remote=False)
    return ResolvedRemote(name=None,
                          raw_spec=spec,
                          raw_url=spec,
                          canonical_url=rewritten,
                          is_named_remote=False)


def _match_wildcard_refspec(pattern: str, ref: str) -> str | None:
    if "*" not in pattern:
        return "" if pattern == ref else None
    pre, suf = pattern.split("*", 1)
    if (len(ref) >= len(pre) + len(suf) and ref.startswith(pre) and
            ref.endswith(suf)):
        return ref[len(pre):len(ref) - len(suf)]
    return None


def map_branch_to_tracking_ref(
        remote_name: str,
        canonical_branch: str,
        fetch_refspecs: Sequence[str] = (),
) -> str | None:
    """Maps `refs/heads/<branch>` via `remote.<name>.fetch` refspecs."""
    branch = strip_refs_heads(canonical_branch)
    full_src = f"refs/heads/{branch}"
    if not fetch_refspecs:
        return f"refs/remotes/{remote_name}/{branch}"
    positives: list[tuple[str, str]] = []
    for raw in fetch_refspecs:
        spec = raw.strip()
        if not spec:
            continue
        if spec.startswith("^"):
            if _match_wildcard_refspec(spec[1:], full_src) is not None:
                return None
            continue
        if spec.startswith("+"):
            spec = spec[1:]
        if ":" not in spec:
            continue
        src_pat, dst_pat = spec.split(":", 1)
        if src_pat and dst_pat:
            positives.append((src_pat, dst_pat))
    for src_pat, dst_pat in positives:
        captured = _match_wildcard_refspec(src_pat, full_src)
        if captured is None:
            continue
        if "*" in src_pat and "*" in dst_pat:
            return dst_pat.replace("*", captured, 1)
        if "*" not in src_pat:
            return dst_pat
    return None


def parse_target_branch_ref(dst_ref: str) -> ParsedTargetBranchRef:
    """Parses `refs/for/[refs/heads/]<branch>[%opts]` or a branch ref."""
    raw = dst_ref.strip()
    if not raw:
        raise GitRefSnapshotError("Destination ref cannot be empty.",
                                  error_code="INVALID_TARGET_REF")
    is_gerrit_for = raw.startswith("refs/for/")
    if is_gerrit_for and "%" in raw:
        base, raw_opts = raw.split("%", 1)
        opts = tuple(o.strip() for o in raw_opts.split(",") if o.strip())
    else:
        base, opts = raw, ()

    if is_gerrit_for:
        rem = base[len("refs/for/"):]
        if rem.startswith("refs/heads/"):
            branch = rem[len("refs/heads/"):]
        elif rem.startswith("refs/"):
            raise GitRefSnapshotError(
                f"Unsupported non-branch namespace under refs/for/: "
                f"{dst_ref!r}.",
                error_code="INVALID_TARGET_REF")
        else:
            branch = rem
    elif base.startswith("refs/heads/"):
        branch = base[len("refs/heads/"):]
    elif base.startswith("refs/"):
        raise GitRefSnapshotError(
            f"Unsupported non-branch destination ref: {dst_ref!r}.",
            error_code="INVALID_TARGET_REF")
    else:
        branch = base

    branch = branch.strip()
    if not branch or branch == "HEAD" or is_commit_oid(branch):
        raise GitRefSnapshotError(
            f"Target ref does not specify a valid branch name: {dst_ref!r}.",
            error_code="INVALID_TARGET_REF")
    return ParsedTargetBranchRef(raw_dst=raw,
                                 target_branch=branch,
                                 push_options=opts,
                                 is_gerrit_for=is_gerrit_for)


parse_gerrit_for_ref = parse_target_branch_ref

__all__ = [
    "ParsedGerritTarget",
    "ParsedTargetBranchRef",
    "ResolvedRemote",
    "canonicalize_remote",
    "map_branch_to_tracking_ref",
    "parse_gerrit_for_ref",
    "parse_target_branch_ref",
]
