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
"""Pure zero-I/O Python lexical masker for full files and partial diff hunks."""

from __future__ import annotations

import ast
import tokenize
from typing import Final

from lib.formal.policy_ast_types import parse_module_safe

__PURE_ZERO_IO__: Final[bool] = True

_FSTRING_START: Final[int | None] = getattr(tokenize, "FSTRING_START", None)
_FSTRING_END: Final[int | None] = getattr(tokenize, "FSTRING_END", None)
_FSTRING_TYPES: Final[frozenset[int]] = frozenset(
    tok_type
    for tok_type in (
        _FSTRING_START, getattr(tokenize, "FSTRING_MIDDLE", None), _FSTRING_END,
    )
    if tok_type is not None
)
_TWO_CHAR_RAW_PREFIXES: Final[frozenset[str]] = frozenset({"rf", "fr", "rb", "br"})
_OPEN_CLOSERS: Final[dict[str, str]] = {"(": ")", "[": "]", "{": "}", "\\": "", ",": ""}
_OPEN_STMTS: Final[tuple[type[ast.AST], ...]] = (
    ast.Assign, ast.AnnAssign, ast.Expr, ast.Return, ast.Raise, ast.Assert,
)
_BLOCK_HDR_PREFIXES: Final[tuple[str, ...]] = (
    "def ", "async def ", "class ", "if ", "elif ", "else:", "for ",
    "async for ", "while ", "with ", "async with ", "try:", "except", "finally:",
)
_BLOCK_HDR_AST: Final[tuple[type[ast.AST], ...]] = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If, ast.For,
    ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try,
)
_MAX_HEADER_LOOKBACK: Final[int] = 16


def _is_maskable_token(tok_type: int) -> bool:
    return tok_type in (tokenize.COMMENT, tokenize.STRING) or tok_type in _FSTRING_TYPES


def _blank_span(grid: list[list[str]], start: tuple[int, int], end: tuple[int, int]) -> None:
    start_row, start_col = start
    end_row, end_col = end
    for row in range(max(1, start_row), min(len(grid), end_row) + 1):
        buf = grid[row - 1]
        col_lo = max(0, start_col) if row == start_row else 0
        col_hi = min(len(buf), end_col) if row == end_row else len(buf)
        for col in range(col_lo, col_hi):
            buf[col] = " "


def _is_raw_string_prefix(line: str, quote_pos: int) -> bool:
    prefix_start = quote_pos
    if quote_pos >= 2 and line[quote_pos - 2:quote_pos].lower() in _TWO_CHAR_RAW_PREFIXES:
        prefix_start = quote_pos - 2
    elif quote_pos >= 1 and line[quote_pos - 1] in ("r", "R"):
        prefix_start = quote_pos - 1
    if prefix_start == quote_pos:
        return False
    prev_ch = line[prefix_start - 1] if prefix_start > 0 else ""
    return not (prev_ch.isalnum() or prev_ch == "_")


def _consume_python_string_on_line(line: str, start: int, out: list[str]) -> tuple[int, bool]:
    n = len(line)
    quote = line[start]
    is_raw = _is_raw_string_prefix(line, start)
    is_triple = line.startswith(quote * 3, start)
    delim = quote * 3 if is_triple else quote
    out.append(" " * len(delim))
    i = start + len(delim)
    while i < n:
        if not is_raw and line[i] == "\\":
            out.append("  " if i + 1 < n else " ")
            i += 2
            continue
        if is_raw and line[i] == "\\" and i + 1 < n and line[i + 1] in (quote, "\\"):
            out.append("  ")
            i += 2
            continue
        if line.startswith(delim, i):
            out.append(" " * len(delim))
            return i + len(delim), False
        out.append(" ")
        i += 1
    return i, is_triple


def _scan_python_line(line: str) -> tuple[str, int | None]:
    """Masks one Python line and returns `(masked, unclosed_triple_quote_col)`."""
    n = len(line)
    i = 0
    out: list[str] = []
    while i < n:
        ch = line[i]
        if ch == "#":
            break
        if ch in ("'", '"'):
            q_start = i
            i, unclosed_triple = _consume_python_string_on_line(line, i, out)
            if unclosed_triple:
                return "".join(out), q_start
            continue
        out.append(ch)
        i += 1
    return "".join(out), None


def mask_python_single_line(line: str) -> str:
    """Linear single-line Python string/comment masker supporting triple quotes."""
    return _scan_python_line(line)[0]


def _shifted_span(
    start: tuple[int, int], end: tuple[int, int], indents: list[int],
) -> tuple[tuple[int, int], tuple[int, int]]:
    start_row, start_col = start
    end_row, end_col = end
    start_ind = indents[start_row - 1] if 1 <= start_row <= len(indents) else 0
    end_ind = indents[end_row - 1] if 1 <= end_row <= len(indents) else 0
    return (start_row, start_col + start_ind), (end_row, end_col + end_ind)


def _find_triple_quote_span(tok_line: str, sc: int) -> tuple[int, int] | None:
    """Finds `(prefix_col, q_col)` for a triple quote near `TokenError` col `sc`."""
    q_col = -1
    for off in (0, -1, 1, 2):
        idx = sc + off
        if idx >= 0 and tok_line[idx:idx + 3] in ('"""', "'''"):
            q_col = idx
            break
    if q_col < 0:
        return None
    p_col = q_col
    while p_col > 0 and tok_line[p_col - 1] in "rRbBuUfF" and (q_col - p_col) < 2:
        p_col -= 1
    if p_col > 0 and (tok_line[p_col - 1].isalnum() or tok_line[p_col - 1] == "_"):
        p_col = q_col
    return p_col, q_col


def _dedent_window(lines: list[str], base_ind: int) -> str | None:
    if any(ln.strip() and (len(ln) - len(ln.lstrip(" \t"))) < base_ind for ln in lines):
        return None
    return "\n".join(ln[base_ind:] if len(ln) >= base_ind else "" for ln in lines)


def _is_valid_assign_opening(
    chunk: list[str], indents: list[int], last_idx: int, opener: str,
) -> bool:
    closer = _OPEN_CLOSERS[opener]
    for start_idx in range(last_idx, max(-1, last_idx - 8), -1):
        hdr = _dedent_window(chunk[start_idx:last_idx + 1], indents[start_idx])
        if hdr is None:
            continue
        snips: tuple[str, ...] = (
            (f'f(\n{hdr}\n    ""\n)\n', f'{{\n{hdr}\n    "": 0\n}}\n')
            if opener == ","
            else (f'{hdr}\n    ""\n{closer}\n',)
        )
        for snip in snips:
            tree, _ = parse_module_safe(snip, "<hunk>")
            if tree is not None and len(tree.body) == 1 and isinstance(
                tree.body[0], _OPEN_STMTS,
            ):
                return True
    return False


def _block_header_lead(hdr: str) -> str:
    if hdr.startswith(("elif ", "else:")):
        return "if 0:\n    pass\n"
    if hdr.startswith(("except", "finally:")):
        return "try:\n    pass\n"
    return ""


def _has_valid_opening_header(chunk: list[str], indents: list[int], sr: int) -> bool:
    last_idx = sr - 2
    while last_idx >= 0 and (
        not chunk[last_idx].strip() or chunk[last_idx].lstrip().startswith("#")
    ):
        last_idx -= 1
    if last_idx < 0:
        return False
    last_code = mask_python_single_line(chunk[last_idx]).strip()
    if not last_code:
        return False
    if last_code[-1] in _OPEN_CLOSERS:
        return _is_valid_assign_opening(chunk, indents, last_idx, last_code[-1])
    if not last_code.endswith(":"):
        return False
    min_hdr = max(0, last_idx - _MAX_HEADER_LOOKBACK)
    hdr_idx = last_idx
    while hdr_idx >= min_hdr and not chunk[hdr_idx].lstrip().startswith(_BLOCK_HDR_PREFIXES):
        hdr_idx -= 1
    if hdr_idx < min_hdr or indents[sr - 1] <= indents[hdr_idx]:
        return False
    hdr = _dedent_window(chunk[hdr_idx:last_idx + 1], indents[hdr_idx])
    if hdr is None:
        return False
    tree, _ = parse_module_safe(f"{_block_header_lead(hdr)}{hdr}\n    pass\n", "<hunk>")
    return (
        tree is not None and len(tree.body) == 1 and isinstance(tree.body[0], _BLOCK_HDR_AST)
    )


def _is_unclosed_multiline_msg(msg: object) -> bool:
    return isinstance(msg, str) and (
        msg == "EOF in multi-line string" or msg.startswith("unterminated triple-quoted")
    )


def _token_error_pos(exc: BaseException) -> tuple[int, int] | None:
    if (
        isinstance(exc, tokenize.TokenError)
        and len(exc.args) >= 2
        and isinstance(exc.args[1], tuple)
        and len(exc.args[1]) == 2
        and isinstance(exc.args[1][0], int)
        and isinstance(exc.args[1][1], int)
    ):
        return exc.args[1][0], exc.args[1][1]
    return None


class _PythonChunkMasker:
    """Masks one Python source slice via `tokenize` with partial-hunk recovery."""

    __slots__ = (
        "_balanced_spans", "_chunk", "_fstr_starts", "_grid",
        "_ignore_indentation", "_indents", "_last_good_row", "_tok_lines",
    )

    def __init__(self, chunk: list[str], *, ignore_indentation: bool) -> None:
        self._chunk = chunk
        self._grid = [list(ln) for ln in chunk]
        self._ignore_indentation = ignore_indentation
        if ignore_indentation:
            self._indents = [len(ln) - len(ln.lstrip(" \t")) for ln in chunk]
            self._tok_lines = [ln[ind:] + "\n" for ln, ind in zip(chunk, self._indents)]
        else:
            self._indents = []
            self._tok_lines = [ln + "\n" for ln in chunk]
        self._last_good_row = 0
        self._balanced_spans: dict[int, int] = {}
        self._fstr_starts: list[tuple[int, int]] = []

    def _mask_grid_row(self, row_idx: int) -> None:
        self._grid[row_idx] = list(mask_python_single_line("".join(self._grid[row_idx])))

    def _is_opening_triple_quote(
        self, sr: int, p_col: int, q_col: int, *, force_check: bool = False,
    ) -> bool:
        if not force_check and not self._ignore_indentation:
            return True
        tok_line = self._tok_lines[sr - 1]
        before = tok_line[:p_col].strip()
        after = tok_line[q_col + 3:].strip()
        if before:
            return before[-1] in "=(,[{:+\\" or before.endswith(
                ("return", "yield", "raise", '"""', "'''")
            )
        if after and not after.startswith("#"):
            if after.startswith(('"""', "'''")):
                return False
            if after[0] not in ")]},;.+%!=<>*/:&|^":
                return True
        return _has_valid_opening_header(self._chunk, self._indents, sr)

    def _is_strong_opening_triple_quote(self, sr: int, p_col: int, q_col: int) -> bool:
        tok_line = self._tok_lines[sr - 1]
        before = tok_line[:p_col].strip()
        after = tok_line[q_col + 3:].strip()
        if before or (after and not after.startswith("#")):
            return True
        delim = tok_line[q_col:q_col + 3]
        if any(delim in ln for ln in self._tok_lines[sr:]):
            return True
        prev_idx = sr - 2
        while prev_idx >= 0 and (
            not self._chunk[prev_idx].strip() or self._chunk[prev_idx].lstrip().startswith("#")
        ):
            prev_idx -= 1
        if prev_idx < 0:
            return False
        prev_code = mask_python_single_line(self._chunk[prev_idx]).strip()
        return prev_code.endswith(":") or self._indents[sr - 1] > self._indents[prev_idx]

    def _blank_unclosed_multiline(self, exc: BaseException) -> bool:
        pos = _token_error_pos(exc)
        if pos is None or not _is_unclosed_multiline_msg(exc.args[0]):
            return False
        sr, sc = pos
        if not (1 <= sr <= len(self._tok_lines)):
            return False
        span = _find_triple_quote_span(self._tok_lines[sr - 1], sc)
        if span is None or not self._is_opening_triple_quote(sr, span[0], span[1]):
            return False
        start = (sr, span[0])
        end = (len(self._chunk), len(self._chunk[-1]))
        if self._ignore_indentation:
            start, _ = _shifted_span(start, end, self._indents)
        _blank_span(self._grid, start, end)
        return True

    def _find_orphan_close_row(self, limit: int) -> tuple[int, int] | None:
        idx = 0
        max_idx = min(limit, len(self._tok_lines))
        balanced = self._balanced_spans
        while idx < max_idx:
            if balanced and (idx + 1) in balanced:
                end_row = balanced[idx + 1]
                while end_row in balanced and balanced[end_row] > end_row:
                    end_row = balanced[end_row]
                idx = max(idx + 1, end_row)
                continue
            _, q_start = _scan_python_line(self._tok_lines[idx])
            if q_start is not None:
                span = _find_triple_quote_span(self._tok_lines[idx], q_start)
                if span is not None and not self._is_opening_triple_quote(
                    idx + 1, span[0], span[1], force_check=True,
                ):
                    return idx + 1, self._indents[idx] + span[1] + 3
                return None
            idx += 1
        return None

    def _record_balanced_span(
        self, start: tuple[int, int], end: tuple[int, int],
    ) -> int | None:
        if not (start[0] < end[0] and end[1] >= 3):
            return None
        s_span = _find_triple_quote_span(self._tok_lines[start[0] - 1], start[1])
        e_span = _find_triple_quote_span(self._tok_lines[end[0] - 1], end[1] - 3)
        is_col0_row1_bare = (
            start[0] == 1
            and s_span is not None
            and self._indents[0] == 0
            and not self._tok_lines[0][:s_span[0]].strip()
            and not self._tok_lines[0][s_span[1] + 3:].strip()
        )
        s_open = s_span is not None and self._is_opening_triple_quote(
            start[0], s_span[0], s_span[1], force_check=True,
        )
        e_open = e_span is not None and self._is_opening_triple_quote(
            end[0], e_span[0], e_span[1], force_check=True,
        )
        e_strong = e_open and e_span is not None and self._is_strong_opening_triple_quote(
            end[0], e_span[0], e_span[1],
        )
        if s_open or not e_open or (is_col0_row1_bare and not e_strong):
            prev_end = self._balanced_spans.get(start[0], 0)
            self._balanced_spans[start[0]] = max(prev_end, end[0])
            return None
        q_col = s_span[1] if s_span is not None else start[1]
        return self._indents[start[0] - 1] + q_col + 3

    def _orphan_close_prefix(
        self, orphan_row: int, close_end: int,
    ) -> tuple[list[str], int | None]:
        raw_ln = self._chunk[orphan_row - 1]
        prefix = [mask_python_single_line("".join(row)) for row in self._grid[:orphan_row - 1]]
        tail = mask_python_single_line(raw_ln[close_end:])
        prefix.append(" " * min(close_end, len(raw_ln)) + tail)
        return prefix, (orphan_row if orphan_row < len(self._chunk) else None)

    def _check_inverted_span(self, tok: tokenize.TokenInfo) -> tuple[int, int] | None:
        if not self._ignore_indentation:
            return None
        if tok.type == tokenize.STRING:
            inv_end = self._record_balanced_span(tok.start, tok.end)
            return (tok.start[0], inv_end) if inv_end is not None else None
        if _FSTRING_START is not None and tok.type == _FSTRING_START:
            self._fstr_starts.append(tok.start)
            return None
        if _FSTRING_END is not None and tok.type == _FSTRING_END and self._fstr_starts:
            f_start = self._fstr_starts.pop()
            inv_end = self._record_balanced_span(f_start, tok.end)
            return (f_start[0], inv_end) if inv_end is not None else None
        return None

    def _recover_token_error(self, exc: BaseException) -> tuple[list[str], int | None]:
        pos = _token_error_pos(exc)
        fail_row = (
            pos[0] if pos is not None and 1 <= pos[0] <= len(self._chunk)
            else max(1, self._last_good_row)
        )
        if self._blank_unclosed_multiline(exc):
            return ["".join(row) for row in self._grid], None
        is_unclosed = (
            self._ignore_indentation
            and isinstance(exc, tokenize.TokenError)
            and bool(exc.args)
            and _is_unclosed_multiline_msg(exc.args[0])
        )
        if is_unclosed:
            orphan = self._find_orphan_close_row(fail_row)
            if orphan is not None:
                return self._orphan_close_prefix(orphan[0], orphan[1])
        if self._ignore_indentation and fail_row < len(self._chunk):
            self._mask_grid_row(fail_row - 1)
            return ["".join(r) for r in self._grid[:fail_row]], fail_row
        for row_idx in range(max(0, self._last_good_row - 1), len(self._chunk)):
            self._mask_grid_row(row_idx)
        return ["".join(row) for row in self._grid], None

    def run(self) -> tuple[list[str], int | None]:
        """Runs chunk masking, returning `(masked_prefix, advance_rows)`."""
        line_iter = iter(self._tok_lines)
        try:
            for tok in tokenize.generate_tokens(lambda: next(line_iter, "")):
                self._last_good_row = max(self._last_good_row, tok.end[0])
                if not _is_maskable_token(tok.type):
                    continue
                inverted = self._check_inverted_span(tok)
                if inverted is not None:
                    return self._orphan_close_prefix(inverted[0], inverted[1])
                start, end = (
                    _shifted_span(tok.start, tok.end, self._indents)
                    if self._ignore_indentation
                    else (tok.start, tok.end)
                )
                _blank_span(self._grid, start, end)
            return ["".join(row) for row in self._grid], None
        except (tokenize.TokenError, IndentationError) as exc:
            return self._recover_token_error(exc)


def mask_python_chunk(
    chunk: list[str], *, ignore_indentation: bool,
) -> tuple[list[str], int | None]:
    """Masks one Python slice via `tokenize`, returning `(masked, advance_rows)`."""
    return _PythonChunkMasker(chunk, ignore_indentation=ignore_indentation).run()


def try_strict_python_mask(raw_lines: list[str]) -> list[str] | None:
    """Masks complete valid Python source strictly via `tokenize`, or returns None."""
    grid = [list(ln) for ln in raw_lines]
    line_iter = iter(ln + "\n" for ln in raw_lines)
    try:
        for tok in tokenize.generate_tokens(lambda: next(line_iter, "")):
            if _is_maskable_token(tok.type):
                _blank_span(grid, tok.start, tok.end)
    except (tokenize.TokenError, IndentationError):
        return None
    return ["".join(row) for row in grid]


__all__ = ["mask_python_chunk", "mask_python_single_line", "try_strict_python_mask"]
