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
"""Pure zero-I/O immutable `DiffHunkSpan` and `FileDiffLineSpans` records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from lib.formal.anchor_primitives import (
    DiffFileKind,
    VALID_DIFF_FILE_KINDS,
    normalize_line_tuple,
    normalize_relative_path,
    require_bool,
    require_int,
    require_str,
)

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True)
class DiffHunkSpan:
    """Immutable line-number span extracted from a single unified diff hunk."""

    hunk_index: int
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    pre_removed_lines: tuple[int, ...] = ()
    post_added_lines: tuple[int, ...] = ()
    section_header: str = ""
    old_no_newline_at_eof: bool = False
    new_no_newline_at_eof: bool = False

    def __post_init__(self) -> None:
        idx = require_int(self.hunk_index, label="hunk_index", minimum=0)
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
        header = require_str(self.section_header, label="section_header")
        old_eof = require_bool(self.old_no_newline_at_eof,
                               label="old_no_newline_at_eof")
        new_eof = require_bool(self.new_no_newline_at_eof,
                               label="new_no_newline_at_eof")
        object.__setattr__(self, "hunk_index", idx)
        object.__setattr__(self, "old_start", old_s)
        object.__setattr__(self, "old_count", old_c)
        object.__setattr__(self, "new_start", new_s)
        object.__setattr__(self, "new_count", new_c)
        object.__setattr__(self, "pre_removed_lines", pre)
        object.__setattr__(self, "post_added_lines", post)
        object.__setattr__(self, "section_header", header)
        object.__setattr__(self, "old_no_newline_at_eof", old_eof)
        object.__setattr__(self, "new_no_newline_at_eof", new_eof)

    @property
    def pre_line_span(self) -> tuple[int, int] | None:
        """Returns inclusive 1-based `(start, end)` removed line range."""
        if not self.pre_removed_lines:
            return None
        return (self.pre_removed_lines[0], self.pre_removed_lines[-1])

    @property
    def post_line_span(self) -> tuple[int, int] | None:
        """Returns inclusive 1-based `(start, end)` added line range."""
        if not self.post_added_lines:
            return None
        return (self.post_added_lines[0], self.post_added_lines[-1])

    @property
    def is_pure_addition(self) -> bool:
        """Returns True when hunk adds lines with zero removals."""
        return bool(self.post_added_lines) and not self.pre_removed_lines

    @property
    def is_pure_deletion(self) -> bool:
        """Returns True when hunk removes lines with zero additions."""
        return bool(self.pre_removed_lines) and not self.post_added_lines


def _validate_status_flags(
    status: DiffFileKind,
    old_p: str | None,
    new_p: str | None,
    is_binary: bool,
    is_rename: bool,
    is_copy: bool,
) -> None:
    if is_rename and is_copy:
        raise ValueError(
            "Invalid FileDiffLineSpans: is_rename and is_copy cannot both be "
            "True.")
    if is_binary and status != "binary":
        raise ValueError(f"Invalid FileDiffLineSpans: is_binary=True requires "
                         f"status='binary', got {status!r}.")
    if status == "binary" and not is_binary:
        raise ValueError("Invalid FileDiffLineSpans: status='binary' requires "
                         "is_binary=True.")
    if status == "added" and old_p is not None:
        raise ValueError(f"Invalid FileDiffLineSpans: status='added' requires "
                         f"old_path=None, got {old_p!r}.")
    if status == "deleted" and new_p is not None:
        raise ValueError(
            f"Invalid FileDiffLineSpans: status='deleted' requires "
            f"new_path=None, got {new_p!r}.")
    if is_rename and status not in ("renamed", "binary"):
        raise ValueError(f"Invalid FileDiffLineSpans: is_rename=True requires "
                         f"status='renamed' or 'binary', got {status!r}.")
    if is_copy and status not in ("copied", "binary"):
        raise ValueError(f"Invalid FileDiffLineSpans: is_copy=True requires "
                         f"status='copied' or 'binary', got {status!r}.")
    if status == "renamed" and (not is_rename or old_p is None or
                                new_p is None):
        raise ValueError("Invalid FileDiffLineSpans: status='renamed' requires "
                         "is_rename=True with non-None old_path and new_path.")
    if status == "copied" and (not is_copy or old_p is None or new_p is None):
        raise ValueError("Invalid FileDiffLineSpans: status='copied' requires "
                         "is_copy=True with non-None old_path and new_path.")


@dataclass(frozen=True)
class FileDiffLineSpans:
    """Immutable unified-diff span summary for a single file."""

    old_path: str | None
    new_path: str | None
    pre_removed_lines: frozenset[int] = frozenset()
    post_added_lines: frozenset[int] = frozenset()
    hunks: tuple[DiffHunkSpan, ...] = ()
    status: DiffFileKind = "modified"
    is_binary: bool = False
    is_rename: bool = False
    is_copy: bool = False
    similarity: int | None = None
    old_mode: str = ""
    new_mode: str = ""

    def __post_init__(self) -> None:
        norm_old = (normalize_relative_path(self.old_path, label="old_path")
                    if self.old_path is not None else None)
        norm_new = (normalize_relative_path(self.new_path, label="new_path")
                    if self.new_path is not None else None)
        if norm_old is None and norm_new is None:
            raise ValueError(
                "Invalid FileDiffLineSpans: old_path and new_path cannot both "
                "be None.")
        if self.status not in VALID_DIFF_FILE_KINDS:
            raise ValueError(f"Invalid status={self.status!r}: expected one of "
                             f"{sorted(VALID_DIFF_FILE_KINDS)}.")
        is_bin = require_bool(self.is_binary, label="is_binary")
        is_ren = require_bool(self.is_rename, label="is_rename")
        is_cpy = require_bool(self.is_copy, label="is_copy")
        _validate_status_flags(self.status, norm_old, norm_new, is_bin, is_ren,
                               is_cpy)
        frozen_hunks = tuple(self.hunks)
        for idx, h in enumerate(frozen_hunks):
            if not isinstance(h, DiffHunkSpan):
                raise ValueError(
                    f"Invalid hunks[{idx}]={h!r}: expected DiffHunkSpan, got "
                    f"{type(h).__name__}.")
        if self.similarity is not None:
            sim = require_int(self.similarity, label="similarity", minimum=0)
            if sim > 100:
                raise ValueError(
                    f"Invalid similarity={sim!r}: expected 0..100.")
            object.__setattr__(self, "similarity", sim)
        raw_pre = {
            require_int(ln, label="pre_removed_lines", minimum=1)
            for ln in self.pre_removed_lines
        }
        raw_post = {
            require_int(ln, label="post_added_lines", minimum=1)
            for ln in self.post_added_lines
        }
        union_pre = {ln for h in frozen_hunks for ln in h.pre_removed_lines}
        union_post = {ln for h in frozen_hunks for ln in h.post_added_lines}
        old_m = require_str(self.old_mode, label="old_mode")
        new_m = require_str(self.new_mode, label="new_mode")
        object.__setattr__(self, "old_path", norm_old)
        object.__setattr__(self, "new_path", norm_new)
        object.__setattr__(self, "hunks", frozen_hunks)
        object.__setattr__(self, "pre_removed_lines",
                           frozenset(raw_pre | union_pre))
        object.__setattr__(self, "post_added_lines",
                           frozenset(raw_post | union_post))
        object.__setattr__(self, "is_binary", is_bin)
        object.__setattr__(self, "is_rename", is_ren)
        object.__setattr__(self, "is_copy", is_cpy)
        object.__setattr__(self, "old_mode", old_m)
        object.__setattr__(self, "new_mode", new_m)

    @property
    def canonical_path(self) -> str:
        """Returns `new_path` when present, else `old_path` (deletions)."""
        if self.new_path is not None:
            return self.new_path
        assert self.old_path is not None
        return self.old_path

    @property
    def is_addition(self) -> bool:
        """Returns True for whole-file additions (`--- /dev/null`)."""
        return self.old_path is None and self.new_path is not None

    @property
    def is_deletion(self) -> bool:
        """Returns True for whole-file deletions (`+++ /dev/null`)."""
        return self.new_path is None and self.old_path is not None

    @property
    def sorted_pre_removed_lines(self) -> tuple[int, ...]:
        """Returns sorted pre-image removed 1-based line numbers."""
        return tuple(sorted(self.pre_removed_lines))

    @property
    def sorted_post_added_lines(self) -> tuple[int, ...]:
        """Returns sorted post-image added 1-based line numbers."""
        return tuple(sorted(self.post_added_lines))


__all__ = [
    "DiffHunkSpan",
    "FileDiffLineSpans",
]
