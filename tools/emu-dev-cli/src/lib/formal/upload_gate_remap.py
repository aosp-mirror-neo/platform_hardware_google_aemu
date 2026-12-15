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
"""Pure zero-I/O two-blob `B2` `ReceiptCoverageMap` anchor remapper."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Final

from lib.commit_provider_types import CommitFileProvider
from lib.formal.anchor_checker import StateAnchorChecker
from lib.formal.anchor_primitives import HunkRing
from lib.formal.anchor_text_verifier import build_stateful_hunk_spans
from lib.formal.anchor_types import (
    ApprovedHunkExemption,
    RemappedAnchor,
    StatefulHunkSpan,
)
from lib.formal.coverage_map_types import (
    AnchorCheckResult,
    FileCoverageDisposition,
    ReceiptCoverageMap,
)
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.receipt_b1_b2 import remap_receipt_coverage_map_for_b2
from lib.formal.receipt_schema import FormalProofReceipt
from lib.formal.upload_gate_results import B2InterdiffEvaluation
from lib.formal.upload_gate_types import LinePair

__PURE_ZERO_IO__: Final[bool] = True

_RING_STRICTNESS: Final[Mapping[str, int]] = MappingProxyType({
    "auxiliary": 0,
    "ring2": 1,
    "ring1": 2,
})


@dataclass(frozen=True)
class B2RemapOutcome:
    """Result of remapping `origin_receipt`'s `ReceiptCoverageMap`."""

    __hash__ = None  # type: ignore[assignment]

    coverage_map: ReceiptCoverageMap | None
    anchor_outcomes_by_file: Mapping[str, tuple[RemappedAnchor, ...]]
    anchor_check: AnchorCheckResult | None = None
    failure_reason: str = ""


def _build_line_multimap(
    pairs: Sequence[LinePair] | None,
) -> dict[int, set[int]] | None:
    """Builds a 1-to-many `{origin_line: {cand_lines...}}` map from pairs."""
    # Keep a 1-to-many multimap rather than `dict(pairs)`: line wrapping or
    # reformatting splits one origin line across multiple candidate lines, and
    # overwriting earlier targets would drop split hunks into `auxiliary`.
    if not pairs:
        return None
    mapping: dict[int, set[int]] = {}
    for orig_ln, cand_ln in pairs:
        mapping.setdefault(orig_ln, set()).add(cand_ln)
    return mapping


def _is_file_normalized_by_b2(
    fp: str,
    pre_key: str,
    orig_disp: FileCoverageDisposition,
    b2_eval: B2InterdiffEvaluation,
    post_pairs: Sequence[LinePair] | None,
) -> bool:
    """Returns True only for token-normalized files or fully aligned alpha-renames."""
    statuses = {
        fe.status
        for fe in b2_eval.file_evaluations
        if fe.file_path in (fp, pre_key)
    }
    if "normalized_equivalent" in statuses:
        return True
    if "alpha_rename_verified" not in statuses or not post_pairs:
        return False
    post_keys = {orig_ln for orig_ln, _ in post_pairs}
    orig_post = {
        ln for h in orig_disp.stateful_hunks for ln in h.post_added_lines
    }
    return orig_post.issubset(post_keys)


def _map_line_set(
    lines: Sequence[int],
    pair_map: Mapping[int, set[int]] | None,
) -> set[int]:
    if not pair_map:
        return set(lines)
    mapped: set[int] = set()
    for ln in lines:
        targets = pair_map.get(ln)
        if targets:
            mapped.update(targets)
    return mapped


def _index_origin_hunk_lines(
    origin_hunks: Sequence[StatefulHunkSpan],
    pairs: Sequence[LinePair] | None,
    *,
    pre_image: bool,
) -> dict[int, set[int]]:
    """Maps each candidate line to the positions of origin hunks landing on it."""
    pair_map = _build_line_multimap(pairs)
    owners: dict[int, set[int]] = {}
    for position, hunk in enumerate(origin_hunks):
        lines = hunk.pre_removed_lines if pre_image else hunk.post_added_lines
        for cand_ln in _map_line_set(lines, pair_map):
            owners.setdefault(cand_ln, set()).add(position)
    return owners


def _match_origin_hunks(
    cand_hunk: StatefulHunkSpan,
    origin_hunks: Sequence[StatefulHunkSpan],
    post_owners: Mapping[int, set[int]],
    pre_owners: Mapping[int, set[int]],
) -> list[StatefulHunkSpan]:
    """Returns all origin hunks intersecting `cand_hunk` via line pairs."""
    positions: set[int] = set()
    for ln in cand_hunk.post_added_lines:
        positions.update(post_owners.get(ln, ()))
    for ln in cand_hunk.pre_removed_lines:
        positions.update(pre_owners.get(ln, ()))
    return [origin_hunks[position] for position in sorted(positions)]


def _strictest_ring(hunks: Sequence[StatefulHunkSpan]) -> HunkRing:
    return max((h.ring for h in hunks),
               key=lambda ring: _RING_STRICTNESS.get(ring, 2))


def _carried_exemption(
    cand_hunk_index: int,
    matches: Sequence[StatefulHunkSpan],
    origin_exemptions: Mapping[int, ApprovedHunkExemption],
) -> ApprovedHunkExemption | None:
    """Returns the origin exemption `matches` carry onto a candidate hunk."""
    # Carry forward an exemption only when every intersecting origin hunk
    # is non-ring1 and explicitly exempted (prevents ring1 downgrades when
    # a comment edit merges a ring1 hunk with an adjacent exempted hunk).
    if not matches or any(
            m.ring == "ring1" or m.hunk_index not in origin_exemptions
            for m in matches):
        return None
    strictest_ring = _strictest_ring(matches)
    chosen = next(origin_exemptions[m.hunk_index]
                  for m in matches
                  if m.ring == strictest_ring)
    return replace(chosen, hunk_index=cand_hunk_index, ring=strictest_ring)


def _b2_normalizer_exemption_id(hunk_index: int) -> str:
    return f"b2-norm-{hunk_index}"


def _is_b2_normalizer_exemption(
    exemption: ApprovedHunkExemption,
    file_path: str,
) -> bool:
    """Returns True for the `auxiliary` exemption `B2` grants a comment hunk."""
    return (exemption.exemption_id == _b2_normalizer_exemption_id(
        exemption.hunk_index) and exemption.ring == "auxiliary" and
            exemption.stage2_verified and exemption.file_path == file_path)


def are_carried_exemptions_bound_to_origin(
    origin_disp: FileCoverageDisposition,
    carried_disp: FileCoverageDisposition,
    *,
    post_pairs: Sequence[LinePair] | None,
    pre_pairs: Sequence[LinePair] | None,
) -> bool:
    """Returns True iff `carried_disp` holds only exemptions `B2` remapping emits.

    A token-normalizer exemption (`b2-norm-<idx>`) must cover a hunk touching no
    origin stateful line. Any other exemption must equal the origin exemption
    carried onto its hunk, which requires every origin hunk that hunk overlaps
    to be exempted and not `ring1`. Empty or `None` pairs map lines to
    themselves (unchanged blob).
    """
    origin_hunks = origin_disp.stateful_hunks
    post_owners = _index_origin_hunk_lines(origin_hunks, post_pairs,
                                           pre_image=False)
    pre_owners = _index_origin_hunk_lines(origin_hunks, pre_pairs,
                                          pre_image=True)
    origin_exemptions = {ex.hunk_index: ex for ex in origin_disp.exemptions}
    carried_hunks = {h.hunk_index: h for h in carried_disp.stateful_hunks}
    for ex in carried_disp.exemptions:
        hunk = carried_hunks.get(ex.hunk_index)
        if hunk is None or hunk.ring != ex.ring:
            return False
        matches = _match_origin_hunks(hunk, origin_hunks, post_owners,
                                      pre_owners)
        if _is_b2_normalizer_exemption(ex, carried_disp.file_path):
            is_bound = not matches
        else:
            is_bound = ex == _carried_exemption(ex.hunk_index, matches,
                                                origin_exemptions)
        if not is_bound:
            return False
    return True


def _reconcile_disposition_hunks(
    origin_disp: FileCoverageDisposition,
    remapped_disp: FileCoverageDisposition,
    cand_span: FileDiffLineSpans | None,
    *,
    post_pairs: Sequence[LinePair] | None,
    pre_pairs: Sequence[LinePair] | None,
    file_normalized_by_b2: bool,
    checker: StateAnchorChecker,
    commit_provider: CommitFileProvider,
    candidate_commit_sha: str,
) -> FileCoverageDisposition:
    """Re-indexes hunks/exemptions after `B2` line shifts (comment inserts)."""
    if cand_span is None:
        return remapped_disp
    if remapped_disp.disposition_kind == "degraded_boundary":
        hunks = build_stateful_hunk_spans(cand_span, default_ring="ring2")
        return replace(remapped_disp, stateful_hunks=hunks, exemptions=())
    default_ring = ("ring2" if remapped_disp.disposition_kind
                    == "approved_ring2_exemption" else "ring1")
    base_hunks = build_stateful_hunk_spans(cand_span,
                                           default_ring=default_ring)
    origin_hunks = origin_disp.stateful_hunks
    post_owners = _index_origin_hunk_lines(origin_hunks, post_pairs,
                                           pre_image=False)
    pre_owners = _index_origin_hunk_lines(origin_hunks, pre_pairs,
                                          pre_image=True)
    orig_ex_by_idx = {ex.hunk_index: ex for ex in origin_disp.exemptions}
    matched_exemptions: dict[int, ApprovedHunkExemption] = {}
    matched_hunk_idxs: set[int] = set()
    new_hunks: list[StatefulHunkSpan] = []
    for ch in base_hunks:
        matches = _match_origin_hunks(ch, origin_hunks, post_owners,
                                      pre_owners)
        if not matches:
            new_hunks.append(ch)
            continue
        matched_hunk_idxs.add(ch.hunk_index)
        new_hunks.append(replace(ch, ring=_strictest_ring(matches)))
        carried = _carried_exemption(ch.hunk_index, matches, orig_ex_by_idx)
        if carried is not None:
            matched_exemptions[ch.hunk_index] = carried
    tentative = replace(
        remapped_disp,
        stateful_hunks=tuple(new_hunks),
        exemptions=tuple(
            matched_exemptions[k] for k in sorted(matched_exemptions)),
    )
    if not file_normalized_by_b2:
        return tentative
    # Any hunk newly introduced strictly by B2-verified comment/format edits
    # (disjoint from all remapped origin stateful hunks) is auxiliary.
    orig_res = checker.check_file_disposition(
        tentative,
        diff_span=cand_span,
        commit_provider=commit_provider,
        commit_sha=candidate_commit_sha,
    )
    if orig_res.passed:
        return tentative
    uncovered_idxs = {
        v.hunk_index
        for v in orig_res.violations
        if v.hunk_index is not None and v.code in (
            "UNCOVERED_HUNK",
            "MISSING_EQUIVALENCE_PRE_ANCHOR",
            "MISSING_EQUIVALENCE_POST_ANCHOR",
        )
    }
    if not uncovered_idxs or not origin_disp.stateful_hunks:
        return tentative
    final_hunks: list[StatefulHunkSpan] = []
    for ch in new_hunks:
        if (ch.hunk_index not in uncovered_idxs or
                ch.hunk_index in matched_exemptions):
            final_hunks.append(ch)
            continue
        if ch.hunk_index not in matched_hunk_idxs:
            final_hunks.append(replace(ch, ring="auxiliary"))
            matched_exemptions[ch.hunk_index] = ApprovedHunkExemption(
                file_path=remapped_disp.file_path,
                hunk_index=ch.hunk_index,
                reason="B2 token-normalizer proven non-executable hunk "
                "(comments/whitespace/formatting only).",
                stage2_verified=True,
                exemption_id=_b2_normalizer_exemption_id(ch.hunk_index),
                ring="auxiliary",
            )
        else:
            final_hunks.append(ch)
    return replace(
        remapped_disp,
        stateful_hunks=tuple(final_hunks),
        exemptions=tuple(
            matched_exemptions[k] for k in sorted(matched_exemptions)),
    )


def remap_coverage_map_for_candidate(
    origin_receipt: FormalProofReceipt,
    b2_eval: B2InterdiffEvaluation,
    *,
    commit_provider: CommitFileProvider,
    candidate_diffs_by_file: Mapping[str, FileDiffLineSpans],
    anchor_checker: StateAnchorChecker | None = None,
    max_blob_bytes: int,
) -> B2RemapOutcome:
    """Remaps `origin_receipt`'s coverage map to `candidate` and verifies it.

    Translates both post-image and (on rebase) pre-image anchor spans directly
    from `origin_receipt` (`PS1`) onto `b2_eval.candidate_commit_sha`, then
    verifies the resulting `ReceiptCoverageMap` via `StateAnchorChecker`.
    """
    if origin_receipt.b2_carry_forward is not None:
        return B2RemapOutcome(
            coverage_map=None,
            anchor_outcomes_by_file=MappingProxyType({}),
            failure_reason="Expected direct origin receipt (PS1), got carried "
            "receipt.",
        )
    if origin_receipt.commit_sha != b2_eval.origin_commit_sha:
        return B2RemapOutcome(
            coverage_map=None,
            anchor_outcomes_by_file=MappingProxyType({}),
            failure_reason=(f"Origin receipt SHA {origin_receipt.commit_sha} "
                            f"!= baseline {b2_eval.origin_commit_sha}."),
        )
    if len(origin_receipt.coverage_map) == 0:
        return B2RemapOutcome(
            coverage_map=ReceiptCoverageMap(),
            anchor_outcomes_by_file=MappingProxyType({}),
        )
    # Key pre-image pairs by disposition `file_path` (even for renamed files).
    pre_pairs_by_disp: dict[str, tuple[LinePair, ...]] = {}
    for fp, disp in origin_receipt.coverage_map.dispositions.items():
        pre_key = disp.old_path or fp
        pairs = b2_eval.aligned_pre_pairs_by_file.get(pre_key)
        if pairs is None and pre_key != fp:
            pairs = b2_eval.aligned_pre_pairs_by_file.get(fp)
        if pairs:
            pre_pairs_by_disp[fp] = pairs
    cand_hunks_by_file = {
        fp: build_stateful_hunk_spans(span, default_ring="ring1")
        for fp, span in candidate_diffs_by_file.items()
    }
    remapped_map, outcomes = remap_receipt_coverage_map_for_b2(
        origin_receipt,
        commit_provider=commit_provider,
        origin_commit_sha=origin_receipt.commit_sha,
        candidate_commit_sha=b2_eval.candidate_commit_sha,
        origin_parent_sha=origin_receipt.parent_sha,
        candidate_parent_sha=b2_eval.candidate_parent_sha,
        candidate_hunks_by_file=cand_hunks_by_file,
        aligned_post_pairs_by_file=b2_eval.aligned_post_pairs_by_file,
        aligned_pre_pairs_by_file=pre_pairs_by_disp,
        max_blob_bytes=max_blob_bytes,
    )
    if remapped_map is None:
        bad = [
            f"{fp}:{o.origin_anchor.symbol_name}({o.status})"
            for fp, items in sorted(outcomes.items())
            for o in items
            if not o.is_valid
        ]
        # A file rejected for its exemptions never reaches anchor remapping, so
        # it has no outcomes entry to report an anchor status from.
        bad.extend(f"{fp}(exemption_or_hunk_mismatch)"
                   for fp in sorted(origin_receipt.coverage_map.files)
                   if fp not in outcomes)
        return B2RemapOutcome(
            coverage_map=None,
            anchor_outcomes_by_file=outcomes,
            failure_reason=f"Anchor remap failed for: {', '.join(bad)}.",
        )
    checker = anchor_checker or StateAnchorChecker()
    reconciled: dict[str, FileCoverageDisposition] = {}
    for fp, disp in remapped_map.dispositions.items():
        orig_disp = origin_receipt.coverage_map.get(fp)
        if orig_disp is None:
            return B2RemapOutcome(
                coverage_map=None,
                anchor_outcomes_by_file=outcomes,
                failure_reason=(f"Remapped disposition {fp!r} is missing from "
                                "origin coverage_map."),
            )
        pre_key = orig_disp.old_path or fp
        post_pairs = b2_eval.aligned_post_pairs_by_file.get(fp)
        reconciled[fp] = _reconcile_disposition_hunks(
            orig_disp,
            disp,
            candidate_diffs_by_file.get(fp),
            post_pairs=post_pairs,
            pre_pairs=pre_pairs_by_disp.get(fp),
            file_normalized_by_b2=_is_file_normalized_by_b2(
                fp, pre_key, orig_disp, b2_eval, post_pairs),
            checker=checker,
            commit_provider=commit_provider,
            candidate_commit_sha=b2_eval.candidate_commit_sha,
        )
    final_map = ReceiptCoverageMap(dispositions=reconciled)
    req_files = frozenset(origin_receipt.coverage_map.files)
    check_res = checker.check_coverage_map(
        final_map,
        required_files=req_files,
        diffs_by_file=candidate_diffs_by_file,
        commit_provider=commit_provider,
        commit_sha=b2_eval.candidate_commit_sha,
    )
    if not check_res.passed:
        codes = ", ".join(sorted({v.code for v in check_res.violations}))
        return B2RemapOutcome(
            coverage_map=None,
            anchor_outcomes_by_file=outcomes,
            anchor_check=check_res,
            failure_reason=f"Remapped anchor check failed: {codes}.",
        )
    return B2RemapOutcome(
        coverage_map=final_map,
        anchor_outcomes_by_file=outcomes,
        anchor_check=check_res,
    )


__all__ = [
    "B2RemapOutcome",
    "are_carried_exemptions_bound_to_origin",
    "remap_coverage_map_for_candidate",
]
