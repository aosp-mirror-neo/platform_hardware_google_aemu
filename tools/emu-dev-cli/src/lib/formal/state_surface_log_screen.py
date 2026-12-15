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
"""Pure zero-I/O Step-6 pure log-wording and UI-message edit screen."""

from __future__ import annotations

import ast
import re
from typing import Final

from lib.formal.anchor_primitives import split_blob_lines
from lib.formal.diff_span_types import FileDiffLineSpans
from lib.formal.diff_token_normalizer import PYTHON_EXTENSIONS
from lib.formal.normalizer_types import (
    MAX_FULL_TOKENIZE_BYTES,
    NormalizationFallbackReason,
)
from lib.formal.state_surface_py_tokens import (
    FSTRING_END,
    FSTRING_START,
    PY_STRING_TOKENS,
    parse_and_tokenize_python,
)
from lib.formal.state_surface_signals import CONTROL_FLOW_KEYWORDS_RE
from lib.formal.state_surface_tokens import (
    comment_scan_flags,
    extract_non_comment_lines,
    scan_comment_line,
)

__PURE_ZERO_IO__: Final[bool] = True

_DOLLAR_INTERP_EXTENSIONS: Final[frozenset[str]] = frozenset({
    ".kt",
    ".kts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".sh",
    ".bash",
})

_LOG_STMT_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:"
    r"(?P<stream_macro>(?:D?LOG|VLOG|PLOG|QLOG|SYSLOG)\s*\()"
    r"|(?P<stream_obj>std::(?:cerr|clog)\s*<<)"
    r"|ALOG[VDIWEF]?\s*\("
    r"|NSLog\s*\("
    r"|(?:self\.)?(?:logger|log|_logger|LOG)\s*\."
    r"\s*(?:debug|info|warn|warning|error|critical|exception|fatal|trace)\s*\("
    r"|logging\s*\.\s*(?:debug|info|warn|warning|error|critical|exception)\s*\("
    r"|console\s*\.\s*(?:log|info|warn|error|debug|trace)\s*\("
    r"|Log\s*\.\s*(?:d|i|w|e|v|wtf)\s*\("
    r"|fmt\s*\.\s*Print(?:f|ln)?\s*\("
    r"|(?:showError|showWarning|showInfo|setError|setText|toast|snackbar)\s*\("
    r")")

_STRING_MASK_RE: Final[re.Pattern[str]] = re.compile(
    r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`''')
_PY_FSTRING_RE: Final[re.Pattern[str]] = re.compile(
    r"""(?<![A-Za-z0-9_])[rRuUbB]*[fF][rRuUbB]*['"]""")
_SINGLE_COLON_RE: Final[re.Pattern[str]] = re.compile(r"(?<!:):(?!:)")
_SIMPLE_STREAM_OPERAND_RE: Final[re.Pattern[str]] = re.compile(
    r'^(?:"<STR>"|[A-Za-z_]\w*(?:(?:\.|->|::)[A-Za-z_]\w*)*)$')


def _has_unsafe_string_interpolation(clean: str, ext: str) -> bool:
    if ext in PYTHON_EXTENSIONS and _PY_FSTRING_RE.search(clean):
        return True
    for match in _STRING_MASK_RE.finditer(clean):
        lit = match.group(0)
        if ext in PYTHON_EXTENSIONS and ("{" in lit or "}" in lit):
            return True
        if ext in _DOLLAR_INTERP_EXTENSIONS and "$" in lit:
            return True
    return False


def _mask_string_literals(line: str) -> str:
    return " ".join(_STRING_MASK_RE.sub('"<STR>"', line).split())


def _is_valid_single_log_stmt(masked: str) -> bool:
    if '"<STR>"' not in masked:
        return False
    quote_free = masked.replace('"<STR>"', "")
    if any(q in quote_free for q in ('"', "'", "`")):
        return False
    if "?" in quote_free or _SINGLE_COLON_RE.search(quote_free):
        return False
    stmt = masked[:-1].rstrip() if masked.endswith(";") else masked
    if ";" in stmt:
        return False
    match = _LOG_STMT_RE.match(stmt)
    if match is None:
        return False
    if match.group("stream_macro") is not None:
        close = stmt.find(")", match.end())
        if close < 0 or "(" in stmt[match.end():close]:
            return False
        rest = stmt[close + 1:].lstrip()
        if not rest.startswith("<<"):
            return False
        stream_tail = rest[2:]
    elif match.group("stream_obj") is not None:
        stream_tail = stmt[match.end():]
    else:
        tail = stmt[match.end():]
        if not tail.endswith(")") or "(" in tail[:-1] or ")" in tail[:-1]:
            return False
        return True
    parts = [p.strip() for p in stream_tail.split("<<")]
    return bool(parts) and all(
        _SIMPLE_STREAM_OPERAND_RE.match(p) for p in parts)


def _python_safe_log_lines(text: str) -> set[int] | None:
    """Returns 1-based lines holding a standalone `ast.Expr(ast.Call)`."""
    parsed = parse_and_tokenize_python(text)
    if parsed is None:
        return None
    tree, raw_lines, tokens = parsed
    multiline_str_lines: set[int] = set()
    fstring_stack: list[int] = []
    for tok in tokens:
        if FSTRING_START is not None and tok.type == FSTRING_START:
            fstring_stack.append(tok.start[0])
        elif FSTRING_END is not None and tok.type == FSTRING_END:
            if fstring_stack:
                s_ln = fstring_stack.pop()
                if tok.end[0] > s_ln:
                    multiline_str_lines.update(range(s_ln, tok.end[0] + 1))
        if tok.type in PY_STRING_TOKENS and tok.end[0] > tok.start[0]:
            multiline_str_lines.update(range(tok.start[0], tok.end[0] + 1))
    call_lines: set[int] = set()
    other_stmt_lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt):
            continue
        end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and
                node.lineno == end_ln and 1 <= node.lineno <= len(raw_lines)):
            prefix = raw_lines[node.lineno -
                               1].encode("utf-8")[:node.col_offset]
            if not prefix.decode("utf-8", errors="replace").strip():
                call_lines.add(node.lineno)
                continue
        other_stmt_lines.add(node.lineno)
    return (call_lines - other_stmt_lines) - multiline_str_lines


def is_pure_log_wording_edit(
    *,
    rel_path: str,
    pre_text: str | None,
    post_text: str | None,
    diff_span: FileDiffLineSpans,
    fallback_reason: NormalizationFallbackReason | None,
    max_bytes: int = MAX_FULL_TOKENIZE_BYTES,
) -> bool:
    """Returns True iff every changed line is pure log/UI wording."""
    if fallback_reason not in (
            NormalizationFallbackReason.TOKEN_SEQUENCE_CHANGED,
            NormalizationFallbackReason.AST_STRUCTURE_CHANGED,
    ):
        return False
    if pre_text is None or post_text is None:
        return False
    if not diff_span.pre_removed_lines or not diff_span.post_added_lines:
        return False
    if not diff_span.hunks:
        return False
    ext, hash_only, _, digit_seps = comment_scan_flags(rel_path)
    pre_safe_py: set[int] | None = None
    post_safe_py: set[int] | None = None
    pre_non_comment: dict[int, str] | None = None
    post_non_comment: dict[int, str] | None = None
    if ext in PYTHON_EXTENSIONS:
        pre_safe_py = _python_safe_log_lines(pre_text)
        post_safe_py = _python_safe_log_lines(post_text)
        if pre_safe_py is None or post_safe_py is None:
            return False
    else:
        pre_non_comment = extract_non_comment_lines(pre_text,
                                                    rel_path,
                                                    max_bytes=max_bytes)
        post_non_comment = extract_non_comment_lines(post_text,
                                                     rel_path,
                                                     max_bytes=max_bytes)
        if pre_non_comment is None or post_non_comment is None:
            return False
    pre_raw = split_blob_lines(pre_text)
    post_raw = split_blob_lines(post_text)
    for hunk in diff_span.hunks:
        if len(hunk.pre_removed_lines) != len(hunk.post_added_lines):
            return False
        for o_ln, c_ln in zip(hunk.pre_removed_lines, hunk.post_added_lines):
            if o_ln > len(pre_raw) or c_ln > len(post_raw):
                return False
            if pre_safe_py is not None and o_ln not in pre_safe_py:
                return False
            if post_safe_py is not None and c_ln not in post_safe_py:
                return False
            if pre_non_comment is not None and post_non_comment is not None:
                proj_o = pre_non_comment.get(o_ln)
                proj_c = post_non_comment.get(c_ln)
                if proj_o is None or proj_c is None:
                    return False
                proj_o_masked = _mask_string_literals(proj_o.strip())
                proj_c_masked = _mask_string_literals(proj_c.strip())
                if (proj_o_masked != proj_c_masked or
                        not _is_valid_single_log_stmt(proj_o_masked)):
                    return False
            o_stripped, o_depth = scan_comment_line(
                pre_raw[o_ln - 1],
                hash_comments=hash_only,
                digit_separators=digit_seps,
            )
            c_stripped, c_depth = scan_comment_line(
                post_raw[c_ln - 1],
                hash_comments=hash_only,
                digit_separators=digit_seps,
            )
            if o_depth > 0 or c_depth > 0:
                return False
            o_clean, c_clean = o_stripped.strip(), c_stripped.strip()
            if not o_clean or not c_clean:
                return False
            if (CONTROL_FLOW_KEYWORDS_RE.search(o_clean) or
                    CONTROL_FLOW_KEYWORDS_RE.search(c_clean)):
                return False
            if (_has_unsafe_string_interpolation(o_clean, ext) or
                    _has_unsafe_string_interpolation(c_clean, ext)):
                return False
            o_masked = _mask_string_literals(o_clean)
            c_masked = _mask_string_literals(c_clean)
            if o_masked != c_masked or not _is_valid_single_log_stmt(o_masked):
                return False
    return True


__all__ = ("is_pure_log_wording_edit",)
