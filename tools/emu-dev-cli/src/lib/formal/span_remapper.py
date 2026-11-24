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
"""Pure zero-I/O two-blob `SymbolAnchor` span remapper."""

from __future__ import annotations

from collections.abc import Sequence
import difflib
from typing import Final

from lib.formal.anchor_primitives import (
    FormalGateError,
    require_int,
    split_blob_lines,
)
from lib.formal.anchor_types import RemappedAnchor, SymbolAnchor

__PURE_ZERO_IO__: Final[bool] = True

Opcode = tuple[str, int, int, int, int]


def _validate_aligned_pairs(
    pairs: Sequence[tuple[int, int]],
    origin_count: int,
    candidate_count: int,
    *,
    validate_monotonic: bool,
) -> tuple[tuple[int, int], ...]:
    """Validates 1-based `(origin_line_no, candidate_line_no)` token pairs."""
    out: list[tuple[int, int]] = []
    prev_o, prev_c = 0, 0
    for idx, pair in enumerate(pairs):
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise FormalGateError(
                f"Invalid aligned_token_line_pairs[{idx}]={pair!r}: expected "
                "2-tuple.",
                error_code="INVALID_TOKEN_LINE_PAIR",
                remediation="Supply 1-based (origin_line, candidate_line) "
                "int pairs.",
            )
        try:
            o_ln = require_int(pair[0], label="origin_line", minimum=1)
            c_ln = require_int(pair[1], label="candidate_line", minimum=1)
        except ValueError as exc:
            raise FormalGateError(
                f"Invalid token pair at index {idx}: {pair!r} ({exc}).",
                error_code="INVALID_TOKEN_LINE_PAIR",
                remediation="Emit integer 1-based line numbers >= 1.",
                cause=exc,
            ) from exc
        if o_ln > origin_count:
            raise FormalGateError(
                f"Token pair [{idx}] origin_line={o_ln} outside "
                f"[1, {origin_count}].",
                error_code="INVALID_TOKEN_LINE_PAIR",
                remediation="Recompute pairs against the exact origin blob.",
            )
        if c_ln > candidate_count:
            raise FormalGateError(
                f"Token pair [{idx}] candidate_line={c_ln} outside "
                f"[1, {candidate_count}].",
                error_code="INVALID_TOKEN_LINE_PAIR",
                remediation="Recompute pairs against the exact candidate blob.",
            )
        if validate_monotonic and (o_ln < prev_o or c_ln < prev_c):
            raise FormalGateError(
                f"Non-monotonic token pair at index {idx}: {(o_ln, c_ln)} "
                f"follows {(prev_o, prev_c)}.",
                error_code="NON_MONOTONIC_TOKEN_PAIRS",
                remediation="Sort token line pairs in program order.",
            )
        prev_o, prev_c = o_ln, c_ln
        out.append((o_ln, c_ln))
    return tuple(out)


def _equal_slice_1based(
    i1: int,
    i2: int,
    j1: int,
    o_lo: int,
    o_hi: int,
) -> tuple[int, int]:
    """Maps overlapping `[max(i1, o_lo), min(i2, o_hi))` to 1-based cand."""
    return (j1 + (max(i1, o_lo) - i1) + 1, j1 + (min(i2, o_hi) - i1))


def _collect_span_opcodes(
    o_lo: int,
    o_hi: int,
    opcodes: Sequence[Opcode],
) -> tuple[list[Opcode], list[Opcode]]:
    """Returns `(overlaps, interior_inserts)` touching 0-based `[o_lo, o_hi)`."""
    overlaps: list[Opcode] = []
    inserts: list[Opcode] = []
    for op in opcodes:
        tag, i1, i2, j1, j2 = op
        if tag == "insert":
            # Strict `<` keeps insertions placed immediately before `o_lo` or
            # immediately after `o_hi` as boundary shifts instead of mutations.
            if o_lo < i1 < o_hi and j2 > j1:
                inserts.append(op)
        elif max(i1, o_lo) < min(i2, o_hi):
            overlaps.append(op)
    return overlaps, inserts


def _project_enclosing_via_opcodes(
    anchor: SymbolAnchor,
    opcodes: Sequence[Opcode],
    new_s: int,
    new_e: int,
    cand_count: int,
) -> tuple[int | None, int | None, bool]:
    """Projects enclosing bounds via opcodes and reports whether mutated."""
    enc_s, enc_e = anchor.enclosing_start_line, anchor.enclosing_end_line
    if enc_s is None or enc_e is None:
        return (None, None, False)
    o_lo, o_hi = enc_s - 1, enc_e
    overlaps, inserts = _collect_span_opcodes(o_lo, o_hi, opcodes)
    mutated = bool(inserts) or any(op[0] != "equal" for op in overlaps)
    starts: list[int] = []
    ends: list[int] = []
    for tag, i1, i2, j1, j2 in overlaps:
        if tag == "equal":
            s_ln, e_ln = _equal_slice_1based(i1, i2, j1, o_lo, o_hi)
            starts.append(s_ln)
            ends.append(e_ln)
        elif tag == "replace" and j2 > j1:
            starts.append(j1 + 1)
            ends.append(j2)
    for _, _, _, j1, j2 in inserts:
        starts.append(j1 + 1)
        ends.append(j2)
    lo = min(starts) if starts else new_s
    hi = max(ends) if ends else new_e
    clamped_lo = max(1, min(lo, new_s))
    clamped_hi = min(cand_count, max(hi, new_e)) if cand_count > 0 else new_e
    return (clamped_lo, clamped_hi, mutated)


def _remap_with_tokens(
    anchor: SymbolAnchor,
    pairs: tuple[tuple[int, int], ...],
) -> RemappedAnchor | None:
    """Projects `anchor` using 1-to-1 aligned non-comment token line pairs."""
    matched = [
        (o, c) for o, c in pairs if anchor.start_line <= o <= anchor.end_line
    ]
    if not matched:
        return None
    new_s = min(c for _, c in matched)
    new_e = max(c for _, c in matched)
    enc_s, enc_e = anchor.enclosing_start_line, anchor.enclosing_end_line
    if enc_s is not None and enc_e is not None:
        # Since `enc_s <= start_line <= end_line <= enc_e`, `enc_c` always
        # contains every line from `matched`, so no opcode fallback is needed.
        enc_c = [c for o, c in pairs if enc_s <= o <= enc_e]
        enc_s, enc_e = min(new_s, min(enc_c)), max(new_e, max(enc_c))
    remapped = anchor.with_lines(new_s,
                                 new_e,
                                 enclosing_start_line=enc_s,
                                 enclosing_end_line=enc_e)
    return RemappedAnchor(
        origin_anchor=anchor,
        remapped_anchor=remapped,
        status="mapped_exact_tokens",
        reason=(f"Projected [{anchor.start_line}, {anchor.end_line}] -> "
                f"[{new_s}, {new_e}] via {len(matched)} aligned token(s)."),
        aligned_line_pairs=tuple(dict.fromkeys(matched)),
        used_token_bijection=True,
        line_delta=new_s - anchor.start_line,
    )


def _remap_with_opcodes(
    anchor: SymbolAnchor,
    same_blob: bool,
    cand_count: int,
    opcodes: Sequence[Opcode],
    *,
    note: str = "",
) -> RemappedAnchor:
    """Remaps one `SymbolAnchor` via deterministic `SequenceMatcher` ops."""
    pfx = f"{note} " if note else ""
    if same_blob:
        return RemappedAnchor(
            origin_anchor=anchor,
            remapped_anchor=anchor,
            status="mapped_identical",
            reason=f"{pfx}Origin and candidate blobs are identical.",
            line_delta=0,
        )
    o_lo, o_hi = anchor.start_line - 1, anchor.end_line
    overlaps, inserts = _collect_span_opcodes(o_lo, o_hi, opcodes)
    if overlaps and all(op[0] == "equal" for op in overlaps):
        bounds = [
            _equal_slice_1based(i1, i2, j1, o_lo, o_hi)
            for _, i1, i2, j1, _ in overlaps
        ]
        new_s = min(s for s, _ in bounds)
        new_e = max(e for _, e in bounds)
        enc_s, enc_e, enc_mutated = _project_enclosing_via_opcodes(
            anchor, opcodes, new_s, new_e, cand_count)
        remapped = anchor.with_lines(new_s,
                                     new_e,
                                     enclosing_start_line=enc_s,
                                     enclosing_end_line=enc_e)
        delta = new_s - anchor.start_line
        if inserts:
            added = sum(j2 - j1 for _, _, _, j1, j2 in inserts)
            return RemappedAnchor(
                origin_anchor=anchor,
                remapped_anchor=remapped,
                status="modified",
                reason=(f"{pfx}{added} line(s) inserted inside span "
                        f"[{anchor.start_line}, {anchor.end_line}]."),
                line_delta=delta,
            )
        if enc_mutated:
            return RemappedAnchor(
                origin_anchor=anchor,
                remapped_anchor=remapped,
                status="modified",
                reason=(f"{pfx}Enclosing span [{anchor.enclosing_start_line}, "
                        f"{anchor.enclosing_end_line}] was mutated."),
                line_delta=delta,
            )
        unchanged = (new_s == anchor.start_line and new_e == anchor.end_line and
                     enc_s == anchor.enclosing_start_line and
                     enc_e == anchor.enclosing_end_line)
        return RemappedAnchor(
            origin_anchor=anchor,
            remapped_anchor=remapped,
            status="mapped_identical" if unchanged else "mapped_shifted",
            reason=(f"{pfx}Verbatim span at [{new_s}, {new_e}] "
                    f"(delta {delta:+d})."),
            line_delta=delta,
        )
    if overlaps and all(op[0] == "delete" for op in overlaps):
        return RemappedAnchor(
            origin_anchor=anchor,
            remapped_anchor=None,
            status="deleted",
            reason=(f"{pfx}All lines in "
                    f"[{anchor.start_line}, {anchor.end_line}] were deleted."),
        )
    c_lo: list[int] = []
    c_hi: list[int] = []
    tags: set[str] = set()
    for tag, i1, i2, j1, j2 in overlaps:
        tags.add(tag)
        if tag == "equal":
            s_ln, e_ln = _equal_slice_1based(i1, i2, j1, o_lo, o_hi)
            c_lo.append(s_ln)
            c_hi.append(e_ln)
        elif tag == "replace" and j2 > j1:
            c_lo.append(j1 + 1)
            c_hi.append(j2)
    for _, _, _, j1, j2 in inserts:
        c_lo.append(j1 + 1)
        c_hi.append(j2)
    cand_anchor: SymbolAnchor | None = None
    delta_val: int | None = None
    if c_lo and c_hi:
        new_s, new_e = max(1, min(c_lo)), min(cand_count, max(c_hi))
        enc_s, enc_e, _ = _project_enclosing_via_opcodes(
            anchor, opcodes, new_s, new_e, cand_count)
        cand_anchor = anchor.with_lines(new_s,
                                        new_e,
                                        enclosing_start_line=enc_s,
                                        enclosing_end_line=enc_e)
        delta_val = new_s - anchor.start_line
    return RemappedAnchor(
        origin_anchor=anchor,
        remapped_anchor=cand_anchor,
        status="modified",
        reason=(f"{pfx}Span [{anchor.start_line}, {anchor.end_line}] "
                f"intersects opcodes ({','.join(sorted(tags))})."),
        line_delta=delta_val,
    )


def build_line_diff_opcodes(
    origin_blob_text: str,
    candidate_blob_text: str,
) -> tuple[Opcode, ...]:
    """Returns deterministic `SequenceMatcher` (`autojunk=False`) opcodes."""
    matcher = difflib.SequenceMatcher(
        None,
        split_blob_lines(origin_blob_text),
        split_blob_lines(candidate_blob_text),
        autojunk=False,
    )
    return tuple(matcher.get_opcodes())


def remap_anchor_spans_between_blobs(
    origin_blob_text: str,
    candidate_blob_text: str,
    anchors: Sequence[SymbolAnchor],
    *,
    aligned_token_line_pairs: Sequence[tuple[int, int]] | None = None,
    validate_monotonic_pairs: bool = True,
) -> tuple[RemappedAnchor, ...]:
    """Remaps `SymbolAnchor` spans from `origin_blob_text` to candidate blob.

    Raises:
        FormalGateError: On malformed, out-of-bounds, or non-monotonic entries
            in `aligned_token_line_pairs`.
    """
    o_lines = split_blob_lines(origin_blob_text)
    c_lines = split_blob_lines(candidate_blob_text)
    o_count, c_count = len(o_lines), len(c_lines)
    pairs = (None
             if aligned_token_line_pairs is None else _validate_aligned_pairs(
                 aligned_token_line_pairs,
                 o_count,
                 c_count,
                 validate_monotonic=validate_monotonic_pairs,
             ))
    if not anchors:
        return ()
    same_blob = o_lines == c_lines
    opcodes: tuple[Opcode, ...] | None = None

    def _ops() -> tuple[Opcode, ...]:
        nonlocal opcodes
        if opcodes is None:
            opcodes = tuple(
                difflib.SequenceMatcher(None, o_lines, c_lines,
                                        autojunk=False).get_opcodes())
        return opcodes

    out: list[RemappedAnchor] = []
    for anchor in anchors:
        if o_count == 0 or anchor.end_line > o_count:
            out.append(
                RemappedAnchor(
                    origin_anchor=anchor,
                    remapped_anchor=None,
                    status="unmapped_out_of_bounds",
                    reason=(f"Origin [{anchor.start_line}, {anchor.end_line}] "
                            f"exceeds line count {o_count}."),
                ))
            continue
        if (anchor.enclosing_end_line is not None and
                anchor.enclosing_end_line > o_count):
            out.append(
                RemappedAnchor(
                    origin_anchor=anchor,
                    remapped_anchor=None,
                    status="unmapped_out_of_bounds",
                    reason=(f"Enclosing span [{anchor.enclosing_start_line}, "
                            f"{anchor.enclosing_end_line}] exceeds {o_count}."),
                ))
            continue
        if pairs is not None:
            hit = _remap_with_tokens(anchor, pairs)
            if hit is not None:
                out.append(hit)
                continue
            out.append(
                _remap_with_opcodes(
                    anchor,
                    same_blob,
                    c_count,
                    _ops(),
                    note="No aligned token overlapped span; fallback used.",
                ))
            continue
        out.append(_remap_with_opcodes(anchor, same_blob, c_count, _ops()))
    return tuple(out)


def all_anchors_remapped_valid(remapped: Sequence[RemappedAnchor]) -> bool:
    """Returns True when every remapped anchor maps cleanly without mutation."""
    return all(item.is_valid for item in remapped)


__all__ = [
    "all_anchors_remapped_valid",
    "build_line_diff_opcodes",
    "remap_anchor_spans_between_blobs",
]
