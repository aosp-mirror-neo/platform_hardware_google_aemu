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
"""Pure zero-I/O 2-ring hunk evaluator and carrier-ownership resolver."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Final

from lib.formal.anchor_primitives import HunkRing
from lib.formal.anchor_text_verifier import build_stateful_hunk_spans
from lib.formal.anchor_types import StatefulHunkSpan
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_spans import HunkRawLines, RawHunkLinesMap
from lib.formal.normalizer_types import NormalizationFallbackReason
from lib.formal.state_surface_companions import (
    BlobPair,
    SnapshotBlobReader,
    find_companion_or_sibling_carriers,
)
from lib.formal.state_surface_signals import (
    detect_ring1_signals,
    detect_ring2_signals,
)
from lib.formal.state_surface_tokens import (
    extract_non_comment_lines,
    strip_comments_fallback,
)
from lib.formal.state_surface_types import MatchedRing

__PURE_ZERO_IO__: Final[bool] = True

_EMPTY_HUNK_RAW_LINES: Final[HunkRawLines] = HunkRawLines()


def _hunk_line_projection(
    full_map: Mapping[int, str] | None,
    target_lines: Iterable[int],
    raw_hunk_lines: Mapping[int, str],
    rel_path: str,
) -> dict[int, str]:
    """Uses full-file projection for `target_lines`, else strips hunk."""
    if full_map is not None:
        return {ln: full_map[ln] for ln in target_lines if ln in full_map}
    if not raw_hunk_lines:
        return {}
    stripped: dict[int, str] = {}
    for ln, raw in raw_hunk_lines.items():
        cleaned_map = strip_comments_fallback(raw, rel_path=rel_path)
        if cleaned_map is None:
            if raw.strip():
                stripped[ln] = raw.strip()
            continue
        cleaned = cleaned_map.get(1, "")
        if cleaned:
            stripped[ln] = cleaned
    return stripped


def _dedupe_tokens(items: Iterable[str]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for item in items:
        if item:
            seen.setdefault(item, None)
    return tuple(seen.keys())


def _fail_closed_reason_token(span: FileDiffLineSpans, pair: BlobPair) -> str:
    if span.is_binary:
        return "binary_input_fail_closed"
    if pair.oversize_blob:
        return "input_too_large_fail_closed"
    return "unreadable_input_fail_closed"


def _build_primary_fail_closed_detail(
    span: FileDiffLineSpans,
    pair: BlobPair,
    *,
    pre_invalid: bool,
    post_invalid: bool,
    old_label: str,
    canonical_path: str,
) -> str:
    parts: list[str] = []
    if pair.fail_closed_detail:
        parts.append(pair.fail_closed_detail)
    if span.is_binary:
        parts.append("[BINARY_INPUT] Binary diff cannot be statically verified "
                     "as stateless; fail closed.")
    if pre_invalid:
        parts.append(f"[INVALID_INPUT] Unable to strip comments/tokenize "
                     f"pre-image {old_label!r} (NUL byte or unclosed block "
                     "comment).")
    if post_invalid:
        parts.append(f"[INVALID_INPUT] Unable to strip comments/tokenize "
                     f"post-image {canonical_path!r} (NUL byte or unclosed "
                     "block comment).")
    return "; ".join(dict.fromkeys(parts))


def _scan_hunk_rings(
    span: FileDiffLineSpans,
    *,
    canonical_path: str,
    old_label: str,
    is_workflow: bool,
    pre_full: Mapping[int, str] | None,
    post_full: Mapping[int, str] | None,
    hunk_raw_lines: RawHunkLinesMap,
    fallback_reason: NormalizationFallbackReason | None,
) -> tuple[set[int], set[int], list[str], list[str]]:
    """Classifies each hunk in `span` as Ring-1, Ring-2 candidate, or aux."""
    ring1_tokens: list[str] = []
    ring2_tokens: list[str] = []
    ring1_hunks: set[int] = set()
    ring2_cand_hunks: set[int] = set()

    for hunk in span.hunks:
        raw = hunk_raw_lines.get(hunk.hunk_index, _EMPTY_HUNK_RAW_LINES)
        pre_targets = hunk.pre_removed_lines
        post_targets = hunk.post_added_lines
        h_pre_map = _hunk_line_projection(pre_full, pre_targets, raw.pre_lines,
                                          old_label)
        h_post_map = _hunk_line_projection(post_full, post_targets,
                                           raw.post_lines, canonical_path)
        r1 = (
            *detect_ring1_signals(h_pre_map,
                                  pre_targets,
                                  rel_path=old_label,
                                  is_workflow=is_workflow),
            *detect_ring1_signals(h_post_map,
                                  post_targets,
                                  rel_path=canonical_path,
                                  is_workflow=is_workflow),
        )
        if r1:
            ring1_hunks.add(hunk.hunk_index)
            ring1_tokens.extend(r1)
            continue
        r2 = (
            *detect_ring2_signals(h_pre_map,
                                  pre_targets,
                                  is_workflow=is_workflow,
                                  fallback_reason=fallback_reason),
            *detect_ring2_signals(h_post_map,
                                  post_targets,
                                  is_workflow=is_workflow,
                                  fallback_reason=fallback_reason),
        )
        if r2:
            ring2_cand_hunks.add(hunk.hunk_index)
            ring2_tokens.extend(r2)
    return (ring1_hunks, ring2_cand_hunks, ring1_tokens, ring2_tokens)


def _full_file_ring1(
    pre_full: Mapping[int, str] | None,
    post_full: Mapping[int, str] | None,
    *,
    old_label: str,
    canonical_path: str,
    is_workflow: bool,
) -> tuple[str, ...]:
    return (
        *detect_ring1_signals(
            pre_full, None, rel_path=old_label, is_workflow=is_workflow),
        *detect_ring1_signals(
            post_full, None, rel_path=canonical_path, is_workflow=is_workflow),
    )


def _full_file_ring2(
    pre_full: Mapping[int, str] | None,
    post_full: Mapping[int, str] | None,
    *,
    is_workflow: bool,
    fallback_reason: NormalizationFallbackReason | None,
) -> tuple[str, ...]:
    return (
        *detect_ring2_signals(
            pre_full,
            None,
            is_workflow=is_workflow,
            fallback_reason=fallback_reason,
        ),
        *detect_ring2_signals(
            post_full,
            None,
            is_workflow=is_workflow,
            fallback_reason=fallback_reason,
        ),
    )


def _resolve_ring2_carrier(
    span: FileDiffLineSpans,
    *,
    canonical_path: str,
    old_label: str,
    is_workflow: bool,
    pair: BlobPair,
    pre_full: Mapping[int, str] | None,
    post_full: Mapping[int, str] | None,
    reader: SnapshotBlobReader,
    check_self_ring1: bool = True,
) -> tuple[bool, tuple[str, ...], tuple[str, ...], str]:
    """Checks self, workflow, and companion/sibling state-carrier ownership."""
    if check_self_ring1:
        self_sigs = _full_file_ring1(
            pre_full,
            post_full,
            old_label=old_label,
            canonical_path=canonical_path,
            is_workflow=is_workflow,
        )
        if self_sigs:
            return (True, _dedupe_tokens(self_sigs), (), "")
    if is_workflow:
        return (True, ("workflow_spec_carrier",), (), "")
    companion_paths, companion_sigs, companion_detail = (
        find_companion_or_sibling_carriers(
            canonical_path,
            old_path=old_label,
            is_deletion=span.is_deletion,
            pre_text=pair.pre_text,
            post_text=pair.post_text,
            reader=reader,
        ))
    if companion_paths or companion_sigs:
        return (True, companion_sigs, companion_paths, companion_detail)
    return (False, (), (), "")


def _build_ring2_hunk_spans(
    span: FileDiffLineSpans,
    ring2_cand_hunks: set[int],
) -> tuple[StatefulHunkSpan, ...]:
    """Marks Ring-2 candidate hunks `ring2`, else defaults all to `ring2`."""
    if not ring2_cand_hunks:
        return build_stateful_hunk_spans(span, default_ring="ring2")
    hunk_rings: dict[int, HunkRing] = {
        h.hunk_index:
            ("ring2" if h.hunk_index in ring2_cand_hunks else "auxiliary")
        for h in span.hunks
    }
    return build_stateful_hunk_spans(span, hunk_rings=hunk_rings)


def _evaluate_empty_hunk_file(
    span: FileDiffLineSpans,
    *,
    canonical_path: str,
    old_label: str,
    is_workflow: bool,
    pair: BlobPair,
    pre_full: Mapping[int, str] | None,
    post_full: Mapping[int, str] | None,
    primary_fail_closed: bool,
    primary_detail: str,
    fallback_reason: NormalizationFallbackReason | None,
    reader: SnapshotBlobReader,
) -> tuple[MatchedRing, tuple[str, ...], tuple[str, ...], tuple[
        StatefulHunkSpan, ...], str]:
    """Evaluates zero-hunk entries (100% renames/copies, binary patches)."""
    full_r1 = _full_file_ring1(
        pre_full,
        post_full,
        old_label=old_label,
        canonical_path=canonical_path,
        is_workflow=is_workflow,
    )
    if full_r1:
        return ("ring1", _dedupe_tokens(full_r1), (), (), primary_detail)
    if primary_fail_closed:
        return ("ring2", (_fail_closed_reason_token(span, pair),), (), (),
                primary_detail)
    full_r2 = _full_file_ring2(
        pre_full,
        post_full,
        is_workflow=is_workflow,
        fallback_reason=fallback_reason,
    )
    if not full_r2 and not is_workflow:
        return ("none", (), (), (), "")
    owns_carrier, carrier_signals, companion_paths, carrier_detail = (
        _resolve_ring2_carrier(
            span,
            canonical_path=canonical_path,
            old_label=old_label,
            is_workflow=is_workflow,
            pair=pair,
            pre_full=pre_full,
            post_full=post_full,
            reader=reader,
            check_self_ring1=False,
        ))
    if not owns_carrier:
        return ("none", (), (), (), "")
    return (
        "ring2",
        _dedupe_tokens((*full_r2, *carrier_signals)),
        companion_paths,
        (),
        carrier_detail,
    )


def evaluate_file_rings(
    span: FileDiffLineSpans,
    *,
    canonical_path: str,
    old_label: str,
    is_workflow: bool,
    pair: BlobPair,
    hunk_raw_lines: RawHunkLinesMap,
    fallback_reason: NormalizationFallbackReason | None,
    reader: SnapshotBlobReader,
    crossed_boundary: bool = False,
) -> tuple[MatchedRing, tuple[str, ...], tuple[str, ...], tuple[
        StatefulHunkSpan, ...], str]:
    """Evaluates Ring 1 and Ring 2 across every hunk in `span`."""
    can_project = not pair.oversize_blob and not pair.read_error
    pre_full = (extract_non_comment_lines(
        pair.pre_text, old_label, max_bytes=reader.max_bytes)
                if can_project else None)
    post_full = (extract_non_comment_lines(
        pair.post_text, canonical_path, max_bytes=reader.max_bytes)
                 if can_project else None)
    pre_invalid = can_project and pair.pre_text is not None and pre_full is None
    post_invalid = (can_project and pair.post_text is not None and
                    post_full is None)
    primary_fail_closed = (pair.oversize_blob or pair.read_error or
                           span.is_binary or pre_invalid or post_invalid or
                           fallback_reason
                           == NormalizationFallbackReason.INVALID_INPUT)
    primary_detail = _build_primary_fail_closed_detail(
        span,
        pair,
        pre_invalid=pre_invalid,
        post_invalid=post_invalid,
        old_label=old_label,
        canonical_path=canonical_path,
    )

    if not span.hunks:
        return _evaluate_empty_hunk_file(
            span,
            canonical_path=canonical_path,
            old_label=old_label,
            is_workflow=is_workflow,
            pair=pair,
            pre_full=pre_full,
            post_full=post_full,
            primary_fail_closed=primary_fail_closed,
            primary_detail=primary_detail,
            fallback_reason=fallback_reason,
            reader=reader,
        )

    ring1_hunks, ring2_cand_hunks, ring1_tokens, ring2_tokens = (
        _scan_hunk_rings(
            span,
            canonical_path=canonical_path,
            old_label=old_label,
            is_workflow=is_workflow,
            pre_full=pre_full,
            post_full=post_full,
            hunk_raw_lines=hunk_raw_lines,
            fallback_reason=fallback_reason,
        ))
    full_r1 = (_full_file_ring1(
        pre_full,
        post_full,
        old_label=old_label,
        canonical_path=canonical_path,
        is_workflow=is_workflow,
    ) if crossed_boundary else ())

    if ring1_hunks or full_r1:
        if ring1_hunks:
            hunk_rings: dict[int, HunkRing] = {
                h.hunk_index: ("ring1" if h.hunk_index in ring1_hunks else
                               ("ring2" if h.hunk_index in ring2_cand_hunks else
                                "auxiliary")) for h in span.hunks
            }
            hunk_spans = build_stateful_hunk_spans(span, hunk_rings=hunk_rings)
        elif ring2_cand_hunks:
            # Boundary-crossing full_r1 with no per-hunk Ring-1 match: promote
            # non-Ring-2 hunks to "ring1" so stateful hunks anchor the verdict.
            hunk_rings = {
                h.hunk_index:
                    ("ring2" if h.hunk_index in ring2_cand_hunks else "ring1")
                for h in span.hunks
            }
            hunk_spans = build_stateful_hunk_spans(span, hunk_rings=hunk_rings)
        else:
            hunk_spans = build_stateful_hunk_spans(span, default_ring="ring1")
        return (
            "ring1",
            _dedupe_tokens((*ring1_tokens, *full_r1, *ring2_tokens)),
            (),
            hunk_spans,
            primary_detail,
        )

    if primary_fail_closed:
        reason_tok = _fail_closed_reason_token(span, pair)
        return (
            "ring2",
            _dedupe_tokens((*ring2_tokens, reason_tok)),
            (),
            _build_ring2_hunk_spans(span, ring2_cand_hunks),
            primary_detail,
        )

    full_r2 = (_full_file_ring2(
        pre_full,
        post_full,
        is_workflow=is_workflow,
        fallback_reason=fallback_reason,
    ) if crossed_boundary else ())
    if (not ring2_cand_hunks and not full_r2 and
            not (crossed_boundary and is_workflow)):
        return ("none", (), (), (), "")

    owns_carrier, carrier_signals, companion_paths, carrier_detail = (
        _resolve_ring2_carrier(
            span,
            canonical_path=canonical_path,
            old_label=old_label,
            is_workflow=is_workflow,
            pair=pair,
            pre_full=pre_full,
            post_full=post_full,
            reader=reader,
            check_self_ring1=not crossed_boundary,
        ))
    if not owns_carrier:
        return ("none", (), (), (), "")

    return (
        "ring2",
        _dedupe_tokens((*ring2_tokens, *full_r2, *carrier_signals)),
        companion_paths,
        _build_ring2_hunk_spans(span, ring2_cand_hunks),
        carrier_detail,
    )


__all__ = ("evaluate_file_rings",)
