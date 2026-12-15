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
"""Pure zero-I/O `B2` exemption-hunk and per-file origin parity helpers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from lib.commit_provider_types import (
    CommitFileProvider,
    CommitFileProviderError,
    DEFAULT_MAX_BLOB_BYTES,
)
from lib.formal.anchor_primitives import split_blob_lines
from lib.formal.anchor_types import StatefulHunkSpan
from lib.formal.coverage_map_types import FileCoverageDisposition
from lib.formal.receipt_types import FormalProofReceipt

__PURE_ZERO_IO__: Final[bool] = True
__FORBIDDEN_DOTTED_IMPORTS__: Final[tuple[str, ...]] = (
    "lib.formal.state_surface",
    "lib.formal.gate_v2_coordinator",
    "lib.formal.upload_gate",
)


def _extract_numbered_lines(
    blob: str | None,
    line_nums: tuple[int, ...],
) -> tuple[str, ...] | None:
    """Returns exact 1-based lines matching `line_nums`, or `None` if missing."""
    if blob is None:
        return None
    lines = split_blob_lines(blob)
    if any(ln < 1 or ln > len(lines) for ln in line_nums):
        return None
    return tuple(lines[ln - 1] for ln in line_nums)


def _aligned_lines_match(
    orig_blob: str | None,
    cand_blob: str | None,
    line_nums: tuple[int, ...],
    line_pairs: Sequence[tuple[int, int]] | None,
) -> bool:
    """Checks 1-based `line_nums` against `cand_blob` (optionally shifted)."""
    orig_l = _extract_numbered_lines(orig_blob, line_nums)
    if orig_l is None:
        return False
    if line_pairs is None:
        cand_l = _extract_numbered_lines(cand_blob, line_nums)
        return cand_l is not None and orig_l == cand_l
    pair_map: dict[int, set[int]] = {}
    for o_ln, c_ln in line_pairs:
        pair_map.setdefault(o_ln, set()).add(c_ln)
    mapped: list[int] = []
    for o_ln in line_nums:
        targets = pair_map.get(o_ln)
        if not targets or len(targets) != 1:
            return False
        mapped.append(next(iter(targets)))
    cand_l = _extract_numbered_lines(cand_blob, tuple(mapped))
    return cand_l is not None and orig_l == cand_l


def _exemption_hunk_blobs_match(
    hunk: StatefulHunkSpan,
    orig_post: str | None,
    cand_post: str | None,
    *,
    rebased: bool,
    orig_pre: str | None,
    cand_pre: str | None,
    post_line_pairs: Sequence[tuple[int, int]] | None,
    pre_line_pairs: Sequence[tuple[int, int]] | None,
) -> bool:
    if hunk.post_added_lines:
        if not _aligned_lines_match(orig_post, cand_post,
                                    hunk.post_added_lines, post_line_pairs):
            return False
    elif not hunk.pre_removed_lines and orig_post != cand_post:
        return False
    if rebased and hunk.pre_removed_lines:
        if not _aligned_lines_match(orig_pre, cand_pre,
                                    hunk.pre_removed_lines, pre_line_pairs):
            return False
    return True


def exemption_blobs_match(
    disp: FileCoverageDisposition,
    orig_post: str | None,
    cand_post: str | None,
    *,
    rebased: bool,
    orig_pre: str | None = None,
    cand_pre: str | None = None,
    post_line_pairs: Sequence[tuple[int, int]] | None = None,
    pre_line_pairs: Sequence[tuple[int, int]] | None = None,
) -> bool:
    """Returns True iff every exempted hunk's blob lines match origin->cand."""
    by_idx = {h.hunk_index: h for h in disp.stateful_hunks}
    for ex in disp.exemptions:
        hunk = by_idx.get(ex.hunk_index)
        if hunk is None or not _exemption_hunk_blobs_match(
                hunk, orig_post, cand_post, rebased=rebased,
                orig_pre=orig_pre, cand_pre=cand_pre,
                post_line_pairs=post_line_pairs,
                pre_line_pairs=pre_line_pairs):
            return False
    return True


def _hunk_line_spans(
    hunks: Sequence[StatefulHunkSpan],
) -> list[tuple[tuple[int, ...], tuple[int, ...]]]:
    return [(h.pre_removed_lines, h.post_added_lines) for h in hunks]


def exempted_hunks_carry_over(
    disp: FileCoverageDisposition,
    cand_hunks: Sequence[StatefulHunkSpan],
    orig_post: str | None,
    cand_post: str | None,
    *,
    rebased: bool,
    orig_pre: str | None = None,
    cand_pre: str | None = None,
    post_line_pairs: Sequence[tuple[int, int]] | None = None,
    pre_line_pairs: Sequence[tuple[int, int]] | None = None,
) -> bool:
    """Returns True iff `disp`'s exempted hunks carry over onto `cand_hunks`.

    An unchanged blob keeps its line numbers, so only a changed blob needs
    aligned line pairs to locate shifted hunks. When neither image changed the
    diff is identical, so `cand_hunks` may differ from the origin hunks only in
    non-positional metadata such as `ring`.
    """
    hunks_differ = tuple(cand_hunks) != disp.stateful_hunks
    post_unchanged = orig_post == cand_post
    pre_unchanged = not rebased or orig_pre == cand_pre
    if hunks_differ and post_unchanged and pre_unchanged:
        if _hunk_line_spans(cand_hunks) != _hunk_line_spans(
                disp.stateful_hunks):
            return False
    elif hunks_differ:
        lacks_post_pairs = not post_unchanged and post_line_pairs is None
        lacks_pre_pairs = (not pre_unchanged and pre_line_pairs is None and
                           any(h.pre_removed_lines
                               for h in disp.stateful_hunks))
        if lacks_post_pairs or lacks_pre_pairs:
            return False
    return exemption_blobs_match(
        disp, orig_post, cand_post, rebased=rebased,
        orig_pre=orig_pre, cand_pre=cand_pre,
        post_line_pairs=post_line_pairs, pre_line_pairs=pre_line_pairs)


def _check_single_file_exemptions(
    fp: str,
    orig_d: FileCoverageDisposition,
    carried_d: FileCoverageDisposition,
    origin_receipt: FormalProofReceipt,
    carried_receipt: FormalProofReceipt,
    commit_provider: CommitFileProvider | None,
    max_blob_bytes: int,
) -> tuple[str, str, str, str] | None:
    if not orig_d.exemptions:
        return None
    if carried_d.stateful_hunks != orig_d.stateful_hunks:
        return (
            "B2_ORIGIN_EXEMPTION_HUNKS_CHANGED",
            f"Exemption-bearing file {fp!r} changed stateful_hunks during B2 "
            "carry-forward.",
            "Re-run Stage-2 ExemptionVerifier on the updated hunks.",
            fp,
        )
    if commit_provider is None:
        return None
    rebased = origin_receipt.parent_sha != carried_receipt.parent_sha
    pre_path = orig_d.old_path or fp
    try:
        op = commit_provider.read_blob_text(
            origin_receipt.commit_sha, fp, max_bytes=max_blob_bytes)
        cp = commit_provider.read_blob_text(
            carried_receipt.commit_sha, fp, max_bytes=max_blob_bytes)
        opr: str | None = None
        cpr: str | None = None
        if rebased:
            opr = ("" if origin_receipt.parent_sha is None else
                   commit_provider.read_blob_text(
                       origin_receipt.parent_sha, pre_path,
                       max_bytes=max_blob_bytes))
            cpr = ("" if carried_receipt.parent_sha is None else
                   commit_provider.read_blob_text(
                       carried_receipt.parent_sha, pre_path,
                       max_bytes=max_blob_bytes))
    except CommitFileProviderError as exc:
        return (
            "B2_ORIGIN_EXEMPTION_CHECK_ERROR",
            f"Cannot read blobs to verify exempted hunk content for {fp!r}: "
            f"{exc.message}",
            "Verify origin and candidate commits are readable and within blob "
            "size limits, then re-run verification.",
            fp,
        )
    if not exemption_blobs_match(
            orig_d, op, cp, rebased=rebased, orig_pre=opr, cand_pre=cpr):
        return (
            "B2_ORIGIN_EXEMPTION_CONTENT_CHANGED",
            f"Exempted hunk content changed for {fp!r} since origin commit.",
            "Re-run Stage-2 ExemptionVerifier directly.",
            fp,
        )
    return None


def check_origin_per_file_dispositions(
    receipt: FormalProofReceipt,
    origin_receipt: FormalProofReceipt,
    *,
    commit_provider: CommitFileProvider | None = None,
    max_blob_bytes: int = DEFAULT_MAX_BLOB_BYTES,
) -> list[tuple[str, str, str, str]]:
    """Checks per-file `disposition_kind`, `proof_mode`, and `exemptions`."""
    out: list[tuple[str, str, str, str]] = []
    shared = sorted(
        set(origin_receipt.coverage_map.files) & set(receipt.coverage_map.files))
    for fp in shared:
        od = origin_receipt.coverage_map.dispositions[fp]
        cd = receipt.coverage_map.dispositions[fp]
        if cd.disposition_kind != od.disposition_kind:
            out.append((
                "B2_ORIGIN_DISPOSITION_MISMATCH",
                f"File {fp!r} disposition_kind {cd.disposition_kind!r} != "
                f"origin {od.disposition_kind!r}.",
                "Re-verify directly instead of relabeling disposition_kind.",
                fp,
            ))
        if cd.proof_mode != od.proof_mode:
            out.append((
                "B2_ORIGIN_PROOF_MODE_MISMATCH",
                f"File {fp!r} proof_mode {cd.proof_mode!r} != origin "
                f"{od.proof_mode!r}.",
                "Re-verify directly instead of changing per-file proof_mode.",
                fp,
            ))
        if cd.exemptions != od.exemptions:
            out.append((
                "B2_ORIGIN_EXEMPTIONS_MISMATCH",
                f"File {fp!r} exemptions differ from origin receipt.",
                "Re-run Stage-2 ExemptionVerifier instead of altering "
                "exemptions.",
                fp,
            ))
        ex_err = _check_single_file_exemptions(
            fp, od, cd, origin_receipt, receipt, commit_provider,
            max_blob_bytes)
        if ex_err is not None:
            out.append(ex_err)
    return out


__all__ = [
    "check_origin_per_file_dispositions",
    "exempted_hunks_carry_over",
    "exemption_blobs_match",
]
