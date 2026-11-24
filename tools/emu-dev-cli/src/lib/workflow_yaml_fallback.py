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
"""Bounded stdlib-only YAML fallback parser for `STATE-<id>.yaml` files.

Used when PyYAML is unavailable in minimal host environments (for example,
standalone Jetski sidecar or hook subprocesses). Preserves
`WorkflowSummaryRecord` parity with `StateYamlDumper`: canonical top-level
scalars and tracked `metadata` scalars (`conversation_id`, `_parent_state_id`)
are decoded, `metadata._call_stack` preserves sequence cardinality/list shape
(nested block-mapping frames are represented as opaque strings rather than
dicts), untracked `metadata` keys are omitted, and top-level block sequences
resolve to `None`.
"""

from __future__ import annotations

from contextlib import suppress
import re
from typing import Any

_MALFORMED_SCALAR = object()
_KEY_VALUE_RE = re.compile(
    r"""^([A-Za-z0-9_.-]+|"[^"]*"|'[^']*'):(?:\s+(.*)|\s*)$""")
_BLOCK_HEADER_RE = re.compile(r"^([|>])([1-9]?[+-]?|[+-]?[1-9]?)$")
_DOUBLE_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"(?:\s+#.*)?')
_SINGLE_QUOTED_RE = re.compile(r"'((?:[^']|'')*)'(?:\s+#.*)?")
_INT_SCALAR_RE = re.compile(r"-?\d+")
_DOUBLE_QUOTE_ESCAPE_RE = re.compile(
    r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|(.))")
# YAML 1.1/1.2 double-quoted escapes emitted by PyYAML's SafeDumper/StateDumper.
_DOUBLE_QUOTE_ESCAPES: dict[str, str] = {
    "\\": "\\",
    '"': '"',
    "/": "/",
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}
_NULL_LITERALS = frozenset({"", "null", "Null", "NULL", "~"})
_TRUE_LITERALS = frozenset({"true", "True", "TRUE"})
_FALSE_LITERALS = frozenset({"false", "False", "FALSE"})
_TRACKED_METADATA_KEYS = frozenset({"conversation_id", "_parent_state_id"})


def _scan_quoted_end(text: str, start: int) -> int | None:
    """Returns index after the closing quote starting at `start`, or `None`."""
    quote = text[start]
    idx = start + 1
    while idx < len(text):
        char = text[idx]
        if quote == '"' and char == "\\" and idx + 1 < len(text):
            idx += 2
            continue
        if (quote == "'" and char == "'" and idx + 1 < len(text) and
                text[idx + 1] == "'"):
            idx += 2
            continue
        if char == quote:
            return idx + 1
        idx += 1
    return None


def _strip_unquoted_comment(raw_value: str) -> str:
    """Strips a trailing `# ...` comment outside flow-collection quotes."""
    stripped = raw_value.strip()
    if not stripped or stripped[0] in ("'", '"'):
        return stripped
    if stripped.startswith("#"):
        return ""
    in_flow = stripped[0] in ("[", "{")
    idx = 0
    while idx < len(stripped):
        char = stripped[idx]
        if in_flow and char in ("'", '"'):
            end_idx = _scan_quoted_end(stripped, idx)
            if end_idx is None:
                return stripped
            idx = end_idx
            continue
        if char == "#" and idx > 0 and stripped[idx - 1].isspace():
            return stripped[:idx].rstrip()
        idx += 1
    return stripped


def _ends_with_unescaped_backslash(text: str) -> bool:
    """Returns True if `text` ends with an odd count of trailing backslashes."""
    return (len(text) - len(text.rstrip("\\"))) % 2 == 1


def _join_continuation_line(combined: str, next_stripped: str) -> str:
    """Appends a wrapped continuation line using YAML folding/escape rules."""
    if combined.startswith('"') and _ends_with_unescaped_backslash(combined):
        return combined[:-1] + next_stripped
    return f"{combined} {next_stripped}"


def _decode_double_quoted_escape(match: re.Match[str]) -> str:
    """Decodes a single regex escape match inside a double-quoted scalar."""
    hex_code = match.group(1) or match.group(2) or match.group(3)
    if hex_code:
        return chr(int(hex_code, 16))
    return _DOUBLE_QUOTE_ESCAPES[match.group(4)]


def _parse_yaml_scalar(raw_value: str) -> Any:
    """Parses a single YAML scalar token or returns `_MALFORMED_SCALAR`."""
    value = raw_value.strip()
    if not value:
        return None
    if value[0] == '"':
        match = _DOUBLE_QUOTED_RE.fullmatch(value)
        if match:
            with suppress(KeyError, ValueError):
                return _DOUBLE_QUOTE_ESCAPE_RE.sub(
                    _decode_double_quoted_escape,
                    match.group(1),
                )
        return _MALFORMED_SCALAR
    if value[0] == "'":
        match = _SINGLE_QUOTED_RE.fullmatch(value)
        if match:
            return match.group(1).replace("''", "'")
        return _MALFORMED_SCALAR
    uncommented = _strip_unquoted_comment(value)
    if uncommented[:1] in ("[", "{"):
        closing = "]" if uncommented[0] == "[" else "}"
        if not uncommented.endswith(closing):
            return _MALFORMED_SCALAR
    if uncommented in _NULL_LITERALS:
        return None
    if uncommented in _TRUE_LITERALS:
        return True
    if uncommented in _FALSE_LITERALS:
        return False
    if _INT_SCALAR_RE.fullmatch(uncommented):
        return int(uncommented)
    return uncommented


def _is_unclosed_quoted_scalar(raw_value: str) -> bool:
    """Returns True when `raw_value` starts a quote that has not yet closed."""
    if not raw_value or raw_value[0] not in ('"', "'"):
        return False
    return _parse_yaml_scalar(raw_value) is _MALFORMED_SCALAR


def _consume_scalar_continuations(
    lines: list[str],
    start_idx: int,
    key_indent: int,
    raw_value: str,
) -> tuple[str, int]:
    """Joins >80-col wrapped continuation lines onto a YAML scalar."""
    if not raw_value:
        return raw_value, start_idx
    continuation_prefix = " " * (key_indent + 1)
    idx = start_idx
    combined = raw_value
    while idx < len(lines) and lines[idx].startswith(continuation_prefix):
        next_stripped = lines[idx].strip()
        if not next_stripped or (next_stripped.startswith("#") and
                                 not _is_unclosed_quoted_scalar(combined)):
            break
        combined = _join_continuation_line(combined, next_stripped)
        idx += 1
    return combined, idx


def _skip_block_lines(lines: list[str], start_idx: int, key_indent: int) -> int:
    """Advances past blank lines and lines indented deeper than `key_indent`."""
    block_prefix = " " * (key_indent + 1)
    idx = start_idx
    while idx < len(lines) and (not lines[idx].strip() or
                                lines[idx].startswith(block_prefix)):
        idx += 1
    return idx


def _fold_block_lines(core: str) -> str:
    """Folds single line breaks to spaces while preserving blank-line runs."""
    folded_parts: list[str] = []
    blank_run = 0
    for line in core.splitlines():
        if not line:
            blank_run += 1
            continue
        if blank_run:
            folded_parts.append("\n" * blank_run)
            blank_run = 0
        elif folded_parts:
            folded_parts.append(" ")
        folded_parts.append(line)
    return "".join(folded_parts)


def _consume_block_scalar(
    lines: list[str],
    start_idx: int,
    key_indent: int,
    style: str,
    modifiers: str,
) -> tuple[str, int]:
    """Consumes a YAML literal (`|`) or folded (`>`) block scalar."""
    explicit_indent = next((int(char) for char in modifiers if char.isdigit()),
                           0)
    chomp = next((char for char in modifiers if char in ("+", "-")), "")
    end_idx = _skip_block_lines(lines, start_idx, key_indent)
    block_lines = lines[start_idx:end_idx]

    # Strip only ASCII spaces up to the YAML block indentation level (never
    # textwrap.dedent) to preserve excess blank-line spaces and literal tabs.
    if explicit_indent > 0:
        strip_cols = key_indent + explicit_indent
    else:
        non_empty_indents = [
            len(line) - len(line.lstrip(" "))
            for line in block_lines
            if line.strip()
        ]
        strip_cols = min(non_empty_indents) if non_empty_indents else 0
    body = "\n".join(line[strip_cols:] if len(line) >= strip_cols else ""
                     for line in block_lines)

    core = body.rstrip("\n")
    trailing_newlines = body[len(core):]
    if style == ">":
        core = _fold_block_lines(core)
    if chomp == "-":
        return core, end_idx
    if chomp == "+":
        return (f"{core}{trailing_newlines}\n") if block_lines else "", end_idx
    return (core + "\n") if core else "", end_idx


def _split_flow_sequence(inner: str) -> list[str] | None:
    """Splits a YAML flow-list body on unquoted commas, or returns `None`."""
    items: list[str] = []
    start = 0
    idx = 0
    while idx < len(inner):
        char = inner[idx]
        if char in ('"', "'"):
            end_idx = _scan_quoted_end(inner, idx)
            if end_idx is None:
                return None
            idx = end_idx
            continue
        if char == ",":
            if segment := inner[start:idx].strip():
                items.append(segment)
            start = idx + 1
        idx += 1
    if tail := inner[start:].strip():
        items.append(tail)
    return items


def _parse_call_stack_field(
    lines: list[str],
    start_idx: int,
    key_indent: int,
    raw_value_no_comment: str,
) -> tuple[Any, int]:
    """Parses `metadata._call_stack` from flow, block-sequence, or null YAML."""
    if raw_value_no_comment and raw_value_no_comment in _NULL_LITERALS:
        return None, start_idx
    if raw_value_no_comment:
        if not (raw_value_no_comment.startswith("[") and
                raw_value_no_comment.endswith("]")):
            return _MALFORMED_SCALAR, start_idx
        raw_items = _split_flow_sequence(raw_value_no_comment[1:-1])
        if raw_items is None:
            return _MALFORMED_SCALAR, start_idx
        idx = start_idx
    else:
        raw_items = []
        item_indent: int | None = None
        idx = start_idx
        while idx < len(lines):
            line = lines[idx]
            current = line.strip()
            if not current or current.startswith("#"):
                idx += 1
                continue
            line_indent = len(line) - len(line.lstrip(" "))
            if item_indent is not None and line_indent > item_indent:
                # Deeper lines belong to the current sequence item (either a
                # wrapped quoted scalar or nested mapping fields like `step:`).
                if _is_unclosed_quoted_scalar(raw_items[-1].strip()):
                    raw_items[-1] = _join_continuation_line(
                        raw_items[-1].strip(), current)
                idx += 1
                continue
            if line_indent < key_indent or (item_indent is not None and
                                            line_indent != item_indent):
                break
            if current[:2] not in ("-", "- "):
                break
            item_indent = line_indent
            raw_items.append(current[1:])
            idx += 1

    parsed_items = [_parse_yaml_scalar(item) for item in raw_items]
    if any(item is _MALFORMED_SCALAR for item in parsed_items):
        return _MALFORMED_SCALAR, idx
    return parsed_items, idx


def _parse_scalar_or_block_value(
    lines: list[str],
    start_idx: int,
    indent: int,
    raw_value: str,
    raw_no_comment: str,
) -> tuple[Any, int]:
    """Parses a YAML block scalar or single/wrapped scalar value."""
    block_match = _BLOCK_HEADER_RE.match(raw_no_comment)
    if block_match:
        return _consume_block_scalar(
            lines,
            start_idx,
            indent,
            block_match.group(1),
            block_match.group(2),
        )
    joined_value, next_idx = _consume_scalar_continuations(
        lines, start_idx, indent, raw_value)
    return _parse_yaml_scalar(joined_value), next_idx


def _parse_metadata_field(
    lines: list[str],
    start_idx: int,
    indent: int,
    key: str,
    raw_value: str,
    raw_no_comment: str,
    metadata: dict[str, Any],
) -> int | None:
    """Parses a direct child key under `metadata:` into `metadata`."""
    if key == "_call_stack":
        parsed_stack, next_idx = _parse_call_stack_field(
            lines, start_idx, indent, raw_no_comment)
        if parsed_stack is _MALFORMED_SCALAR:
            return None
        metadata[key] = parsed_stack
        return next_idx
    if key not in _TRACKED_METADATA_KEYS:
        if _BLOCK_HEADER_RE.match(raw_no_comment):
            return _skip_block_lines(lines, start_idx, indent)
        return start_idx
    parsed_value, next_idx = _parse_scalar_or_block_value(
        lines, start_idx, indent, raw_value, raw_no_comment)
    if parsed_value is _MALFORMED_SCALAR:
        return None
    metadata[key] = parsed_value
    return next_idx


def parse_legacy_yaml_fallback(text: str) -> dict[str, Any] | None:
    """Parses a `STATE-<id>.yaml` document using only the Python stdlib.

    Decodes canonical top-level scalars and tracked `metadata` scalars
    (`conversation_id`, `_parent_state_id`) faithfully. For
    `metadata._call_stack`, preserves list shape and item cardinality (nested
    block-mapping frames are represented as opaque scalar strings rather than
    dicts). Untracked `metadata` keys are omitted and top-level block sequences
    resolve to `None`.

    Args:
        text: Full UTF-8 text of a `STATE-<id>.yaml` document.

    Returns:
        A parsed dictionary matching the fields needed by
        `WorkflowSummaryRecord`, or `None` on empty/malformed/non-mapping YAML.
    """
    lines = text.splitlines()
    result: dict[str, Any] = {}
    metadata: dict[str, Any] = {}
    in_metadata = False
    metadata_indent: int | None = None
    # True only right after an empty-valued top-level key (e.g. `history:`) so
    # PyYAML's column-0 `- item` entries skip without accepting a root list.
    skip_top_level_sequence = False
    idx = 0

    while idx < len(lines):
        line = lines[idx]
        idx += 1
        stripped = line.strip()
        if line.rstrip() == "...":
            break
        if not stripped or stripped.startswith("#") or line.rstrip() == "---":
            continue

        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_metadata = False
            metadata_indent = None
            if skip_top_level_sequence and (stripped == "-" or
                                            stripped.startswith("- ")):
                continue
            skip_top_level_sequence = False
        elif not in_metadata or (metadata_indent is not None and
                                 indent != metadata_indent):
            continue
        else:
            metadata_indent = indent

        kv_match = _KEY_VALUE_RE.match(stripped)
        if not kv_match:
            if indent == 0:
                return None
            continue

        key = kv_match.group(1).strip("\"'")
        raw_value = (kv_match.group(2) or "").strip()
        raw_no_comment = _strip_unquoted_comment(raw_value)

        if indent == 0 and key == "metadata":
            if not raw_no_comment:
                in_metadata = True
                result["metadata"] = metadata
            elif raw_no_comment == "{}":
                result["metadata"] = {}
            elif raw_no_comment in _NULL_LITERALS:
                result["metadata"] = None
            else:
                return None
            continue

        if indent == 0:
            if not raw_no_comment:
                result[key] = None
                skip_top_level_sequence = True
                continue
            parsed_value, idx = _parse_scalar_or_block_value(
                lines, idx, 0, raw_value, raw_no_comment)
            if parsed_value is _MALFORMED_SCALAR:
                return None
            result[key] = parsed_value
        else:
            next_idx = _parse_metadata_field(lines, idx, indent, key, raw_value,
                                             raw_no_comment, metadata)
            if next_idx is None:
                return None
            idx = next_idx

    return result or None


__all__ = ["parse_legacy_yaml_fallback"]
