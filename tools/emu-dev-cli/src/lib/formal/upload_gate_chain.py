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
"""Pure zero-I/O parent-chain, OID resolution, and commit diff helpers."""

from __future__ import annotations

import re
from typing import Final, Literal

from core.errors import FormalGateError
from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    CommitParentsInfo,
    MergeCommitInChainError,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
)
from lib.commit_tree_index import validate_relative_repo_path
from lib.formal.anchor_primitives import UNSET, UnsetType
from lib.formal.receipt_b2_validator import is_commit_reachable
from lib.formal.receipt_schema import (
    ReceiptValidationIssue,
    normalize_git_oid,
    normalize_optional_git_oid,
    validate_change_key_slug,
)
from lib.formal.upload_gate_types import (
    BlobOidProvider,
    CommitDiffProvider,
    CommitHistoryProvider,
    CommitOidResolver,
    LinearParentChainProvider,
    ObjectFormatProvider,
    SingleBlobOidProvider,
)

__PURE_ZERO_IO__: Final[bool] = True

_CHANGE_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*Change-Id:\s*(I[0-9a-fA-F]{40})\s*$")
_REGULAR_FILE_MODES: Final[frozenset[str]] = frozenset({"", "100644", "100755"})
UNSHALLOW_HINT: Final[str] = (
    "Run 'git fetch --unshallow' (or deepen your clone with "
    "'git fetch --depth=<N>') so full parent history is available locally.")
LINEARIZE_HINT: Final[str] = (
    "Linearize history with 'git rebase' so every commit in the upload "
    "range has at most one parent (no merge commits).")


def extract_change_key_from_message(commit_message: str | None) -> str | None:
    """Extracts the trailing Gerrit `Change-Id: I<40-hex>` footer, or None."""
    if not commit_message:
        return None
    found: str | None = None
    for line in commit_message.splitlines():
        match = _CHANGE_ID_RE.match(line)
        if match:
            found = match.group(1)
    return None if found is None else validate_change_key_slug(found)


def is_regular_blob_mode(mode: str) -> bool:
    """Returns True for empty (unspecified) or regular Git blob modes."""
    return mode in _REGULAR_FILE_MODES


def object_format_for_provider(
    provider: CommitFileProvider,
    commit_sha: str,
) -> str:
    """Infers `'sha1'` or `'sha256'` for `provider` and `commit_sha`."""
    if isinstance(provider, ObjectFormatProvider):
        fmt = provider.object_format
        if fmt in ("sha1", "sha256"):
            return str(fmt)
    return "sha256" if len(commit_sha) == 64 else "sha1"


def map_provider_error_to_gate_error(
    exc: CommitFileProviderError,
    *,
    commit_sha: str = "",
) -> FormalGateError:
    """Converts `CommitFileProviderError` into a structured `FormalGateError`."""
    if isinstance(exc, ShallowHistoryBoundaryError):
        return FormalGateError(
            exc.message,
            error_code="SHALLOW_HISTORY_BOUNDARY",
            remediation=UNSHALLOW_HINT,
            details={
                "commit_sha": exc.commit_sha or commit_sha,
                "missing_parent_sha": exc.missing_parent_sha,
            },
            cause=exc,
        )
    if isinstance(exc, MergeCommitInChainError):
        return FormalGateError(
            exc.message,
            error_code="MERGE_COMMIT_IN_CHAIN",
            remediation=LINEARIZE_HINT,
            details={
                "commit_sha": exc.commit_sha or commit_sha,
                "parents": list(exc.parents),
            },
            cause=exc,
        )
    return FormalGateError(
        exc.message,
        error_code=exc.error_code or "COMMIT_FILE_PROVIDER_ERROR",
        remediation=exc.remediation or UNSHALLOW_HINT,
        details={"commit_sha": commit_sha} if commit_sha else {},
        cause=exc,
    )


def resolve_commit_oid(provider: CommitFileProvider, ref: str) -> str:
    """Resolves `ref` to a normalized 40/64-hex OID via `provider`."""
    if isinstance(provider, CommitOidResolver):
        try:
            return normalize_git_oid(provider.resolve_commit_oid(ref),
                                     label="commit_sha")
        except CommitFileProviderError as exc:
            raise map_provider_error_to_gate_error(exc) from exc
    return normalize_git_oid(ref.strip(), label="commit_sha")


def get_commit_parents_info(
    provider: CommitFileProvider,
    commit_sha: str,
) -> CommitParentsInfo:
    """Returns `CommitParentsInfo`, mapping shallow/merge issues."""
    if not isinstance(provider, CommitHistoryProvider):
        raise FormalGateError(
            f"Provider {type(provider).__name__} does not expose "
            "get_commit_parents() for linear-parent verification.",
            error_code="UNSUPPORTED_COMMIT_PROVIDER",
            remediation="Use GitBlobCommitFileProvider or a provider "
            "implementing get_commit_parents().",
        )
    try:
        return provider.get_commit_parents(commit_sha)
    except CommitFileProviderError as exc:
        raise map_provider_error_to_gate_error(exc,
                                               commit_sha=commit_sha) from exc


def resolve_single_parent_oid(
    provider: CommitFileProvider,
    commit_sha: str,
) -> str | None:
    """Returns `commit_sha`'s unique parent OID, or `None` for a root commit."""
    info = get_commit_parents_info(provider, commit_sha)
    if len(info.parents) > 1 or len(info.raw_parent_headers) > 1:
        parents = (info.parents
                   if len(info.parents) > 1 else info.raw_parent_headers)
        raise FormalGateError(
            f"Commit {info.commit_sha[:12]} is a merge commit with "
            f"{len(parents)} parents; side-branch M^2 deltas cannot be "
            "concealed behind first-parent diffs.",
            error_code="MERGE_COMMIT_IN_CHAIN",
            remediation=LINEARIZE_HINT,
            details={
                "commit_sha": info.commit_sha,
                "parents": list(parents),
            },
        )
    if info.is_shallow_graft:
        missing = (info.raw_parent_headers[0]
                   if info.raw_parent_headers else None)
        raise FormalGateError(
            f"Commit {info.commit_sha[:12]} stops at a shallow-clone graft "
            "boundary; its parent commit object is unavailable locally.",
            error_code="SHALLOW_HISTORY_BOUNDARY",
            remediation=UNSHALLOW_HINT,
            details={
                "commit_sha": info.commit_sha,
                "missing_parent_sha": missing,
            },
        )
    if not info.parents:
        return None
    parent_oid = normalize_git_oid(info.parents[0], label="parent_sha")
    if not is_commit_reachable(provider, parent_oid):
        raise FormalGateError(
            f"Parent commit {parent_oid[:12]} of {info.commit_sha[:12]} "
            "is missing from the local repository (shallow clone boundary).",
            error_code="SHALLOW_HISTORY_BOUNDARY",
            remediation=UNSHALLOW_HINT,
            details={
                "commit_sha": info.commit_sha,
                "missing_parent_sha": parent_oid,
            },
        )
    return parent_oid


def _raise_base_not_ancestor(base_oid: str, tip_oid: str) -> None:
    raise FormalGateError(
        f"Base commit {base_oid[:12]} is not an ancestor of {tip_oid[:12]}.",
        error_code="BASE_NOT_ANCESTOR",
        remediation="Rebase tip onto the target base commit or check "
        "the requested commit range.",
        details={
            "base_sha": base_oid,
            "tip_sha": tip_oid,
        },
    )


def _assert_chain_spans_range(
    provider: CommitFileProvider,
    chain: tuple[str, ...],
    base_sha: str,
    tip_sha: str,
) -> None:
    """Raises `BASE_NOT_ANCESTOR` unless `chain` is exactly `base_sha..tip_sha`."""
    # Git `rev-list base..tip` returns empty for BOTH `base == tip` and
    # reversed/diverged ranges where `base` is not an ancestor of `tip`;
    # re-check endpoints and `chain[0]`'s parent so non-ancestor ranges fail
    # closed instead of silently passing as 0 commits.
    base_oid = resolve_commit_oid(provider, base_sha)
    tip_oid = resolve_commit_oid(provider, tip_sha)
    if chain:
        spans_range = (chain[-1] == tip_oid and resolve_single_parent_oid(
            provider, chain[0]) == base_oid)
    else:
        spans_range = base_oid == tip_oid
    if not spans_range:
        _raise_base_not_ancestor(base_oid, tip_oid)


def assert_linear_chain(
    provider: CommitFileProvider,
    base_sha: str | None,
    tip_sha: str,
) -> tuple[str, ...]:
    """Enumerates `base_sha..tip_sha` oldest-first, rejecting merges/grafts."""
    has_base = base_sha is not None and bool(base_sha.strip())
    if isinstance(provider, LinearParentChainProvider):
        try:
            raw_chain = provider.assert_linear_parent_chain(base_sha, tip_sha)
        except CommitFileProviderError as exc:
            raise map_provider_error_to_gate_error(
                exc, commit_sha=str(tip_sha)) from exc
        chain = tuple(
            normalize_git_oid(sha, label="commit_sha") for sha in raw_chain)
        if has_base:
            _assert_chain_spans_range(provider, chain, str(base_sha), tip_sha)
        return chain

    tip_oid = resolve_commit_oid(provider, tip_sha)
    if not has_base:
        resolve_single_parent_oid(provider, tip_oid)
        return (tip_oid,)
    base_oid = resolve_commit_oid(provider, str(base_sha))
    if base_oid == tip_oid:
        if not is_commit_reachable(provider, tip_oid):
            raise FormalGateError(
                f"Tip commit {tip_oid[:12]} is missing from local repository.",
                error_code="COMMIT_NOT_FOUND",
                remediation=UNSHALLOW_HINT,
            )
        return ()
    if not is_commit_reachable(provider, base_oid):
        raise FormalGateError(
            f"Base commit {base_oid[:12]} is unavailable in local history.",
            error_code="SHALLOW_HISTORY_BOUNDARY",
            remediation=UNSHALLOW_HINT,
            details={
                "commit_sha": tip_oid,
                "missing_parent_sha": base_oid,
            },
        )
    ordered_rev: list[str] = []
    seen: set[str] = set()
    cursor: str | None = tip_oid
    while cursor is not None and cursor != base_oid:
        if cursor in seen:
            raise FormalGateError(
                f"Cycle detected in commit history at {cursor[:12]}.",
                error_code="INVALID_COMMIT_CHAIN",
                remediation="Run 'git fsck' to verify repository integrity.",
            )
        seen.add(cursor)
        parent = resolve_single_parent_oid(provider, cursor)
        ordered_rev.append(cursor)
        cursor = parent
    if cursor != base_oid:
        _raise_base_not_ancestor(base_oid, tip_oid)
    ordered_rev.reverse()
    return tuple(ordered_rev)


def get_blob_oid_at(
    provider: CommitFileProvider,
    commit_sha: str,
    rel_path: str,
) -> str | None:
    """Returns blob OID for `commit_sha:rel_path`, or `None` when absent."""
    norm = validate_relative_repo_path(rel_path)
    if isinstance(provider, SingleBlobOidProvider):
        return provider.lookup_single_blob_oid(commit_sha, norm)
    if isinstance(provider, BlobOidProvider):
        return provider.get_blob_oid(commit_sha, norm)
    snap = provider.build_tree_snapshot_view(commit_sha)
    return snap.blob_oids.get(norm)


def list_commit_diff_entries(
    provider: CommitFileProvider,
    commit_sha: str,
    parent_sha: str | None,
    *,
    detect_renames: bool = True,
) -> tuple[TreeDiffEntry, ...]:
    """Returns symmetric `TreeDiffEntry` items for `parent(C)..C`."""
    try:
        if parent_sha is not None:
            return provider.diff_trees(parent_sha,
                                       commit_sha,
                                       detect_renames=detect_renames)
        if isinstance(provider, CommitDiffProvider):
            return provider.diff_commit(commit_sha,
                                        detect_renames=detect_renames)
        snap = provider.build_tree_snapshot_view(commit_sha)
        return tuple(
            TreeDiffEntry(
                status="A",
                old_path=None,
                new_path=path,
                old_blob_oid=None,
                new_blob_oid=snap.blob_oids.get(path),
                old_mode="",
                new_mode="100644",
            ) for path in sorted(snap.paths))
    except CommitFileProviderError as exc:
        raise map_provider_error_to_gate_error(exc,
                                               commit_sha=commit_sha) from exc


def resolve_expected_parent(
    clean_sha: str,
    expected_parent_sha: str | None | Literal[UnsetType.TOKEN],
    commit_provider: CommitFileProvider | None,
) -> tuple[str | None | Literal[UnsetType.TOKEN],
           ReceiptValidationIssue | None]:
    """Resolves trusted Git parent when `expected_parent_sha` is `UNSET`."""
    if not isinstance(expected_parent_sha, UnsetType):
        return (normalize_optional_git_oid(expected_parent_sha,
                                           label="expected_parent_sha"), None)
    if (commit_provider is None or
            not isinstance(commit_provider, CommitHistoryProvider)):
        return UNSET, None
    try:
        return resolve_single_parent_oid(commit_provider, clean_sha), None
    except FormalGateError as exc:
        return UNSET, ReceiptValidationIssue(
            code="PARENT_RESOLUTION_ERROR",
            message=(f"Unable to resolve parent of {clean_sha[:12]}: "
                     f"{exc.message}"),
            remediation=(exc.remediation or
                         "Ensure commit and parent objects are linear and "
                         "reachable locally."),
            details={
                "commit_sha": clean_sha,
                "cause_code": exc.error_code,
            },
        )


__all__ = [
    "LINEARIZE_HINT",
    "UNSHALLOW_HINT",
    "assert_linear_chain",
    "extract_change_key_from_message",
    "get_blob_oid_at",
    "get_commit_parents_info",
    "is_regular_blob_mode",
    "list_commit_diff_entries",
    "map_provider_error_to_gate_error",
    "object_format_for_provider",
    "resolve_commit_oid",
    "resolve_expected_parent",
    "resolve_single_parent_oid",
]
