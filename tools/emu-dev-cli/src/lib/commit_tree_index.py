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
"""Pure zero-I/O Git `ls-tree`, `rev-list`, `diff-tree`, and glob parsers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import re
from types import MappingProxyType
from typing import Final

from lib.commit_provider_types import (
    CommitFileProviderError,
    PathContainmentError,
    TreeDiffEntry,
    TreeDiffStatus,
    TreeEntry,
)
from lib.git_primitives import (
    is_commit_oid,
    scan_git_config_logical_lines,
    scan_git_config_section_header,
    unquote_git_config_value,
)

__PURE_ZERO_IO__: Final[bool] = True

_VALID_DIFF_STATUSES: Final[frozenset[str]] = frozenset(
    {"A", "M", "D", "R", "C", "T"})
_DRIVE_LETTER_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")
_NULL_OID_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0{40}|0{64})$")


@dataclass(frozen=True)
class TreeIndex:
    """Immutable indexed snapshot of a single Git tree."""

    tree_ref: str
    entries: Mapping[str, TreeEntry]
    paths: frozenset[str] = field(default_factory=frozenset)
    blob_oids: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        frozen_entries = dict(self.entries)
        object.__setattr__(self, "entries", MappingProxyType(frozen_entries))
        if not self.paths and frozen_entries:
            object.__setattr__(
                self, "paths",
                frozenset(p for p, e in frozen_entries.items()
                          if e.object_type == "blob"))
        else:
            object.__setattr__(self, "paths", frozenset(self.paths))
        if not self.blob_oids and frozen_entries:
            oids = {
                k: e.blob_oid
                for k, e in frozen_entries.items()
                if e.object_type == "blob"
            }
            object.__setattr__(self, "blob_oids", MappingProxyType(oids))
        else:
            object.__setattr__(self, "blob_oids",
                               MappingProxyType(dict(self.blob_oids)))

    def has_path(self, rel_path: str) -> bool:
        """Returns True if normalized `rel_path` is a blob entry in tree."""
        entry = self.entries.get(rel_path)
        return entry is not None and entry.object_type == "blob"

    def get(self, rel_path: str) -> TreeEntry | None:
        """Returns the `TreeEntry` for `rel_path`, or `None` when absent."""
        return self.entries.get(rel_path)

    def size_of(self, rel_path: str) -> int | None:
        """Returns the blob size in bytes when indexed, else `None`."""
        entry = self.entries.get(rel_path)
        return entry.size_bytes if entry is not None else None

    def glob_nonempty_files(self, pattern: str) -> tuple[str, ...]:
        """Returns sorted repo paths matching `pattern` with size > 0."""
        return tuple(
            sorted(
                path for path, entry in self.entries.items()
                if entry.object_type == "blob" and entry.size_bytes is not None
                and entry.size_bytes > 0 and glob_match_posix(path, pattern)))


def git_blob_oid_bytes(raw: bytes, *, object_format: str = "sha1") -> str:
    """Computes Git's framed blob OID (`blob <len>\\0<bytes>`) for `raw`."""
    hasher = hashlib.sha256() if object_format == "sha256" else hashlib.sha1()
    hasher.update(f"blob {len(raw)}\x00".encode("ascii"))
    hasher.update(raw)
    return hasher.hexdigest()


def is_null_oid(oid: str) -> bool:
    """Returns True for all-zero Git null OIDs (SHA-1 or SHA-256)."""
    return bool(_NULL_OID_RE.match(oid.strip()))


def validate_git_ref(ref: str, *, label: str = "git revision") -> str:
    """Validates a single Git ref/OID string against injection and bad bytes."""
    cleaned = ref.strip()
    if not cleaned:
        raise CommitFileProviderError(
            f"Expected a non-empty {label}.",
            error_code="INVALID_GIT_REF",
            remediation="Provide a valid commit SHA, branch, or tag name.")
    if any(ch in cleaned for ch in ("\x00", "\n", "\r")) or any(
            ch.isspace() for ch in cleaned):
        raise CommitFileProviderError(
            f"Invalid whitespace or control byte in {label}: {ref!r}.",
            error_code="INVALID_GIT_REF",
            remediation="Pass a single Git SHA, branch, or tag without "
            "whitespace, newlines, or control bytes.")
    if cleaned.startswith(("-", "^")):
        raise CommitFileProviderError(
            f"Git {label} cannot start with {cleaned[0]!r}: {cleaned!r}.",
            error_code="INVALID_GIT_REF",
            remediation="Pass a concrete commit SHA or ref name not starting "
            "with '-' or '^'.")
    if ".." in cleaned:
        raise CommitFileProviderError(
            f"Revision range syntax ('..') is not allowed in {label}: "
            f"{cleaned!r}.",
            error_code="INVALID_GIT_REF",
            remediation="Pass a single revision instead of a 'base..tip' range.")
    return cleaned


def validate_relative_repo_path(rel_path: str) -> str:
    """Validates and normalizes a strictly relative repository POSIX path."""
    if not rel_path or "\x00" in rel_path:
        raise PathContainmentError(
            f"Repository-relative path cannot be empty or contain null bytes: "
            f"{rel_path!r}.")
    raw = rel_path.replace("\\", "/")
    if raw.startswith("/") or _DRIVE_LETTER_RE.match(raw):
        raise PathContainmentError(
            f"Repository path must be relative, got absolute path {rel_path!r}."
        )
    parts: list[str] = []
    for seg in raw.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise PathContainmentError(
                f"Parent traversal ('..') is not allowed in path {rel_path!r}.")
        parts.append(seg)
    if not parts:
        raise PathContainmentError(
            f"Repository path resolves to empty path: {rel_path!r}.")
    return "/".join(parts)


def parse_ls_tree_z(stdout: str, tree_ref: str) -> TreeIndex:
    """Parses NUL-delimited `git ls-tree -r -l -z <tree>` output."""
    entries: dict[str, TreeEntry] = {}
    for record in stdout.split("\x00"):
        if not record:
            continue
        if "\t" not in record:
            raise CommitFileProviderError(
                f"Malformed ls-tree record for {tree_ref}: missing path tab.",
                error_code="MALFORMED_TREE_ENTRY")
        meta, path = record.split("\t", 1)
        fields = meta.split()
        if len(fields) != 4:
            raise CommitFileProviderError(
                f"Malformed ls-tree header for {tree_ref}: {meta!r}.",
                error_code="MALFORMED_TREE_ENTRY")
        mode, obj_type, oid, size_tok = fields
        if not is_commit_oid(oid):
            raise CommitFileProviderError(
                f"Invalid object ID in ls-tree for {tree_ref}: {oid!r}.",
                error_code="MALFORMED_TREE_ENTRY")
        if size_tok == "-":
            size_bytes = None
        elif size_tok.isdigit():
            size_bytes = int(size_tok)
        else:
            raise CommitFileProviderError(
                f"Invalid blob size in ls-tree for {tree_ref}: {size_tok!r}.",
                error_code="MALFORMED_TREE_ENTRY")
        clean_path = validate_relative_repo_path(path)
        entries[clean_path] = TreeEntry(
            path=clean_path,
            mode=mode,
            object_type=obj_type,
            blob_oid=oid.lower(),
            size_bytes=size_bytes,
        )
    blob_paths = frozenset(
        p for p, e in entries.items() if e.object_type == "blob")
    blob_oids = {
        p: e.blob_oid for p, e in entries.items() if e.object_type == "blob"
    }
    return TreeIndex(tree_ref=tree_ref,
                     entries=entries,
                     paths=blob_paths,
                     blob_oids=blob_oids)


def parse_rev_list_parents(
        stdout: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Parses `git rev-list --parents` output lines into `(oid, parents)`."""
    rows: list[tuple[str, tuple[str, ...]]] = []
    for raw_line in stdout.splitlines():
        tokens = raw_line.strip().split()
        if not tokens:
            continue
        if not all(is_commit_oid(tok) for tok in tokens):
            raise CommitFileProviderError(
                f"Unexpected rev-list output line: {raw_line.strip()!r}.",
                error_code="MALFORMED_REV_LIST")
        rows.append((tokens[0].lower(), tuple(t.lower() for t in tokens[1:])))
    return tuple(rows)


def parse_commit_parent_headers(raw_commit: str) -> tuple[str, ...]:
    """Extracts `parent <oid>` lines from raw `git cat-file commit` headers."""
    parents: list[str] = []
    for line in raw_commit.splitlines():
        if not line:
            break
        if line.startswith("parent "):
            candidate = line[len("parent "):].strip()
            if is_commit_oid(candidate):
                parents.append(candidate.lower())
    return tuple(parents)


def parse_shallow_file_text(text: str) -> frozenset[str]:
    """Parses a Git `shallow` file listing one grafted commit OID per line."""
    oids: set[str] = set()
    for raw_line in text.splitlines():
        tok = raw_line.strip()
        if tok and is_commit_oid(tok):
            oids.add(tok.lower())
    return frozenset(oids)


def parse_diff_tree_z(stdout: str) -> tuple[TreeDiffEntry, ...]:
    """Parses `git diff-tree --no-commit-id -r --raw -z` output."""
    if not stdout:
        return ()
    tokens = stdout.split("\x00")
    entries: list[TreeDiffEntry] = []
    idx, total = 0, len(tokens)
    while idx < total:
        raw_meta = tokens[idx].lstrip("\r\n")
        if not raw_meta:
            idx += 1
            continue
        if not raw_meta.startswith(":"):
            raise CommitFileProviderError(
                f"Malformed diff-tree record header: {raw_meta!r}.",
                error_code="MALFORMED_DIFF_TREE")
        fields = raw_meta[1:].split()
        if len(fields) != 5:
            raise CommitFileProviderError(
                f"Malformed diff-tree metadata fields: {raw_meta!r}.",
                error_code="MALFORMED_DIFF_TREE")
        old_mode, new_mode, old_raw, new_raw, raw_status = fields
        st_char = raw_status[0].upper()
        if st_char not in _VALID_DIFF_STATUSES:
            raise CommitFileProviderError(
                f"Unsupported diff-tree status {raw_status!r}.",
                error_code="MALFORMED_DIFF_TREE")
        status: TreeDiffStatus = st_char  # type: ignore[assignment]
        sim = (int(raw_status[1:])
               if len(raw_status) > 1 and raw_status[1:].isdigit() else None)
        for label_oid in (old_raw, new_raw):
            if not is_null_oid(label_oid) and not is_commit_oid(label_oid):
                raise CommitFileProviderError(
                    f"Invalid object ID in diff-tree: {label_oid!r}.",
                    error_code="MALFORMED_DIFF_TREE")
        old_oid = None if is_null_oid(old_raw) else old_raw.lower()
        new_oid = None if is_null_oid(new_raw) else new_raw.lower()
        if status in ("R", "C"):
            if idx + 2 >= total:
                raise CommitFileProviderError(
                    f"Truncated diff-tree rename/copy record: {raw_meta!r}.",
                    error_code="MALFORMED_DIFF_TREE")
            old_p = validate_relative_repo_path(tokens[idx + 1])
            new_p = validate_relative_repo_path(tokens[idx + 2])
            idx += 3
        else:
            if idx + 1 >= total:
                raise CommitFileProviderError(
                    f"Truncated diff-tree path record: {raw_meta!r}.",
                    error_code="MALFORMED_DIFF_TREE")
            path = validate_relative_repo_path(tokens[idx + 1])
            idx += 2
            old_p = None if status == "A" else path
            new_p = None if status == "D" else path
        entries.append(
            TreeDiffEntry(status=status,
                          old_path=old_p,
                          new_path=new_p,
                          old_blob_oid=old_oid,
                          new_blob_oid=new_oid,
                          old_mode=old_mode,
                          new_mode=new_mode,
                          similarity=sim))
    return tuple(entries)


@lru_cache(maxsize=256)
def _compile_segment_re(segment: str) -> re.Pattern[str]:
    out: list[str] = ["^"]
    idx, n = 0, len(segment)
    while idx < n:
        ch = segment[idx]
        if ch == "*":
            out.append("[^/]*")
            idx += 1
        elif ch == "?":
            out.append("[^/]")
            idx += 1
        elif ch == "[":
            scan = idx + 1
            if scan < n and segment[scan] == "!":
                scan += 1
            if scan < n and segment[scan] == "]":
                scan += 1
            end = segment.find("]", scan)
            if end == -1:
                out.append(re.escape(ch))
                idx += 1
            else:
                body = segment[idx + 1:end]
                neg = body.startswith("!")
                if neg:
                    body = body[1:]
                safe = body.replace("\\", "\\\\")
                if safe.startswith("]"):
                    safe = "\\]" + safe[1:]
                cls_expr = f"[^{safe}]" if neg else f"[{safe}]"
                try:
                    re.compile(cls_expr)
                    out.append(cls_expr)
                except re.error:
                    out.append(re.escape(segment[idx:end + 1]))
                idx = end + 1
        else:
            out.append(re.escape(ch))
            idx += 1
    out.append("$")
    return re.compile("".join(out))


def glob_match_posix(path: str, pattern: str) -> bool:
    """Matches a repo-relative POSIX path against a `**`-aware glob pattern."""
    if not path or not pattern or pattern.endswith("/"):
        return False
    p_segs = [s for s in path.replace("\\", "/").split("/") if s]
    pat_raw = [
        s for s in pattern.replace("\\", "/").split("/") if s and s != "."
    ]
    if not pat_raw:
        return False
    pat_regex = [None if s == "**" else _compile_segment_re(s) for s in pat_raw]
    memo: dict[tuple[int, int], bool] = {}

    def _match(pi: int, gi: int) -> bool:
        key = (pi, gi)
        if key in memo:
            return memo[key]
        if gi == len(pat_raw):
            res = pi == len(p_segs)
        elif pat_raw[gi] == "**":
            if gi == len(pat_raw) - 1:
                res = pi < len(p_segs)
            else:
                res = _match(pi, gi + 1) or (pi < len(p_segs) and
                                             _match(pi + 1, gi))
        elif pi == len(p_segs):
            res = False
        else:
            seg_re = pat_regex[gi]
            assert seg_re is not None
            res = bool(seg_re.match(p_segs[pi])) and _match(pi + 1, gi + 1)
        memo[key] = res
        return res

    return _match(0, 0)


def parse_object_format_from_config(config_text: str) -> str:
    """Returns `'sha256'` if `[extensions] objectFormat = sha256`, else `'sha1'`."""
    section = ""
    fmt = "sha1"
    for raw_line in scan_git_config_logical_lines(config_text):
        rest = raw_line.strip()
        while rest.startswith("["):
            hdr = scan_git_config_section_header(rest)
            if hdr is None:
                break
            sec, sub, rest = hdr[0], hdr[1], hdr[2].strip()
            section = f"{sec}.{sub}" if sub else sec
        if section == "extensions" and "=" in rest:
            key, val = rest.split("=", 1)
            if key.strip().lower() == "objectformat":
                cleaned = unquote_git_config_value(val).strip().lower()
                if cleaned in ("sha1", "sha256"):
                    fmt = cleaned
    return fmt


def parse_ls_tree_single_entry(stdout: str) -> tuple[str, str, str] | None:
    """Parses `(object_type, oid, path)` from single-path `ls-tree -z`."""
    rec = stdout.split("\x00", 1)[0]
    if not rec:
        return None
    meta, sep, path = rec.partition("\t")
    if not sep:
        return ("", "", "")
    parts = meta.split(" ")
    if len(parts) < 3:
        return ("", "", "")
    return (parts[1], parts[2].lower(), path)


__all__ = [
    "TreeIndex",
    "git_blob_oid_bytes",
    "glob_match_posix",
    "is_null_oid",
    "parse_commit_parent_headers",
    "parse_diff_tree_z",
    "parse_ls_tree_single_entry",
    "parse_ls_tree_z",
    "parse_object_format_from_config",
    "parse_rev_list_parents",
    "parse_shallow_file_text",
    "validate_git_ref",
    "validate_relative_repo_path",
]
