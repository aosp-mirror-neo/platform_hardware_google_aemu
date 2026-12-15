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
"""Pure zero-I/O scanners for un-bug-linked test skips and test sleeps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Final

from lib.formal.policy_ast_types import normalize_posix_rel_path
from lib.formal.skip_sleep_masking import (
    mask_clike_hunk_runs,
    mask_clike_source_lines,
    mask_python_hunk_runs,
    mask_python_single_line,
    mask_python_source_lines,
)
from lib.formal import skip_sleep_patterns as _pat

__PURE_ZERO_IO__: Final[bool] = True

TEST_SKIP_BLOCKING_CODE: Final[str] = "UNLINKED_TEST_SKIP"
TEST_SLEEP_ADVISORY_CODE: Final[str] = "TEST_SLEEP_ADVISORY"
DEFAULT_BUG_CONTEXT_RADIUS: Final[int] = 2
MAX_ADVISORY_SNIPPET_CHARS: Final[int] = 100
_MAX_COMMENT_BLOCK_LOOKAHEAD: Final[int] = 64


@dataclass(frozen=True, slots=True)
class _ScanContext:
    """Immutable per-file context for skip/sleep window and comment scans."""

    hunk_map: Mapping[int, str]
    full_lines: Sequence[str] | None
    masked_lines: Sequence[str] | None
    hunk_masked: Mapping[int, str] | None
    rel_path: str
    ext: str


def is_test_path(path: str) -> bool:
    """Returns True when `path` denotes a test source file across languages."""
    norm = normalize_posix_rel_path(path)
    if not norm:
        return False
    ext = PurePosixPath(norm).suffix.lower()
    if ext not in _pat.TEST_SOURCE_EXTS:
        return False
    return bool(_pat.TEST_PATH_RE.search(norm))


def has_bug_reference(text: str) -> bool:
    """Returns True when `text` contains a Buganizer link like `b/123456`."""
    return bool(_pat.BUG_REF_RE.search(text or ""))


def _masked_lines_for_source(
    source_text: str, rel_path: str, *, ignore_indentation: bool = False,
    try_strict_first: bool = False,
) -> list[str]:
    norm = normalize_posix_rel_path(rel_path)
    ext = PurePosixPath(norm).suffix.lower()
    if ext == ".py":
        return mask_python_source_lines(
            source_text,
            ignore_indentation=ignore_indentation,
            try_strict_first=try_strict_first,
        )
    if ext in _pat.CLIKE_EXTS:
        return mask_clike_source_lines(source_text, norm)
    return source_text.replace("\r\n", "\n").split("\n")


def _mask_single_line(raw_text: str, rel_path: str, ext: str) -> str:
    if ext == ".py":
        return mask_python_single_line(raw_text)
    if ext in _pat.CLIKE_EXTS:
        masked = mask_clike_source_lines(raw_text, rel_path)
        return masked[0] if masked else ""
    return raw_text


def _has_settimeout_wait(code_line: str) -> bool:
    """Linear O(N) check for `new Promise(...setTimeout(` or `await ...setTimeout(`."""
    st_matches = [m.start() for m in _pat.SET_TIMEOUT_RE.finditer(code_line)]
    if not st_matches:
        return False
    st_idx = 0
    total_st = len(st_matches)
    semi_pos = -1
    for match in _pat.PROMISE_OR_AWAIT_RE.finditer(code_line):
        start = match.end()
        while st_idx < total_st and st_matches[st_idx] < start:
            st_idx += 1
        if st_idx >= total_st:
            return False
        if semi_pos < start:
            semi_pos = code_line.find(";", start)
            if semi_pos < 0:
                return True
        if st_matches[st_idx] < semi_pos:
            return True
    return False


def _match_skip_label(code_line: str, ext: str, prev_lines: Sequence[str] = ()) -> str | None:
    if not code_line.strip():
        return None
    if ext in _pat.CPP_EXTS:
        if _pat.GTEST_DISABLED_RE.search(code_line):
            return "DISABLED_"
        prefix_lines = tuple(prev_lines[-2:])
        if prefix_lines and _pat.DISABLED_TOKEN_RE.search(code_line):
            prev_prefix = " ".join(prefix_lines)
            window = f"{prev_prefix} {code_line}"
            if _pat.GTEST_MACRO_HEAD_RE.search(prev_prefix) and any(
                m.end() > len(prev_prefix) for m in _pat.GTEST_DISABLED_RE.finditer(window)
            ):
                return "DISABLED_"
    if ext == ".go" and _pat.GO_SKIP_RE.search(code_line):
        return "t.Skip()"
    if ext == ".rs" and _pat.RUST_IGNORE_RE.search(code_line):
        return "#[ignore]"
    for label, exts, pat in _pat.TEST_SKIP_PATTERNS:
        if ext in exts and pat.search(code_line):
            return label
    return None


def _match_sleep_label(code_line: str, ext: str) -> str | None:
    if not code_line.strip():
        return None
    for label, exts, pat in _pat.TEST_SLEEP_PATTERNS:
        if ext in exts and pat.search(code_line):
            return label
    if ext in _pat.JS_TS_EXTS and _has_settimeout_wait(code_line):
        return "setTimeout promise wait"
    return None


def _open_delim_delta(code_line: str) -> int:
    opens = code_line.count("(") + code_line.count("[")
    closes = code_line.count(")") + code_line.count("]")
    return opens - closes


def _raw_at(ctx: _ScanContext, lineno: int) -> str | None:
    if ctx.full_lines is not None and 1 <= lineno <= len(ctx.full_lines):
        return ctx.full_lines[lineno - 1]
    return ctx.hunk_map.get(lineno)


def _code_at(ctx: _ScanContext, lineno: int) -> str:
    if ctx.masked_lines is not None and 1 <= lineno <= len(ctx.masked_lines):
        return ctx.masked_lines[lineno - 1]
    if ctx.hunk_masked is not None and lineno in ctx.hunk_masked:
        return ctx.hunk_masked[lineno]
    raw = ctx.hunk_map.get(lineno)
    return "" if raw is None else _mask_single_line(raw, ctx.rel_path, ctx.ext)


def _prev_code_lines(ctx: _ScanContext, lineno: int) -> list[str]:
    return [_code_at(ctx, k) for k in (lineno - 2, lineno - 1) if k >= 1]


def _is_skip_at(ctx: _ScanContext, lineno: int) -> bool:
    code = _code_at(ctx, lineno)
    if not code.strip():
        return False
    prev = _prev_code_lines(ctx, lineno)
    return _match_skip_label(code, ctx.ext, prev_lines=prev) is not None


def _is_comment_only_line(raw: str, masked: str, ext: str = "") -> bool:
    if masked.strip():
        return False
    stripped = raw.lstrip()
    if ext in _pat.CLIKE_EXTS:
        return stripped.startswith(("//", "/*", "*", "*/"))
    return bool(_pat.COMMENT_PREFIX_RE.match(raw) or stripped.startswith(("*", "*/")))


def _is_comment_only_at(ctx: _ScanContext, lineno: int, raw: str) -> bool:
    code = _code_at(ctx, lineno)
    if _is_comment_only_line(raw, code, ctx.ext):
        return True
    if code.strip() or ctx.ext not in _pat.CLIKE_EXTS:
        return False
    stop_ln = max(0, lineno - _MAX_COMMENT_BLOCK_LOOKAHEAD - 1)
    for prev_ln in range(lineno - 1, stop_ln, -1):
        prev_raw = _raw_at(ctx, prev_ln)
        if prev_raw is None:
            return False
        prev_code = _code_at(ctx, prev_ln)
        open_idx = prev_raw.rfind("/*")
        close_idx = prev_raw.rfind("*/")
        if open_idx > close_idx and not prev_code[open_idx:].strip():
            return True
        if close_idx > open_idx or prev_code.strip():
            return False
    return False


def _is_gtest_sibling_skip_head(ctx: _ScanContext, cur_ln: int, code: str) -> bool:
    """Returns True when `cur_ln` opens a multiline C++ GTest macro that skips below."""
    return (
        ctx.ext in _pat.CPP_EXTS
        and bool(_pat.GTEST_MACRO_HEAD_RE.search(code))
        and any(_is_skip_at(ctx, cur_ln + off) for off in (1, 2))
    )


def _comment_precedes_sibling_skip(ctx: _ScanContext, cur_ln: int) -> bool:
    """Walks past consecutive comment lines to check for a sibling skip below."""
    probe = cur_ln + 1
    for _ in range(_MAX_COMMENT_BLOCK_LOOKAHEAD):
        raw = _raw_at(ctx, probe)
        if raw is None:
            return False
        if _is_comment_only_at(ctx, probe, raw):
            probe += 1
            continue
        return _is_skip_at(ctx, probe) or _is_gtest_sibling_skip_head(
            ctx, probe, _code_at(ctx, probe),
        )
    return False


def _scan_window_direction(
    ctx: _ScanContext, lineno: int, step: int, open_depth: int, radius: int,
) -> bool:
    max_dist = max(radius, _MAX_COMMENT_BLOCK_LOOKAHEAD) if step == 1 else radius
    for dist in range(1, max_dist + 1):
        if dist > radius and not (step == 1 and open_depth > 0):
            break
        cur_ln = lineno + step * dist
        txt = _raw_at(ctx, cur_ln)
        if txt is None:
            continue
        if _is_skip_at(ctx, cur_ln):
            return False
        cur_open = open_depth > 0
        if (
            step == 1
            and not cur_open
            and _is_gtest_sibling_skip_head(ctx, cur_ln, _code_at(ctx, cur_ln))
        ):
            return False
        if step == 1 and open_depth > 0:
            open_depth = max(0, open_depth + _open_delim_delta(_code_at(ctx, cur_ln)))
        if not has_bug_reference(txt):
            continue
        if (
            step == 1
            and not cur_open
            and _is_comment_only_at(ctx, cur_ln, txt)
            and _comment_precedes_sibling_skip(ctx, cur_ln)
        ):
            continue
        return True
    return False


def _has_bug_in_window(ctx: _ScanContext, lineno: int, own_code: str, radius: int) -> bool:
    own = _raw_at(ctx, lineno)
    if own is not None and has_bug_reference(own):
        return True
    open_depth = max(0, _open_delim_delta(own_code))
    return any(
        _scan_window_direction(ctx, lineno, step, open_depth, radius) for step in (-1, 1)
    )


def _make_skip_finding(file_path: str, ln: int, label: str) -> dict[str, Any]:
    return {
        "file": file_path,
        "line": ln,
        "severity": "blocking",
        "category": "contracts",
        "code": TEST_SKIP_BLOCKING_CODE,
        "message": (
            f"Added test skip `{label}` at `{file_path}:{ln}` "
            "without a linked Buganizer issue (`b/<id>`)."
        ),
        "suggested_fix": (
            "Fix and re-enable the test, or link an open tracking bug "
            "(`b/<id>`) in the skip reason or immediately adjacent line."
        ),
    }


def _make_sleep_finding(file_path: str, ln: int, label: str) -> dict[str, Any]:
    return {
        "file": file_path,
        "line": ln,
        "severity": "warning",
        "category": "testing",
        "code": TEST_SLEEP_ADVISORY_CODE,
        "message": (
            f"Added fixed sleep (`{label}`) at `{file_path}:{ln}` "
            "can introduce test flakiness and slow presubmit runs."
        ),
        "suggested_fix": (
            "Synchronize on an event, notification, condition variable, "
            "fake clock, or bounded polling helper instead of sleeping."
        ),
    }


def _build_scan_context(
    file_path: str, entries: Sequence[tuple[int, str]], added: Sequence[tuple[int, str]],
    *, full_text: str | None, context_lines: Mapping[int, str] | None,
) -> _ScanContext:
    hunk_map: dict[int, str] = dict(context_lines or {})
    for ln, txt in entries:
        if txt.startswith(" "):
            hunk_map.setdefault(ln, txt[1:])
    for ln, raw in added:
        hunk_map[ln] = raw
    norm_path = normalize_posix_rel_path(file_path)
    ext = PurePosixPath(norm_path).suffix.lower()
    full_lines = (
        full_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if full_text is not None
        else None
    )
    masked_lines = (
        _masked_lines_for_source(full_text, norm_path) if full_text is not None else None
    )
    hunk_masked: dict[int, str] | None = None
    if masked_lines is None:
        if ext == ".py":
            hunk_masked = mask_python_hunk_runs(hunk_map)
        elif ext in _pat.CLIKE_EXTS:
            hunk_masked = mask_clike_hunk_runs(hunk_map, norm_path)
    return _ScanContext(hunk_map, full_lines, masked_lines, hunk_masked, norm_path, ext)


def scan_test_skip_and_sleep_entries(
    file_path: str,
    entries: Sequence[tuple[int, str]],
    *,
    full_text: str | None = None,
    context_lines: Mapping[int, str] | None = None,
    bug_context_radius: int = DEFAULT_BUG_CONTEXT_RADIUS,
) -> list[dict[str, Any]]:
    """Scans added `+` lines in a test file for unlinked skips and sleeps."""
    if not is_test_path(file_path):
        return []
    if (
        isinstance(bug_context_radius, bool)
        or not isinstance(bug_context_radius, int)
        or bug_context_radius < 0
    ):
        raise ValueError(f"bug_context_radius must be >= 0 int, got {bug_context_radius!r}.")
    added = [(ln, txt[1:]) for ln, txt in entries if txt.startswith("+")]
    if not added:
        return []
    ctx = _build_scan_context(
        file_path, entries, added, full_text=full_text, context_lines=context_lines,
    )
    findings: list[dict[str, Any]] = []
    for ln, _ in added:
        code_line = _code_at(ctx, ln)
        if not code_line.strip():
            continue
        prev = _prev_code_lines(ctx, ln)
        skip_label = _match_skip_label(code_line, ctx.ext, prev_lines=prev)
        if skip_label is not None and not _has_bug_in_window(
            ctx, ln, code_line, bug_context_radius,
        ):
            findings.append(_make_skip_finding(file_path, ln, skip_label))
        sleep_label = _match_sleep_label(code_line, ctx.ext)
        if sleep_label is not None:
            findings.append(_make_sleep_finding(file_path, ln, sleep_label))
    return findings


def _truncate_snippet(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) > MAX_ADVISORY_SNIPPET_CHARS:
        return collapsed[:MAX_ADVISORY_SNIPPET_CHARS - 3] + "..."
    return collapsed


def test_sleep_advisories(norm_path: str, content: str) -> list[str]:
    """Returns a non-blocking PostToolUse advisory for test sleeps in `content`."""
    norm = normalize_posix_rel_path(norm_path or "")
    if not content or not is_test_path(norm):
        return []
    ext = PurePosixPath(norm).suffix.lower()
    hits: list[tuple[str, str]] = []
    for code_line in _masked_lines_for_source(
        content, norm, ignore_indentation=True, try_strict_first=True,
    ):
        label = _match_sleep_label(code_line, ext)
        if label is not None:
            hits.append((label, code_line.strip()))
    if not hits:
        return []
    first_label, first_line = hits[0]
    extra = f" (+{len(hits) - 1} more)" if len(hits) > 1 else ""
    return [
        f"test sleep ({first_label}): '{_truncate_snippet(first_line)}'"
        f"{extra} adds a real-time wait inside a test. Prefer a "
        "deterministic barrier, notification, fake clock, or bounded poll "
        "loop to avoid flakiness."
    ]


__all__ = [
    "DEFAULT_BUG_CONTEXT_RADIUS",
    "MAX_ADVISORY_SNIPPET_CHARS",
    "TEST_SKIP_BLOCKING_CODE",
    "TEST_SLEEP_ADVISORY_CODE",
    "has_bug_reference",
    "is_test_path",
    "scan_test_skip_and_sleep_entries",
    "test_sleep_advisories",
]
