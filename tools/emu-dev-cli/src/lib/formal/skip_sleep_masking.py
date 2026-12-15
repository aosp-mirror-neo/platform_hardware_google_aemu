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
"""Pure zero-I/O lexical masking helpers for `skip_sleep_guardrails`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from lib.formal.anchor_primitives import FormalGateError
from lib.formal.clike_js_template import INTERP_REGEX_KEYWORDS
from lib.formal.clike_lexical_normalizer import resolve_lexical_profile
from lib.formal.clike_lexical_scanner import scan_clike_tokens
from lib.formal.clike_lexical_types import LexToken
from lib.formal.diff_hunk_parser import HUNK_HEADER_RE
from lib.formal.diff_path_codec import (
    DEV_NULL_PATH,
    PrefixMode,
    parse_diff_git_header_info,
    unquote_git_diff_path,
)
from lib.formal.skip_sleep_clike_mask import mask_clike_linear
from lib.formal.skip_sleep_patterns import CPP_EXTS, JS_TS_EXTS
from lib.formal.skip_sleep_python_mask import (
    mask_python_chunk,
    mask_python_single_line,
    try_strict_python_mask,
)

__PURE_ZERO_IO__: Final[bool] = True

_OPAQUE_LIT_KINDS: Final[frozenset[str]] = frozenset(
    {"multiline_string", "raw_string", "regex_line", "template_literal"}
)
_MAX_CLIKE_SCAN_CHARS: Final[int] = 1_048_576
_MAX_PYTHON_MASK_RESTARTS: Final[int] = 64
_TS_SCAN_EXTS: Final[frozenset[str]] = frozenset({".ts", ".mts", ".cts"})


def mask_python_source_lines(
    source_text: str,
    *,
    ignore_indentation: bool = False,
    try_strict_first: bool = False,
) -> list[str]:
    """Masks Python comments and string literals using `tokenize` (zero I/O)."""
    raw_lines = source_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if ignore_indentation and try_strict_first:
        strict = try_strict_python_mask(raw_lines)
        if strict is not None:
            return strict
    out: list[str] = []
    offset = 0
    restarts = 0
    while offset < len(raw_lines):
        if restarts >= _MAX_PYTHON_MASK_RESTARTS:
            out.extend(mask_python_single_line(ln) for ln in raw_lines[offset:])
            break
        masked, advance = mask_python_chunk(
            raw_lines[offset:], ignore_indentation=ignore_indentation,
        )
        out.extend(masked)
        if advance is None:
            break
        offset += advance
        restarts += 1
    return out


@dataclass(slots=True)
class _DiffParseState:
    """Mutable cursor state for scanning unified-diff context lines."""

    current: str | None = None
    no_prefix: bool = False
    saw_minus: bool = False
    old_rem: int = 0
    new_rem: int = 0
    new_ln: int = 0


def _need_space_between(prev: str, nxt: str) -> bool:
    if not prev or not nxt:
        return False
    prev_ch = prev[-1]
    next_ch = nxt[0]
    return (prev_ch.isalnum() or prev_ch in "_$") and (
        next_ch.isalnum() or next_ch in "_$"
    )


def _append_preprocessor_lines(
    by_line: list[list[str]],
    start_row: int,
    raw_value: str,
    line_count: int,
) -> None:
    masked_lines = mask_clike_linear(raw_value, is_cpp=True).split("\n")
    for offset, line in enumerate(masked_lines):
        target_row = start_row + offset
        stripped = line.strip()
        if 0 <= target_row < line_count and stripped:
            by_line[target_row].append(stripped)


def _render_clike_token_lines(
    tokens: tuple[LexToken, ...],
    line_count: int,
) -> list[str]:
    by_line: list[list[str]] = [[] for _ in range(line_count)]
    for tok in tokens:
        row = tok.line - 1
        if tok.kind == "asi_semi" or not (0 <= row < line_count):
            continue
        if tok.kind in ("string", "char") or (
            tok.kind == "opaque" and tok.opaque_kind in _OPAQUE_LIT_KINDS
        ):
            by_line[row].append('""')
        elif tok.kind == "opaque" and tok.opaque_kind == "preprocessor":
            _append_preprocessor_lines(by_line, row, tok.value, line_count)
        elif tok.kind != "opaque":
            by_line[row].append(tok.value)
    rendered: list[str] = []
    for parts in by_line:
        buf: list[str] = []
        for part in parts:
            if buf and _need_space_between(buf[-1], part):
                buf.append(" ")
            buf.append(part)
        rendered.append("".join(buf))
    return rendered


def _has_ambiguous_js_regex(tokens: tuple[LexToken, ...], ext: str) -> bool:
    if ext not in JS_TS_EXTS:
        return False
    for idx, tok in enumerate(tokens):
        if tok.kind != "opaque" or tok.opaque_kind != "regex_line" or idx == 0:
            continue
        if ext in _TS_SCAN_EXTS and tokens[idx - 1].value == "!":
            return True
        if (
            idx >= 2
            and tokens[idx - 1].value in INTERP_REGEX_KEYWORDS
            and tokens[idx - 2].value in (".", "?.")
        ):
            return True
    return False


def mask_clike_source_lines(source_text: str, rel_path: str) -> list[str]:
    """Masks C-like comments and string literals using `scan_clike_tokens`."""
    norm = source_text.replace("\r\n", "\n").replace("\r", "\n")
    line_count = norm.count("\n") + 1
    clean_path = rel_path.strip().replace("\\", "/")
    ext = PurePosixPath(clean_path).suffix.lower()
    if len(norm) <= _MAX_CLIKE_SCAN_CHARS:
        profile = resolve_lexical_profile(rel_path=clean_path)
        if profile is not None:
            scanned = scan_clike_tokens(norm, profile, rel_path=clean_path)
            has_tpl_interp = ext in JS_TS_EXTS and any(
                t.kind == "opaque"
                and t.opaque_kind == "template_literal"
                and "${" in t.value
                for t in scanned.tokens
            )
            if (
                scanned.error is None
                and not has_tpl_interp
                and not _has_ambiguous_js_regex(scanned.tokens, ext)
            ):
                return _render_clike_token_lines(scanned.tokens, line_count)
    return mask_clike_linear(
        norm,
        is_rust=(ext == ".rs"),
        is_cpp=(ext in CPP_EXTS),
        nested_block=(ext in (".kt", ".kts", ".rs")),
        supports_backtick=(ext in JS_TS_EXTS),
        supports_jsx=(ext in (".jsx", ".tsx")),
        raw_backtick=(ext == ".go"),
        supports_triple_dq=(ext in (".java", ".kt", ".kts")),
        triple_dq_escape=(ext == ".java"),
    ).split("\n")


def _decode_plus_header(raw_header: str, no_prefix: bool) -> str | None:
    mode: PrefixMode = "none" if no_prefix else "b/"
    try:
        dec = unquote_git_diff_path(raw_header, strip_prefix=mode, allow_dev_null=True)
    except (FormalGateError, ValueError):
        raw = raw_header.split("\t", 1)[0].strip()
        dec = raw[2:] if (not no_prefix and raw.startswith("b/")) else raw
    return None if dec in ("", DEV_NULL_PATH) else dec


def _parse_no_prefix(line: str) -> bool:
    try:
        return parse_diff_git_header_info(line)[2]
    except FormalGateError:
        return False


def _consume_hunk_body_line(
    line: str,
    state: _DiffParseState,
    by_file: dict[str, dict[int, str]],
) -> bool:
    """Consumes one active hunk line; returns True if handled."""
    if line.startswith("\\ "):
        return True
    if line.startswith("+") and state.new_rem > 0:
        state.new_ln += 1
        state.new_rem -= 1
        return True
    if line.startswith("-") and state.old_rem > 0:
        state.old_rem -= 1
        return True
    if (
        (line.startswith(" ") or line == "")
        and state.old_rem > 0
        and state.new_rem > 0
    ):
        if state.current is not None:
            by_file.setdefault(state.current, {})[state.new_ln] = (
                line[1:] if line else ""
            )
        state.new_ln += 1
        state.old_rem -= 1
        state.new_rem -= 1
        return True
    state.old_rem = 0
    state.new_rem = 0
    return False


def extract_unified_diff_context_lines(diff_text: str) -> dict[str, dict[int, str]]:
    """Extracts unchanged `' '` context lines keyed by `(rel_path, new_lineno)`."""
    by_file: dict[str, dict[int, str]] = {}
    state = _DiffParseState()
    for line in (diff_text or "").replace("\r\n", "\n").split("\n"):
        if state.old_rem > 0 or state.new_rem > 0:
            if _consume_hunk_body_line(line, state, by_file):
                continue
        if line.startswith("diff --git "):
            state.current = None
            state.saw_minus = False
            state.no_prefix = _parse_no_prefix(line)
        elif line.startswith("--- "):
            state.saw_minus = True
        elif state.saw_minus and line.startswith("+++ "):
            state.saw_minus = False
            state.current = _decode_plus_header(line[4:], state.no_prefix)
        else:
            state.saw_minus = False
            match = HUNK_HEADER_RE.match(line)
            if match is not None:
                state.old_rem = int(match.group(2)) if match.group(2) is not None else 1
                state.new_ln = int(match.group(3))
                state.new_rem = int(match.group(4)) if match.group(4) is not None else 1
    return by_file


def _group_contiguous_runs(hunk_map: Mapping[int, str]) -> list[list[int]]:
    runs: list[list[int]] = []
    for ln in sorted(hunk_map):
        if runs and ln == runs[-1][-1] + 1:
            runs[-1].append(ln)
        else:
            runs.append([ln])
    return runs


def mask_clike_hunk_runs(hunk_map: Mapping[int, str], rel_path: str) -> dict[int, str]:
    """Masks contiguous line runs in `hunk_map` so multiline comments close."""
    out: dict[int, str] = {}
    for run in _group_contiguous_runs(hunk_map):
        joined = "\n".join(hunk_map[ln] for ln in run)
        out.update(zip(run, mask_clike_source_lines(joined, rel_path)))
    return out


def mask_python_hunk_runs(hunk_map: Mapping[int, str]) -> dict[int, str]:
    """Masks contiguous Python hunk runs so multiline strings/docstrings close."""
    out: dict[int, str] = {}
    for run in _group_contiguous_runs(hunk_map):
        joined = "\n".join(hunk_map[ln] for ln in run)
        masked = mask_python_source_lines(joined, ignore_indentation=True)
        out.update(zip(run, masked))
    return out


__all__ = [
    "extract_unified_diff_context_lines",
    "mask_clike_hunk_runs",
    "mask_clike_linear",
    "mask_clike_source_lines",
    "mask_python_hunk_runs",
    "mask_python_single_line",
    "mask_python_source_lines",
]
