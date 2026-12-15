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
"""Pure zero-PyYAML text injection of `metadata.conversation_id`.

Updates block mappings, empty/null scalars, and single-line `{...}` flow
mappings safely without importing `yaml`, and fails closed (`None`) on
multiline flow mappings or unsupported top-level `metadata:` scalar/alias
syntax rather than writing corrupt YAML or duplicate keys.
"""

from __future__ import annotations

import contextlib
import json
import re

_TOP_METADATA_KEY_RE = re.compile(
    r"""^(?:metadata|"metadata"|'metadata'):(.*)$""")
_CHILD_CONV_KEY_RE = re.compile(
    r"""^(?:conversation_id|"conversation_id"|'conversation_id'):""")
_NULL_SCALARS = frozenset({"", "null", "Null", "NULL", "~"})


def _scan_quoted_end(text: str, start: int) -> int:
    """Returns the closing quote index matching `text[start]`, or `-1`."""
    quote, idx = text[start], start + 1
    while idx < len(text):
        ch = text[idx]
        if quote == '"':
            if ch == "\\":
                idx += 2
                continue
            if ch == '"':
                return idx
        elif ch == "'":
            if idx + 1 < len(text) and text[idx + 1] == "'":
                idx += 2
                continue
            return idx
        idx += 1
    return -1


def _unquote_yaml_scalar(token: str) -> str:
    """Unquotes a single- or double-quoted YAML scalar if wrapped."""
    s = token.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        with contextlib.suppress(ValueError):
            decoded = json.loads(s)
            if isinstance(decoded, str):
                return decoded
        return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def strip_yaml_inline_comment(text: str) -> str:
    """Strips an unquoted trailing `# ...` comment from a YAML scalar line."""
    stripped = text.strip()
    if not stripped or stripped.startswith("#"):
        return ""
    idx = 0
    while idx < len(stripped):
        ch = stripped[idx]
        if ch in ('"', "'"):
            end = _scan_quoted_end(stripped, idx)
            if end < 0:
                return stripped
            idx = end + 1
            continue
        if ch == "#" and idx > 0 and stripped[idx - 1].isspace():
            return stripped[:idx].rstrip()
        idx += 1
    return stripped


def _extract_flow_mapping(stripped: str) -> tuple[str | None, str]:
    """Scans a single-line `{...}` flow mapping and trailing `#` comment."""
    depth = idx = 0
    while idx < len(stripped):
        ch = stripped[idx]
        if ch in ('"', "'"):
            end = _scan_quoted_end(stripped, idx)
            if end < 0:
                return None, ""
            idx = end + 1
            continue
        if ch == "#" and idx > 0 and stripped[idx - 1].isspace():
            return None, ""
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                tail = stripped[idx + 1:].strip()
                if tail and not tail.startswith("#"):
                    return None, ""
                return stripped[:idx + 1], tail
        idx += 1
    return None, ""


def _update_flow_mapping(flow: str, encoded: str) -> str | None:
    """Updates depth-1 `conversation_id` inside `{...}`, failing closed."""
    inner = flow[1:-1]
    entries: list[str] = []
    replaced = False
    start, colon_pos = 0, -1
    brace_d = bracket_d = idx = 0

    def _flush(end_idx: int) -> bool:
        nonlocal replaced
        raw_entry = inner[start:end_idx]
        chunk = raw_entry.strip()
        if not chunk:
            return True
        if colon_pos < 0:
            return False
        rel_colon = colon_pos - start
        if _unquote_yaml_scalar(raw_entry[:rel_colon]) == "conversation_id":
            val = raw_entry[rel_colon + 1:].strip()
            empty_q = (len(val) >= 2 and val[0] in ('"', "'") and
                       val[-1] == val[0] and
                       not _unquote_yaml_scalar(val).strip())
            if val not in _NULL_SCALARS and not empty_q:
                return False
            entries.append(f"{raw_entry[:rel_colon].strip()}: {encoded}")
            replaced = True
        else:
            entries.append(chunk)
        return True

    while idx < len(inner):
        ch = inner[idx]
        if ch in ('"', "'"):
            end = _scan_quoted_end(inner, idx)
            if end < 0:
                return None
            idx = end + 1
            continue
        if ch == "{":
            brace_d += 1
        elif ch == "}":
            brace_d -= 1
        elif ch == "[":
            bracket_d += 1
        elif ch == "]":
            bracket_d -= 1
        elif brace_d == 0 and bracket_d == 0:
            if ch == ":" and colon_pos < 0:
                colon_pos = idx
            elif ch == ",":
                if not _flush(idx):
                    return None
                start, colon_pos = idx + 1, -1
        if brace_d < 0 or bracket_d < 0:
            return None
        idx += 1
    if brace_d != 0 or bracket_d != 0 or not _flush(len(inner)):
        return None
    if not replaced:
        entries.append(f'"conversation_id": {encoded}')
    return "{" + ", ".join(entries) + "}"


def inject_conversation_id_yaml(
    yaml_text: str,
    conversation_id: str,
) -> str | None:
    """Injects `metadata.conversation_id` into YAML text, or `None` on fail."""
    encoded = json.dumps(conversation_id, ensure_ascii=False)
    lines = yaml_text.splitlines()
    doc_end_idx: int | None = None

    for idx, line in enumerate(lines):
        if line.rstrip() == "...":
            doc_end_idx = idx
            break
        if line.startswith(" "):
            continue
        match = _TOP_METADATA_KEY_RE.match(line)
        if not match:
            continue
        after = match.group(1).lstrip()
        if not after or after.startswith("#"):
            child_indent, seen_indent, cursor = 2, False, idx + 1
            while cursor < len(lines):
                child = lines[cursor]
                stripped = child.strip()
                if not stripped:
                    cursor += 1
                    continue
                if not child.startswith(" "):
                    break
                indent = len(child) - len(child.lstrip(" "))
                if not seen_indent and not stripped.startswith("#"):
                    child_indent, seen_indent = indent, True
                if indent == child_indent and _CHILD_CONV_KEY_RE.match(
                        stripped):
                    end_cursor = cursor + 1
                    while end_cursor < len(lines):
                        nxt = lines[end_cursor]
                        if not nxt.strip() or (len(nxt) - len(nxt.lstrip(" "))
                                               <= indent):
                            break
                        end_cursor += 1
                    lines[cursor:end_cursor] = [
                        f"{' ' * child_indent}conversation_id: {encoded}"
                    ]
                    return "\n".join(lines) + "\n"
                cursor += 1
            lines.insert(idx + 1,
                         f"{' ' * child_indent}conversation_id: {encoded}")
            return "\n".join(lines) + "\n"

        if after.startswith("{"):
            flow, comment = _extract_flow_mapping(after)
            if flow is None:
                return None
            if not flow[1:-1].strip():
                lines[idx:idx +
                      1] = ["metadata:", f"  conversation_id: {encoded}"]
                return "\n".join(lines) + "\n"
            updated_flow = _update_flow_mapping(flow, encoded)
            if updated_flow is None:
                return None
            suffix = f" {comment}" if comment else ""
            lines[idx] = f"metadata: {updated_flow}{suffix}"
            return "\n".join(lines) + "\n"

        scalar = strip_yaml_inline_comment(after)
        if scalar in _NULL_SCALARS:
            lines[idx:idx + 1] = ["metadata:", f"  conversation_id: {encoded}"]
            return "\n".join(lines) + "\n"
        return None

    addition = ["metadata:", f"  conversation_id: {encoded}"]
    if doc_end_idx is not None:
        lines[doc_end_idx:doc_end_idx] = addition
    else:
        lines.extend(addition)
    return "\n".join(lines) + "\n"


__all__ = [
    "inject_conversation_id_yaml",
    "strip_yaml_inline_comment",
]
