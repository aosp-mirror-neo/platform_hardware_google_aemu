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
"""Pure zero-I/O YAML line scanner and `YamlLogicalLine` representation."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Final

from lib.formal.normalizer_types import (
    NormalizationFallbackReason,
    NormalizedTokenResult,
    freeze_str_tuple,
    require_non_bool_int,
)
from lib.formal.normalizer_validation import split_blob_lines
from lib.formal.yaml_quote_scanner import (
    DOC_MARKER_TOKENS,
    FLOW_CLOSE,
    FLOW_OPEN,
    check_flow_balance,
    make_yaml_error,
    strip_comment_and_scan_quotes,
)

__PURE_ZERO_IO__: Final[bool] = True

# Non-LF YAML 1.1 / Python splitlines() line separators that could split `#`
# comments or inject executable keys when ignored by an LF-only splitter.
_EXTRA_LINE_BREAKS: Final[tuple[str, ...]] = (
    "\x85",
    "\u2028",
    "\u2029",
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
)
# Matches a YAML tag (including RFC 4151 verbatim `!<...>`) or `&anchor`.
_TAG_OR_ANCHOR_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:!<[^>\s]+>|![^\s{}\[\],]*|&[^\s{}\[\],]+)(?:[ \t]+|$)")
_ANCHOR_OR_ALIAS_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:^|[\s:,\[\]{}])([&*][^\s{}\[\],:]+)")
_ASCII_WS_RE: Final[re.Pattern[str]] = re.compile(r"[ \t]+")


@dataclass(frozen=True)
class YamlLogicalLine:
    """Deep-frozen logical YAML line emitted after stripping `#` comments."""

    line_no: int
    indent_col: int
    tokens: tuple[str, ...]
    preceding_blank_lines: int = 0
    preceded_by_comment: bool = False
    has_trailing_comment: bool = False
    is_doc_marker: bool = False
    has_flow: bool = False
    has_anchor_or_alias: bool = False
    is_plain_continuation: bool = False
    has_scalar_tail: bool = False

    def __post_init__(self) -> None:
        ln = require_non_bool_int(self.line_no, label="line_no", minimum=1)
        col = require_non_bool_int(self.indent_col,
                                   label="indent_col",
                                   minimum=0)
        blanks = require_non_bool_int(self.preceding_blank_lines,
                                      label="preceding_blank_lines",
                                      minimum=0)
        object.__setattr__(self, "line_no", ln)
        object.__setattr__(self, "indent_col", col)
        object.__setattr__(self, "tokens",
                           freeze_str_tuple(self.tokens, label="tokens"))
        object.__setattr__(self, "preceding_blank_lines", blanks)
        object.__setattr__(self, "preceded_by_comment",
                           bool(self.preceded_by_comment))
        object.__setattr__(self, "has_trailing_comment",
                           bool(self.has_trailing_comment))
        object.__setattr__(self, "is_doc_marker", bool(self.is_doc_marker))
        object.__setattr__(self, "has_flow", bool(self.has_flow))
        object.__setattr__(self, "has_anchor_or_alias",
                           bool(self.has_anchor_or_alias))
        object.__setattr__(self, "is_plain_continuation",
                           bool(self.is_plain_continuation))
        object.__setattr__(self, "has_scalar_tail", bool(self.has_scalar_tail))

    @property
    def preceded_by_blank(self) -> bool:
        """Returns True iff at least one empty line preceded this line."""
        return self.preceding_blank_lines > 0

    def as_indent_tuple(self) -> tuple[int, tuple[str, ...]]:
        """Returns the canonical `(indent_col, line_tokens)` pair."""
        return (self.indent_col, self.tokens)

    def comparison_key(self) -> tuple[int, bool, tuple[str, ...]]:
        """Returns `(indent_col, is_doc_marker, tokens)` preventing collision."""
        return (self.indent_col, self.is_doc_marker, self.tokens)


@dataclass(frozen=True)
class _ParsedYamlLine:
    """Structured result of tokenizing one comment-stripped YAML line."""

    tokens: tuple[str, ...] = ()
    is_doc_marker: bool = False
    has_anchor_or_alias: bool = False
    is_plain_continuation: bool = False
    has_scalar_tail: bool = False
    error: NormalizedTokenResult | None = None


def _is_unquoted_block_scalar_head(
    text: str,
    pos: int,
    unquoted_pos: frozenset[int],
) -> bool:
    """Detects unquoted `|`/`>` headers using an offset cursor (YAML §8.1)."""
    # Per YAML 1.2 §8.1, unquoted `|` or `>` cannot start a plain scalar; any
    # leading tag (`!<...>`, `!!str`) or `&anchor` sequence is skipped in O(n).
    n = len(text)
    while pos < n:
        while pos < n and text[pos] in (" ", "\t"):
            pos += 1
        match = _TAG_OR_ANCHOR_RE.match(text, pos)
        if match is None:
            break
        pos = match.end()
    return pos < n and pos in unquoted_pos and text[pos] in ("|", ">")


def _has_anchor_or_alias(trimmed: str, unquoted_pos: frozenset[int]) -> bool:
    """Checks for unquoted `&anchor` or `*alias` tokens inside `trimmed`."""
    return any(
        m.start(1) in unquoted_pos
        for m in _ANCHOR_OR_ALIAS_RE.finditer(trimmed))


def _scan_ascii_sep(
    text: str,
    start: int,
    *,
    line_no: int,
    label: str,
    rel_path: str,
    indicator: str,
) -> tuple[int, NormalizedTokenResult | None]:
    """Advances past spaces after `-`/`?`/`:`, rejecting tab indentation."""
    n = len(text)
    pos = start
    while pos < n and text[pos] in (" ", "\t"):
        if text[pos] == "\t":
            return pos, make_yaml_error(
                NormalizationFallbackReason.TAB_INDENTATION,
                f"{rel_path}: {label} L{line_no} uses tab after {indicator!r}.",
                "Replace tab after YAML block indicator with spaces.",
                line_no=line_no,
                label=label,
            )
        pos += 1
    return pos, None


def _is_directive_prefix(trimmed: str) -> bool:
    """Returns True for `%YAML` / `%TAG` followed by ASCII ws or EOL."""
    for kw in ("%YAML", "%TAG"):
        if trimmed.startswith(kw):
            return len(trimmed) == len(kw) or trimmed[len(kw)] in (" ", "\t")
    return False


def _find_mapping_colon(text: str, pos: int,
                        unquoted_pos: frozenset[int]) -> int | None:
    """Finds first top-level unquoted mapping `:` separator starting at `pos`."""
    n = len(text)
    flow_depth = 0
    for j in range(pos, n):
        if j not in unquoted_pos:
            continue
        ch = text[j]
        if ch in FLOW_OPEN:
            flow_depth += 1
        elif ch in FLOW_CLOSE:
            flow_depth = max(0, flow_depth - 1)
        elif flow_depth == 0 and ch == ":" and (
                j + 1 == n or text[j + 1] in (" ", "\t") or
            (j > pos and text[j - 1] in ("'", '"') and
             (j - 1) not in unquoted_pos)):
            return j
    return None


def _tokenize_fragment(
    text: str,
    pos: int,
    unquoted_pos: frozenset[int],
    tokens: list[str],
    *,
    line_no: int,
    label: str,
    rel_path: str,
) -> tuple[bool, bool, bool, NormalizedTokenResult | None]:
    """Tokenizes `text[pos:]` iteratively using offsets (O(1) stack)."""
    n = len(text)
    saw_empty_colon = False
    while pos < n:
        had_ind = False
        while pos < n and pos in unquoted_pos and text[pos] in (
                "-", "?") and (pos + 1 == n or text[pos + 1] in (" ", "\t")):
            ind = text[pos]
            had_ind = True
            if pos + 1 == n:
                tokens.append(ind)
                return False, False, False, None
            nxt, tab_err = _scan_ascii_sep(text,
                                           pos + 1,
                                           line_no=line_no,
                                           label=label,
                                           rel_path=rel_path,
                                           indicator=ind)
            if tab_err is not None:
                return False, False, False, tab_err
            adv = nxt - pos
            tokens.append(ind if adv == 2 else f"{ind}({adv})")
            pos = nxt

        if pos < n and _is_unquoted_block_scalar_head(text, pos, unquoted_pos):
            what = "sequence/key" if had_ind else "standalone"
            err = make_yaml_error(
                NormalizationFallbackReason.BLOCK_SCALAR_UNSAFE,
                f"{rel_path}: {label} L{line_no} defines {what} block scalar.",
                "Run full formal verification on YAML files with block scalars.",
                line_no=line_no,
                label=label,
            )
            return False, False, False, err

        colon_pos = _find_mapping_colon(text, pos, unquoted_pos)
        if colon_pos is None:
            if pos < n:
                tokens.append(text[pos:])
                return False, (not had_ind and not saw_empty_colon), True, None
            return False, False, False, None

        key_end = colon_pos
        while key_end > pos and text[key_end - 1] in (" ", "\t"):
            key_end -= 1
        key_part = text[pos:key_end]
        val_start, tab_err = _scan_ascii_sep(text,
                                             colon_pos + 1,
                                             line_no=line_no,
                                             label=label,
                                             rel_path=rel_path,
                                             indicator=":")
        if tab_err is not None:
            return False, False, False, tab_err
        sep_len = val_start - (colon_pos + 1)
        if key_part == "":
            tokens.append(":" if sep_len <= 1 else f":({sep_len})")
            saw_empty_colon = True
            pos = val_start
            continue

        tokens.extend((key_part, ":"))
        is_merge = key_part == "<<"
        if val_start < n:
            if _is_unquoted_block_scalar_head(text, val_start, unquoted_pos):
                err = make_yaml_error(
                    NormalizationFallbackReason.BLOCK_SCALAR_UNSAFE,
                    f"{rel_path}: {label} L{line_no} defines mapping block "
                    "scalar (`|`/`>`).",
                    "Run full formal verification on block-scalar YAML.",
                    line_no=line_no,
                    label=label,
                )
                return is_merge, False, False, err
            tokens.append(text[val_start:])
            return is_merge, False, True, None
        return is_merge, False, False, None

    return False, False, False, None


def _tokenize_logical_line(
    trimmed: str,
    indent_col: int,
    unquoted_pos: frozenset[int],
    *,
    line_no: int,
    label: str,
    rel_path: str,
) -> _ParsedYamlLine:
    """Splits a comment-stripped line into canonical logical tokens."""
    if indent_col == 0 and _is_directive_prefix(trimmed):
        parts = tuple(p for p in _ASCII_WS_RE.split(trimmed) if p)
        return _ParsedYamlLine(tokens=parts, is_doc_marker=True)

    has_anc = _has_anchor_or_alias(trimmed, unquoted_pos)
    if (indent_col == 0 and trimmed[:3] in DOC_MARKER_TOKENS and
        (len(trimmed) == 3 or trimmed[3] in (" ", "\t"))):
        head = trimmed[:3]
        tokens: list[str] = [head]
        rest_pos, tab_err = _scan_ascii_sep(trimmed,
                                            3,
                                            line_no=line_no,
                                            label=label,
                                            rel_path=rel_path,
                                            indicator=head)
        if tab_err is not None:
            return _ParsedYamlLine(is_doc_marker=True, error=tab_err)
        has_tail = False
        if rest_pos < len(trimmed):
            sub_m, _, sub_t, err = _tokenize_fragment(trimmed,
                                                      rest_pos,
                                                      unquoted_pos,
                                                      tokens,
                                                      line_no=line_no,
                                                      label=label,
                                                      rel_path=rel_path)
            if err is not None:
                return _ParsedYamlLine(is_doc_marker=True, error=err)
            has_anc |= sub_m
            has_tail = sub_t
        return _ParsedYamlLine(tokens=tuple(tokens),
                               is_doc_marker=True,
                               has_anchor_or_alias=has_anc,
                               has_scalar_tail=has_tail)

    tokens = []
    is_merge, is_cont, has_tail, err = _tokenize_fragment(trimmed,
                                                          0,
                                                          unquoted_pos,
                                                          tokens,
                                                          line_no=line_no,
                                                          label=label,
                                                          rel_path=rel_path)
    if err is not None:
        return _ParsedYamlLine(has_anchor_or_alias=has_anc or is_merge,
                               error=err)
    return _ParsedYamlLine(
        tokens=tuple(tokens),
        has_anchor_or_alias=has_anc or is_merge,
        is_plain_continuation=is_cont,
        has_scalar_tail=has_tail,
    )


def scan_yaml_lines(
    text: str,
    *,
    label: str,
    rel_path: str,
) -> tuple[tuple[YamlLogicalLine, ...], int, NormalizedTokenResult | None]:
    """Scans normalized YAML text into comment-stripped logical lines."""
    raw_lines = split_blob_lines(text)
    for idx, raw in enumerate(raw_lines):
        bad_sep = next((sep for sep in _EXTRA_LINE_BREAKS if sep in raw), None)
        if bad_sep is not None:
            err = make_yaml_error(
                NormalizationFallbackReason.ENCODING_OR_NUL_ERROR,
                f"{rel_path}: {label} L{idx + 1} contains non-LF separator "
                f"(U+{ord(bad_sep):04X}).",
                "Normalize Unicode/control line separators to LF first.",
                line_no=idx + 1,
                label=label,
            )
            return (), len(raw_lines), err

    logical: list[YamlLogicalLine] = []
    blank_count = 0
    saw_comment = False

    for idx, raw in enumerate(raw_lines):
        line_no = idx + 1
        line = raw[1:] if idx == 0 and raw.startswith("\ufeff") else raw
        ws_end = 0
        while ws_end < len(line) and line[ws_end] in (" ", "\t"):
            if line[ws_end] == "\t":
                err = make_yaml_error(
                    NormalizationFallbackReason.TAB_INDENTATION,
                    f"{rel_path}: {label} L{line_no} uses tab indentation.",
                    "Replace leading tabs with spaces in YAML indentation.",
                    line_no=line_no,
                    label=label,
                )
                return (), len(raw_lines), err
            ws_end += 1
        if ws_end == len(line):
            blank_count += 1
            continue
        if line[ws_end] == "#":
            # Keep blank_count across comment lines so a blank line before `#`
            # still triggers the multi-line plain scalar fold check.
            saw_comment = True
            continue

        stripped = strip_comment_and_scan_quotes(line[ws_end:],
                                                 line_no=line_no,
                                                 label=label,
                                                 rel_path=rel_path)
        if stripped.error is not None:
            return (), len(raw_lines), stripped.error
        has_flow, flow_err = check_flow_balance(stripped.unquoted,
                                                line_no=line_no,
                                                label=label,
                                                rel_path=rel_path)
        if flow_err is not None:
            return (), len(raw_lines), flow_err

        u_pos = frozenset(p for p, _ in stripped.unquoted)
        parsed = _tokenize_logical_line(stripped.code,
                                        ws_end,
                                        u_pos,
                                        line_no=line_no,
                                        label=label,
                                        rel_path=rel_path)
        if parsed.error is not None:
            return (), len(raw_lines), parsed.error

        logical.append(
            YamlLogicalLine(
                line_no=line_no,
                indent_col=ws_end,
                tokens=parsed.tokens,
                preceding_blank_lines=blank_count,
                preceded_by_comment=saw_comment,
                has_trailing_comment=stripped.has_trailing_comment,
                is_doc_marker=parsed.is_doc_marker,
                has_flow=has_flow,
                has_anchor_or_alias=parsed.has_anchor_or_alias,
                is_plain_continuation=parsed.is_plain_continuation,
                has_scalar_tail=parsed.has_scalar_tail,
            ))
        blank_count = 0
        saw_comment = False
    return tuple(logical), len(raw_lines), None


__all__ = (
    "YamlLogicalLine",
    "scan_yaml_lines",
)
