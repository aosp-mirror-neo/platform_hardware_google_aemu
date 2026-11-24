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
"""Unified diff line-number and deletion parser for `gerrit stack pre-upload`."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Final

from lib.formal.anchors import (
    FileDiffLineSpans,
    FormalGateError,
    classify_hunk_line,
    parse_unified_diff_list,
    split_blob_lines,
)

_SKIPPABLE_PATH_ERRORS: Final[frozenset[str]] = frozenset({
    "AMBIGUOUS_DIFF_HEADER",
    "INVALID_DIFF_PATH",
    "INVALID_QUOTED_PATH",
    "INVALID_UTF8_PATH",
})


@dataclass(frozen=True)
class ParsedDiffFile:
    """Line additions, removals, and deletion status parsed for one diffed file."""

    path: str
    added_lines: dict[int, str]
    removed_lines: dict[int, str]
    is_deleted: bool = False


def _split_diff_stanzas(diff_text: str) -> tuple[tuple[str, ...], ...]:
    """Splits a unified diff into `diff --git` stanzas (or one bare stanza)."""
    lines = split_blob_lines(diff_text)
    stanzas: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.startswith("diff --git ") and current:
            stanzas.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        stanzas.append(current)
    return tuple(tuple(stanza) for stanza in stanzas)


def _iter_tolerant_diff_stanzas(
    diff_text: str,
    *,
    is_protected_stanza: Callable[[tuple[str, ...]], bool] | None = None,
) -> Iterator[tuple[tuple[str, ...], tuple[FileDiffLineSpans, ...]]]:
    """Yields `(stanza_lines, spans)` via `parse_unified_diff_list` per stanza."""
    for stanza_lines in _split_diff_stanzas(diff_text):
        try:
            spans = parse_unified_diff_list(
                "\n".join(stanza_lines),
                strict=False,
            )
        except FormalGateError as exc:
            # Never silently drop caller-protected stanzas so callers can
            # fail closed on malformed or backslash-containing headers.
            protected = (is_protected_stanza is not None
                         and is_protected_stanza(stanza_lines))
            if not protected and exc.error_code in _SKIPPABLE_PATH_ERRORS:
                continue
            raise
        if spans:
            yield stanza_lines, spans


def parse_tolerant_diff_spans(
    diff_text: str,
    *,
    is_protected_stanza: Callable[[tuple[str, ...]], bool] | None = None,
) -> tuple[FileDiffLineSpans, ...]:
    """Parses `FileDiffLineSpans` per stanza for standalone diff strings.

    Skips `FormalGateError` stanzas with path-validation errors (ambiguous
    headers, invalid paths, invalid quoted paths, or invalid UTF-8 paths)
    unless `is_protected_stanza(stanza_lines)` returns True, so malformed
    non-protected path headers in a direct working-tree diff do not abort
    checks while protected stanzas fail closed. When invoked via
    `TargetCollector`, `parse_diff_lines_and_spans` parses the diff once and
    supplies pre-parsed spans on `PreUploadTarget`.
    """
    if not diff_text or not diff_text.strip():
        return ()
    return tuple(span for _, spans in _iter_tolerant_diff_stanzas(
        diff_text, is_protected_stanza=is_protected_stanza) for span in spans)


def _extract_stanza_hunk_texts(
    stanza_lines: tuple[str, ...],
    spans: tuple[FileDiffLineSpans, ...],
) -> tuple[tuple[dict[int, str], dict[int, str]], ...]:
    """Collects `(added_lines, removed_lines)` dicts aligned to validated `spans`."""
    # `parse_unified_diff_list` already validated each `@@` header and exact
    # hunk line counts in stanza order, so positional `@@` consumption matches
    # each hunk body to its pre-validated `span_idx` and starting line numbers
    # without re-parsing hunk header syntax.
    hunk_targets = [(span_idx, hunk) for span_idx, span in enumerate(spans)
                    for hunk in span.hunks]
    added_by_span: list[dict[int, str]] = [{} for _ in spans]
    removed_by_span: list[dict[int, str]] = [{} for _ in spans]
    if not hunk_targets:
        return tuple(zip(added_by_span, removed_by_span))
    target_idx = 0
    cur_span_idx = 0
    old_ln = new_ln = old_rem = new_rem = 0
    for line in stanza_lines:
        if old_rem > 0 or new_rem > 0:
            tag = classify_hunk_line(
                line,
                old_rem=old_rem,
                new_rem=new_rem,
                allow_empty_context=True,
            )
            if tag == "\\ ":
                continue
            if tag == "-":
                removed_by_span[cur_span_idx][old_ln] = line[1:]
                old_ln, old_rem = old_ln + 1, old_rem - 1
            elif tag == "+":
                added_by_span[cur_span_idx][new_ln] = line[1:]
                new_ln, new_rem = new_ln + 1, new_rem - 1
            elif tag == " ":
                old_ln, new_ln = old_ln + 1, new_ln + 1
                old_rem, new_rem = old_rem - 1, new_rem - 1
            else:
                raise FormalGateError(
                    f"Unexpected post-validation hunk line {line!r} "
                    f"(tag={tag!r}).",
                    error_code="MALFORMED_DIFF_HUNK",
                )
            continue
        if line.startswith("@@") and target_idx < len(hunk_targets):
            cur_span_idx, hunk = hunk_targets[target_idx]
            target_idx += 1
            old_ln, old_rem = hunk.old_start, hunk.old_count
            new_ln, new_rem = hunk.new_start, hunk.new_count
    return tuple(zip(added_by_span, removed_by_span))


def parse_diff_lines_and_spans(
    diff_text: str,
    *,
    is_protected_stanza: Callable[[tuple[str, ...]], bool] | None = None,
) -> tuple[tuple[ParsedDiffFile, ...], tuple[FileDiffLineSpans, ...]]:
    """Parses a unified diff once into `(ParsedDiffFile, ...)` and `(FileDiffLineSpans, ...)`.

    Delegates header, rename/copy, mode, and hunk parsing to `parse_unified_diff_list`
    stanza-by-stanza, skipping non-protected stanzas that fail diff
    path-validation checks unless `is_protected_stanza(stanza_lines)` returns True.
    """
    if not diff_text or not diff_text.strip():
        return (), ()
    by_path: dict[str, ParsedDiffFile] = {}
    all_spans: list[FileDiffLineSpans] = []
    for stanza_lines, spans in _iter_tolerant_diff_stanzas(
            diff_text, is_protected_stanza=is_protected_stanza):
        all_spans.extend(spans)
        for span, (added, removed) in zip(
                spans, _extract_stanza_hunk_texts(stanza_lines, spans)):
            path = span.canonical_path
            is_del = span.is_deletion
            prev = by_path.get(path)
            if prev is None:
                by_path[path] = ParsedDiffFile(path,
                                               added,
                                               removed,
                                               is_deleted=is_del)
            else:
                by_path[path] = ParsedDiffFile(
                    path,
                    {
                        **prev.added_lines,
                        **added
                    },
                    {
                        **prev.removed_lines,
                        **removed
                    },
                    is_deleted=is_del,
                )
    return tuple(by_path.values()), tuple(all_spans)


__all__ = [
    "ParsedDiffFile",
    "parse_diff_lines_and_spans",
    "parse_tolerant_diff_spans",
]
