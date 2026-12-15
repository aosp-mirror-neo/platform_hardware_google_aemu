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
"""Pure zero-I/O diff-triggered reliability check matcher and formatter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
import re
from types import MappingProxyType
from typing import Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.diff_hunk_parser import HUNK_HEADER_RE
from lib.formal.diff_path_codec import (
    DEV_NULL_PATH,
    PrefixMode,
    parse_diff_git_header_info,
    unquote_git_diff_path,
)
from lib.formal.reliability_checks_catalog import (
    DIFF_TRIGGERED_RELIABILITY_CHECKS,
    MAX_RELIABILITY_CHECK_CATALOG,
    ReliabilityCheckSpec,
    VALID_TARGET_SPECIALISTS,
)

__PURE_ZERO_IO__: Final[bool] = True

# Equal to the largest per-specialist catalog bucket (`concurrency-and-safety-auditor` = 9).
DEFAULT_MAX_PER_SPECIALIST: Final[int] = 9
COMMIT_MSG_KEY: Final[str] = "/COMMIT_MSG"

# Only ignore clear `#` (non-preprocessor, non-Rust-attr) and `//` line comments;
# leading `/* ... */` and `*/` segments are stripped so trailing code still scans.
_LINE_COMMENT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:#(?!\s*(?:include|define|undef|if|endif|pragma)\b|\[)|//)")
_COMPILED_PATTERNS: Final[Mapping[str, tuple[re.Pattern[str], ...]]] = (
    MappingProxyType({
        spec.check_id: tuple(re.compile(p) for p in spec.patterns)
        for spec in DIFF_TRIGGERED_RELIABILITY_CHECKS
    }))
_COMPILED_CONJUNCTIONS: Final[Mapping[
    str, tuple[tuple[re.Pattern[str], ...], ...]]] = MappingProxyType({
        spec.check_id: tuple(
            tuple(re.compile(p) for p in grp) for grp in spec.conjunctions)
        for spec in DIFF_TRIGGERED_RELIABILITY_CHECKS
    })


def _decode_plus_header(raw_header: str, no_prefix: bool) -> str | None:
    mode: PrefixMode = "none" if no_prefix else "b/"
    try:
        dec = unquote_git_diff_path(
            raw_header, strip_prefix=mode, allow_dev_null=True)
    except (FormalGateError, ValueError):
        raw = raw_header.split("\t", 1)[0].strip()
        if not no_prefix and raw.startswith("b/"):
            raw = raw[2:]
        dec = raw
    return None if dec in ("", DEV_NULL_PATH) else dec


def _strip_leading_block_comments(raw_line: str) -> str | None:
    """Returns `None` for comment-only lines, or the line with leading block comments removed."""
    if _LINE_COMMENT_RE.match(raw_line):
        return None
    n = len(raw_line)
    i = 0
    while i < n and raw_line[i] in (" ", "\t"):
        i += 1
    if not raw_line.startswith(("/*", "*/"), i):
        return raw_line
    lead = raw_line[:i]
    while i < n:
        while i < n and raw_line[i] in (" ", "\t"):
            i += 1
        if raw_line.startswith("/*", i):
            close = raw_line.find("*/", i + 2)
            if close < 0:
                return None
            i = close + 2
        elif raw_line.startswith("*/", i):
            i += 2
        elif raw_line.startswith("//", i):
            return None
        else:
            break
    if i >= n:
        return None
    return lead + raw_line[i:]


def _parse_no_prefix(line: str) -> bool:
    try:
        _, _, no_prefix = parse_diff_git_header_info(line)
        return no_prefix
    except FormalGateError:
        return False


def _extract_added_lines_from_diff(diff_text: str) -> dict[str, list[str]]:
    """Extracts added `+` lines per file using `@@` hunk line counters."""
    by_file: dict[str, list[str]] = {}
    current: str | None = None
    no_prefix = False
    saw_minus = False
    saw_diff_header = False
    old_rem = new_rem = 0
    for line in (diff_text or "").replace("\r\n", "\n").split("\n"):
        if old_rem > 0 or new_rem > 0:
            if line.startswith("\\ "):
                continue
            if line.startswith("+") and new_rem > 0:
                if current is not None:
                    by_file[current].append(line[1:])
                new_rem -= 1
                continue
            if line.startswith("-") and old_rem > 0:
                old_rem -= 1
                continue
            if (line.startswith(" ") or line == "") and old_rem > 0 and new_rem > 0:
                old_rem -= 1
                new_rem -= 1
                continue
            # Truncated hunk or count mismatch: fall through to re-process line.
            old_rem = new_rem = 0
        if line.startswith("diff --git "):
            current = None
            saw_minus = False
            saw_diff_header = True
            no_prefix = _parse_no_prefix(line)
            continue
        if line.startswith("--- "):
            saw_minus = True
            saw_diff_header = True
            continue
        if saw_minus and line.startswith("+++ "):
            saw_minus = False
            saw_diff_header = True
            current = _decode_plus_header(line[4:], no_prefix)
            if current is not None:
                by_file.setdefault(current, [])
            continue
        saw_minus = False
        hm = HUNK_HEADER_RE.match(line)
        if hm is not None:
            old_rem = int(hm.group(2)) if hm.group(2) is not None else 1
            new_rem = int(hm.group(4)) if hm.group(4) is not None else 1
    if not by_file and not saw_diff_header and diff_text:
        loose = [
            ln[1:] for ln in diff_text.splitlines()
            if ln.startswith("+") and not ln.startswith("+++ ")
        ]
        if loose:
            by_file[""] = loose
    return by_file


def _normalize_diff_input(
    source: str | Mapping[str, Sequence[str]] | Sequence[str],
    commit_message: str = "",
) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]]
    if isinstance(source, str):
        extracted = _extract_added_lines_from_diff(source)
        out = {k: tuple(v) for k, v in extracted.items()}
    elif isinstance(source, (bytes, bytearray, memoryview)):
        raise TypeError(
            "Expected str, Mapping, or sequence of str lines, got "
            f"{type(source).__name__}.")
    elif isinstance(source, Mapping):
        out = {}
        for k, v in source.items():
            if isinstance(v, (str, bytes, bytearray, memoryview, Mapping)):
                raise TypeError(
                    f"Expected sequence of lines for {k!r}, got "
                    f"{type(v).__name__}.")
            out[str(k)] = tuple(str(x) for x in v)
    else:
        out = {"": tuple(str(x) for x in source)}
    if commit_message and commit_message.strip():
        msg_lines = tuple(commit_message.replace("\r\n", "\n").splitlines())
        prev = out.get(COMMIT_MSG_KEY, ())
        out[COMMIT_MSG_KEY] = prev + msg_lines
    return out


def _path_matches_extensions(rel_path: str, exts: tuple[str, ...]) -> bool:
    if not exts or not rel_path:
        return True
    posix_path = PurePosixPath(rel_path.replace("\\", "/"))
    if ".bazel" in exts and posix_path.name in (
            "BUILD", "BUILD.bazel", "MODULE.bazel"):
        return True
    return posix_path.suffix.lower() in exts


def _validate_cap(max_per_specialist: int) -> int:
    if (isinstance(max_per_specialist, bool)
            or not isinstance(max_per_specialist, int)
            or max_per_specialist < 0):
        raise ValueError(
            "max_per_specialist must be a non-negative int, "
            f"got {max_per_specialist!r}.")
    return max_per_specialist


def _line_matches_spec(spec: ReliabilityCheckSpec, raw_line: str) -> bool:
    for pat in _COMPILED_PATTERNS[spec.check_id]:
        if pat.search(raw_line):
            return True
    for group in _COMPILED_CONJUNCTIONS[spec.check_id]:
        if all(pat.search(raw_line) for pat in group):
            return True
    return False


def _spec_matches_lines(
    spec: ReliabilityCheckSpec,
    lines_by_file: Mapping[str, tuple[str, ...]],
) -> bool:
    for path, lines in lines_by_file.items():
        if spec.match_target == "commit_msg":
            if path not in (COMMIT_MSG_KEY, "COMMIT_MSG"):
                continue
        else:
            if path in (COMMIT_MSG_KEY, "COMMIT_MSG"):
                continue
            if not _path_matches_extensions(path, spec.file_extensions):
                continue
        for raw_line in lines:
            if spec.match_target == "commit_msg":
                scan_line = raw_line
            else:
                stripped = _strip_leading_block_comments(raw_line)
                if stripped is None:
                    continue
                scan_line = stripped
            if _line_matches_spec(spec, scan_line):
                return True
    return False


def match_reliability_checks_by_specialist(
    changed_lines_or_diff: str | Mapping[str, Sequence[str]] | Sequence[str],
    *,
    commit_message: str = "",
    max_per_specialist: int = DEFAULT_MAX_PER_SPECIALIST,
) -> Mapping[str, tuple[ReliabilityCheckSpec, ...]]:
    """Groups matching reliability checks by `target_specialist` (`<= cap`)."""
    cap = _validate_cap(max_per_specialist)
    if cap == 0:
        return MappingProxyType({})
    lines_by_file = _normalize_diff_input(
        changed_lines_or_diff, commit_message=commit_message)
    if not any(lines_by_file.values()):
        return MappingProxyType({})
    buckets: dict[str, list[ReliabilityCheckSpec]] = {}
    for spec in DIFF_TRIGGERED_RELIABILITY_CHECKS:
        current = buckets.get(spec.target_specialist, [])
        if len(current) >= cap:
            continue
        if _spec_matches_lines(spec, lines_by_file):
            buckets.setdefault(spec.target_specialist, []).append(spec)
    return MappingProxyType({k: tuple(v) for k, v in sorted(buckets.items())})


def match_reliability_checks(
    changed_lines_or_diff: str | Mapping[str, Sequence[str]] | Sequence[str],
    *,
    commit_message: str = "",
    specialist: str | None = None,
    max_per_specialist: int = DEFAULT_MAX_PER_SPECIALIST,
) -> tuple[ReliabilityCheckSpec, ...]:
    """Returns matched checks in deterministic catalog order (`<= cap`/role)."""
    if specialist is not None and specialist not in VALID_TARGET_SPECIALISTS:
        valid = ", ".join(sorted(VALID_TARGET_SPECIALISTS))
        raise ValueError(
            f"Unknown target specialist {specialist!r}; "
            f"expected one of: {valid}.")
    grouped = match_reliability_checks_by_specialist(
        changed_lines_or_diff,
        commit_message=commit_message,
        max_per_specialist=max_per_specialist,
    )
    if specialist is not None:
        return grouped.get(specialist, ())
    selected = {s.check_id for specs in grouped.values() for s in specs}
    return tuple(
        s for s in DIFF_TRIGGERED_RELIABILITY_CHECKS if s.check_id in selected)


def format_reliability_checks_section(
    checks: Sequence[ReliabilityCheckSpec],
) -> str:
    """Formats matched reliability checks for a single specialist prompt."""
    if not checks:
        return ""
    lines = ["## Diff-Triggered Reliability Checks"]
    lines.extend(
        f"- [`{s.check_id}` | {s.reference_label} | `{s.category}`] "
        f"{s.question}" for s in checks)
    return "\n".join(lines) + "\n\n"


__all__ = [
    "COMMIT_MSG_KEY",
    "DEFAULT_MAX_PER_SPECIALIST",
    "DIFF_TRIGGERED_RELIABILITY_CHECKS",
    "MAX_RELIABILITY_CHECK_CATALOG",
    "ReliabilityCheckSpec",
    "VALID_TARGET_SPECIALISTS",
    "format_reliability_checks_section",
    "match_reliability_checks",
    "match_reliability_checks_by_specialist",
]
