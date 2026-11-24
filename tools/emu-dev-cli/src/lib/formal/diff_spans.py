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
"""Pure zero-I/O fail-closed unified diff parser for `FileDiffLineSpans`."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from lib.formal.anchor_primitives import FormalGateError, split_blob_lines
from lib.formal.diff_hunk_parser import (
    FileBuilder,
    GIT_BASE85_LINE_RE,
    GIT_BINARY_STANZA_RE,
    HUNK_HEADER_RE,
    HunkBuilder,
    HunkRawLines,
    RawHunkLinesMap,
    apply_extended_header,
    apply_no_newline_marker,
    consume_hunk_body_line,
    make_diff_error,
)
from lib.formal.diff_path_codec import parse_diff_git_header_info
from lib.formal.diff_span_types import FileDiffLineSpans

__PURE_ZERO_IO__: Final[bool] = True


def _open_git_file_builder(
    line: str,
    line_no: int,
    *,
    capture_raw_lines: bool = False,
) -> FileBuilder:
    """Starts a `FileBuilder` for a `diff --git` header."""
    try:
        old_p, new_p, no_prefix = parse_diff_git_header_info(line)
        return FileBuilder(
            old_path=old_p,
            new_path=new_p,
            has_git_header=True,
            git_header_raw=line,
            is_no_prefix=no_prefix,
            header_line_no=line_no,
            capture_raw_lines=capture_raw_lines,
        )
    except FormalGateError as exc:
        if exc.error_code != "AMBIGUOUS_DIFF_HEADER":
            raise
        # Defer resolution so real `git diff -M` renames of paths containing
        # `' b/'` can resolve via `rename from`/`rename to` or `---`/`+++`.
        return FileBuilder(
            has_git_header=True,
            git_header_raw=line,
            ambiguous_git_header=True,
            header_line_no=line_no,
            capture_raw_lines=capture_raw_lines,
        )


def _start_hunk(cur: FileBuilder, line: str, line_no: int) -> None:
    """Validates and opens a new `@@ ... @@` hunk header on `cur`."""
    if cur.is_binary:
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Unexpected text hunk inside binary diff {cur.label()!r} at line "
            f"{line_no}.",
            "Separate binary and text patches with 'diff --git'.",
        )
    if not (cur.saw_minus_header and cur.saw_plus_header):
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Hunk header before complete '---'/'+++' headers for "
            f"{cur.label()!r} at line {line_no}.",
            "Provide both '--- <old>' and '+++ <new>' lines.",
        )
    if line.startswith("@@@"):
        raise make_diff_error(
            "COMBINED_DIFF_UNSUPPORTED",
            f"Combined/merge diff header at line {line_no}: {line!r}.",
            "Generate a 2-way single-parent diff (e.g. 'git diff -U0') or "
            "rebase merge commits linearly.",
        )
    match = HUNK_HEADER_RE.match(line)
    if not match:
        raise make_diff_error(
            "MALFORMED_HUNK_HEADER",
            f"Malformed hunk header in {cur.label()!r} at line {line_no}: "
            f"{line!r}.",
            "Expected '@@ -<old>[,<cnt>] +<new>[,<cnt>] @@'.",
        )
    old_start = int(match.group(1))
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_start = int(match.group(3))
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    section = (match.group(5) or "").strip()
    if old_count == 0 and new_count == 0:
        raise make_diff_error(
            "MALFORMED_HUNK_HEADER",
            f"Empty zero-line hunk header in {cur.label()!r} at line "
            f"{line_no}: {line!r}.",
            "Valid hunks must have old_count > 0 or new_count > 0.",
        )
    if (old_start == 0 and old_count > 0) or (new_start == 0 and new_count > 0):
        raise make_diff_error(
            "MALFORMED_HUNK_HEADER",
            f"Invalid 0-based non-empty hunk bounds in {cur.label()!r} at line "
            f"{line_no}: {line!r}.",
            "Non-empty hunks must start at line >= 1.",
        )
    if cur.last_hunk is not None:
        cur.flush_hunk(at_line=line_no)
    if cur.hunks:
        prev = cur.hunks[-1]
        prev_old_end = (prev.old_start + prev.old_count -
                        1 if prev.old_count > 0 else prev.old_start)
        prev_new_end = (prev.new_start + prev.new_count -
                        1 if prev.new_count > 0 else prev.new_start)
        # In `-U0` pure insertion/deletion hunks, a zero-count start denotes the
        # anchor line immediately before the edit, so it may legally equal the
        # preceding hunk's last line (`<`), while non-empty hunks cannot (`<=`).
        old_bad = (old_start <= prev_old_end
                   if old_count > 0 else old_start < prev_old_end)
        new_bad = (new_start <= prev_new_end
                   if new_count > 0 else new_start < prev_new_end)
        if old_bad or new_bad:
            raise make_diff_error(
                "HUNK_ORDER_INVALID",
                f"Overlapping/out-of-order hunk #{len(cur.hunks)} in "
                f"{cur.label()!r} at line {line_no}: {line!r}.",
                "Order hunks monotonically without overlaps.",
            )
    cur.last_hunk = HunkBuilder(
        hunk_index=len(cur.hunks),
        old_start=old_start,
        old_count=old_count,
        new_start=new_start,
        new_count=new_count,
        section_header=section,
        old_line=old_start,
        new_line=new_start,
        old_rem=old_count,
        new_rem=new_count,
        capture_raw_lines=cur.capture_raw_lines,
    )


def _consume_git_binary_line(cur: FileBuilder, line: str, line_no: int) -> bool:
    """Consumes one `GIT binary patch` line; returns False on bare `--- `."""
    if not line:
        # Blank line terminates the active literal/delta base85 stanza.
        cur.in_binary_stanza = False
        return True
    if GIT_BINARY_STANZA_RE.match(line):
        cur.in_binary_stanza = True
        cur.saw_binary_stanza = True
        return True
    if cur.in_binary_stanza and GIT_BASE85_LINE_RE.match(line):
        return True
    if line.startswith("--- ") and not cur.in_binary_stanza:
        return False
    raise make_diff_error(
        "MALFORMED_DIFF_HEADER",
        f"Unexpected line inside 'GIT binary patch' for {cur.label()!r} at "
        f"line {line_no}: {line!r}.",
        "Keep valid Git binary patch stanzas (`literal`/`delta` + base85) "
        "terminated by a blank line or next `diff --git`.",
    )


def _parse_unified_diff_internal(
    diff_text: str,
    *,
    strict: bool = True,
    capture_raw_lines: bool = False,
) -> tuple[tuple[FileDiffLineSpans, ...], tuple[RawHunkLinesMap, ...]]:
    """Parses a unified diff and optionally captures per-hunk raw lines."""
    if not isinstance(diff_text, str):
        raise make_diff_error(
            "MALFORMED_DIFF_HEADER",
            f"Expected diff_text str, got {type(diff_text).__name__}.",
            "Decode the unified diff patch as UTF-8 text first.",
        )
    if not diff_text.strip():
        return ((), ())
    results: list[FileDiffLineSpans] = []
    raw_lines: list[RawHunkLinesMap] = []
    cur: FileBuilder | None = None
    lines = split_blob_lines(diff_text)

    def _flush_cur(at_line: int) -> None:
        assert cur is not None
        results.append(cur.finalize(at_line=at_line))
        if capture_raw_lines:
            raw_lines.append(MappingProxyType(dict(cur.hunk_raw_lines)))

    for line_no, line in enumerate(lines, start=1):
        if cur is not None and cur.last_hunk is not None:
            if cur.last_hunk.active:
                consume_hunk_body_line(
                    cur.last_hunk,
                    line,
                    file_label=cur.label(),
                    line_no=line_no,
                    strict=strict,
                )
                continue
            if line.startswith("\\ "):
                apply_no_newline_marker(cur.last_hunk,
                                        file_label=cur.label(),
                                        line_no=line_no)
                continue
        if line.startswith(("diff --cc ", "diff --combined ")):
            raise make_diff_error(
                "COMBINED_DIFF_UNSUPPORTED",
                f"Combined diff unsupported at line {line_no}: {line!r}.",
                "Generate a 2-way single-parent diff linearly.",
            )
        if line.startswith("diff --git "):
            if cur is not None:
                _flush_cur(line_no)
            cur = _open_git_file_builder(line,
                                         line_no,
                                         capture_raw_lines=capture_raw_lines)
            continue
        if cur is not None and cur.in_git_binary_patch:
            if _consume_git_binary_line(cur, line, line_no):
                continue
            _flush_cur(line_no)
            cur = None
        if line.startswith("--- "):
            if cur is not None and cur.saw_plus_header:
                _flush_cur(line_no)
                cur = None
            if cur is None:
                cur = FileBuilder(header_line_no=line_no,
                                  capture_raw_lines=capture_raw_lines)
            elif cur.saw_minus_header:
                raise make_diff_error(
                    "MALFORMED_DIFF_HEADER",
                    f"Duplicate '--- ' in {cur.label()!r} at line {line_no}.",
                    "Emit exactly one '--- ' line per file.",
                )
            cur.apply_text_header("old", line[4:], line_no)
            continue
        if line.startswith("+++ "):
            if cur is None or not cur.saw_minus_header or cur.saw_plus_header:
                raise make_diff_error(
                    "MALFORMED_DIFF_HEADER",
                    f"Unexpected '+++ ' at line {line_no} without '--- '.",
                    "Pair every '+++ ' after a matching '--- '.",
                )
            cur.apply_text_header("new", line[4:], line_no)
            continue
        if line.startswith("@@"):
            if cur is None:
                raise make_diff_error(
                    "MALFORMED_DIFF_HEADER",
                    f"Orphan hunk header at line {line_no} without file hdr.",
                    "Include '--- <old>' and '+++ <new>' first.",
                )
            _start_hunk(cur, line, line_no)
            continue
        if cur is not None and not cur.saw_minus_header:
            if apply_extended_header(cur, line, line_no):
                continue
        if not line:
            continue
        if (cur is not None and cur.last_hunk is not None and
                line[0] in ("+", "-", " ")):
            raise make_diff_error(
                "HUNK_LINE_COUNT_MISMATCH",
                f"Extra diff body line after completed hunk "
                f"#{cur.last_hunk.hunk_index} in {cur.label()!r} at line "
                f"{line_no}.",
                "Regenerate patch so hunk header counts match.",
            )
        if line.startswith("\\ "):
            raise make_diff_error(
                "MALFORMED_DIFF_HUNK",
                f"Stray '\\ No newline' outside hunk body at line {line_no}.",
                "Place '\\ No newline' only after a hunk line.",
            )
        if strict or cur is not None:
            raise make_diff_error(
                "MALFORMED_DIFF_HEADER",
                f"Unexpected diff line at line {line_no}: {line!r}.",
                "Pass standard 2-way 'git diff' output.",
            )
    if cur is not None:
        _flush_cur(len(lines) + 1)
    return (tuple(results), tuple(raw_lines))


def parse_unified_diff_list(
    diff_text: str,
    *,
    strict: bool = True,
) -> tuple[FileDiffLineSpans, ...]:
    """Parses a unified diff into ordered immutable `FileDiffLineSpans`.

    Supports `diff --git` and bare `---`/`+++` diffs, renames/copies,
    `/dev/null` additions and deletions, `Binary files` / `GIT binary patch`,
    zero-context (`-U0`) hunks, `\\ No newline at end of file`, and C-quoted
    UTF-8 octal filenames.

    Raises:
        FormalGateError: On non-string input, combined/merge diffs, malformed
            or contradictory headers, invalid `GIT binary patch` stanzas,
            truncated hunks, overlapping hunks, or line-count mismatches.
    """
    return _parse_unified_diff_internal(diff_text,
                                        strict=strict,
                                        capture_raw_lines=False)[0]


def parse_unified_diff_with_lines(
    diff_text: str,
    *,
    strict: bool = True,
) -> tuple[tuple[FileDiffLineSpans, ...], tuple[RawHunkLinesMap, ...]]:
    """Parses a unified diff into `(spans, raw_lines_per_file)`.

    Args:
        diff_text: UTF-8 unified diff patch text.
        strict: When `True`, reject unexpected non-diff preamble lines outside
            recognized file sections.

    Returns:
        A 2-tuple `(spans, raw_lines_per_file)` where `spans` is an ordered
        tuple of `FileDiffLineSpans` and `raw_lines_per_file` is a parallel
        tuple of immutable `RawHunkLinesMap` (`Mapping[int, HunkRawLines]`)
        keyed by 0-based `hunk_index`. Each `HunkRawLines` stores 1-based
        `pre_lines` and `post_lines` keyed by old/new line number with the
        leading `-`/`+` marker stripped (binary or zero-hunk entries map to
        `{}`).

    Raises:
        FormalGateError: On non-string input, combined/merge diffs, malformed
            or contradictory headers, invalid `GIT binary patch` stanzas,
            truncated hunks, overlapping hunks, or line-count mismatches.
    """
    return _parse_unified_diff_internal(diff_text,
                                        strict=strict,
                                        capture_raw_lines=True)


def parse_unified_diff(
    diff_text: str,
    *,
    strict: bool = True,
) -> Mapping[str, FileDiffLineSpans]:
    """Parses a unified diff into an immutable map keyed by `canonical_path`.

    Raises:
        FormalGateError: On malformed diff input or duplicate canonical paths.
    """
    parsed: dict[str, FileDiffLineSpans] = {}
    for entry in parse_unified_diff_list(diff_text, strict=strict):
        key = entry.canonical_path
        if key in parsed:
            raise make_diff_error(
                "DUPLICATE_DIFF_FILE",
                f"Duplicate file section for {key!r} inside unified diff.",
                "Pass a single-commit patch without duplicate file entries "
                "(or call parse_unified_diff_list).",
            )
        parsed[key] = entry
    return MappingProxyType(parsed)


__all__ = [
    "HunkRawLines",
    "RawHunkLinesMap",
    "parse_unified_diff",
    "parse_unified_diff_list",
    "parse_unified_diff_with_lines",
]
