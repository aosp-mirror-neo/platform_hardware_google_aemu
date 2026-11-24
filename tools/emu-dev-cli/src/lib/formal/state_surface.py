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
"""Pure zero-I/O Stage A 2-ring deterministic state-surface filter."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from lib.commit_provider_types import CommitFileProvider
from lib.formal.anchor_primitives import FormalGateError, split_blob_lines
from lib.formal.anchor_text_verifier import build_stateful_hunk_spans
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_spans import (
    RawHunkLinesMap,
    parse_unified_diff_with_lines,
)
from lib.formal.diff_token_normalizer import (
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
    compare_blobs_for_fast_skip,
    is_supported_normalizer_path,
)
from lib.formal.manifest import (
    ProtectedPackageBoundary,
    default_protected_boundary,
)
from lib.formal.normalizer_validation import validate_max_bytes
from lib.formal.state_surface_companions import BlobPair, SnapshotBlobReader
from lib.formal.state_surface_log_screen import is_pure_log_wording_edit
from lib.formal.state_surface_paths import (
    is_code_or_workflow_path,
    is_test_path,
    is_third_party_or_prebuilt,
    is_workflow_spec_path,
)
from lib.formal.state_surface_rings import evaluate_file_rings
from lib.formal.state_surface_types import (
    DiffTier,
    StateSurfaceFileDecision,
    StateSurfaceVerdict,
    build_state_surface_verdict,
)

__PURE_ZERO_IO__: Final[bool] = True


def _validate_provider_and_sha(
    commit_file_provider: CommitFileProvider | None,
    commit_sha: str | None,
    *,
    require_provider_when_sha: bool,
) -> str | None:
    if commit_file_provider is None:
        if commit_sha is not None and require_provider_when_sha:
            raise ValueError(f"commit_file_provider must be supplied when "
                             f"commit_sha={commit_sha!r} is given.")
        return commit_sha.strip() if isinstance(commit_sha, str) else None
    if not isinstance(commit_sha, str) or not commit_sha.strip():
        raise ValueError(
            "commit_sha must be a non-empty string when commit_file_provider "
            f"is supplied, got {commit_sha!r}.")
    return commit_sha.strip()


def _resolve_step5_normalizer(
    span: FileDiffLineSpans,
    canonical_path: str,
    pair: BlobPair,
    *,
    max_bytes: int,
) -> tuple[bool, NormalizationFallbackReason | None]:
    """Runs Step-5 token normalizer; returns `(fast_skip, fallback_reason)`."""
    if pair.oversize_blob:
        return (False, NormalizationFallbackReason.INPUT_TOO_LARGE)
    if pair.read_error or span.is_binary:
        return (False, NormalizationFallbackReason.INVALID_INPUT)
    if ((pair.pre_text is not None and "\x00" in pair.pre_text) or
        (pair.post_text is not None and "\x00" in pair.post_text)):
        return (False, NormalizationFallbackReason.INVALID_INPUT)
    if (pair.pre_text is None or pair.post_text is None or
            not is_supported_normalizer_path(canonical_path)):
        return (False, None)
    norm_res = compare_blobs_for_fast_skip(
        canonical_path,
        pair.pre_text,
        pair.post_text,
        max_bytes=max_bytes,
    )
    if norm_res.fast_skip_allowed:
        return (True, None)
    return (False, norm_res.fallback_reason)


def _make_self_mod_decision(
    span: FileDiffLineSpans,
    canonical_path: str,
    *,
    fallback_reason: NormalizationFallbackReason | None = None,
) -> StateSurfaceFileDecision:
    """Builds a fail-closed `verifier_self_modification` decision."""
    return StateSurfaceFileDecision(
        rel_path=canonical_path,
        disposition="verifier_self_modification",
        verifier_self_modification=True,
        matched_ring="ring2",
        matched_tokens=("verifier_self_modification",),
        stateful_hunks=build_stateful_hunk_spans(span, default_ring="ring2"),
        old_path=span.old_path,
        is_file_deletion=span.is_deletion,
        normalization_fallback_reason=fallback_reason,
        diff_tier="tier_d",
    )


def _fast_skip(
    span: FileDiffLineSpans,
    canonical_path: str,
    reason: str,
    diff_tier: DiffTier,
    *,
    fallback_reason: NormalizationFallbackReason | None = None,
) -> StateSurfaceFileDecision:
    """Builds a `stateless_fast_skip` decision for `_analyze_single_file`."""
    return StateSurfaceFileDecision(
        rel_path=canonical_path,
        disposition="stateless_fast_skip",
        fast_skip_reason=reason,
        old_path=span.old_path,
        is_file_deletion=span.is_deletion,
        normalization_fallback_reason=fallback_reason,
        diff_tier=diff_tier,
    )


def _check_side_hunk_lines(
    blob_text: str | None,
    path: str | None,
    role: str,
    hunk_raw_lines: RawHunkLinesMap,
) -> str:
    if path is None or blob_text is None:
        return ""
    lines = split_blob_lines(blob_text)
    for hunk_idx, raw in sorted(hunk_raw_lines.items()):
        side_map = raw.pre_lines if role == "pre" else raw.post_lines
        for ln, expected in sorted(side_map.items()):
            if ln < 1 or ln > len(lines) or lines[ln - 1] != expected:
                return (f"[DIFF_BLOB_MISMATCH] {role}-image blob for {path!r} "
                        f"disagrees with diff hunk #{hunk_idx} at line {ln}. "
                        "Next step: Regenerate the diff against the matching "
                        "commit SHA.")
    return ""


def _verify_pair_against_hunk_lines(
    pair: BlobPair,
    span: FileDiffLineSpans,
    hunk_raw_lines: RawHunkLinesMap,
) -> BlobPair:
    """Fails closed as `read_error` if blob text disagrees with diff hunks."""
    if pair.oversize_blob or pair.read_error or span.is_binary:
        return pair
    pre_err = _check_side_hunk_lines(pair.pre_text, span.old_path, "pre",
                                     hunk_raw_lines)
    post_err = _check_side_hunk_lines(pair.post_text, span.new_path, "post",
                                      hunk_raw_lines)
    if not pre_err and not post_err:
        return pair
    detail = "; ".join(p for p in (pre_err, post_err) if p)
    return BlobPair(
        pre_text=pair.pre_text,
        post_text=pair.post_text,
        oversize_blob=pair.oversize_blob,
        read_error=True,
        fail_closed_detail=detail,
    )


def _analyze_single_file(
    span: FileDiffLineSpans,
    *,
    hunk_raw_lines: RawHunkLinesMap,
    reader: SnapshotBlobReader,
    boundary: ProtectedPackageBoundary,
    max_tokenize_bytes: int,
) -> StateSurfaceFileDecision:
    """Linear guard-clause pipeline classifying one `FileDiffLineSpans`."""
    canonical_path = span.canonical_path
    old_label = span.old_path or canonical_path

    # Step 1: Subtree-scoped verifier self-modification screen (before filters).
    is_self_mod = (boundary.matches(span.old_path) or
                   boundary.matches(span.new_path))
    is_code_or_wf = (is_code_or_workflow_path(span.old_path) or
                     is_code_or_workflow_path(span.new_path))
    if is_self_mod and not is_code_or_wf:
        return _make_self_mod_decision(span, canonical_path)

    # Step 2: Tier A non-code / non-workflow extension screen.
    if not is_code_or_wf:
        return _fast_skip(span, canonical_path, "non_code_non_workflow_path",
                          "tier_a")

    # Step 3: Pure empty-line-delta screen (never skips `-`, binary, dels,
    # renames, or copies).
    if (not is_self_mod and not span.is_binary and
            not span.pre_removed_lines and not span.post_added_lines and
            not span.is_deletion and not span.is_addition and
            not span.is_rename and not span.is_copy):
        return _fast_skip(span, canonical_path, "empty_line_delta", "tier_a")

    # Step 4: Tier B third_party/prebuilts and non-protected test-only paths.
    non_null_paths = tuple(p for p in (span.old_path, span.new_path) if p)
    if not is_self_mod and all(
            is_third_party_or_prebuilt(p) for p in non_null_paths):
        return _fast_skip(span, canonical_path, "third_party_or_prebuilt",
                          "tier_b")
    if not is_self_mod and all(is_test_path(p) for p in non_null_paths):
        return _fast_skip(span, canonical_path, "test_only_path", "tier_b")

    # Step 5: Full-image token normalizer fast-skip (<= 1 MiB).
    # Moving or copying token-identical stateful code into or out of an
    # exempted test/third_party/prebuilts path alters the production state
    # surface and must fall through to Step 7 rather than fast-skipping.
    pair = _verify_pair_against_hunk_lines(
        reader.read_pair(span.old_path, span.new_path),
        span,
        hunk_raw_lines,
    )
    fast_ok, fallback_reason = _resolve_step5_normalizer(
        span, canonical_path, pair, max_bytes=max_tokenize_bytes)
    crossed_boundary = ((span.is_rename or span.is_copy) and
                        (is_third_party_or_prebuilt(span.old_path) or
                         is_test_path(span.old_path) or
                         is_third_party_or_prebuilt(span.new_path) or
                         is_test_path(span.new_path)))
    if fast_ok and not is_self_mod and not crossed_boundary:
        return _fast_skip(span, canonical_path, "token_normalized_equivalent",
                          "tier_b")

    # Step 6: Pure LOG(...) / UI error-string wording fast-skip (Tier B).
    if (not is_self_mod and not crossed_boundary and not pair.oversize_blob and
            not pair.read_error and is_pure_log_wording_edit(
                rel_path=canonical_path,
                pre_text=pair.pre_text,
                post_text=pair.post_text,
                diff_span=span,
                fallback_reason=fallback_reason,
                max_bytes=max_tokenize_bytes,
            )):
        return _fast_skip(
            span,
            canonical_path,
            "pure_log_or_string_wording",
            "tier_b",
            fallback_reason=fallback_reason,
        )

    # Step 7: Two-ring per-hunk detection + companion/sibling checks.
    is_workflow = (is_workflow_spec_path(span.new_path) or
                   is_workflow_spec_path(span.old_path))
    ring, tokens, companions, stateful_hunks, fail_closed_detail = (
        evaluate_file_rings(
            span,
            canonical_path=canonical_path,
            old_label=old_label,
            is_workflow=is_workflow,
            pair=pair,
            hunk_raw_lines=hunk_raw_lines,
            fallback_reason=fallback_reason,
            reader=reader,
            crossed_boundary=crossed_boundary,
        ))
    if ring != "none":
        return StateSurfaceFileDecision(
            rel_path=canonical_path,
            disposition="stateful",
            verifier_self_modification=is_self_mod,
            matched_ring=ring,
            matched_tokens=tokens,
            stateful_hunks=stateful_hunks,
            old_path=span.old_path,
            is_file_deletion=span.is_deletion,
            normalization_fallback_reason=fallback_reason,
            companion_carrier_paths=companions,
            diff_tier="tier_d",
            fail_closed_detail=fail_closed_detail,
        )

    if is_self_mod:
        return _make_self_mod_decision(span,
                                       canonical_path,
                                       fallback_reason=fallback_reason)

    return StateSurfaceFileDecision(
        rel_path=canonical_path,
        disposition="non_state_code",
        old_path=span.old_path,
        is_file_deletion=span.is_deletion,
        normalization_fallback_reason=fallback_reason,
        diff_tier="tier_c",
    )


def analyze_state_surface(
    diff_text: str,
    *,
    commit_file_provider: CommitFileProvider | None = None,
    commit_sha: str | None = None,
    pre_texts: Mapping[str, str | None] | None = None,
    post_texts: Mapping[str, str | None] | None = None,
    boundary: ProtectedPackageBoundary | None = None,
    max_tokenize_bytes: int = MAX_FULL_TOKENIZE_BYTES,
    strict_diff: bool = True,
    require_provider_when_sha: bool = True,
) -> StateSurfaceVerdict:
    """Runs Stage A 2-ring state-surface filter over a unified commit diff.

    Evaluates each changed file through a deterministic 7-step pipeline
    (protected verifier boundary, non-code/empty-delta screens, vendored/test
    screens, full-blob token normalization, pure log-wording screening, and
    two-ring hunk/companion analysis).

    When `commit_file_provider`, `pre_texts`, and `post_texts` are all `None`
    (diff-only mode), Steps 5-6 full-blob normalizers are skipped and Step 7
    evaluates Ring-1/Ring-2 signals solely against captured `HunkRawLines`
    without full-file state-carrier or companion/sibling header resolution;
    Ring-2 edits whose state carrier lives outside the diff hunk will not be
    promoted to `stateful` in diff-only mode.

    Args:
        diff_text: UTF-8 unified diff text to analyze.
        commit_file_provider: Optional `CommitFileProvider` used to read
            pre/post blobs and companion/sibling carriers at `commit_sha`.
        commit_sha: Target commit SHA (or `WORKING_TREE_REF`); required to be
            non-empty whenever `commit_file_provider` is supplied.
        pre_texts: Optional `{rel_path: text}` pre-image blob overrides. When
            supplied, key hits take precedence over `commit_file_provider`;
            `None` entries or missing non-null diff paths fail closed when a
            blob source is active.
        post_texts: Optional `{rel_path: text}` post-image blob overrides,
            following the same precedence and fail-closed rules as `pre_texts`.
        boundary: Optional `ProtectedPackageBoundary` overriding
            `default_protected_boundary()`.
        max_tokenize_bytes: Maximum UTF-8 byte ceiling for full-blob reads and
            normalization (defaults to `MAX_FULL_TOKENIZE_BYTES`, 1 MiB).
        strict_diff: Passed to `parse_unified_diff_with_lines`; when `True`,
            rejects unexpected lines outside file diff sections.
        require_provider_when_sha: When `True` (default), raises `ValueError`
            if `commit_sha` is passed without `commit_file_provider`. Set to
            `False` to attach `commit_sha` to a diff-only or map-only verdict.

    Returns:
        Immutable `StateSurfaceVerdict` aggregating per-file dispositions,
        overall `diff_tier`, and `requires_formal_receipt`.

    Raises:
        ValueError: On invalid `max_tokenize_bytes`, missing/empty `commit_sha`
            with a provider, `commit_sha` without a provider when
            `require_provider_when_sha=True`, or duplicate/escaping keys in
            `pre_texts`/`post_texts`.
        FormalGateError: On non-string or malformed/truncated/ambiguous
            `diff_text`.
    """
    limit = validate_max_bytes(max_tokenize_bytes)
    sha = _validate_provider_and_sha(
        commit_file_provider,
        commit_sha,
        require_provider_when_sha=require_provider_when_sha,
    )
    if not isinstance(diff_text, str):
        raise FormalGateError(
            f"Expected diff_text str, got {type(diff_text).__name__}.",
            error_code="MALFORMED_DIFF_HEADER",
            remediation="Pass UTF-8 unified diff text to "
            "analyze_state_surface.",
        )
    if not diff_text.strip():
        return build_state_surface_verdict(sha, ())

    spans, raw_lines_per_file = parse_unified_diff_with_lines(
        diff_text, strict=strict_diff)
    active_boundary = boundary or default_protected_boundary()
    reader = SnapshotBlobReader(
        commit_file_provider=commit_file_provider,
        commit_sha=sha,
        pre_texts=pre_texts,
        post_texts=post_texts,
        max_bytes=limit,
    )
    decisions = [
        _analyze_single_file(
            span,
            hunk_raw_lines=raw_lines_per_file[idx],
            reader=reader,
            boundary=active_boundary,
            max_tokenize_bytes=limit,
        ) for idx, span in enumerate(spans)
    ]
    return build_state_surface_verdict(sha, decisions)


__all__ = (
    "StateSurfaceFileDecision",
    "StateSurfaceVerdict",
    "analyze_state_surface",
    "build_state_surface_verdict",
)
