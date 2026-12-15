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
"""Pure zero-I/O single-commit `parent(C_i)..C_i` boundary preconditions."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Final, Literal

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    CommitParentsInfo,
    MergeCommitInChainError,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
)
from lib.formal.anchor_primitives import (
    FormalGateError,
    UNSET,
    UnsetType,
    normalize_relative_path,
)
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_spans import parse_unified_diff_list
from lib.formal.gate_v2_result_types import CommitBoundaryEvidence
from lib.formal.receipt_primitives import (
    normalize_git_oid,
    normalize_optional_git_oid,
)
from lib.formal.red_green_pair import RedGreenPairVerdict
from lib.formal.red_green_types import RedGreenPhase, RedGreenStatus
from lib.formal.red_green_verdict import RedGreenVerdict
from lib.formal.state_surface_paths import is_test_path
from lib.git_primitives import empty_tree_oid

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "commands",
    "workflows",
    "lib.formal.upload_gate",
)


def _load_commit_parents(
    getter: Callable[[str], object],
    commit_sha: str,
) -> CommitParentsInfo:
    """Fetches `CommitParentsInfo`, normalizing provider failures."""
    try:
        info = getter(commit_sha)
    except (MergeCommitInChainError, ShallowHistoryBoundaryError) as exc:
        raise FormalGateError(
            str(exc),
            error_code=exc.error_code,
            remediation=exc.remediation,
            cause=exc,
        ) from exc
    except CommitFileProviderError as exc:
        raise FormalGateError(
            f"Failed resolving parents for {commit_sha[:12]}: {exc}",
            error_code="COMMIT_PARENTS_UNAVAILABLE",
            remediation="Verify commit exists locally and is readable.",
            cause=exc,
        ) from exc
    if not isinstance(info, CommitParentsInfo):
        raise FormalGateError(
            f"get_commit_parents returned {type(info).__name__} for commit "
            f"{commit_sha[:12]}; expected CommitParentsInfo.",
            error_code="COMMIT_PARENTS_INVALID",
            remediation="Fix the CommitFileProvider so get_commit_parents() "
            "returns a CommitParentsInfo.",
        )
    return info


def _resolve_single_parent(
    provider: CommitFileProvider,
    commit_sha: str,
    explicit_parent: str | None | Literal[UnsetType.TOKEN],
) -> tuple[str | None, bool]:
    """Resolves linear `parent(C_i)` failing closed on merges/shallow grafts."""
    getter = getattr(provider, "get_commit_parents", None)
    if not callable(getter):
        if isinstance(explicit_parent, UnsetType):
            return None, False
        norm = normalize_optional_git_oid(explicit_parent, label="parent_sha")
        return norm, norm is None
    info = _load_commit_parents(getter, commit_sha)
    if len(info.parents) > 1:
        raise FormalGateError(
            f"Merge commit {commit_sha[:12]} has {len(info.parents)} "
            "parents; linear history is required.",
            error_code="MERGE_COMMIT_IN_CHAIN",
            remediation="Rebase to a single-parent linear commit chain.",
        )
    if info.is_shallow_graft:
        raise FormalGateError(
            f"Commit {commit_sha[:12]} is a shallow-clone graft root.",
            error_code="SHALLOW_HISTORY_BOUNDARY",
            remediation="Run 'git fetch --unshallow' to restore parents.",
        )
    parent = info.parents[0].lower() if info.parents else None
    is_root = info.is_root_commit and parent is None
    if not isinstance(explicit_parent, UnsetType):
        exp = normalize_optional_git_oid(explicit_parent, label="parent_sha")
        if exp != parent:
            raise FormalGateError(
                f"parent_sha {exp!r} mismatches linear parent {parent!r} "
                f"for commit {commit_sha[:12]}.",
                error_code="PARENT_SHA_MISMATCH",
                remediation="Supply exact single-commit parent OID.",
            )
    if parent is not None:
        exists_fn = getattr(provider, "object_exists", None)
        if callable(exists_fn) and not exists_fn(f"{parent}^{{commit}}"):
            raise FormalGateError(
                f"Parent commit {parent[:12]} of {commit_sha[:12]} is "
                "missing locally (shallow history boundary).",
                error_code="SHALLOW_HISTORY_BOUNDARY",
                remediation="Run 'git fetch --unshallow' locally.",
            )
    return parent, is_root


def _record_changed_path(
    raw_path: str | None,
    label: str,
    paths: set[str],
    test_paths: set[str],
    *,
    credit_test: bool = True,
) -> None:
    """Records `raw_path` as changed, and as a test edit when it is credited.

    Skips the absent (`None`/empty) side of an added or deleted entry.
    """
    if not raw_path:
        return
    norm = normalize_relative_path(raw_path, label=label)
    paths.add(norm)
    if credit_test and is_test_path(norm):
        test_paths.add(norm)


def _is_mode_only_change(ent: TreeDiffEntry) -> bool:
    """True for identical-blob `M` entries such as a bare `chmod +x`."""
    return (ent.status == "M" and ent.old_path == ent.new_path
            and ent.old_blob_oid is not None
            and ent.old_blob_oid == ent.new_blob_oid)


def _collect_parent_diff_paths(
    provider: CommitFileProvider,
    commit_sha: str,
    parent_sha: str,
) -> tuple[set[str], set[str]]:
    """Returns `(changed_paths, changed_test_paths)` of `parent..commit`."""
    try:
        entries = provider.diff_trees(parent_sha, commit_sha)
    except CommitFileProviderError as exc:
        raise FormalGateError(
            f"Failed diffing parent {parent_sha[:12]}..{commit_sha[:12]}: "
            f"{exc}",
            error_code="SINGLE_COMMIT_DIFF_FAILED",
            remediation="Ensure both commit and parent trees are present.",
            cause=exc,
        ) from exc
    paths: set[str] = set()
    test_paths: set[str] = set()
    for ent in entries:
        # A mode-only edit changes no test logic, so it earns no test credit.
        credit_test = not _is_mode_only_change(ent)
        for raw in (ent.old_path, ent.new_path):
            _record_changed_path(raw,
                                 "tree_diff_path",
                                 paths,
                                 test_paths,
                                 credit_test=credit_test)
    return paths, test_paths


def _snapshot_root_paths(
    provider: CommitFileProvider,
    commit_sha: str,
) -> frozenset[str]:
    """Lists every path in root `commit_sha` via its tree snapshot."""
    try:
        return frozenset(provider.build_tree_snapshot_view(commit_sha).paths)
    except CommitFileProviderError as exc:
        raise FormalGateError(
            f"Failed listing root commit {commit_sha[:12]} tree: {exc}",
            error_code="SINGLE_COMMIT_DIFF_FAILED",
            remediation="Ensure the root commit tree is present and readable.",
            cause=exc,
        ) from exc


def _collect_root_commit_paths(
    provider: CommitFileProvider,
    commit_sha: str,
) -> tuple[set[str], set[str]]:
    """Returns `(paths, test_paths)` of a root commit (all files are new)."""
    paths: set[str] = set()
    test_paths: set[str] = set()
    fmt = getattr(provider, "object_format", "sha1")
    try:
        entries = provider.diff_trees(empty_tree_oid(fmt), commit_sha)
    except CommitFileProviderError:
        # Providers without an empty-tree object fall back to the snapshot.
        for raw in _snapshot_root_paths(provider, commit_sha):
            _record_changed_path(raw, "root_tree_path", paths, test_paths)
        return paths, test_paths
    for ent in entries:
        _record_changed_path(ent.new_path, "root_diff_path", paths, test_paths)
    return paths, test_paths


def _collect_tree_changed_paths(
    provider: CommitFileProvider,
    commit_sha: str,
    parent_sha: str | None,
    *,
    is_root: bool,
) -> tuple[set[str] | None, set[str]]:
    """Returns `(authoritative_paths_or_none, authoritative_test_paths)`."""
    if parent_sha is not None:
        return _collect_parent_diff_paths(provider, commit_sha, parent_sha)
    if is_root:
        return _collect_root_commit_paths(provider, commit_sha)
    return None, set()


def _span_has_line_delta(span: FileDiffLineSpans) -> bool:
    """True if `span` adds, removes, renames, deletes, or adds a file."""
    return bool(span.pre_removed_lines or span.post_added_lines
                or span.is_deletion or span.is_addition or span.is_rename
                or span.is_copy or span.is_binary)


def _evaluate_red_green_candidate(
    raw: object,
    commit_sha: str,
) -> tuple[bool, str, str | None]:
    """Checks one `RedGreenVerdict`/`RedGreenPairVerdict`/dict against SHA."""
    item = raw
    if isinstance(raw, Mapping):
        try:
            item = (RedGreenPairVerdict.from_dict(raw)
                    if "red" in raw else RedGreenVerdict.from_dict(raw))
        except FormalGateError as exc:
            return False, "", f"malformed red_green verdict: {exc.message}"
    if isinstance(item, RedGreenPairVerdict):
        if not item.passed or item.green is None:
            return (False, "pair_failed",
                    "RedGreenPairVerdict did not pass both RED and GREEN.")
        green = item.green
        if (green.violations or green.rejected_flags or item.red.violations
                or item.red.rejected_flags):
            return (False, "flake_flag_rejected",
                    "RedGreenPairVerdict contains flake-masking flags.")
        if (green.timed_out
                or green.status is not RedGreenStatus.GREEN_CONFIRMED):
            return (False, green.status.value,
                    "RedGreenPairVerdict.green is not green_confirmed.")
        if green.commit_sha is None:
            return (
                False, "missing_commit_sha",
                "RedGreenPairVerdict.green lacks exact commit_sha binding.")
        if green.commit_sha.lower() != commit_sha:
            return (
                False,
                "commit_sha_mismatch",
                f"RedGreenPairVerdict.green commit_sha {green.commit_sha[:12]} "
                f"!= {commit_sha[:12]}.",
            )
        return True, green.status.value, None
    if isinstance(item, RedGreenVerdict):
        if item.phase is not RedGreenPhase.GREEN:
            return (False, item.status.value,
                    f"RedGreenVerdict phase={item.phase.value!r} is not "
                    "'green' (RED step alone cannot satisfy boundary).")
        if item.timed_out:
            return (False, item.status.value,
                    "RedGreenVerdict timed out; cannot satisfy boundary.")
        if item.violations or item.rejected_flags:
            return (False, item.status.value,
                    "RedGreenVerdict contains rejected flake-masking flags.")
        if not item.passed or item.status is not RedGreenStatus.GREEN_CONFIRMED:
            return (False, item.status.value,
                    f"RedGreenVerdict status={item.status.value!r} "
                    f"(passed={item.passed}) is not green_confirmed.")
        if item.commit_sha is None:
            return (False, item.status.value,
                    "RedGreenVerdict lacks exact 40-char commit_sha binding.")
        if item.commit_sha.lower() != commit_sha:
            return (
                False,
                item.status.value,
                f"RedGreenVerdict commit_sha {item.commit_sha[:12]} != "
                f"target {commit_sha[:12]}.",
            )
        return True, item.status.value, None
    return (False, "", f"Unsupported RedGreenVerdict type "
            f"{type(raw).__name__}; expected RedGreenVerdict or mapping.")


def verify_commit_boundary_preconditions(
        commit_file_provider: CommitFileProvider,
        commit_sha: str,
        *,
        parent_sha: str | None | Literal[UnsetType.TOKEN] = UNSET,
        diff_text: str | None = None,
        diffs_by_file: Mapping[str, FileDiffLineSpans] | None = None,
        red_green_verdict: object | None = None,
        red_green_verdicts: Sequence[object] = (),
) -> CommitBoundaryEvidence:
    """Checks strictly single-commit `parent(C_i)..C_i` boundary preconditions.

    A `DegradedBoundary` (`inconclusive_boundary`) commit satisfies
    preconditions iff at least one of the following holds strictly for `C_i`:
      1. `parent(C_i)..C_i` modifies/adds/deletes a recognized native test file
         (never masking behind test edits in earlier/later stack commits!).
      2. A verified `GREEN_CONFIRMED` `RedGreenVerdict` (or pair verdict)
         is bound to the **exact** 40-char `commit_sha`.
    """
    clean_sha = normalize_git_oid(commit_sha, label="commit_sha")
    resolved_parent, is_root = _resolve_single_parent(commit_file_provider,
                                                      clean_sha, parent_sha)
    auth_paths, auth_tests = _collect_tree_changed_paths(commit_file_provider,
                                                         clean_sha,
                                                         resolved_parent,
                                                         is_root=is_root)

    span_list: list[FileDiffLineSpans] = []
    if diffs_by_file is not None:
        span_list.extend(diffs_by_file.values())
    elif diff_text is not None and diff_text.strip():
        span_list.extend(parse_unified_diff_list(diff_text, strict=True))

    span_tests: set[str] = set()
    span_changed: set[str] = set()
    dropped_zero_tests: set[str] = set()
    for span in span_list:
        cands = tuple(p for p in (span.old_path, span.new_path) if p)
        if not cands:
            continue
        norm_cands = {normalize_relative_path(p, label="p") for p in cands}
        if not _span_has_line_delta(span):
            dropped_zero_tests.update(norm_cands)
            continue
        # Never credit a test file absent from authoritative `parent(C_i)..C_i`.
        if auth_paths is not None and not (norm_cands & auth_paths):
            continue
        span_changed.update(norm_cands)
        span_tests.update(p for p in norm_cands if is_test_path(p))

    if auth_paths is not None:
        single_changed = auth_paths
        # Intersect with `auth_tests` (never `auth_paths`): a stacked diff must
        # not re-credit a test whose own commit only flipped its file mode.
        effective_tests = (auth_tests - dropped_zero_tests) | (span_tests
                                                               & auth_tests)
    else:
        single_changed = span_changed
        effective_tests = span_tests

    has_test_delta = bool(effective_tests)
    candidates: list[object] = []
    if red_green_verdict is not None:
        candidates.append(red_green_verdict)
    candidates.extend(red_green_verdicts)

    rg_bound = False
    rg_status = ""
    rg_rejects: list[str] = []
    for cand in candidates:
        ok, status, err = _evaluate_red_green_candidate(cand, clean_sha)
        if ok:
            rg_bound = True
            rg_status = status
            break
        if err:
            rg_rejects.append(err)
        if status and not rg_status:
            rg_status = status

    missing = ""
    if not has_test_delta and not rg_bound:
        detail = (f" Rejected verdict(s): {'; '.join(rg_rejects)}."
                  if rg_rejects else "")
        missing = (
            f"No single-commit test edit found in parent..{clean_sha[:12]} "
            "and no exact commit_sha-bound GREEN_CONFIRMED "
            f"RedGreenVerdict attached.{detail}")
    return CommitBoundaryEvidence(
        commit_sha=clean_sha,
        parent_sha=resolved_parent,
        has_test_delta=has_test_delta,
        changed_test_files=tuple(sorted(effective_tests)),
        red_green_verdict_bound=rg_bound,
        red_green_status=rg_status,
        red_green_reject_reasons=tuple(rg_rejects),
        single_commit_changed_files=tuple(sorted(single_changed)),
        missing_reason=missing,
        is_root_commit=is_root,
    )


__all__ = ["verify_commit_boundary_preconditions"]
