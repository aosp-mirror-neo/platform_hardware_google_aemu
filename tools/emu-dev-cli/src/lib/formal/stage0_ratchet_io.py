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
"""`CommitFileProvider` blob hydration helpers for Stage 0 ratchet checks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final, Protocol, runtime_checkable

from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
    WORKING_TREE_REF,
)
from lib.formal.policy_ast_eval import extract_manifest_globs
from lib.formal.policy_ast_types import (
    ARCH_POLICIES_REL_PATH,
    BUILD_BAZEL_REL_PATH,
    COMMIT_MSG_FILE,
    MANIFEST_REL_PATH,
    RatchetDiffSnapshot,
    RatchetViolation,
    TOOL_MOUNT_PREFIXES,
    detect_tool_mount_prefix,
    normalize_tool_rel_path,
)
from lib.formal.stage0_ratchet_paths import (
    extract_retired_paths_from_texts as extract_retired_paths_from_texts,
    extract_retired_paths_with_errors as extract_retired_paths_with_errors,
    find_by_norm as find_by_norm,
    is_non_test_python as is_non_test_python,
    needs_blob_read,
)


@runtime_checkable
class _SingleCommitDiffProvider(Protocol):
    """Protocol capability check for single-commit diff providers."""

    def diff_commit(
        self,
        commit_sha: str,
        *,
        detect_renames: bool = True,
        detect_copies: bool = False,
    ) -> tuple[TreeDiffEntry, ...]:
        ...


_TOOL_ANCHOR_PATHS: tuple[tuple[str, str], ...] = tuple(
    (prefix, f"{prefix}{anchor}")
    for prefix in TOOL_MOUNT_PREFIXES
    for anchor in (ARCH_POLICIES_REL_PATH, BUILD_BAZEL_REL_PATH))


def _safe_read_image(
    provider: CommitFileProvider,
    commit_sha: str,
    rel_path: str,
    *,
    is_pre: bool,
    verb: str = "read",
    fix: str = "Verify the blob is accessible and under the size limit.",
) -> tuple[str | None, RatchetViolation | None]:
    try:
        text = (provider.read_pre_image(
            commit_sha, rel_path, encoding_errors="replace")
                if is_pre else provider.read_post_image(
                    commit_sha, rel_path, encoding_errors="replace"))
        return text, None
    except CommitFileProviderError as exc:
        lbl = "pre-image" if is_pre else "post-image"
        return None, RatchetViolation(
            "RATCHET_PROVIDER_ERROR",
            rel_path,
            1,
            f"Unable to {verb} {lbl} `{rel_path}` at `{commit_sha}`: {exc}.",
            fix,
            side="PARENT" if is_pre else None)


def _root_commit_prefix(
    provider: CommitFileProvider,
    commit_sha: str,
) -> tuple[str | None, RatchetViolation | None]:
    for prefix, rel in _TOOL_ANCHOR_PATHS:
        try:
            exists = provider.file_exists(commit_sha, rel)
        except CommitFileProviderError as exc:
            return None, RatchetViolation(
                "RATCHET_PROVIDER_ERROR", rel, 1,
                f"Unable to probe `{rel}` at `{commit_sha}`: {exc}.",
                "Verify the repository object database is accessible.")
        if exists:
            return prefix, None
    return None, None


def _detect_commit_mount_prefix(
    provider: CommitFileProvider,
    commit_sha: str,
    entries: Sequence[TreeDiffEntry],
) -> tuple[str, RatchetViolation | None]:
    # Probe every candidate root so an anchor committed earlier under a second
    # prefix fails closed instead of winning the probe order.
    hits: list[str] = []
    tool_texts: list[str | None] = []
    for prefix, rel in (*_TOOL_ANCHOR_PATHS, ("", ARCH_POLICIES_REL_PATH)):
        txt, err = _safe_read_image(
            provider, commit_sha, rel, is_pre=True, verb="probe",
            fix="Verify the repository object database is accessible.")
        if err is not None:
            return "", err
        if prefix:
            tool_texts.append(txt)
        if txt and prefix not in hits:
            hits.append(prefix)
    if len(hits) > 1:
        found = ", ".join(repr(h) for h in hits)
        return "", RatchetViolation(
            "RATCHET_MOUNT_PREFIX_AMBIGUOUS", COMMIT_MSG_FILE, 1,
            f"Pre-image of `{commit_sha}` has `emu-dev-cli` anchors under "
            f"{len(hits)} mount prefixes ({found}); expected exactly one.",
            "Remove the stray `src/core/architecture_policies.py` or "
            "`BUILD.bazel` copy so exactly one mount prefix remains.")
    if hits:
        return hits[0], None
    # `read_pre_image` returns `""` on parentless root commits vs `None` when
    # a file is absent from an existing parent commit.
    if tool_texts and all(t == "" for t in tool_texts):
        root_prefix, err = _root_commit_prefix(provider, commit_sha)
        if err is not None or root_prefix is not None:
            return root_prefix or "", err
    non_added = [
        p for e in entries if e.status not in ("A", "C")
        for p in (e.old_path, e.new_path) if p
    ]
    return detect_tool_mount_prefix(non_added), None


def _load_diff_entries(
    provider: CommitFileProvider,
    commit_sha: str,
    explicit: Sequence[TreeDiffEntry] | None,
) -> tuple[tuple[TreeDiffEntry, ...], RatchetViolation | None]:
    if explicit is not None:
        return tuple(explicit), None
    if commit_sha == WORKING_TREE_REF:
        return (), None
    try:
        if isinstance(provider, _SingleCommitDiffProvider):
            return provider.diff_commit(commit_sha, detect_renames=True), None
        git_prov = getattr(provider, "git_provider", None)
        if isinstance(git_prov, _SingleCommitDiffProvider):
            return git_prov.diff_commit(commit_sha, detect_renames=True), None
        return provider.diff_trees(
            f"{commit_sha}~1", commit_sha, detect_renames=True), None
    except CommitFileProviderError as exc:
        return (), RatchetViolation(
            "RATCHET_PROVIDER_ERROR", COMMIT_MSG_FILE, 1,
            f"Failed to diff `{commit_sha}` for monotonic ratchet audit: "
            f"{exc}.",
            "Ensure commit history is unshallowed and linear (non-merge) "
            "before running Stage 0 checks.")


def _hydrate_entry_blob(
    provider: CommitFileProvider,
    commit_sha: str,
    rel_path: str,
    *,
    is_pre: bool,
    status: str,
    require_blob: bool,
    texts: dict[str, str],
    errors: list[RatchetViolation],
) -> None:
    txt, err = _safe_read_image(
        provider, commit_sha, rel_path, is_pre=is_pre)
    if err is not None:
        errors.append(err)
        return
    if txt is not None:
        texts[rel_path] = txt
        return
    if not require_blob:
        return
    lbl = "pre-image" if is_pre else "post-image"
    errors.append(
        RatchetViolation(
            "RATCHET_PROVIDER_ERROR", rel_path, 1,
            f"Missing {lbl} blob `{rel_path}` at `{commit_sha}` "
            f"(status={status!r}).",
            "Verify diff entries match the commit tree and blob.",
            side="PARENT" if is_pre else None))


_NON_REGULAR_MODES: Final[frozenset[str]] = frozenset({"120000", "160000"})


def _is_non_regular_replacement(entry: TreeDiffEntry) -> bool:
    return (entry.status == "T" and entry.old_mode not in _NON_REGULAR_MODES
            and entry.new_mode in _NON_REGULAR_MODES)


def _hydrate_changed_entries(
    provider: CommitFileProvider,
    commit_sha: str,
    entries: Sequence[TreeDiffEntry],
    mount_prefix: str,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], set[str],
           list[RatchetViolation]]:
    pre_texts: dict[str, str] = {}
    post_texts: dict[str, str] = {}
    renamed: dict[str, str] = {}
    deleted: set[str] = set()
    read_errors: list[RatchetViolation] = []
    for entry in entries:
        # Copies ("C") leave `old_path` intact in post-image; additions ("A")
        # introduce new files and cannot weaken a pre-existing ratchet.
        if entry.status in ("A", "C"):
            continue
        old_p = entry.old_path or entry.new_path
        new_p = entry.new_path
        if (entry.status == "D" or _is_non_regular_replacement(entry)) and old_p:
            deleted.add(old_p)
        elif entry.status == "R" and old_p and new_p and old_p != new_p:
            renamed[old_p] = new_p
        if not needs_blob_read(old_p, new_p, mount_prefix):
            continue
        if old_p is not None and entry.old_mode not in _NON_REGULAR_MODES:
            _hydrate_entry_blob(
                provider, commit_sha, old_p, is_pre=True, status=entry.status,
                require_blob=True,
                texts=pre_texts, errors=read_errors)
        if (entry.status != "D" and new_p is not None
                and entry.new_mode not in _NON_REGULAR_MODES):
            _hydrate_entry_blob(
                provider, commit_sha, new_p, is_pre=False, status=entry.status,
                require_blob=entry.status in ("M", "R", "T"),
                texts=post_texts, errors=read_errors)
    return pre_texts, post_texts, renamed, deleted, read_errors


def _read_anchor_or_error(
    provider: CommitFileProvider,
    commit_sha: str,
    texts: Mapping[str, str],
    rel_path: str,
    mount_prefix: str,
    *,
    is_pre: bool,
    errors: list[RatchetViolation],
) -> tuple[str, str | None]:
    hit = find_by_norm(texts, rel_path, mount_prefix=mount_prefix)
    if hit is not None:
        return hit[0], hit[1]
    full_path = f"{mount_prefix}{rel_path}"
    txt, err = _safe_read_image(
        provider, commit_sha, full_path, is_pre=is_pre)
    if err is not None:
        errors.append(err)
        return full_path, None
    return full_path, txt


def _load_delete_rename_context(
    provider: CommitFileProvider,
    commit_sha: str,
    pre_texts: Mapping[str, str],
    post_texts: Mapping[str, str],
    mount_prefix: str,
) -> tuple[frozenset[str], frozenset[str], list[RatchetViolation]]:
    errs: list[RatchetViolation] = []
    pol_in_post = find_by_norm(
        post_texts, ARCH_POLICIES_REL_PATH, mount_prefix=mount_prefix)
    man_in_post = find_by_norm(
        post_texts, MANIFEST_REL_PATH, mount_prefix=mount_prefix)
    man_in_pre = find_by_norm(
        pre_texts, MANIFEST_REL_PATH, mount_prefix=mount_prefix)
    pol_path, pol_text = _read_anchor_or_error(
        provider, commit_sha, post_texts, ARCH_POLICIES_REL_PATH, mount_prefix,
        is_pre=False, errors=errs)
    man_post_path, man_post_text = _read_anchor_or_error(
        provider, commit_sha, post_texts, MANIFEST_REL_PATH, mount_prefix,
        is_pre=False, errors=errs)
    man_pre_path, man_pre_text = _read_anchor_or_error(
        provider, commit_sha, pre_texts, MANIFEST_REL_PATH, mount_prefix,
        is_pre=True, errors=errs)
    boundary: set[str] = set()
    man_pre_res = None
    if man_pre_text is not None:
        man_pre_res = extract_manifest_globs(man_pre_text, filename=man_pre_path)
        if man_pre_res.errors and man_in_post is None:
            errs.extend(
                RatchetViolation(
                    "RATCHET_MANIFEST_PARSE_ERROR", man_pre_path, e.lineno,
                    f"Unreadable pre-image manifest constant `{e.binding}` in "
                    f"`{man_pre_path}`: {e.message}.",
                    "Keep `manifest.py` constants as pure literal AST.",
                    side="PARENT") for e in man_pre_res.errors)
        boundary.update(
            man_pre_res.globs.get("VERIFIER_SELF_MODIFICATION_GLOBS", ()))
    reuse_pre_man = (
        man_pre_res is not None and man_in_pre is None and man_in_post is None
        and man_post_text == man_pre_text)
    retired, ret_errs = extract_retired_paths_with_errors(
        pol_text if pol_in_post is None else None,
        None if (man_in_post is not None or reuse_pre_man) else man_post_text,
        policy_path=pol_path, manifest_path=man_post_path)
    errs.extend(ret_errs)
    if reuse_pre_man and man_pre_res is not None:
        retired = retired | frozenset(
            normalize_tool_rel_path(x)
            for x in man_pre_res.globs.get("RETIRED_PATHS", ()))
    if pol_in_post is not None or man_in_post is not None:
        changed_ret = extract_retired_paths_from_texts(
            pol_in_post[1] if pol_in_post else None,
            man_in_post[1] if man_in_post else None)
        retired = retired | changed_ret
    return frozenset(boundary), retired, errs


def load_commit_ratchet_snapshot(
    provider: CommitFileProvider,
    commit_sha: str,
    *,
    diff_entries: Sequence[TreeDiffEntry] | None = None,
) -> tuple[RatchetDiffSnapshot | None, tuple[RatchetViolation, ...]]:
    """Loads pre/post text blobs for changed entries in a single commit.

    Args:
        provider: Commit blob/tree diff provider backed by Git or the working tree.
        commit_sha: Commit SHA or `WORKING_TREE_REF` to inspect.
        diff_entries: Optional pre-computed `commit_sha~1..commit_sha` tree diff
            entries. Required when `commit_sha` is `WORKING_TREE_REF`; otherwise
            queried from `provider`.

    Returns:
        A `(snapshot, violations)` pair:
        - `(None, ())` when there is nothing to compare (including
          `WORKING_TREE_REF` without `diff_entries`, or an empty diff).
        - `(None, violations)` when diffing, mount-prefix probing, blob reading,
          or delete/rename context parsing fails closed (`violations` non-empty).
        - `(snapshot, ())` with `renamed_paths` and `deleted_paths` holding
          unstripped repository-relative paths across the commit (callers
          filter and strip them against `snapshot.tool_mount_prefix`).
    """
    entries, err_v = _load_diff_entries(provider, commit_sha, diff_entries)
    if err_v is not None:
        return None, (err_v,)
    if not entries:
        return None, ()
    prefix, probe_err = _detect_commit_mount_prefix(
        provider, commit_sha, entries)
    if probe_err is not None:
        return None, (probe_err,)
    pre_texts, post_texts, renamed, deleted, read_errors = (
        _hydrate_changed_entries(provider, commit_sha, entries, prefix))
    if read_errors:
        return None, tuple(read_errors)
    boundary_globs: frozenset[str] = frozenset()
    extra_retired: frozenset[str] = frozenset()
    if any(e.status in ("D", "R") or _is_non_regular_replacement(e) for e in entries):
        boundary_globs, extra_retired, ctx_errs = _load_delete_rename_context(
            provider, commit_sha, pre_texts, post_texts, prefix)
        if ctx_errs:
            return None, tuple(ctx_errs)
    snap = RatchetDiffSnapshot(
        pre_texts=pre_texts,
        post_texts=post_texts,
        renamed_paths=renamed,
        deleted_paths=frozenset(deleted),
        protected_boundary_globs=boundary_globs,
        extra_retired_paths=extra_retired,
        tool_mount_prefix=prefix,
    )
    return snap, ()


__all__ = [
    "extract_retired_paths_from_texts",
    "extract_retired_paths_with_errors",
    "find_by_norm",
    "is_non_test_python",
    "load_commit_ratchet_snapshot",
]
