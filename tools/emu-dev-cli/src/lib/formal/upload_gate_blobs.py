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
"""Pure zero-I/O bounded blob normalization and dependency-closure helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from core.errors import FormalGateError
from lib.commit_provider_types import (
    BlobTooLargeError,
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
    TreeDiffEntry,
)
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_spans import parse_unified_diff
from lib.formal.diff_token_normalizer import (
    LanguageTokenNormalizer,
    compare_blobs_for_fast_skip,
)
from lib.formal.normalizer_types import NormalizationFallbackReason
from lib.formal.receipt_b2_exemptions import exemption_blobs_match
from lib.formal.receipt_schema import (
    FormalProofReceipt,
    ReceiptValidationIssue,
)
from lib.formal.state_surface import analyze_state_surface
from lib.formal.upload_gate_chain import (
    get_blob_oid_at,
    is_regular_blob_mode,
    list_commit_diff_entries,
)
from lib.formal.upload_gate_diff import synthesize_unified_diff
from lib.formal.upload_gate_remap import are_carried_exemptions_bound_to_origin
from lib.formal.upload_gate_types import LinePair, UploadGatePolicy

__PURE_ZERO_IO__: Final[bool] = True

BlobComparisonErrorKind = Literal["", "mode", "read", "executable"]


@dataclass(frozen=True)
class BlobComparisonResult:
    """Result of comparing two commit blobs for mode and token equivalence."""

    equivalent: bool
    identical_oid: bool = False
    aligned_line_pairs: tuple[LinePair, ...] = ()
    fallback_reason: NormalizationFallbackReason | None = None
    error_kind: BlobComparisonErrorKind = ""
    detail: str = ""
    origin_text: str | None = None
    candidate_text: str | None = None


def has_mode_mismatch(old_mode: str, new_mode: str) -> str | None:
    """Returns a rejection detail when a Git tree mode is invalid or flips."""
    if not is_regular_blob_mode(old_mode) or not is_regular_blob_mode(new_mode):
        return (f"Non-regular file mode transition {old_mode!r} -> "
                f"{new_mode!r} cannot be normalized.")
    if old_mode and new_mode and old_mode != new_mode:
        return (f"Executable file mode bit changed from {old_mode!r} to "
                f"{new_mode!r}.")
    return None


def read_blob_for_normalizer(
    provider: CommitFileProvider,
    commit_sha: str,
    rel_path: str,
    *,
    max_tokenize_bytes: int,
) -> tuple[str | None, NormalizationFallbackReason | None, str]:
    """Reads a bounded UTF-8 blob strictly for token normalization."""
    try:
        text = provider.read_blob_text(
            commit_sha,
            rel_path,
            max_bytes=max_tokenize_bytes,
            encoding_errors="strict",
        )
    except BlobTooLargeError as exc:
        return None, NormalizationFallbackReason.INPUT_TOO_LARGE, exc.message
    except CommitFileProviderError as exc:
        return None, NormalizationFallbackReason.INVALID_INPUT, exc.message
    if text is None:
        return (None, NormalizationFallbackReason.INVALID_INPUT,
                f"Blob {rel_path!r} is missing at {commit_sha[:12]}.")
    if "\x00" in text:
        return (None, NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                f"Blob {rel_path!r} at {commit_sha[:12]} contains NUL bytes.")
    raw_len = len(text.encode("utf-8"))
    if raw_len > max_tokenize_bytes:
        return (None, NormalizationFallbackReason.INPUT_TOO_LARGE,
                f"Blob {rel_path!r} ({raw_len} bytes) exceeds cap "
                f"{max_tokenize_bytes}.")
    return text, None, ""


def compare_commit_blobs_for_fast_skip(
    provider: CommitFileProvider,
    origin_sha: str,
    candidate_sha: str,
    rel_path: str,
    *,
    old_mode: str = "",
    new_mode: str = "",
    origin_blob_oid: str | None = None,
    candidate_blob_oid: str | None = None,
    max_tokenize_bytes: int,
    normalizer: LanguageTokenNormalizer | None = None,
) -> BlobComparisonResult:
    """Checks Git mode parity, OID equality, and token-normalized equivalence."""
    mode_err = has_mode_mismatch(old_mode, new_mode)
    if mode_err is not None:
        return BlobComparisonResult(
            equivalent=False,
            error_kind="mode",
            detail=mode_err,
        )
    if origin_blob_oid is not None and origin_blob_oid == candidate_blob_oid:
        return BlobComparisonResult(equivalent=True, identical_oid=True)
    o_txt, o_fb, o_err = read_blob_for_normalizer(
        provider,
        origin_sha,
        rel_path,
        max_tokenize_bytes=max_tokenize_bytes,
    )
    c_txt, c_fb, c_err = read_blob_for_normalizer(
        provider,
        candidate_sha,
        rel_path,
        max_tokenize_bytes=max_tokenize_bytes,
    )
    if o_txt is None or c_txt is None:
        return BlobComparisonResult(
            equivalent=False,
            fallback_reason=(o_fb or c_fb or
                             NormalizationFallbackReason.INVALID_INPUT),
            error_kind="read",
            detail=o_err or c_err,
        )
    norm = compare_blobs_for_fast_skip(
        rel_path,
        o_txt,
        c_txt,
        max_bytes=max_tokenize_bytes,
        normalizer=normalizer,
    )
    if norm.fast_skip_allowed:
        return BlobComparisonResult(
            equivalent=True,
            aligned_line_pairs=tuple(norm.aligned_token_line_pairs),
            origin_text=o_txt,
            candidate_text=c_txt,
        )
    return BlobComparisonResult(
        equivalent=False,
        fallback_reason=norm.fallback_reason,
        error_kind="executable",
        detail=f"Executable delta in {rel_path!r}: {norm.fallback_reason}.",
        origin_text=o_txt,
        candidate_text=c_txt,
    )


def are_commit_blobs_mode_and_token_equivalent(
    provider: CommitFileProvider,
    origin_sha: str,
    candidate_sha: str,
    rel_paths: Iterable[str],
    *,
    max_tokenize_bytes: int,
    normalizer: LanguageTokenNormalizer | None = None,
) -> bool:
    """Returns True iff every path has regular identical mode & token parity."""
    paths = tuple(str(p) for p in rel_paths)
    if not paths:
        return False
    try:
        inter_entries = provider.diff_trees(origin_sha,
                                            candidate_sha,
                                            detect_renames=False)
    except CommitFileProviderError:
        return False
    inter_by_path = {e.path: e for e in inter_entries if e.path}
    for rel_str in paths:
        entry = inter_by_path.get(rel_str)
        if entry is not None and entry.status != "M":
            return False
        cmp = compare_commit_blobs_for_fast_skip(
            provider,
            origin_sha,
            candidate_sha,
            rel_str,
            old_mode=entry.old_mode if entry is not None else "",
            new_mode=entry.new_mode if entry is not None else "",
            max_tokenize_bytes=max_tokenize_bytes,
            normalizer=normalizer,
        )
        if not cmp.equivalent:
            return False
    return True


def resolve_stateful_deps(
    provider: CommitFileProvider,
    commit_sha: str,
    seed_paths: Iterable[str],
    policy: UploadGatePolicy,
) -> frozenset[str]:
    """Resolves bounded transitive dependency paths under `policy` caps."""
    seeds = tuple(seed_paths)
    if not seeds:
        return frozenset()
    return provider.stateful_dependency_paths(
        commit_sha,
        seeds,
        max_hops=policy.max_hops,
        max_package_siblings=policy.max_package_siblings,
        include_cap_marker=True,
        max_blob_bytes=policy.max_blob_bytes,
    )


def _screen_uncovered_stateful_paths(
    loaded: FormalProofReceipt,
    entries: Sequence[TreeDiffEntry],
    *,
    clean_sha: str,
    base_for_diff: str | None,
    commit_provider: CommitFileProvider,
    policy: UploadGatePolicy,
) -> tuple[str, ...] | None:
    """Returns stateful changed paths missing from `loaded.coverage_map`."""
    covered = set(loaded.coverage_map.files)
    uncovered = sorted(
        {e.path for e in entries if e.path and e.path not in covered})
    if not uncovered:
        return None
    raw_unc = synthesize_unified_diff(
        commit_provider,
        base_for_diff,
        clean_sha,
        entries,
        max_bytes=policy.max_tokenize_bytes,
        only_paths=uncovered,
    )
    surf = analyze_state_surface(
        raw_unc,
        commit_file_provider=commit_provider,
        commit_sha=clean_sha,
        boundary=policy.boundary,
        max_tokenize_bytes=policy.max_tokenize_bytes,
    )
    if not surf.requires_formal_receipt:
        return None
    return tuple(sorted(surf.stateful_files))


def prepare_receipt_diff_and_uncovered(
    loaded: FormalProofReceipt,
    *,
    clean_sha: str,
    base_for_diff: str | None,
    commit_provider: CommitFileProvider | None,
    diff_entries: Sequence[TreeDiffEntry] | None,
    diffs_by_file: Mapping[str, FileDiffLineSpans] | None,
    policy: UploadGatePolicy,
) -> tuple[
        Sequence[TreeDiffEntry] | None,
        Mapping[str, FileDiffLineSpans] | None,
        tuple[str, ...] | None,
        ReceiptValidationIssue | None,
]:
    """Resolves commit diff spans and screens uncovered paths for state."""
    if commit_provider is None or loaded.commit_sha != clean_sha:
        return diff_entries, diffs_by_file, None, None
    screen_uncovered = (
        loaded.verified_mode not in ("stateless_fast_skip",
                                     "advisory_unverified") or
        (loaded.verified_mode == "stateless_fast_skip" and
         policy.verify_cached_stateless_against_diff))
    eff_entries = diff_entries
    try:
        if eff_entries is None and (bool(loaded.coverage_map.files) or
                                    screen_uncovered):
            eff_entries = list_commit_diff_entries(
                commit_provider,
                clean_sha,
                base_for_diff,
                detect_renames=policy.detect_renames,
            )
        eff_diffs = diffs_by_file
        if (eff_diffs is None and loaded.coverage_map.files and
                eff_entries is not None):
            raw_diff = synthesize_unified_diff(
                commit_provider,
                base_for_diff,
                clean_sha,
                eff_entries,
                max_bytes=policy.max_blob_bytes,
                only_paths=loaded.coverage_map.files,
            )
            eff_diffs = (parse_unified_diff(raw_diff)
                         if raw_diff.strip() else {})
        req_stateful: tuple[str, ...] | None = None
        if screen_uncovered and eff_entries is not None:
            req_stateful = _screen_uncovered_stateful_paths(
                loaded,
                eff_entries,
                clean_sha=clean_sha,
                base_for_diff=base_for_diff,
                commit_provider=commit_provider,
                policy=policy,
            )
    except (CommitFileProviderError, FormalGateError) as exc:
        fix = exc.remediation or "Ensure commit/parent objects are readable."
        return None, diffs_by_file, None, ReceiptValidationIssue(
            code="DIFF_VERIFICATION_ERROR",
            message=(f"Unable to verify commit diff for {clean_sha[:12]}: "
                     f"{exc.message}"),
            remediation=fix,
            details={
                "commit_sha": clean_sha,
                "cause_code": exc.error_code,
            },
        )
    return eff_entries, eff_diffs, req_stateful, None


def _compare_tree_blob_pair(
    provider: CommitFileProvider,
    origin_sha: str,
    candidate_sha: str,
    rel_path: str,
    *,
    max_tokenize_bytes: int,
    normalizer: LanguageTokenNormalizer | None,
    identical_text_max_bytes: int | None,
    allow_both_missing: bool = False,
) -> BlobComparisonResult | None:
    """Returns the blob comparison iff `rel_path` is token-equivalent.

    An OID-identical blob is read (once) only when `identical_text_max_bytes`
    is set, so callers needing exact line text get it on both sides.
    """
    try:
        entries = provider.diff_trees(
            origin_sha, candidate_sha, detect_renames=False)
        # Blob OIDs let an unchanged blob pass on identity instead of being
        # re-read under the `max_tokenize_bytes` cap.
        origin_oid = get_blob_oid_at(provider, origin_sha, rel_path)
        candidate_oid = get_blob_oid_at(provider, candidate_sha, rel_path)
    except CommitFileProviderError:
        return None
    entry = next((e for e in entries if e.path == rel_path), None)
    if entry is not None and entry.status != "M":
        return None
    if origin_oid is None and candidate_oid is None and entry is None:
        return (BlobComparisonResult(equivalent=True, identical_oid=True)
                if allow_both_missing else None)
    cmp = compare_commit_blobs_for_fast_skip(
        provider, origin_sha, candidate_sha, rel_path,
        old_mode=entry.old_mode if entry is not None else "",
        new_mode=entry.new_mode if entry is not None else "",
        origin_blob_oid=origin_oid, candidate_blob_oid=candidate_oid,
        max_tokenize_bytes=max_tokenize_bytes, normalizer=normalizer)
    if not cmp.equivalent:
        return None
    if not cmp.identical_oid or identical_text_max_bytes is None:
        return cmp
    try:
        text = provider.read_blob_text(
            origin_sha, rel_path, max_bytes=identical_text_max_bytes)
    except CommitFileProviderError:
        return None
    return replace(cmp, origin_text=text, candidate_text=text)


def is_b2_exemption_drift_token_equivalent(
    receipt: FormalProofReceipt,
    origin: FormalProofReceipt,
    rel_path: str,
    provider: CommitFileProvider,
    *,
    max_tokenize_bytes: int,
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
    normalizer: LanguageTokenNormalizer | None = None,
) -> bool:
    """Returns True iff `rel_path` exemption drift is comment/shift-only.

    Requires token-equivalent blobs, unchanged exempted hunk lines, and carried
    exemptions still bound to the origin hunks they were approved for.
    """
    od = origin.coverage_map.dispositions.get(rel_path)
    cd = receipt.coverage_map.dispositions.get(rel_path)
    if od is None or cd is None:
        return False
    # Exact line checks only need blob text when origin exempted a hunk.
    text_cap = max_blob_bytes if od.exemptions else None
    post = _compare_tree_blob_pair(
        provider, origin.commit_sha, receipt.commit_sha, rel_path,
        max_tokenize_bytes=max_tokenize_bytes, normalizer=normalizer,
        identical_text_max_bytes=text_cap,
        allow_both_missing=od.is_file_deletion)
    if post is None:
        return False
    rebased = origin.parent_sha != receipt.parent_sha
    pre: BlobComparisonResult | None
    if not rebased:
        # Both commits share one parent, hence one identical pre-image.
        pre = BlobComparisonResult(equivalent=True, identical_oid=True)
    elif origin.parent_sha is None or receipt.parent_sha is None:
        pre = None
    else:
        allow_missing_pre = not any(
            h.pre_removed_lines for h in od.stateful_hunks)
        pre = _compare_tree_blob_pair(
            provider, origin.parent_sha, receipt.parent_sha,
            od.old_path or rel_path,
            max_tokenize_bytes=max_tokenize_bytes, normalizer=normalizer,
            identical_text_max_bytes=text_cap,
            allow_both_missing=allow_missing_pre)
    if pre is None:
        return False
    post_pairs = post.aligned_line_pairs or None
    pre_pairs = pre.aligned_line_pairs or None
    exempted_lines_unchanged = exemption_blobs_match(
        od, post.origin_text, post.candidate_text, rebased=rebased,
        orig_pre=pre.origin_text, cand_pre=pre.candidate_text,
        post_line_pairs=post_pairs, pre_line_pairs=pre_pairs)
    return exempted_lines_unchanged and are_carried_exemptions_bound_to_origin(
        od, cd, post_pairs=post_pairs, pre_pairs=pre_pairs)


__all__ = [
    "BlobComparisonErrorKind",
    "BlobComparisonResult",
    "are_commit_blobs_mode_and_token_equivalent",
    "compare_commit_blobs_for_fast_skip",
    "has_mode_mismatch",
    "is_b2_exemption_drift_token_equivalent",
    "prepare_receipt_diff_and_uncovered",
    "read_blob_for_normalizer",
    "resolve_stateful_deps",
]
