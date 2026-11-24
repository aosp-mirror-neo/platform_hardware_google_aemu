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
"""Pure zero-I/O Git string primitives and INI line/header scanners."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from types import MappingProxyType
from typing import Final, NamedTuple

from core.errors import ExecutionError

__PURE_ZERO_IO__: Final[bool] = True

EMPTY_TREE_SHA1: Final[str] = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
EMPTY_TREE_SHA256: Final[str] = (
    "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b4b939dd74decc5321")

_HEX_OID_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_SECTION_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9-]+$")
_ESCAPE_MAP: Final[Mapping[str, str]] = MappingProxyType({
    "\\": "\\",
    '"': '"',
    "n": "\n",
    "t": "\t",
    "b": "\b",
})


class GitRefSnapshotError(ExecutionError):
    """Raised when Git layout, config, remote, or ref resolution fails."""

    default_error_code = "GIT_REF_SNAPSHOT_ERROR"


class UrlRewriteRule(NamedTuple):
    """A `git config` `url.<base>.[push]insteadOf = <prefix>` rewrite rule."""

    base: str
    instead_of_prefix: str


def is_commit_oid(value: str | None) -> bool:
    """Returns True if `value` is a 40-hex SHA-1 or 64-hex SHA-256 OID."""
    if not value:
        return False
    return bool(_HEX_OID_RE.match(value.strip()))


def empty_tree_oid(object_format: str = "sha1") -> str:
    """Returns the canonical Git empty-tree OID for `object_format`."""
    fmt = object_format.strip().lower()
    if fmt in ("", "sha1"):
        return EMPTY_TREE_SHA1
    if fmt == "sha256":
        return EMPTY_TREE_SHA256
    raise ValueError(f"Unsupported git object_format: {object_format!r}")


def strip_refs_heads(ref_name: str) -> str:
    """Strips a single leading `refs/heads/` prefix when present."""
    cleaned = ref_name.strip()
    if cleaned.startswith("refs/heads/"):
        return cleaned[len("refs/heads/"):]
    return cleaned


def rewrite_url_instead_of_match(
    url: str,
    rules: Sequence[UrlRewriteRule | tuple[str, str]],
) -> tuple[str, bool]:
    """Applies longest-prefix rewrite rule; breaks ties first-wins (`>`).

    Returns `(rewritten_url, matched)` so callers can distinguish an identity
    rule (`base == prefix`) from no rule match.
    """
    best_len = -1
    best_base: str | None = None
    best_prefix = ""
    for rule in rules:
        base, prefix = rule[0], rule[1]
        if prefix and url.startswith(prefix) and len(prefix) > best_len:
            best_len = len(prefix)
            best_base = base
            best_prefix = prefix
    if best_base is None:
        return url, False
    return best_base + url[len(best_prefix):], True


def rewrite_url_instead_of(
    url: str,
    rules: Sequence[UrlRewriteRule | tuple[str, str]],
) -> str:
    """Applies longest-prefix `insteadOf` URL rewrite (first-wins ties)."""
    rewritten, _ = rewrite_url_instead_of_match(url, rules)
    return rewritten


def scan_git_config_logical_lines(text: str) -> list[str]:
    """Joins Git config line continuations while stripping `#`/`;` comments."""
    lines: list[str] = []
    buf: list[str] = []
    in_quotes = False
    in_comment = False
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == "\r":
            if idx + 1 < length and text[idx + 1] == "\n":
                idx += 1
            ch = "\n"
        if in_comment:
            if ch == "\n":
                in_comment = False
                lines.append("".join(buf))
                buf = []
            idx += 1
            continue
        if ch == "\\":
            if idx + 1 < length:
                nxt = text[idx + 1]
                if nxt == "\n":
                    idx += 2
                    continue
                if nxt == "\r" and idx + 2 < length and text[idx + 2] == "\n":
                    idx += 3
                    continue
                buf.append(ch)
                buf.append(nxt)
                idx += 2
                continue
            buf.append(ch)
            idx += 1
            continue
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            idx += 1
            continue
        if not in_quotes and ch in ("#", ";"):
            in_comment = True
            idx += 1
            continue
        if ch == "\n":
            in_quotes = False
            lines.append("".join(buf))
            buf = []
            idx += 1
            continue
        buf.append(ch)
        idx += 1
    if buf:
        lines.append("".join(buf))
    return lines


def scan_git_config_section_header(line: str,) -> tuple[str, str, str] | None:
    """Parses `[sec]`, `[sec "sub"]`, or `[sec.sub]` plus trailing text."""
    if not line.startswith("["):
        return None
    idx = 1
    n = len(line)
    while idx < n and line[idx] in (" ", "\t"):
        idx += 1
    name_start = idx
    while idx < n and line[idx] not in (" ", "\t", '"', ".", "]"):
        idx += 1
    section = line[name_start:idx]
    if not section or not _SECTION_NAME_RE.match(section):
        return None
    subsection = ""
    if idx < n and line[idx] == ".":
        idx += 1
        sub_start = idx
        while idx < n and line[idx] != "]":
            if line[idx] in (" ", "\t"):
                return None
            idx += 1
        subsection = line[sub_start:idx].lower()
    else:
        while idx < n and line[idx] in (" ", "\t"):
            idx += 1
        if idx < n and line[idx] == '"':
            idx += 1
            parts: list[str] = []
            while idx < n and line[idx] != '"':
                if line[idx] == "\\" and idx + 1 < n:
                    parts.append(line[idx + 1])
                    idx += 2
                else:
                    parts.append(line[idx])
                    idx += 1
            if idx >= n or line[idx] != '"':
                return None
            idx += 1
            subsection = "".join(parts)
            while idx < n and line[idx] in (" ", "\t"):
                idx += 1
    if idx >= n or line[idx] != "]":
        return None
    return section.lower(), subsection, line[idx + 1:].strip()


def unquote_git_config_value(raw: str) -> str:
    """Unquotes/unescapes a Git config value (comments already stripped)."""
    out: list[str] = []
    in_quotes = False
    escaped = False
    trailing_ws = 0
    for ch in raw:
        if escaped:
            out.append(_ESCAPE_MAP.get(ch, ch))
            escaped = False
            trailing_ws = 0
            continue
        if ch == "\\":
            escaped = True
            trailing_ws = 0
            continue
        if ch == '"':
            in_quotes = not in_quotes
            trailing_ws = 0
            continue
        if not in_quotes and not out and ch in (" ", "\t"):
            continue
        out.append(ch)
        if not in_quotes and ch in (" ", "\t"):
            trailing_ws += 1
        else:
            trailing_ws = 0
    if trailing_ws:
        del out[-trailing_ws:]
    return "".join(out)


__all__ = [
    "EMPTY_TREE_SHA1",
    "EMPTY_TREE_SHA256",
    "GitRefSnapshotError",
    "UrlRewriteRule",
    "empty_tree_oid",
    "is_commit_oid",
    "rewrite_url_instead_of",
    "rewrite_url_instead_of_match",
    "scan_git_config_logical_lines",
    "scan_git_config_section_header",
    "strip_refs_heads",
    "unquote_git_config_value",
]
