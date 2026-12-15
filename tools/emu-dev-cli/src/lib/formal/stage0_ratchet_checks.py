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
"""Stage 0 monotonic ratchet comparator and test-skip/sleep entrypoint."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set as AbstractSet
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from lib.commit_file_provider import (
    CommitFileProvider,
    CommitFileProviderError,
    TreeDiffEntry,
    glob_match_posix,
)
from lib.formal.build_bazel_anchors import compare_build_bazel_anchors
from lib.formal.marker_ratchet_compare import (
    check_boundary_deletions,
    check_python_module_markers,
    compare_manifest_ast,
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
    normalize_posix_rel_path,
    normalize_tool_rel_path,
    strip_tool_mount_prefix,
)
from lib.formal.policy_ratchet_compare import compare_architecture_policies
from lib.formal.skip_sleep_guardrails import (
    TEST_SKIP_BLOCKING_CODE,
    TEST_SLEEP_ADVISORY_CODE,
    is_test_path,
    scan_test_skip_and_sleep_entries,
)
from lib.formal.stage0_ratchet_io import (
    extract_retired_paths_with_errors,
    find_by_norm,
    load_commit_ratchet_snapshot,
)
from lib.formal.stage0_tree_checks_io import (
    read_repo_file_text,
    require_commit_sha,
)

__GATE_CLOSURE_ENTRYPOINT__: Final[bool] = True

# Intentionally excludes `BUILD.bazel` because `aemu` and superproject checkouts
# carry a top-level `BUILD.bazel` alongside `tools/emu-dev-cli/`.
_STANDALONE_ROOT_ANCHORS: Final[frozenset[str]] = frozenset({
    ARCH_POLICIES_REL_PATH,
    MANIFEST_REL_PATH,
})


def _resolve_mount_prefix(
    snapshot: RatchetDiffSnapshot,
) -> tuple[str, RatchetViolation | None]:
    if snapshot.tool_mount_prefix is not None:
        return snapshot.tool_mount_prefix, None
    pre_norms = tuple(
        normalize_posix_rel_path(p)
        for p in (
            *snapshot.pre_texts.keys(),
            *snapshot.deleted_paths,
            *snapshot.renamed_paths.keys(),
        ) if p)
    hits = [
        prefix for prefix in TOOL_MOUNT_PREFIXES
        if any(n.startswith(prefix) for n in pre_norms)
    ]
    if any(n in _STANDALONE_ROOT_ANCHORS for n in pre_norms):
        hits.append("")
    if len(hits) > 1:
        found = ", ".join(repr(h) for h in hits)
        return "", RatchetViolation(
            "RATCHET_MOUNT_PREFIX_AMBIGUOUS", COMMIT_MSG_FILE, 1,
            f"Pre-image snapshot spans {len(hits)} tool mount prefixes "
            f"({found}); expected at most one.",
            "Set `tool_mount_prefix` explicitly or scope snapshot pre-image "
            "paths to a single `emu-dev-cli` mount root.")
    return (hits[0] if hits else ""), None


def _index_mounted_paths(
    texts: Mapping[str, str],
    mount_prefix: str,
    side_label: str,
    out: list[RatchetViolation],
) -> dict[str, str]:
    """Maps normalized tool-relative path -> raw path, catching collisions."""
    mapped: dict[str, str] = {}
    for raw_p in sorted(texts):
        norm = strip_tool_mount_prefix(raw_p, mount_prefix)
        if norm is None:
            continue
        if norm in mapped:
            out.append(
                RatchetViolation(
                    "RATCHET_PATH_COLLISION", raw_p, 1,
                    f"Colliding normalized {side_label} paths "
                    f"`{mapped[norm]}` and `{raw_p}` both map to `{norm}`.",
                    "Avoid duplicate/aliasing path forms within one commit.",
                    side="PARENT" if side_label == "pre-image" else None))
            continue
        mapped[norm] = raw_p
    return mapped


def _check_policy_file(
    snapshot: RatchetDiffSnapshot,
    pre_pol: tuple[str, str] | None,
    post_pol: tuple[str, str] | None,
    mount_prefix: str,
    out: list[RatchetViolation],
) -> None:
    if pre_pol is None:
        return
    if post_pol is None:
        out.append(
            RatchetViolation(
                "RATCHET_CRITICAL_FILE_DELETED", pre_pol[0], 1,
                f"Cannot delete protected policy file `{pre_pol[0]}`.",
                "Restore `src/core/architecture_policies.py`.", side="PARENT"))
    elif pre_pol[1] != post_pol[1]:
        out.extend(
            compare_architecture_policies(
                pre_pol[1], post_pol[1], file_path=post_pol[0],
                renamed_paths=snapshot.renamed_paths,
                deleted_paths=snapshot.deleted_paths,
                mount_prefix=mount_prefix))


def _check_manifest_file(
    snapshot: RatchetDiffSnapshot,
    pre_man: tuple[str, str] | None,
    post_man: tuple[str, str] | None,
    retired: AbstractSet[str],
    mount_prefix: str,
    boundary_globs: set[str],
    out: list[RatchetViolation],
) -> None:
    if pre_man is None:
        return
    pre_m = extract_manifest_globs(pre_man[1], filename=f"pre:{pre_man[0]}")
    boundary_globs.update(pre_m.globs.get("VERIFIER_SELF_MODIFICATION_GLOBS", ()))
    is_mod = post_man is not None and pre_man[1] != post_man[1]
    if pre_m.errors and not is_mod:
        out.extend(
            RatchetViolation(
                "RATCHET_MANIFEST_PARSE_ERROR", pre_man[0], err.lineno,
                f"Unreadable manifest constant `{err.binding}` in "
                f"pre:{pre_man[0]}: {err.message}.",
                "Keep `manifest.py` constants as pure literal AST.",
                side="PARENT") for err in pre_m.errors)
    if post_man is None:
        out.append(
            RatchetViolation(
                "RATCHET_CRITICAL_FILE_DELETED", pre_man[0], 1,
                f"Cannot delete protected manifest file `{pre_man[0]}`.",
                "Restore `src/lib/formal/manifest.py`.", side="PARENT"))
    elif is_mod:
        out.extend(
            compare_manifest_ast(
                pre_man[1], post_man[1], file_path=post_man[0],
                renamed_paths=snapshot.renamed_paths,
                retired_paths_override=retired,
                deleted_paths=snapshot.deleted_paths,
                mount_prefix=mount_prefix))


def _filter_retired_parse_errors(
    ret_errs: Sequence[RatchetViolation],
    *,
    pol_mod: bool,
    post_pol_missing: bool,
    has_pre_man: bool,
) -> list[RatchetViolation]:
    """Deduplicates retired-path parse errors against policy/manifest checks."""
    filtered: list[RatchetViolation] = []
    for err_v in ret_errs:
        if err_v.code == "RATCHET_POLICY_PARSE_ERROR" and pol_mod:
            continue
        if err_v.code == "RATCHET_POLICY_PARSE_ERROR" and post_pol_missing:
            filtered.append(replace(err_v, side="PARENT"))
            continue
        if err_v.code == "RATCHET_MANIFEST_PARSE_ERROR" and has_pre_man:
            continue
        filtered.append(err_v)
    return filtered


def anchor_stage0_ratchet_finding(
    cand: dict[str, Any],
    path: str,
    post: AbstractSet[int],
    pre: AbstractSet[int],
) -> None:
    """Anchors a blocking `RATCHET_*` finding onto diff hunks or `/COMMIT_MSG`.

    Args:
        cand: Stage 0 finding dict mutated in place (`line`, `side`, `file`,
            and `message`).
        path: Original finding file path prefixed onto `message` on fallback.
        post: Changed post-image (`REVISION`) line numbers for `path`.
        pre: Removed pre-image (`PARENT`) line numbers for `path`.

    Returns:
        None. `PARENT` findings prefer `pre` then `post`; post-image findings
        prefer `post` then `pre`; empty pools re-anchor to `/COMMIT_MSG:1`.
    """
    side = cand.get("side")
    line_num = int(cand["line"])
    pool = (pre if side == "PARENT" else post) or post or pre
    if pool:
        cand["line"] = min(pool, key=lambda ln: (abs(ln - line_num), ln))
        if (side == "PARENT" and pre) or (not post and pre):
            cand["side"] = "PARENT"
        else:
            cand.pop("side", None)
        return
    cand["file"] = COMMIT_MSG_FILE
    cand["line"] = 1
    cand.pop("side", None)
    msg = str(cand.get("message") or "")
    if path and path not in msg:
        cand["message"] = f"[{path}] {msg}"


def compare_ratchet_snapshots(
    snapshot: RatchetDiffSnapshot,
) -> tuple[RatchetViolation, ...]:
    """Runs all monotonic AST ratchet checks on an in-memory snapshot.

    Args:
        snapshot: Pre/post text snapshot whose `renamed_paths` and
            `deleted_paths` hold unstripped repo-relative paths filtered
            against `tool_mount_prefix`.

    Returns:
        Tuple of blocking `RatchetViolation` items, failing closed with
        `RATCHET_MOUNT_PREFIX_AMBIGUOUS` when pre-image paths span multiple
        tool mount roots.
    """
    out: list[RatchetViolation] = []
    mount_prefix, mount_err = _resolve_mount_prefix(snapshot)
    if mount_err is not None:
        return (mount_err,)
    _index_mounted_paths(snapshot.pre_texts, mount_prefix, "pre-image", out)
    post_norm_map = _index_mounted_paths(
        snapshot.post_texts, mount_prefix, "post-image", out)
    renamed_raw_by_norm = {
        old_n: new_raw
        for old_raw, new_raw in snapshot.renamed_paths.items()
        if (old_n := strip_tool_mount_prefix(old_raw, mount_prefix)) is not None
    }
    deleted_norm = frozenset(
        norm for p in snapshot.deleted_paths
        if (norm := strip_tool_mount_prefix(p, mount_prefix)) is not None)

    pre_pol = find_by_norm(
        snapshot.pre_texts, ARCH_POLICIES_REL_PATH, mount_prefix=mount_prefix)
    post_pol = find_by_norm(
        snapshot.post_texts, ARCH_POLICIES_REL_PATH, mount_prefix=mount_prefix)
    pre_man = find_by_norm(
        snapshot.pre_texts, MANIFEST_REL_PATH, mount_prefix=mount_prefix)
    post_man = find_by_norm(
        snapshot.post_texts, MANIFEST_REL_PATH, mount_prefix=mount_prefix)
    pol_mod = (pre_pol is not None and post_pol is not None and
               pre_pol[1] != post_pol[1])
    src_pol, src_man = (post_pol or pre_pol), (post_man or pre_man)
    retired_ast, ret_errs = extract_retired_paths_with_errors(
        src_pol[1] if src_pol else None,
        src_man[1] if src_man else None,
        policy_path=src_pol[0] if src_pol else ARCH_POLICIES_REL_PATH,
        manifest_path=src_man[0] if src_man else MANIFEST_REL_PATH,
    )
    out.extend(
        _filter_retired_parse_errors(
            ret_errs, pol_mod=pol_mod, post_pol_missing=(post_pol is None),
            has_pre_man=(pre_man is not None)))
    retired = (
        {normalize_tool_rel_path(p) for p in snapshot.extra_retired_paths}
        | set(retired_ast))
    _check_policy_file(snapshot, pre_pol, post_pol, mount_prefix, out)
    boundary_globs = set(snapshot.protected_boundary_globs)
    _check_manifest_file(
        snapshot, pre_man, post_man, retired, mount_prefix,
        boundary_globs, out)
    pre_bld = find_by_norm(
        snapshot.pre_texts, BUILD_BAZEL_REL_PATH, mount_prefix=mount_prefix)
    post_bld = find_by_norm(
        snapshot.post_texts, BUILD_BAZEL_REL_PATH, mount_prefix=mount_prefix)
    if pre_bld is not None and post_bld is None:
        out.append(
            RatchetViolation(
                "RATCHET_CRITICAL_FILE_DELETED", pre_bld[0], 1,
                f"Cannot delete `{pre_bld[0]}`.", "Restore `BUILD.bazel`.",
                category="build", side="PARENT"))
    elif pre_bld is not None and post_bld is not None and pre_bld[1] != post_bld[1]:
        out.extend(
            compare_build_bazel_anchors(
                pre_bld[1], post_bld[1], file_path=post_bld[0]))
    boundary_hits, emitted_escapes = check_boundary_deletions(
        snapshot, boundary_globs, mount_prefix, retired, glob_match_posix)
    check_python_module_markers(
        snapshot, post_norm_map, renamed_raw_by_norm, deleted_norm, retired,
        mount_prefix, emitted_escapes, out)
    out.extend(boundary_hits)
    return tuple(out)


def compare_commit_ratchets(
    commit_file_provider: CommitFileProvider,
    commit_sha: str,
    *,
    diff_entries: Sequence[TreeDiffEntry] | None = None,
) -> tuple[RatchetViolation, ...]:
    """Loads changed blobs via `CommitFileProvider` and compares ASTs.

    Args:
        commit_file_provider: Commit blob/tree provider for the target repo.
        commit_sha: Non-empty commit SHA or `WORKING_TREE_REF`.
        diff_entries: Optional pre-computed `commit_sha~1..commit_sha` entries.

    Returns:
        Tuple of blocking `RatchetViolation` items, or `()` when clean.

    Raises:
        ValueError: From `require_commit_sha` if `commit_sha` is invalid/empty.
    """
    sha = require_commit_sha(commit_file_provider, commit_sha)
    if sha is None:
        return ()
    snapshot, load_errs = load_commit_ratchet_snapshot(
        commit_file_provider, sha, diff_entries=diff_entries)
    if load_errs:
        return load_errs
    return () if snapshot is None else compare_ratchet_snapshots(snapshot)


def _anchor_line_for_entries(
    finding: dict[str, Any],
    hunk_by_norm: Mapping[str, Sequence[tuple[int, str]]],
    removed_by_norm: Mapping[str, AbstractSet[int]] | None = None,
) -> dict[str, Any]:
    fpath = str(finding.get("file") or "")
    norm_p = normalize_posix_rel_path(fpath)
    entries = hunk_by_norm.get(norm_p) or ()
    post = {ln for ln, txt in entries if txt.startswith("+")} or {
        ln for ln, _ in entries
    }
    pre = set((removed_by_norm or {}).get(norm_p) or ())
    anchored = dict(finding)
    anchor_stage0_ratchet_finding(anchored, fpath, post, pre)
    return anchored


def run_stage0_ratchet_checks(
    hunk_entries: Mapping[str, Sequence[tuple[int, str]]],
    repo_root: Path,
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    allowed_lines_map: Mapping[str, AbstractSet[int]] | None = None,
    diff_entries: Sequence[TreeDiffEntry] | None = None,
    context_lines_by_file: Mapping[str, Mapping[int, str]] | None = None,
    removed_lines_by_file: Mapping[str, AbstractSet[int]] | None = None,
) -> list[dict[str, Any]]:
    """Runs Stage 0 test-skip/sleep scans and monotonic ratchet comparisons.

    Args:
        hunk_entries: Unified diff `(lineno, raw_line)` entries per file path.
        repo_root: Local repository root used when `commit_file_provider` is None.
        commit_file_provider: Optional commit blob provider (paired with `commit_sha`).
        commit_sha: Optional commit SHA (paired with `commit_file_provider`).
        allowed_lines_map: Optional incremental line filter applied only to
            skip/sleep hits (never suppresses `RATCHET_*` findings).
        diff_entries: Optional pre-computed tree diff entries for commit checks.
        context_lines_by_file: Optional unchanged diff context lines per file.
        removed_lines_by_file: Optional `PARENT`-side removed lines per file.

    Returns:
        List of Stage 0 finding dicts (`UNLINKED_TEST_SKIP`, `TEST_SLEEP_ADVISORY`,
        and anchored `RATCHET_*` violations).

    Raises:
        ValueError: From `require_commit_sha` if provider/SHA pairing is invalid.
    """
    sha = require_commit_sha(commit_file_provider, commit_sha)
    hunk_by_norm = {normalize_posix_rel_path(k): v for k, v in hunk_entries.items()}
    allowed_by_norm = (
        {normalize_posix_rel_path(k): v for k, v in allowed_lines_map.items()}
        if allowed_lines_map is not None else None)
    ctx_by_norm = (
        {normalize_posix_rel_path(k): v for k, v in context_lines_by_file.items()}
        if context_lines_by_file else {})
    removed_by_norm = (
        {normalize_posix_rel_path(k): v for k, v in removed_lines_by_file.items()}
        if removed_lines_by_file else None)
    findings: list[dict[str, Any]] = []
    for file_path, entries in hunk_entries.items():
        if not is_test_path(file_path):
            continue
        norm_p = normalize_posix_rel_path(file_path)
        try:
            loaded = read_repo_file_text(
                repo_root, file_path, commit_file_provider=commit_file_provider,
                commit_sha=sha)
        except CommitFileProviderError as exc:
            loaded = None
            findings.append(
                _anchor_line_for_entries(
                    RatchetViolation(
                        "RATCHET_PROVIDER_ERROR",
                        file_path,
                        1,
                        f"Unable to read test file `{file_path}` at "
                        f"`{sha}`: {exc}.",
                        "Verify the commit object and blob are accessible.",
                    ).to_finding_dict(),
                    hunk_by_norm,
                    removed_by_norm=removed_by_norm,
                ))
        hits = scan_test_skip_and_sleep_entries(
            file_path, entries,
            full_text=loaded[1] if loaded is not None else None,
            context_lines=ctx_by_norm.get(norm_p))
        if allowed_by_norm is not None:
            ok = allowed_by_norm.get(norm_p, frozenset())
            hits = [h for h in hits if h.get("line") in ok]
        findings.extend(hits)
    if commit_file_provider is not None and sha is not None:
        for v in compare_commit_ratchets(
                commit_file_provider, sha, diff_entries=diff_entries):
            findings.append(
                _anchor_line_for_entries(
                    v.to_finding_dict(), hunk_by_norm,
                    removed_by_norm=removed_by_norm))
    return findings


__all__ = [
    "ARCH_POLICIES_REL_PATH",
    "BUILD_BAZEL_REL_PATH",
    "MANIFEST_REL_PATH",
    "RatchetDiffSnapshot",
    "RatchetViolation",
    "TEST_SKIP_BLOCKING_CODE",
    "TEST_SLEEP_ADVISORY_CODE",
    "anchor_stage0_ratchet_finding",
    "compare_commit_ratchets",
    "compare_ratchet_snapshots",
    "run_stage0_ratchet_checks",
]
