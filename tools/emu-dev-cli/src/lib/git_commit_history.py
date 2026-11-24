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
"""Git parent-chain, merge-commit, and shallow-clone graft checks."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from lib.commit_provider_types import (
    CommitFileProviderError,
    CommitParentsInfo,
    MergeCommitInChainError,
    ShallowHistoryBoundaryError,
    TreeDiffEntry,
)
from lib.commit_tree_index import (
    parse_commit_parent_headers,
    parse_diff_tree_z,
    parse_rev_list_parents,
    parse_shallow_file_text,
    validate_git_ref,
)
from lib.git_blob_io import GitRunnerFn
from lib.git_primitives import is_commit_oid
from lib.git_worktree_layout import GitWorktreeLayout


def read_shallow_oids(layout: GitWorktreeLayout) -> frozenset[str]:
    """Reads commit OIDs listed in `commondir/shallow` or `gitdir/shallow`."""
    oids: set[str] = set()
    for base in (layout.commondir, layout.gitdir):
        shallow_file = base / "shallow"
        if not shallow_file.is_file():
            continue
        try:
            text = shallow_file.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise CommitFileProviderError(
                f"Unable to read shallow boundary file {shallow_file}: {exc}",
                error_code="SHALLOW_FILE_READ_ERROR",
                cause=exc) from exc
        oids.update(parse_shallow_file_text(text))
    return frozenset(oids)


def _try_raw_parent_headers(
    run_git: GitRunnerFn,
    oid: str,
) -> tuple[bool, tuple[str, ...]]:
    hdr = run_git(["cat-file", "commit", oid])
    if hdr.ok and hdr.stdout:
        return True, parse_commit_parent_headers(hdr.stdout)
    return False, ()


def read_raw_parent_headers(run_git: GitRunnerFn, oid: str) -> tuple[str, ...]:
    """Reads `parent <oid>` header lines directly from a raw commit object."""
    _, parents = _try_raw_parent_headers(run_git, oid)
    return parents


def inspect_commit_parents(
    layout: GitWorktreeLayout,
    run_git: GitRunnerFn,
    commit_sha: str,
    cache: dict[str, CommitParentsInfo],
) -> CommitParentsInfo:
    """Loads `CommitParentsInfo` classifying root vs shallow graft boundary."""
    ref = validate_git_ref(commit_sha, label="commit")
    is_oid = is_commit_oid(ref)
    if is_oid and ref.lower() in cache:
        return cache[ref.lower()]
    res = run_git(
        ["rev-list", "--parents", "-n", "1", "--end-of-options", ref, "--"])
    if not res.ok:
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise CommitFileProviderError(
            f"Failed to read commit parents for {ref!r}: {err}",
            error_code="REV_LIST_FAILED")
    rows = parse_rev_list_parents(res.stdout)
    if not rows:
        raise CommitFileProviderError(f"No commit entry returned for {ref!r}.",
                                      error_code="COMMIT_NOT_FOUND")
    oid, parents = rows[0]
    shallow_oids = read_shallow_oids(layout)
    in_shallow = oid in shallow_oids
    raw_ok, raw_headers = (
        _try_raw_parent_headers(run_git, oid) if (not parents or in_shallow)
        else (False, ())
    )
    if in_shallow:
        # `git clone --depth=N` writes a true root commit into `.git/shallow`
        # with zero `parent` headers; keep true root distinct from grafts.
        is_shallow = (not raw_ok) or bool(raw_headers) or bool(parents)
    else:
        is_shallow = bool(raw_headers)
    info = CommitParentsInfo(
        commit_sha=oid,
        parents=parents,
        is_shallow_graft=is_shallow,
        is_root_commit=(not parents and not is_shallow),
        raw_parent_headers=raw_headers,
    )
    cache[oid] = info
    return info


def _require_first_parent_available(
    info: CommitParentsInfo,
    object_exists: Callable[[str], bool],
) -> tuple[CommitParentsInfo, str | None]:
    """Ensures `info` is not shallow-truncated and its first parent exists locally."""
    if info.is_shallow_graft:
        missing = (info.raw_parent_headers[0]
                   if info.raw_parent_headers else None)
        raise ShallowHistoryBoundaryError(
            f"Commit {info.commit_sha[:12]} is at a shallow history boundary; "
            "its parent commit object is unavailable locally.",
            commit_sha=info.commit_sha,
            missing_parent_sha=missing,
        )
    if info.parents:
        parent_oid = info.parents[0]
        if not object_exists(f"{parent_oid}^{{commit}}"):
            raise ShallowHistoryBoundaryError(
                f"Parent commit {parent_oid[:12]} of "
                f"{info.commit_sha[:12]} is missing from local history.",
                commit_sha=info.commit_sha,
                missing_parent_sha=parent_oid,
            )
        return info, parent_oid
    return info, None


def resolve_first_parent(
    layout: GitWorktreeLayout,
    run_git: GitRunnerFn,
    object_exists: Callable[[str], bool],
    commit_sha: str,
    cache: dict[str, CommitParentsInfo],
) -> tuple[CommitParentsInfo, str | None]:
    """Resolves `(info, first_parent_or_none)` for `commit_sha`, allowing merges."""
    info = inspect_commit_parents(layout, run_git, commit_sha, cache)
    return _require_first_parent_available(info, object_exists)


def require_linear_parent(
    layout: GitWorktreeLayout,
    run_git: GitRunnerFn,
    object_exists: Callable[[str], bool],
    commit_sha: str,
    cache: dict[str, CommitParentsInfo],
) -> tuple[CommitParentsInfo, str | None]:
    """Ensures `commit_sha` has `<= 1` parent and is not shallow-truncated."""
    info = inspect_commit_parents(layout, run_git, commit_sha, cache)
    if len(info.parents) > 1 or len(info.raw_parent_headers) > 1:
        merge_parents = (info.parents
                         if len(info.parents) > 1 else info.raw_parent_headers)
        raise MergeCommitInChainError(
            f"Commit {info.commit_sha[:12]} is a merge commit with "
            f"{len(merge_parents)} parents.",
            commit_sha=info.commit_sha,
            parents=merge_parents,
        )
    return _require_first_parent_available(info, object_exists)


def verify_linear_parent_chain(
    layout: GitWorktreeLayout,
    run_git: GitRunnerFn,
    object_exists: Callable[[str], bool],
    base_sha: str | None,
    tip_sha: str,
    cache: dict[str, CommitParentsInfo],
) -> tuple[str, ...]:
    """Verifies `base_sha..tip_sha` contains no merge or shallow commits."""
    tip_ref = validate_git_ref(tip_sha, label="tip commit")
    if base_sha is None or not base_sha.strip():
        info, _ = require_linear_parent(layout, run_git, object_exists, tip_ref,
                                        cache)
        return (info.commit_sha,)
    base_ref = validate_git_ref(base_sha, label="base commit")
    shallow_oids = read_shallow_oids(layout)
    res = run_git([
        "rev-list",
        "--parents",
        "--reverse",
        "--end-of-options",
        f"{base_ref}..{tip_ref}",
        "--",
    ])
    if not res.ok:
        if shallow_oids and not object_exists(f"{base_ref}^{{commit}}"):
            raise ShallowHistoryBoundaryError(
                f"Base commit {base_ref!r} is missing in a shallow repository "
                "checkout.",
                commit_sha=tip_ref,
                missing_parent_sha=base_ref,
            )
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise CommitFileProviderError(
            f"Failed to enumerate commits for {base_ref}..{tip_ref}: {err}",
            error_code="REV_LIST_FAILED")
    ordered: list[str] = []
    for oid, parents in parse_rev_list_parents(res.stdout):
        if len(parents) > 1:
            raise MergeCommitInChainError(
                f"Commit {oid[:12]} in {base_ref}..{tip_ref} is a merge "
                f"commit with {len(parents)} parents.",
                commit_sha=oid,
                parents=parents,
            )
        if oid in shallow_oids:
            raw_ok, hdr_parents = _try_raw_parent_headers(run_git, oid)
            if len(hdr_parents) > 1:
                raise MergeCommitInChainError(
                    f"Commit {oid[:12]} in {base_ref}..{tip_ref} is a merge "
                    f"commit with {len(hdr_parents)} parents.",
                    commit_sha=oid,
                    parents=hdr_parents,
                )
            if not raw_ok or hdr_parents or parents:
                raise ShallowHistoryBoundaryError(
                    f"Commit {oid[:12]} hits a shallow clone graft boundary.",
                    commit_sha=oid,
                    missing_parent_sha=hdr_parents[0] if hdr_parents else None,
                )
        if not parents:
            hdr_parents = read_raw_parent_headers(run_git, oid)
            if hdr_parents:
                raise ShallowHistoryBoundaryError(
                    f"Commit {oid[:12]} references missing parent "
                    f"{hdr_parents[0][:12]}.",
                    commit_sha=oid,
                    missing_parent_sha=hdr_parents[0],
                )
        ordered.append(oid)
    return tuple(ordered)


def _run_diff_tree_cmd(
    run_git: GitRunnerFn,
    rev_args: Sequence[str],
    *,
    label: str,
    root_mode: bool = False,
    detect_renames: bool = True,
    detect_copies: bool = False,
) -> tuple[TreeDiffEntry, ...]:
    args = ["diff-tree"]
    if root_mode:
        args.append("--root")
    args.extend(["--no-commit-id", "-r", "--raw", "-z"])
    if detect_renames:
        args.append("-M")
    if detect_copies:
        args.append("-C")
    args.extend(["--end-of-options", *rev_args, "--"])
    res = run_git(args)
    if not res.ok:
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise CommitFileProviderError(f"Failed to diff {label}: {err}",
                                      error_code="DIFF_TREE_FAILED")
    return parse_diff_tree_z(res.stdout)


def run_diff_trees(
    run_git: GitRunnerFn,
    tree_a: str,
    tree_b: str,
    *,
    detect_renames: bool = True,
    detect_copies: bool = False,
) -> tuple[TreeDiffEntry, ...]:
    """Executes symmetric `git diff-tree --raw -z` between two trees."""
    ref_a = validate_git_ref(tree_a, label="tree_a")
    ref_b = validate_git_ref(tree_b, label="tree_b")
    return _run_diff_tree_cmd(
        run_git,
        (ref_a, ref_b),
        label=f"trees {ref_a}..{ref_b}",
        detect_renames=detect_renames,
        detect_copies=detect_copies,
    )


def check_unborn_head(run_git: GitRunnerFn) -> bool:
    """Returns True if `HEAD` is a valid symbolic ref pointing to an unborn branch."""
    sym = run_git(["symbolic-ref", "--quiet", "HEAD"])
    if not sym.ok or not sym.stdout.strip().startswith("refs/"):
        return False
    target = sym.stdout.strip()
    exists = run_git(
        ["rev-parse", "--verify", "--quiet", "--end-of-options", target])
    return not exists.ok


def run_diff_root_commit(
    run_git: GitRunnerFn,
    commit_oid: str,
    *,
    detect_renames: bool = True,
    detect_copies: bool = False,
) -> tuple[TreeDiffEntry, ...]:
    """Executes `git diff-tree --root --raw -z` for a root commit."""
    ref = validate_git_ref(commit_oid, label="root commit")
    return _run_diff_tree_cmd(
        run_git,
        (ref,),
        label=f"root commit {ref[:12]}",
        root_mode=True,
        detect_renames=detect_renames,
        detect_copies=detect_copies,
    )


__all__ = [
    "GitRunnerFn",
    "check_unborn_head",
    "inspect_commit_parents",
    "read_raw_parent_headers",
    "read_shallow_oids",
    "require_linear_parent",
    "resolve_first_parent",
    "run_diff_root_commit",
    "run_diff_trees",
    "verify_linear_parent_chain",
]
