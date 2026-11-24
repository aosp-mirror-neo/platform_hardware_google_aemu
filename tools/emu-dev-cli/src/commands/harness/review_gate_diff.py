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
"""Pure zero-I/O unified diff slicing and `FileDiffLineSpans` routing counts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import PurePosixPath
import re
from typing import Any, Final

from commands.harness.review_gate_schema import normalize_line_map
from lib.formal.anchors import (
    DEV_NULL_PATH,
    FileDiffLineSpans,
    FormalGateError,
    HUNK_HEADER_RE,
    PrefixMode,
    parse_diff_git_header_info,
    parse_unified_diff_list,
    split_blob_lines,
    unquote_git_diff_path,
)

__PURE_ZERO_IO__: Final[bool] = True


def extract_manifest_diff_text(target_manifest: Mapping[str, Any]) -> str:
    """Returns unified diff text, preferring `full_diff_text` over `diff_text`."""
    return str(
        target_manifest.get("full_diff_text") or
        target_manifest.get("diff_text") or
        target_manifest.get("unified_diff") or "")


def incremental_changed_lines(
    target_manifest: Mapping[str, Any],) -> dict[str, set[int]] | None:
    """Returns allowed lines map when `review_scope == 'incremental'`."""
    if target_manifest.get("review_scope") != "incremental":
        return None
    if "changed_lines_by_file" not in target_manifest:
        return None
    return normalize_line_map(target_manifest.get("changed_lines_by_file"),
                              keep_empty=True)


def _parse_spans(diff_text: str) -> tuple[FileDiffLineSpans, ...]:
    if not diff_text or not diff_text.strip():
        return ()
    try:
        return parse_unified_diff_list(diff_text, strict=False)
    except FormalGateError:
        return ()


def extract_diff_spans_map(diff_text: str) -> dict[str, FileDiffLineSpans]:
    """Parses `diff_text` (`strict=False`) keyed by `span.canonical_path`."""
    return {span.canonical_path: span for span in _parse_spans(diff_text)}


def _sorted_lines(m: Mapping[str, AbstractSet[int]]) -> dict[str, list[int]]:
    return {p: sorted(ls) for p, ls in sorted(m.items())}


def extract_all_removed_lines(
    diff_text: str, *, deletions_only: bool = False) -> dict[str, list[int]]:
    """Extracts sorted pre-image removed lines across diff sections."""
    removed: dict[str, set[int]] = {}
    for span in _parse_spans(diff_text):
        if span.pre_removed_lines and (not deletions_only or span.is_deletion):
            removed.setdefault(span.canonical_path, set()).update(
                span.pre_removed_lines)
    return _sorted_lines(removed)


def extract_deleted_file_removed_lines(diff_text: str) -> dict[str, list[int]]:
    """Extracts sorted pre-image removed lines for whole-file deletions."""
    return extract_all_removed_lines(diff_text, deletions_only=True)


def resolve_manifest_removed_lines(
    target_manifest: Mapping[str, Any]) -> dict[str, list[int]]:
    """Returns `removed_lines_by_file`, deriving removed lines on full scope."""
    raw = target_manifest.get("removed_lines_by_file")
    if raw is not None:
        return _sorted_lines(normalize_line_map(raw))
    if target_manifest.get("review_scope") == "incremental":
        return {}
    return extract_all_removed_lines(
        extract_manifest_diff_text(target_manifest))


def _group_removed_by_source(
    diff_text: str) -> dict[tuple[str, str | None], tuple[set[int], bool]]:
    grouped: dict[tuple[str, str | None], tuple[set[int], bool]] = {}
    for sp in _parse_spans(diff_text):
        if sp.pre_removed_lines or sp.is_deletion:
            key = (sp.canonical_path, sp.old_path)
            lines, was_del = grouped.get(key, (set(), False))
            grouped[key] = (lines | sp.pre_removed_lines,
                            was_del or sp.is_deletion)
    return grouped


def compute_removed_lines_delta(
    prev_full_diff: str, curr_full_diff: str) -> dict[str, list[int]]:
    """Computes newly removed pre-image line numbers between two patchsets."""
    curr = _group_removed_by_source(curr_full_diff)
    if not curr:
        return {}
    prev = _group_removed_by_source(prev_full_diff)
    removed: dict[str, set[int]] = {}
    for key, (lines, is_del) in curr.items():
        if not lines:
            continue
        prior = prev.get(key)
        delta = (lines if prior is None or (is_del and not prior[1])
                 else lines - prior[0])
        if delta:
            removed.setdefault(key[0], set()).update(delta)
    return _sorted_lines(removed)


def _decode_path(raw: str, strip_prefix: PrefixMode) -> str | None:
    try:
        out = unquote_git_diff_path(raw, strip_prefix=strip_prefix,
                                    allow_dev_null=True)
    except (FormalGateError, ValueError):
        return None
    return None if out == DEV_NULL_PATH else out


def _is_dev_null(raw: str) -> bool:
    return raw.split("\t", 1)[0] == DEV_NULL_PATH


def _lookup_span_lines(
    line_map: Mapping[str, AbstractSet[int]], canon: str, old_path: str | None,
    canonical_paths: AbstractSet[str] = frozenset()) -> frozenset[int]:
    lines = frozenset(line_map.get(canon) or ())
    if old_path and old_path != canon and old_path not in canonical_paths:
        lines |= frozenset(line_map.get(old_path) or ())
    return lines


@dataclass
class _HunkBuffer:
    lines: list[str]
    old_ln: int
    old_rem: int
    new_ln: int
    new_rem: int
    post_lines: set[int] = field(default_factory=set)
    pre_lines: set[int] = field(default_factory=set)
    add_lines: set[int] = field(default_factory=set)
    del_counts: dict[int, int] = field(default_factory=dict)

    @classmethod
    def from_header(cls, line: str, m: re.Match[str]) -> _HunkBuffer:
        o_c = 1 if m.group(2) is None else int(m.group(2))
        n_s, n_c = int(m.group(3)), 1 if m.group(4) is None else int(m.group(4))
        post = {max(1, n_s)} if n_c == 0 else set()
        return cls([line], int(m.group(1)), o_c, n_s, n_c, post_lines=post)

    @property
    def active(self) -> bool:
        return self.old_rem > 0 or self.new_rem > 0

    def consume_line(self, line: str) -> None:
        self.lines.append(line)
        if line.startswith("+") and self.new_rem > 0:
            self.post_lines.add(self.new_ln)
            self.add_lines.add(self.new_ln)
            self.new_ln, self.new_rem = self.new_ln + 1, self.new_rem - 1
        elif line.startswith("-") and self.old_rem > 0:
            self.pre_lines.add(self.old_ln)
            anchor = max(1, self.new_ln)
            self.post_lines.add(anchor)
            self.del_counts[anchor] = self.del_counts.get(anchor, 0) + 1
            self.old_ln, self.old_rem = self.old_ln + 1, self.old_rem - 1
        elif (line.startswith(" ") or not line) and self.old_rem > 0 and self.new_rem > 0:
            self.old_ln, self.new_ln = self.old_ln + 1, self.new_ln + 1
            self.old_rem, self.new_rem = self.old_rem - 1, self.new_rem - 1


_SectionRecord = tuple[str, "str | None", list[str], list[_HunkBuffer]]


@dataclass
class _SectionBuffer:
    headers: list[str] = field(default_factory=list)
    no_prefix: bool = False
    saw_minus: bool = False
    saw_plus: bool = False
    saw_binary: bool = False
    git_old: str | None = None
    git_new: str | None = None
    old_path: str | None = None
    new_path: str | None = None
    hunks: list[_HunkBuffer] = field(default_factory=list)
    cur_hunk: _HunkBuffer | None = None

    def close_hunk(self) -> None:
        if self.cur_hunk is not None:
            self.hunks.append(self.cur_hunk)
            self.cur_hunk = None

    def flush_into(self, sections: list[_SectionRecord]) -> None:
        self.close_hunk()
        canon = self.new_path if self.new_path is not None else self.old_path
        if self.saw_minus and self.saw_plus and self.hunks and canon:
            sections.append((canon, self.old_path, self.headers, self.hunks))
        self.headers, self.hunks = [], []
        self.no_prefix = self.saw_minus = self.saw_plus = False
        self.saw_binary = False
        self.git_old = self.git_new = self.old_path = self.new_path = None

    def feed(self, line: str, sections: list[_SectionRecord]) -> None:
        if line.startswith("\\ ") and self.hunks:
            self.hunks[-1].lines.append(line)
        elif line.startswith("--- "):
            raw = line[4:]
            mode: PrefixMode = "none" if self.no_prefix else "a/"
            bad_hdr = (self.git_old is not None and not _is_dev_null(raw) and
                       _decode_path(raw, mode) != self.git_old)
            if self.saw_minus or self.saw_plus or self.saw_binary or bad_hdr:
                self.flush_into(sections)
                mode = "a/"
            self.headers.append(line)
            self.saw_minus = True
            self.old_path = _decode_path(raw, mode)
        elif line.startswith("+++ ") and self.saw_minus and not self.saw_plus:
            raw = line[4:]
            cand = _decode_path(raw, "none" if self.no_prefix else "b/")
            if (self.git_new is not None and not _is_dev_null(raw) and
                    cand != self.git_new):
                self.headers = self.headers[-1:]
                self.old_path = _decode_path(self.headers[0][4:], "a/")
                self.no_prefix = False
                self.git_old = self.git_new = None
                cand = _decode_path(raw, "b/")
            self.headers.append(line)
            self.saw_plus, self.new_path = True, cand
        elif line.startswith("@@") and self.saw_minus and self.saw_plus:
            match = HUNK_HEADER_RE.match(line)
            if match:
                self.cur_hunk = _HunkBuffer.from_header(line, match)
        elif self.headers and not self.saw_minus:
            if line == "GIT binary patch" or (
                    line.startswith(("Binary files ", "Files ")) and
                    line.endswith(" differ")):
                self.saw_binary = True
            self.headers.append(line)


def _parse_diff_sections(diff_text: str) -> list[_SectionRecord]:
    sections: list[_SectionRecord] = []
    sec = _SectionBuffer()
    for line in split_blob_lines(diff_text):
        # `diff --git ` forces a section boundary even on truncated hunks.
        if line.startswith("diff --git "):
            sec.flush_into(sections)
            sec.headers = [line]
            try:
                sec.git_old, sec.git_new, sec.no_prefix = (
                    parse_diff_git_header_info(line))
            except FormalGateError:
                pass
            continue
        if sec.cur_hunk is not None and sec.cur_hunk.active:
            match = HUNK_HEADER_RE.match(line) if line.startswith("@@") else None
            if match:
                sec.close_hunk()
                sec.cur_hunk = _HunkBuffer.from_header(line, match)
            else:
                sec.cur_hunk.consume_line(line)
                if not sec.cur_hunk.active:
                    sec.close_hunk()
            continue
        sec.feed(line, sections)
    sec.flush_into(sections)
    return sections


def filter_unified_diff_to_lines(
    diff_text: str,
    allowed_lines_by_file: Mapping[str, AbstractSet[int] | Sequence[int]],
    *,
    removed_lines_by_file: (Mapping[str, AbstractSet[int] | Sequence[int]] |
                            None) = None,
) -> str:
    """Slices `diff_text` to complete unified diff hunks matching allowed lines."""
    if not diff_text or not diff_text.strip():
        return ""
    post_map = normalize_line_map(allowed_lines_by_file)
    pre_map = normalize_line_map(removed_lines_by_file)
    if not post_map and not pre_map:
        return ""
    sections = _parse_diff_sections(diff_text)
    canonical_paths = {canon for canon, _, _, _ in sections}
    out_lines: list[str] = []
    for canon, old_path, headers, hunks in sections:
        allowed_post = _lookup_span_lines(post_map, canon, old_path,
                                          canonical_paths)
        allowed_pre = _lookup_span_lines(pre_map, canon, old_path,
                                         canonical_paths)
        kept = [
            h.lines for h in hunks
            if (h.post_lines & allowed_post) or (h.pre_lines & allowed_pre)
        ]
        if kept:
            out_lines.extend(headers)
            for h_lines in kept:
                out_lines.extend(h_lines)
    return ("\n".join(out_lines) + "\n") if out_lines else ""


def _is_code_path(path: str | None, exts: AbstractSet[str]) -> bool:
    return bool(path) and PurePosixPath(path).suffix.lower() in exts


def _count_from_line_maps(
    changed_lines_by_file: Mapping[str, Any],
    removed_lines_by_file: Mapping[str, Any] | None,
    code_extensions: AbstractSet[str],
) -> tuple[list[str], int]:
    code_files: list[str] = []
    seen: set[str] = set()
    total = 0
    for src, keep_empty in ((changed_lines_by_file, True),
                            (removed_lines_by_file, False)):
        for p, lines in normalize_line_map(src, keep_empty=keep_empty).items():
            if not _is_code_path(p, code_extensions):
                continue
            if lines or (keep_empty and p not in seen):
                if p not in seen:
                    code_files.append(p)
                    seen.add(p)
                total += len(lines)
    return code_files, total


def _hunk_excess_del(hunk: _HunkBuffer, allowed_post: AbstractSet[int]) -> int:
    """Counts removed lines anchored in `allowed_post` beyond paired `+` runs."""
    removed = 0
    for anchor, count in hunk.del_counts.items():
        if anchor not in allowed_post:
            continue
        off = paired = 0
        while ((anchor + off) in hunk.add_lines and
               (off == 0 or (anchor + off) not in hunk.del_counts)):
            paired += (anchor + off) in allowed_post
            off += 1
        removed += max(0, count - paired)
    return removed


def _span_delta(
    span: FileDiffLineSpans, post_map: Mapping[str, AbstractSet[int]],
    pre_map: Mapping[str, AbstractSet[int]], has_removed: bool,
    hunks: Sequence[_HunkBuffer], canon_paths: AbstractSet[str],
) -> int:
    allowed_post = _lookup_span_lines(post_map, span.canonical_path,
                                      span.old_path, canon_paths)
    added = len(span.post_added_lines & allowed_post)
    if has_removed:
        allowed_pre = _lookup_span_lines(pre_map, span.canonical_path,
                                         span.old_path, canon_paths)
        return added + len(span.pre_removed_lines & allowed_pre)
    return added + sum(
        _hunk_excess_del(h, allowed_post) for h in hunks if h.del_counts)


def count_code_lines_changed(
    diff_text: str,
    changed_lines_by_file: Mapping[str, Any],
    code_extensions: AbstractSet[str],
    *,
    is_incremental: bool = False,
    removed_lines_by_file: Mapping[str, Any] | None = None,
) -> tuple[list[str], int]:
    """Counts added + removed code lines via `FileDiffLineSpans`, or line-map fallback.

    In incremental mode, pass `removed_lines_by_file={}` for explicit zero
    deletions vs `None` to count excess deletions anchored in `changed_lines_by_file`.
    """
    spans = _parse_spans(diff_text)
    if not spans:
        return _count_from_line_maps(changed_lines_by_file,
                                     removed_lines_by_file, code_extensions)
    has_rem = removed_lines_by_file is not None
    post_map = normalize_line_map(changed_lines_by_file) if is_incremental else {}
    pre_map = (normalize_line_map(removed_lines_by_file)
               if is_incremental and has_rem else {})
    queues: dict[str, list[list[_HunkBuffer]]] = {}
    if is_incremental and not has_rem:
        for canon, _old, _hdrs, hunks in _parse_diff_sections(diff_text):
            queues.setdefault(canon, []).append(hunks)
    canon_paths = {s.canonical_path for s in spans}
    files: list[str] = []
    seen: set[str] = set()
    total = 0
    for sp in spans:
        hunks = queues[sp.canonical_path].pop(0) if (
            is_incremental and not has_rem and sp.hunks and
            queues.get(sp.canonical_path)) else []
        if not (_is_code_path(sp.new_path, code_extensions) or
                _is_code_path(sp.old_path, code_extensions)):
            continue
        delta = (_span_delta(sp, post_map, pre_map, has_rem, hunks, canon_paths)
                 if is_incremental else
                 len(sp.post_added_lines) + len(sp.pre_removed_lines))
        if delta > 0:
            if sp.canonical_path not in seen:
                files.append(sp.canonical_path)
                seen.add(sp.canonical_path)
            total += delta
    return files, total


__all__ = [
    "compute_removed_lines_delta",
    "count_code_lines_changed",
    "extract_all_removed_lines",
    "extract_deleted_file_removed_lines",
    "extract_diff_spans_map",
    "extract_manifest_diff_text",
    "filter_unified_diff_to_lines",
    "incremental_changed_lines",
    "resolve_manifest_removed_lines",
]
