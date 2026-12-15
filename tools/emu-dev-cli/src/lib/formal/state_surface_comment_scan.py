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
"""Pure zero-I/O multi-line fallback comment and string-state scanner."""

from __future__ import annotations

from typing import Final

__PURE_ZERO_IO__: Final[bool] = True

_PYTHON_EXTENSIONS: Final[frozenset[str]] = frozenset({".py", ".pyi"})
_BACKTICK_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go"})
_TRIPLE_DOUBLE_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".kt", ".kts", ".java"})
_CPP_RAW_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl", ".inc"})
_HEX_DIGITS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")


def _flush_clean_line(
    line_buf: list[str],
    out: dict[int, str],
    line_no: int,
) -> None:
    stripped = "".join(line_buf).strip()
    if stripped:
        out[line_no] = stripped
    line_buf.clear()


def _consume_multiline_delim(
    norm: str,
    start: int,
    close_delim: str,
    *,
    escape: bool,
    line_no: int,
    line_buf: list[str],
    out: dict[int, str],
) -> tuple[int, int]:
    j = start
    n = len(norm)
    dlen = len(close_delim)
    while j < n:
        if escape and norm[j] == "\\" and j + 1 < n:
            if norm[j + 1] == "\n":
                _flush_clean_line(line_buf, out, line_no)
                line_no += 1
            else:
                line_buf.append(norm[j:j + 2])
            j += 2
            continue
        if norm.startswith(close_delim, j):
            line_buf.append(close_delim)
            return (j + dlen, line_no)
        if norm[j] == "\n":
            _flush_clean_line(line_buf, out, line_no)
            line_no += 1
        else:
            line_buf.append(norm[j])
        j += 1
    return (n, line_no)


def _match_rust_raw_string(norm: str, idx: int) -> tuple[int, str] | None:
    if idx > 0 and (norm[idx - 1].isalnum() or norm[idx - 1] == "_"):
        return None
    if norm.startswith(("br", "cr"), idx):
        p_end = idx + 2
    elif norm[idx] == "r":
        p_end = idx + 1
    else:
        return None
    j = p_end
    n = len(norm)
    while j < n and norm[j] == "#":
        j += 1
    if j < n and norm[j] == '"':
        return (j + 1, '"' + "#" * (j - p_end))
    return None


def _match_cpp_raw_string(norm: str, idx: int) -> tuple[int, str] | None:
    if not norm.startswith('R"', idx):
        return None
    if idx > 0 and norm[idx - 1].isalnum():
        pfx = norm[max(0, idx - 2):idx]
        if pfx not in ("u8", "u", "U",
                       "L") and not (len(pfx) == 2 and pfx[1] in "uUL" and
                                     not pfx[0].isalnum()):
            return None
    n = len(norm)
    open_p = norm.find("(", idx + 2, min(n, idx + 19))
    if open_p < 0:
        return None
    delim = norm[idx + 2:open_p]
    if any(c.isspace() or c in ")\\" for c in delim):
        return None
    return (open_p + 1, f'){delim}"')


def _rust_char_literal_end(norm: str, idx: int) -> int | None:
    n = len(norm)
    if idx + 1 >= n or norm[idx + 1] == "\n":
        return None
    if norm[idx + 1] == "\\":
        j = idx + 2
        if j < n and norm[j] != "\n":
            j += 1
        while j < n and norm[j] not in ("'", "\n") and j - idx <= 16:
            j += 1
        return j + 1 if j < n and norm[j] == "'" else None
    if norm[idx + 1] != "'" and idx + 2 < n and norm[idx + 2] == "'":
        return idx + 3
    return None


def _consume_single_line_quote(
    norm: str,
    idx: int,
    quote: str,
    *,
    line_no: int,
    line_buf: list[str],
    out: dict[int, str],
) -> tuple[int, int]:
    n = len(norm)
    line_buf.append(quote)
    j = idx + 1
    while j < n:
        ch = norm[j]
        if ch == "\n":
            break
        if ch == "\\" and j + 1 < n:
            if norm[j + 1] == "\n":
                _flush_clean_line(line_buf, out, line_no)
                line_no += 1
            else:
                line_buf.append(norm[j:j + 2])
            j += 2
            continue
        line_buf.append(ch)
        j += 1
        if ch == quote:
            break
    return (j, line_no)


def scan_multiline_comments_fallback(
    text: str,
    *,
    ext: str,
    hash_only: bool,
    nested_blocks: bool,
    digit_seps: bool,
) -> dict[int, str] | None:
    """Carries multi-line strings/comments; returns `None` if `/*` unclosed."""
    norm = text.replace("\r\n", "\n")
    if norm.endswith("\n"):
        norm = norm[:-1]
    if not norm:
        return {}
    out: dict[int, str] = {}
    line_buf: list[str] = []
    line_no = 1
    i = 0
    n = len(norm)
    is_rust = ext == ".rs"
    is_py = ext in _PYTHON_EXTENSIONS
    while i < n:
        ch = norm[i]
        if ch == "\n":
            _flush_clean_line(line_buf, out, line_no)
            line_no += 1
            i += 1
            continue
        if not hash_only and norm.startswith("/*", i):
            depth = 1
            i += 2
            while i < n and depth > 0:
                if nested_blocks and norm.startswith("/*", i):
                    depth += 1
                    i += 2
                elif norm.startswith("*/", i):
                    depth -= 1
                    i += 2
                elif norm[i] == "\n":
                    _flush_clean_line(line_buf, out, line_no)
                    line_no += 1
                    i += 1
                else:
                    i += 1
            if depth > 0:
                return None
            line_buf.append(" ")
            continue
        if not hash_only and norm.startswith("//", i):
            nl = norm.find("\n", i + 2)
            i = n if nl < 0 else nl
            continue
        if hash_only and ch == "#":
            nl = norm.find("\n", i + 1)
            i = n if nl < 0 else nl
            continue
        if is_py and norm[i:i + 3] in ('"""', "'''"):
            delim = norm[i:i + 3]
            line_buf.append(delim)
            i, line_no = _consume_multiline_delim(
                norm,
                i + 3,
                delim,
                escape=True,
                line_no=line_no,
                line_buf=line_buf,
                out=out,
            )
            continue
        if ext in _TRIPLE_DOUBLE_EXTENSIONS and norm.startswith('"""', i):
            line_buf.append('"""')
            i, line_no = _consume_multiline_delim(
                norm,
                i + 3,
                '"""',
                escape=(ext == ".java"),
                line_no=line_no,
                line_buf=line_buf,
                out=out,
            )
            continue
        if is_rust and ch in ("r", "b", "c"):
            rust_raw = _match_rust_raw_string(norm, i)
            if rust_raw is not None:
                body_start, close_delim = rust_raw
                line_buf.append(norm[i:body_start])
                i, line_no = _consume_multiline_delim(
                    norm,
                    body_start,
                    close_delim,
                    escape=False,
                    line_no=line_no,
                    line_buf=line_buf,
                    out=out,
                )
                continue
        if ext in _CPP_RAW_EXTENSIONS and ch == "R":
            cpp_raw = _match_cpp_raw_string(norm, i)
            if cpp_raw is not None:
                body_start, close_delim = cpp_raw
                line_buf.append(norm[i:body_start])
                i, line_no = _consume_multiline_delim(
                    norm,
                    body_start,
                    close_delim,
                    escape=False,
                    line_no=line_no,
                    line_buf=line_buf,
                    out=out,
                )
                continue
        if ext in _BACKTICK_EXTENSIONS and ch == "`":
            line_buf.append("`")
            i, line_no = _consume_multiline_delim(
                norm,
                i + 1,
                "`",
                escape=(ext != ".go"),
                line_no=line_no,
                line_buf=line_buf,
                out=out,
            )
            continue
        if (not hash_only and digit_seps and ch == "'" and 0 < i < n - 1 and
                norm[i - 1] in _HEX_DIGITS and norm[i + 1] in _HEX_DIGITS and
                norm[max(0, i - 2):i] != "u8"):
            line_buf.append(ch)
            i += 1
            continue
        if is_rust and ch == "'":
            end_char = _rust_char_literal_end(norm, i)
            if end_char is not None:
                line_buf.append(norm[i:end_char])
                i = end_char
                continue
            line_buf.append(ch)
            i += 1
            continue
        if ch in ('"', "'"):
            i, line_no = _consume_single_line_quote(
                norm,
                i,
                ch,
                line_no=line_no,
                line_buf=line_buf,
                out=out,
            )
            continue
        line_buf.append(ch)
        i += 1
    _flush_clean_line(line_buf, out, line_no)
    return out


__all__ = ("scan_multiline_comments_fallback",)
