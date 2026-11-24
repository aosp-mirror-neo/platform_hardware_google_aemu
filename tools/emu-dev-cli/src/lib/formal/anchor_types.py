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
"""Pure zero-I/O immutable `SymbolAnchor`, `RemappedAnchor`, and hunk types."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Final

from lib.formal.anchor_primitives import (
    AnchorImageRole,
    HunkRing,
    RemapStatus,
    SUCCESSFUL_REMAP_STATUSES,
    VALID_HUNK_RINGS,
    VALID_IMAGE_ROLES,
    VALID_REMAP_STATUSES,
    normalize_line_tuple,
    normalize_relative_path,
    require_bool,
    require_int,
    require_nonempty_str,
    require_str,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class SymbolAnchor:
    """Immutable anchor binding a formal symbol to a bounded line span."""

    file_path: str
    symbol_name: str
    start_line: int
    end_line: int
    image_role: AnchorImageRole = "post"
    formal_symbol: str = ""
    enclosing_start_line: int | None = None
    enclosing_end_line: int | None = None
    anchor_id: str = ""

    def __post_init__(self) -> None:
        clean_path = normalize_relative_path(self.file_path, label="file_path")
        clean_sym = require_nonempty_str(self.symbol_name,
                                         label="symbol_name").strip()
        start = require_int(self.start_line, label="start_line", minimum=1)
        end = require_int(self.end_line, label="end_line", minimum=1)
        if end < start:
            raise ValueError(
                f"Invalid SymbolAnchor span [{start}, {end}] for "
                f"{clean_path}:{clean_sym!r}: end_line must be >= start_line.")
        if self.image_role not in VALID_IMAGE_ROLES:
            raise ValueError(
                f"Invalid image_role={self.image_role!r}: expected 'pre' or "
                "'post'.")
        enc_s = self.enclosing_start_line
        enc_e = self.enclosing_end_line
        if (enc_s is None) != (enc_e is None):
            raise ValueError(
                f"Invalid enclosing span ({enc_s!r}, {enc_e!r}) on "
                f"{clean_path}:{clean_sym!r}: pass both bounds or neither.")
        if enc_s is not None and enc_e is not None:
            lo = require_int(enc_s, label="enclosing_start_line", minimum=1)
            hi = require_int(enc_e, label="enclosing_end_line", minimum=1)
            if lo > start or hi < end:
                raise ValueError(
                    f"Invalid enclosing span [{lo}, {hi}] for anchor "
                    f"[{start}, {end}] on {clean_path}:{clean_sym!r}: must "
                    "contain [start_line, end_line].")
            object.__setattr__(self, "enclosing_start_line", lo)
            object.__setattr__(self, "enclosing_end_line", hi)
        formal_sym = require_str(self.formal_symbol,
                                 label="formal_symbol").strip()
        anchor_id = require_str(self.anchor_id, label="anchor_id").strip()
        object.__setattr__(self, "file_path", clean_path)
        object.__setattr__(self, "symbol_name", clean_sym)
        object.__setattr__(self, "start_line", start)
        object.__setattr__(self, "end_line", end)
        object.__setattr__(self, "formal_symbol", formal_sym)
        object.__setattr__(self, "anchor_id", anchor_id)

    def effective_span(
        self,
        *,
        include_enclosing: bool = True,
    ) -> tuple[int, int]:
        """Returns inclusive `[lo, hi]` span with optional enclosing bounds."""
        if (include_enclosing and self.enclosing_start_line is not None and
                self.enclosing_end_line is not None):
            return (self.enclosing_start_line, self.enclosing_end_line)
        return (self.start_line, self.end_line)

    def intersects_span(
        self,
        start: int,
        end: int,
        *,
        include_enclosing: bool = True,
    ) -> bool:
        """Returns True if inclusive span `[start, end]` intersects anchor."""
        lo, hi = self.effective_span(include_enclosing=include_enclosing)
        return max(lo, start) <= min(hi, end)

    def intersects_lines(
        self,
        lines: Iterable[int],
        *,
        include_enclosing: bool = True,
    ) -> bool:
        """Returns True if any 1-based line in `lines` lies inside anchor."""
        lo, hi = self.effective_span(include_enclosing=include_enclosing)
        return any(lo <= ln <= hi for ln in lines)

    def with_lines(
        self,
        start_line: int,
        end_line: int,
        *,
        enclosing_start_line: int | None = None,
        enclosing_end_line: int | None = None,
    ) -> SymbolAnchor:
        """Returns a copy of this anchor with updated line bounds."""
        return replace(
            self,
            start_line=start_line,
            end_line=end_line,
            enclosing_start_line=enclosing_start_line,
            enclosing_end_line=enclosing_end_line,
        )


@dataclass(frozen=True)
class RemappedAnchor:
    """Outcome of remapping one `SymbolAnchor` between two blob snapshots."""

    origin_anchor: SymbolAnchor
    remapped_anchor: SymbolAnchor | None
    status: RemapStatus
    reason: str = ""
    aligned_line_pairs: tuple[tuple[int, int], ...] = ()
    used_token_bijection: bool = False
    line_delta: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.origin_anchor, SymbolAnchor):
            raise ValueError(
                f"Invalid origin_anchor={self.origin_anchor!r}: expected "
                "SymbolAnchor.")
        if (self.remapped_anchor is not None and
                not isinstance(self.remapped_anchor, SymbolAnchor)):
            raise ValueError(
                f"Invalid remapped_anchor={self.remapped_anchor!r}: expected "
                "SymbolAnchor or None.")
        if self.status not in VALID_REMAP_STATUSES:
            raise ValueError(
                f"Invalid remap status={self.status!r}: expected one of "
                f"{sorted(VALID_REMAP_STATUSES)}.")
        if (self.status in SUCCESSFUL_REMAP_STATUSES and
                self.remapped_anchor is None):
            raise ValueError(
                f"Remap status {self.status!r} requires a non-None "
                "remapped_anchor.")
        if (self.status in ("deleted", "unmapped_out_of_bounds") and
                self.remapped_anchor is not None):
            raise ValueError(
                f"Remap status {self.status!r} requires remapped_anchor=None.")
        pairs: list[tuple[int, int]] = []
        for idx, p in enumerate(self.aligned_line_pairs):
            if not isinstance(p, (tuple, list)) or len(p) != 2:
                raise ValueError(
                    f"Invalid aligned_line_pairs[{idx}]={p!r}: expected a "
                    "2-element (origin_line, candidate_line) tuple.")
            pairs.append((
                require_int(p[0], label="origin_line", minimum=1),
                require_int(p[1], label="candidate_line", minimum=1),
            ))
        if self.line_delta is not None and (isinstance(
                self.line_delta, bool) or not isinstance(self.line_delta, int)):
            raise ValueError(
                f"Invalid line_delta={self.line_delta!r}: expected int or None."
            )
        reason = require_str(self.reason, label="reason")
        flag = require_bool(self.used_token_bijection,
                            label="used_token_bijection")
        object.__setattr__(self, "aligned_line_pairs", tuple(pairs))
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "used_token_bijection", flag)

    @property
    def is_valid(self) -> bool:
        """Returns True iff the anchor remapped cleanly without mutation."""
        return (self.status in SUCCESSFUL_REMAP_STATUSES and
                self.remapped_anchor is not None)


@dataclass(frozen=True)
class StatefulHunkSpan:
    """Immutable per-hunk stateful diff obligation checked by anchors."""

    file_path: str
    hunk_index: int
    ring: HunkRing = "ring1"
    old_path: str | None = None
    pre_removed_lines: tuple[int, ...] = ()
    post_added_lines: tuple[int, ...] = ()
    old_start: int = 0
    old_count: int = 0
    new_start: int = 0
    new_count: int = 0
    is_file_deletion: bool = False
    enclosing_symbol: str = ""
    description: str = ""

    def __post_init__(self) -> None:
        clean_file = normalize_relative_path(self.file_path, label="file_path")
        clean_old = (normalize_relative_path(self.old_path, label="old_path")
                     if self.old_path is not None else None)
        idx = require_int(self.hunk_index, label="hunk_index", minimum=0)
        if self.ring not in VALID_HUNK_RINGS:
            raise ValueError(f"Invalid ring={self.ring!r}: expected one of "
                             f"{sorted(VALID_HUNK_RINGS)}.")
        old_s = require_int(self.old_start, label="old_start", minimum=0)
        old_c = require_int(self.old_count, label="old_count", minimum=0)
        new_s = require_int(self.new_start, label="new_start", minimum=0)
        new_c = require_int(self.new_count, label="new_count", minimum=0)
        if old_s == 0 and old_c > 0:
            raise ValueError(
                f"Invalid hunk {idx}: old_start=0 with old_count={old_c} > 0.")
        if new_s == 0 and new_c > 0:
            raise ValueError(
                f"Invalid hunk {idx}: new_start=0 with new_count={new_c} > 0.")
        pre = normalize_line_tuple(self.pre_removed_lines,
                                   label="pre_removed_lines")
        post = normalize_line_tuple(self.post_added_lines,
                                    label="post_added_lines")
        is_del = require_bool(self.is_file_deletion, label="is_file_deletion")
        enc_sym = require_str(self.enclosing_symbol, label="enclosing_symbol")
        desc = require_str(self.description, label="description")
        object.__setattr__(self, "file_path", clean_file)
        object.__setattr__(self, "old_path", clean_old)
        object.__setattr__(self, "hunk_index", idx)
        object.__setattr__(self, "pre_removed_lines", pre)
        object.__setattr__(self, "post_added_lines", post)
        object.__setattr__(self, "old_start", old_s)
        object.__setattr__(self, "old_count", old_c)
        object.__setattr__(self, "new_start", new_s)
        object.__setattr__(self, "new_count", new_c)
        object.__setattr__(self, "is_file_deletion", is_del)
        object.__setattr__(self, "enclosing_symbol", enc_sym)
        object.__setattr__(self, "description", desc)

    @property
    def is_ring1(self) -> bool:
        """Returns True when this hunk carries a direct Ring-1 state change."""
        return self.ring == "ring1"

    @property
    def is_pure_deletion_hunk(self) -> bool:
        """Returns True when this hunk removes lines with no additions."""
        return bool(self.pre_removed_lines) and not self.post_added_lines


@dataclass(frozen=True)
class ApprovedHunkExemption:
    """Stage-2-verified exemption covering one non-Ring-1 auxiliary hunk.

    `stage2_verified` defaults to `False` (fail-closed) so callers must
    explicitly attest Stage-2 verification before an exemption is accepted.
    """

    file_path: str
    hunk_index: int
    reason: str
    stage2_verified: bool = False
    exemption_id: str = ""
    ring: HunkRing = "ring2"

    def __post_init__(self) -> None:
        clean_file = normalize_relative_path(self.file_path, label="file_path")
        idx = require_int(self.hunk_index, label="hunk_index", minimum=0)
        reason = require_nonempty_str(self.reason, label="reason").strip()
        if self.ring not in VALID_HUNK_RINGS:
            raise ValueError(
                f"Invalid exemption ring={self.ring!r}: expected one of "
                f"{sorted(VALID_HUNK_RINGS)}.")
        verified = require_bool(self.stage2_verified, label="stage2_verified")
        ex_id = require_str(self.exemption_id, label="exemption_id").strip()
        object.__setattr__(self, "file_path", clean_file)
        object.__setattr__(self, "hunk_index", idx)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "stage2_verified", verified)
        object.__setattr__(self, "exemption_id", ex_id)


__all__ = [
    "ApprovedHunkExemption",
    "RemappedAnchor",
    "StatefulHunkSpan",
    "SymbolAnchor",
]
