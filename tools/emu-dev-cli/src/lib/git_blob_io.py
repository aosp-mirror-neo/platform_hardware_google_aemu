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
"""Git runner factory, bounded blob cat-file readers, and empty-tree resolution."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from core.git import GitService
from core.process import ProcessResult, ProcessRunner, SubprocessRunner
from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProviderError,
    EncodingErrorMode,
)
from lib.commit_tree_index import (
    TreeIndex,
    parse_ls_tree_single_entry,
    parse_ls_tree_z,
)
from lib.git_primitives import GitRefSnapshotError, empty_tree_oid, is_commit_oid
from lib.git_worktree_layout import GitWorktreeLayout, discover_worktree_layout
from lib.worktree_fs_io import detect_repo_object_format, verify_and_decode_blob_text

GitRunnerFn = Callable[[Sequence[str]], ProcessResult]


def make_git_runner(
    *,
    runner: ProcessRunner | None = None,
    git_service: GitService | None = None,
    timeout_sec: float,
) -> GitRunnerFn:
    """Builds a `GitRunnerFn` backed by `git_service` or `runner`."""
    if runner is not None and git_service is not None:
        raise ValueError("Pass at most one of runner or git_service.")
    if git_service is not None:
        return lambda args: git_service.run_git(args, timeout_sec=timeout_sec)
    active_runner = runner or SubprocessRunner()
    return lambda args: active_runner.run(["git", *args],
                                          timeout_sec=timeout_sec)


def is_entry_absent_or_non_blob(run_git: GitRunnerFn, ref: str,
                                norm_path: str) -> bool:
    """Returns True when `norm_path` is absent or not a blob in `ref`."""
    res = run_git(["ls-tree", "-z", "--end-of-options", ref, "--", norm_path])
    if not res.ok:
        return False
    parsed = parse_ls_tree_single_entry(res.stdout)
    if parsed is None:
        return True
    obj_type, _, path = parsed
    if not obj_type:
        return False
    if path != norm_path:
        return True
    return obj_type != "blob"


def lookup_blob_oid_at_ref(
    run_git: GitRunnerFn,
    ref: str,
    clean_path: str,
) -> str | None:
    """Resolves a single path's blob OID via `git ls-tree -z`."""
    res = run_git(["ls-tree", "-z", "--end-of-options", ref, "--", clean_path])
    if not res.ok:
        return None
    parsed = parse_ls_tree_single_entry(res.stdout)
    if parsed is None:
        return None
    obj_type, oid, path = parsed
    if obj_type == "blob" and path == clean_path and is_commit_oid(oid):
        return oid
    return None


def check_uncached_blob_size(
    run_git: GitRunnerFn,
    ref: str,
    norm: str,
    max_bytes: int,
) -> tuple[bool, int | None]:
    """Inspects blob size via `cat-file -s`. Returns `(exists, size_bytes)`."""
    spec = f"{ref}:{norm}"
    sz_res = run_git(["cat-file", "-s", spec])
    if not sz_res.ok:
        if sz_res.timed_out:
            raise CommitFileProviderError(
                f"Timed out inspecting {spec!r}.",
                error_code="CAT_FILE_TIMEOUT",
                remediation="Retry or pass a larger timeout_sec.")
        if is_entry_absent_or_non_blob(run_git, ref, norm):
            return False, None
        commit_chk = run_git(["cat-file", "-t", f"{ref}^{{commit}}"])
        err_code = ("CAT_FILE_FAILED"
                    if commit_chk.ok and commit_chk.stdout.strip() == "commit"
                    else "COMMIT_NOT_FOUND")
        err = sz_res.stderr.strip() or f"exit {sz_res.returncode}"
        raise CommitFileProviderError(f"Unable to inspect {spec!r}: {err}",
                                      error_code=err_code)
    raw_sz = sz_res.stdout.strip()
    if not raw_sz.isdigit():
        return True, None
    size = int(raw_sz)
    if size > max_bytes:
        kind = run_git(["cat-file", "-t", spec])
        if kind.ok and kind.stdout.strip() != "blob":
            return False, None
        raise BlobTooLargeError(
            f"Blob {norm!r} is {size} bytes, exceeding limit of {max_bytes} bytes.",
            rel_path=norm,
            size_bytes=size,
            max_bytes=max_bytes)
    return True, size


def read_indexed_blob_text(
    layout: GitWorktreeLayout,
    run_git: GitRunnerFn,
    blob_oid: str,
    norm: str,
    *,
    max_bytes: int | None,
    encoding_errors: EncodingErrorMode,
    timeout_sec: float,
) -> str:
    """Reads an indexed Git blob by OID, verifying timeout and CRLF/UTF-8."""
    res = run_git(["cat-file", "blob", blob_oid])
    if not res.ok:
        if res.timed_out:
            raise CommitFileProviderError(
                f"Timed out reading blob {blob_oid[:12]} for "
                f"{norm!r} after {timeout_sec}s.",
                error_code="CAT_FILE_TIMEOUT",
                remediation="Retry or pass a larger timeout_sec.")
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise CommitFileProviderError(
            f"Unable to read blob for {norm!r}: {err}",
            error_code="CAT_FILE_FAILED")
    return verify_and_decode_blob_text(res.stdout,
                                       norm,
                                       blob_oid=blob_oid,
                                       layout=layout,
                                       encoding_errors=encoding_errors,
                                       max_bytes=max_bytes)


def read_uncached_blob_text(
    layout: GitWorktreeLayout,
    run_git: GitRunnerFn,
    lookup_oid: Callable[[str, str], str | None],
    ref: str,
    norm: str,
    *,
    max_bytes: int | None,
    encoding_errors: EncodingErrorMode,
) -> str | None:
    """Reads an uncached Git blob, verifying size, timeout, and CRLF/UTF-8."""
    expected_bytes: int | None = None
    if max_bytes is not None:
        exists, expected_bytes = check_uncached_blob_size(
            run_git, ref, norm, max_bytes)
        if not exists:
            return None
    obj_spec = f"{ref}:{norm}"
    res = run_git(["cat-file", "blob", obj_spec])
    if not res.ok:
        if res.timed_out:
            raise CommitFileProviderError(
                f"Timed out reading blob {obj_spec!r}.",
                error_code="CAT_FILE_TIMEOUT",
                remediation="Retry or pass a larger timeout_sec.")
        if is_entry_absent_or_non_blob(run_git, ref, norm):
            return None
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise CommitFileProviderError(
            f"Unable to read blob {obj_spec!r}: {err}",
            error_code="CAT_FILE_FAILED")
    # Query blob OID only when newline translation or U+FFFD replacement
    # could diverge from the raw Git blob bytes.
    blob_oid: str | None = None
    needs_oid = ("\ufffd" in res.stdout or
                 (expected_bytes is not None and
                  len(res.stdout.encode("utf-8")) != expected_bytes))
    if not needs_oid and max_bytes is None and "\n" in res.stdout:
        needs_oid = (layout.commondir / "objects").is_dir()
    if needs_oid:
        blob_oid = lookup_oid(ref, norm)
    return verify_and_decode_blob_text(res.stdout,
                                       norm,
                                       blob_oid=blob_oid,
                                       layout=layout,
                                       encoding_errors=encoding_errors,
                                       max_bytes=max_bytes)


def resolve_empty_tree_oid(
    repo_root: Path | str,
    *,
    git_service: GitService | None = None,
    object_format: str | None = None,
) -> str:
    """Returns the repository's empty-tree OID (SHA-1 or SHA-256)."""
    if object_format:
        return empty_tree_oid(object_format)
    if git_service is not None:
        res = git_service.run_git(["hash-object", "-t", "tree", "/dev/null"],
                                  cwd=repo_root)
        oid = res.stdout.strip()
        if res.returncode == 0 and is_commit_oid(oid):
            return oid
        fmt = git_service.get_config("extensions.objectformat", cwd=repo_root)
        if fmt:
            return empty_tree_oid(fmt)
    try:
        fmt = detect_repo_object_format(discover_worktree_layout(repo_root))
    except GitRefSnapshotError:
        fmt = "sha1"
    return empty_tree_oid(fmt)


def resolve_commit_oid_via_git(
    run_git: GitRunnerFn,
    object_exists: Callable[[str], bool],
    cleaned_ref: str,
) -> str:
    """Resolves a validated revision string to its lowercase commit OID."""
    if is_commit_oid(cleaned_ref):
        low = cleaned_ref.lower()
        if object_exists(f"{low}^{{commit}}"):
            return low
    res = run_git([
        "rev-parse", "--verify", "--quiet", "--end-of-options",
        f"{cleaned_ref}^{{commit}}"
    ])
    oid = res.stdout.strip().lower()
    if not res.ok or not is_commit_oid(oid):
        err = res.stderr.strip() or f"unknown revision {cleaned_ref!r}"
        raise CommitFileProviderError(
            f"Unable to resolve commit {cleaned_ref!r}: {err}",
            error_code="COMMIT_NOT_FOUND")
    return oid


def load_tree_index_via_git(run_git: GitRunnerFn, ref: str) -> TreeIndex:
    """Runs `git ls-tree -r -l -z` and parses a `TreeIndex` for `ref`."""
    res = run_git(["ls-tree", "-r", "-l", "-z", "--end-of-options", ref])
    if not res.ok:
        err = res.stderr.strip() or f"exit {res.returncode}"
        raise CommitFileProviderError(
            f"Failed to list tree for {ref!r}: {err}",
            error_code="LS_TREE_FAILED")
    return parse_ls_tree_z(res.stdout, ref)


__all__ = [
    "GitRunnerFn",
    "check_uncached_blob_size",
    "is_entry_absent_or_non_blob",
    "load_tree_index_via_git",
    "lookup_blob_oid_at_ref",
    "make_git_runner",
    "read_indexed_blob_text",
    "read_uncached_blob_text",
    "resolve_commit_oid_via_git",
    "resolve_empty_tree_oid",
]
