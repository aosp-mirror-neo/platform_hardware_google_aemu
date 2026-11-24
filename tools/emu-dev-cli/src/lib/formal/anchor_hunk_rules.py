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
"""Internal pure zero-I/O per-hunk anchor matching and exemption rules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from lib.formal.anchor_types import StatefulHunkSpan, SymbolAnchor
from lib.formal.coverage_map_types import (
    AnchorViolation,
    FileCoverageDisposition,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class HunkCheckContext:
    """Bundled read-only parameters for checking one file's hunks."""

    disposition: FileCoverageDisposition
    expected_pre: str
    is_file_deletion: bool
    valid_pre: tuple[SymbolAnchor, ...]
    valid_post: tuple[SymbolAnchor, ...]
    pre_count: int | None
    post_count: int | None
    include_enclosing: bool
    require_full: bool


def clamp_line(line_no: int, max_lines: int | None) -> int:
    """Clamps a 1-based line number within `[1, max_lines]` when known."""
    lo = max(1, line_no)
    return min(lo, max_lines) if max_lines and max_lines > 0 else lo


def anchors_cover_lines(
    anchors: Sequence[SymbolAnchor],
    lines: Sequence[int],
    *,
    include_enclosing: bool,
    require_full: bool,
) -> bool:
    """Returns True when `anchors` cover `lines` (intersecting or full)."""
    if not anchors or not lines:
        return False
    if require_full:
        return all(
            any(
                a.intersects_lines((ln,), include_enclosing=include_enclosing)
                for a in anchors)
            for ln in lines)
    return any(
        a.intersects_lines(lines, include_enclosing=include_enclosing)
        for a in anchors)


def hunk_pre_targets(
    hunk: StatefulHunkSpan,
    pre_count: int | None = None,
) -> tuple[int, ...]:
    """Returns 1-based pre-image line targets for a `StatefulHunkSpan`."""
    if hunk.pre_removed_lines:
        return hunk.pre_removed_lines
    if hunk.old_count > 0:
        return tuple(range(hunk.old_start, hunk.old_start + hunk.old_count))
    if pre_count == 0 or hunk.is_file_deletion:
        return ()
    if hunk.old_start >= 1:
        return (clamp_line(hunk.old_start, pre_count),)
    # Symmetric with `-1,1 +0,0`: `-0,0 +1,k` prepends into an existing
    # non-empty file (`old_path is not None`), mapping to pre-image line 1.
    if hunk.old_path is not None and hunk.post_added_lines:
        return (clamp_line(hunk.old_start, pre_count),)
    return ()


def hunk_post_targets(
    hunk: StatefulHunkSpan,
    post_count: int | None = None,
) -> tuple[int, ...]:
    """Returns 1-based post-image line targets for a `StatefulHunkSpan`."""
    if hunk.is_file_deletion:
        return ()
    if hunk.post_added_lines:
        return hunk.post_added_lines
    if hunk.new_count > 0:
        return tuple(range(hunk.new_start, hunk.new_start + hunk.new_count))
    if post_count == 0:
        return ()
    if hunk.new_start >= 1 or hunk.pre_removed_lines:
        return (clamp_line(hunk.new_start, post_count),)
    return ()


def deletion_bracket_pairs(
        hunk: StatefulHunkSpan) -> tuple[tuple[int, int], ...]:
    """Returns post-image `(before, after)` pairs bracketing removed clusters.

    For `-U0` (`new_count == 0`), the removed block sits directly between
    `new_start` and `new_start + 1`. For context diffs (`new_count > 0`), each
    contiguous cluster starting at `k`-th removed line `rm_ln` sits immediately
    after `new_start + (rm_ln - old_start) - k - 1`.
    """
    if not hunk.pre_removed_lines:
        return ()
    if hunk.new_count == 0:
        return ((hunk.new_start, hunk.new_start + 1),)
    if hunk.old_start == 0:
        return ()
    out: list[tuple[int, int]] = []
    prev_rm: int | None = None
    for k, rm_ln in enumerate(hunk.pre_removed_lines):
        if prev_rm is None or rm_ln != prev_rm + 1:
            before = hunk.new_start + (rm_ln - hunk.old_start) - k - 1
            out.append((before, before + 1))
        prev_rm = rm_ln
    return tuple(out)


def _post_anchors_bracket_deletion(
    valid_post: Sequence[SymbolAnchor],
    hunk: StatefulHunkSpan,
    post_count: int | None,
    *,
    include_enclosing: bool,
) -> bool:
    """Returns True only if post anchors strictly enclose each deletion gap."""
    brackets = deletion_bracket_pairs(hunk)
    if not brackets or not valid_post:
        return False
    for before, after in brackets:
        if before < 1:
            return False
        if post_count is not None and after > post_count:
            return False
        covered = any(lo <= before and after <= hi
                      for anc in valid_post
                      for lo, hi in (anc.effective_span(
                          include_enclosing=include_enclosing),))
        if not covered:
            return False
    return True


def check_equivalence_hunk(
    ctx: HunkCheckContext,
    hunk: StatefulHunkSpan,
    covered: dict[tuple[str, int], str],
    violations: list[AnchorViolation],
) -> None:
    """Enforces dual pre/post (`old_step`/`new_step`) anchors on one hunk."""
    fp = ctx.disposition.file_path
    hi = hunk.hunk_index
    is_del = ctx.is_file_deletion or hunk.is_file_deletion
    pre_ln = hunk_pre_targets(hunk, ctx.pre_count)
    post_ln = hunk_post_targets(hunk, ctx.post_count)
    has_pre = anchors_cover_lines(
        ctx.valid_pre,
        pre_ln,
        include_enclosing=ctx.include_enclosing,
        require_full=ctx.require_full,
    )
    has_post = (not is_del and anchors_cover_lines(
        ctx.valid_post,
        post_ln,
        include_enclosing=ctx.include_enclosing,
        require_full=ctx.require_full,
    ))
    if not has_pre:
        violations.append(
            AnchorViolation(
                code="MISSING_EQUIVALENCE_PRE_ANCHOR",
                file_path=fp,
                hunk_index=hi,
                image_role="pre",
                message=(f"equivalence_proof hunk #{hi} missing pre-image "
                         f"('old_step') anchor for {ctx.expected_pre!r} lines "
                         f"{pre_ln}."),
                remediation=(f"Add a pre-image SymbolAnchor for "
                             f"{ctx.expected_pre!r} (old_step)."),
            ))
    if not has_post:
        violations.append(
            AnchorViolation(
                code="MISSING_EQUIVALENCE_POST_ANCHOR",
                file_path=fp,
                hunk_index=hi,
                image_role="post",
                message=(f"equivalence_proof hunk #{hi} missing post-image "
                         f"('new_step') anchor for {fp!r} lines {post_ln}."),
                remediation=f"Add a post-image SymbolAnchor for {fp!r}.",
            ))
    if has_pre and has_post:
        covered[(fp, hi)] = "anchored_pre_and_post"


def check_transition_hunk(
    ctx: HunkCheckContext,
    hunk: StatefulHunkSpan,
    covered: dict[tuple[str, int], str],
    violations: list[AnchorViolation],
) -> None:
    """Enforces post-image (or pre-image/bracketed deletion) anchor."""
    fp = ctx.disposition.file_path
    hi = hunk.hunk_index
    if ctx.is_file_deletion or hunk.is_file_deletion:
        pre_ln = hunk_pre_targets(hunk, ctx.pre_count)
        if anchors_cover_lines(ctx.valid_pre,
                               pre_ln,
                               include_enclosing=ctx.include_enclosing,
                               require_full=ctx.require_full):
            covered[(fp, hi)] = "anchored_pre_deletion"
            return
        violations.append(
            AnchorViolation(
                code="MISSING_PRE_ANCHOR_ON_DELETION",
                file_path=fp,
                hunk_index=hi,
                image_role="pre",
                message=(f"Deleted file hunk #{hi} lacks pre-image anchor for "
                         f"{ctx.expected_pre!r} lines {pre_ln}."),
                remediation=(f"Attach a pre-image SymbolAnchor for "
                             f"{ctx.expected_pre!r}."),
            ))
        return
    if hunk.post_added_lines:
        if anchors_cover_lines(ctx.valid_post,
                               hunk.post_added_lines,
                               include_enclosing=ctx.include_enclosing,
                               require_full=ctx.require_full):
            direct = (not ctx.include_enclosing) or anchors_cover_lines(
                ctx.valid_post,
                hunk.post_added_lines,
                include_enclosing=False,
                require_full=ctx.require_full,
            )
            covered[(fp, hi)] = "anchored" if direct else "anchored_enclosing"
            return
        violations.append(
            AnchorViolation(
                code="UNCOVERED_HUNK",
                file_path=fp,
                hunk_index=hi,
                image_role="post",
                message=(f"Hunk #{hi} ({hunk.ring}) post lines "
                         f"{hunk.post_added_lines} are uncovered."),
                remediation=(f"Anchor {hunk.post_added_lines} in {fp!r} or "
                             "exempt if non-Ring-1."),
            ))
        return
    if hunk.pre_removed_lines:
        if anchors_cover_lines(ctx.valid_pre,
                               hunk.pre_removed_lines,
                               include_enclosing=ctx.include_enclosing,
                               require_full=ctx.require_full):
            covered[(fp, hi)] = "anchored_pre_deletion"
            return
        if _post_anchors_bracket_deletion(
                ctx.valid_post,
                hunk,
                ctx.post_count,
                include_enclosing=ctx.include_enclosing,
        ):
            covered[(fp, hi)] = "anchored"
            return
        violations.append(
            AnchorViolation(
                code="UNCOVERED_HUNK",
                file_path=fp,
                hunk_index=hi,
                image_role="pre",
                message=(f"Pure-deletion hunk #{hi} removed lines "
                         f"{hunk.pre_removed_lines} without a pre-image anchor "
                         "or strictly bracketing post-image anchor."),
                remediation=(f"Anchor removed lines {hunk.pre_removed_lines} "
                             f"in {ctx.expected_pre!r} or a post anchor "
                             "strictly enclosing both sides of the deletion."),
            ))
        return
    violations.append(
        AnchorViolation(
            code="UNCOVERED_HUNK",
            file_path=fp,
            hunk_index=hi,
            message=f"Empty hunk #{hi} has no removed/added lines to anchor.",
            remediation="Populate pre_removed_lines/post_added_lines or add "
            "a verified exemption.",
        ))


__all__ = [
    "HunkCheckContext",
    "anchors_cover_lines",
    "check_equivalence_hunk",
    "check_transition_hunk",
    "clamp_line",
    "deletion_bracket_pairs",
    "hunk_post_targets",
    "hunk_pre_targets",
]
