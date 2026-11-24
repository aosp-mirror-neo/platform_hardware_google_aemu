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
"""Pure zero-I/O `FileCoverageDisposition` anchor remap orchestration."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Final, Literal

from lib.formal.anchor_primitives import (
    FormalGateError,
    RemapStatus,
    UNSET,
    UnsetType,
)
from lib.formal.anchor_types import (
    RemappedAnchor,
    StatefulHunkSpan,
    SymbolAnchor,
)
from lib.formal.coverage_map_types import FileCoverageDisposition
from lib.formal.span_remapper import (
    all_anchors_remapped_valid,
    remap_anchor_spans_between_blobs,
)

__PURE_ZERO_IO__: Final[bool] = True


def remap_disposition_anchors(
    disposition: FileCoverageDisposition,
    *,
    origin_post_text: str | None | Literal[UnsetType.TOKEN] = UNSET,
    candidate_post_text: str | None | Literal[UnsetType.TOKEN] = UNSET,
    aligned_post_token_line_pairs: Sequence[tuple[int, int]] | None = None,
    origin_pre_text: str | None | Literal[UnsetType.TOKEN] = UNSET,
    candidate_pre_text: str | None | Literal[UnsetType.TOKEN] = UNSET,
    aligned_pre_token_line_pairs: Sequence[tuple[int, int]] | None = None,
    candidate_stateful_hunks: Sequence[StatefulHunkSpan] = (),
) -> tuple[FileCoverageDisposition | None, tuple[RemappedAnchor, ...]]:
    """Remaps pre/post anchors on `disposition`; fails closed on missing blobs.

    Omitted blob pairs (`UNSET`, `UNSET`) keep that role's anchors intact. If
    only one side of a pair is supplied (the other `UNSET`), raises
    `FormalGateError(error_code="INCOMPLETE_REMAP_INPUT")`. Passing an explicit
    `None` for `candidate_*_text` (e.g. a deleted file) records `deleted`
    outcomes and returns `(None, outcomes)`. On success after remapping any
    supplied blob pair, replaces stale origin `stateful_hunks` with
    `candidate_stateful_hunks`. Existing `exemptions` keep their origin hunk
    indices and must be re-indexed if the candidate diff renumbers hunks.
    """
    outcomes: list[RemappedAnchor] = []
    updated: list[SymbolAnchor] = []
    specs = (
        ("pre", disposition.pre_anchors, origin_pre_text, candidate_pre_text,
         aligned_pre_token_line_pairs),
        ("post", disposition.post_anchors, origin_post_text,
         candidate_post_text, aligned_post_token_line_pairs),
    )
    did_remap = False
    for role, group, orig, cand, pairs in specs:
        orig_unset = isinstance(orig, UnsetType)
        cand_unset = isinstance(cand, UnsetType)
        if orig_unset != cand_unset:
            raise FormalGateError(
                f"Incomplete {role}-image remap input: supply both "
                f"origin_{role}_text and candidate_{role}_text together.",
                error_code="INCOMPLETE_REMAP_INPUT",
                remediation="Pass both origin and candidate blob texts "
                "(using explicit None only for missing/deleted files).",
            )
        if orig_unset and cand_unset:
            updated.extend(group)
            continue
        if (orig is not None and
                not isinstance(orig, str)) or (cand is not None and
                                               not isinstance(cand, str)):
            raise FormalGateError(
                f"Expected str or None for {role}-image blob text.",
                error_code="INVALID_BLOB_TEXT",
                remediation="Decode Git blob bytes to UTF-8 str before remap.",
            )
        did_remap = True
        if not group:
            continue
        if orig is None or cand is None:
            is_del = orig is not None and cand is None
            st: RemapStatus = "deleted" if is_del else "unmapped_out_of_bounds"
            why = (f"Candidate {role}-image blob missing or deleted."
                   if is_del else f"Origin {role}-image blob missing.")
            outcomes.extend(
                RemappedAnchor(
                    origin_anchor=a,
                    remapped_anchor=None,
                    status=st,
                    reason=why,
                ) for a in group)
            continue
        res = remap_anchor_spans_between_blobs(
            orig,
            cand,
            group,
            aligned_token_line_pairs=pairs,
        )
        outcomes.extend(res)
        for item in res:
            if item.is_valid and item.remapped_anchor is not None:
                updated.append(item.remapped_anchor)
    outcome_tuple = tuple(outcomes)
    if not all_anchors_remapped_valid(outcome_tuple):
        return None, outcome_tuple
    next_hunks = (tuple(candidate_stateful_hunks)
                  if did_remap else disposition.stateful_hunks)
    return (
        replace(disposition, anchors=tuple(updated), stateful_hunks=next_hunks),
        outcome_tuple,
    )


__all__ = ["remap_disposition_anchors"]
