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
"""Layer-2 project/path-keyed commit-message dialect resolver and facade.

Dialects are classified strictly from Gerrit project identity (`git remote` URL
or `.repo` manifest project via `lib.git_ref_snapshot`) and superproject-
relative repository path — NEVER from Git branch names (e.g.,
`platform/hardware/google/aemu` tracks Gerrit branch `studio-main` while using
`AEMU_SEMANTIC`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal
from urllib.parse import unquote

from lib.commit_dialect_rules import audit_commit_message, parse_commit_message
from lib.commit_dialect_specs import (
    ALLOWED_SEMANTIC_TYPES, BRACKET_SUBJECT_PATTERN, BUG_LINE_PATTERN,
    CHANGE_ID_LINE_PATTERN, CHANGE_ID_PATTERN, CommitDialect, CommitIssue,
    CommitMessageParts, CommitValidationResult, DEFAULT_COMMIT_DIALECT,
    DIALECT_SPECS, DialectSpec, IMPERATIVE_EXCEPTIONS, IssueSeverity,
    ORIGINAL_AUTHOR_LINE_PATTERN, SEMANTIC_SUBJECT_PATTERN, SubjectFormat,
    TEST_LINE_PATTERN, UNIVERSAL_FORBIDDEN_EQ_TRAILERS, build_semantic_subject_pattern,
    coerce_commit_dialect, contains_banned_codename, extract_all_change_ids,
    extract_change_id, find_banned_codename_lines, get_dialect_spec,
    non_imperative_lead_word, strip_subject_prefix)
from lib.git_ref_snapshot import (
    GitRefSnapshotError, GitWorktreeLayout, RepoDefault, RepoManifestError,
    RepoManifestSnapshot, discover_repo_project_from_commondir,
    discover_worktree_layout, extract_project_name_from_url,
    find_repo_workspace_root, load_repo_manifest_snapshot,
    lookup_gerrit_project_name, resolve_manifest_project_for_path)

ResolutionSource = Literal["explicit_project", "manifest_project",
                           "remote_config", "explicit_rel_path",
                           "repo_rel_path", "path_suffix", "default"]

_HOST_NAMESPACE_PREFIXES: Final[tuple[str, ...]] = ("googleplex-android/",
                                                    "android/", "aosp/")
_GENERIC_SINGLE_SEG_DIRS: Final[frozenset[str]] = frozenset(
    {"system", "packages", "frameworks"})
_HOST_NON_ANDROID_PREFIXES: Final[tuple[str, ...]] = ("system/volumes/",
                                                      "system/library/")


@dataclass(frozen=True)
class DialectRule:
    """Immutable rule mapping a normalized pattern to a `CommitDialect`."""

    pattern: str
    dialect: CommitDialect
    is_wildcard: bool = False


def _build_rules(attr: str) -> tuple[DialectRule, ...]:
    items: list[DialectRule] = []
    for dialect in CommitDialect:
        for raw in getattr(DIALECT_SPECS[dialect], attr):
            norm = raw.strip().strip("/").lower()
            if norm:
                items.append(
                    DialectRule(norm, dialect, "*" in norm or "?" in norm))
    return tuple(items)


PROJECT_DIALECT_RULES: Final[tuple[DialectRule,
                                   ...]] = _build_rules("project_patterns")
REL_PATH_DIALECT_RULES: Final[tuple[DialectRule,
                                    ...]] = _build_rules("rel_path_prefixes")


@dataclass(frozen=True)
class DialectResolution:
    """Deep-frozen outcome of classifying a repository's commit dialect."""

    dialect: CommitDialect
    spec: DialectSpec
    source: ResolutionSource
    project_name: str | None = None
    rel_path: str | None = None
    matched_rule: str | None = None

    @property
    def is_fallback(self) -> bool:
        return self.source == "default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "dialect": self.dialect.value,
            "display_name": self.spec.display_name,
            "source": self.source,
            "project_name": self.project_name,
            "rel_path": self.rel_path,
            "matched_rule": self.matched_rule,
            "is_fallback": self.is_fallback
        }


@dataclass(frozen=True)
class _RepoIdentity:
    """Internal record returned by `_discover_repo_identities`."""

    manifest_project: str | None = None
    remote_project: str | None = None
    rel_path: str | None = None
    anchor_root: Path | None = None


def _collapse_posix_segments(raw: str, *, clamp_at_root: bool = False) -> str:
    """Collapses `.`, `//`, and `..`; returns `''` on relative underflow."""
    stack: list[str] = []
    for seg in raw.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if stack:
                stack.pop()
            elif not clamp_at_root:
                return ""
            continue
        stack.append(seg)
    return "/".join(stack)


def normalize_project_name(raw: str | None) -> str:
    """Normalizes a Gerrit project name or remote URL to lowercase POSIX."""
    cleaned = (raw or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    if "://" in cleaned or (":" in cleaned and "@" in cleaned.split(":", 1)[0]):
        cleaned = extract_project_name_from_url(cleaned) or ""
        if not cleaned:
            return ""
    norm = _collapse_posix_segments(unquote(cleaned).lower())
    if not norm:
        return ""
    norm = norm[2:] if norm.startswith("a/") else norm
    norm = norm[:-4] if norm.endswith(".git") else norm
    while True:
        for ns in _HOST_NAMESPACE_PREFIXES:
            if (ns != "android/" or norm.startswith("android/platform/")
               ) and norm.startswith(ns):
                norm = norm[len(ns):]
                break
        else:
            break
    if norm.startswith("platform/"):
        norm = norm[len("platform/"):]
    return norm.strip("/")


def normalize_rel_path(raw: Path | str | None) -> str:
    """Normalizes a filesystem or relative path to lowercase POSIX segments."""
    if raw is None:
        return ""
    text = os.fspath(raw).strip().replace("\\", "/").lower()
    return _collapse_posix_segments(text, clamp_at_root=text.startswith("/"))


def _match_score(cand: str, rule: DialectRule) -> tuple[int, int, int] | None:
    """Returns `(segments, literal_len, kind_rank)` (`3`=exact, `2`=leaf glob, `1`=prefix)."""
    pat = rule.pattern
    if rule.is_wildcard:
        lit = pat.split("*", 1)[0].split("?", 1)[0]
        segs = pat.count("/") + 1
        head = cand.split("/")
        if len(head) >= segs and fnmatch.fnmatchcase("/".join(head[:segs]),
                                                     pat):
            return (segs, len(lit), 2 if len(head) == segs else 1)
        return None
    if cand == pat:
        return (pat.count("/") + 1, len(pat), 3)
    if cand.startswith(pat + "/"):
        return (pat.count("/") + 1, len(pat), 1)
    return None


def _best_rule_match(
        cand: str,
        rules: Sequence[DialectRule]) -> tuple[CommitDialect, str] | None:
    best_score: tuple[int, int, int] | None = None
    best_hit: tuple[CommitDialect, str] | None = None
    for rule in rules:
        score = _match_score(cand, rule)
        if score is not None and (best_score is None or score > best_score):
            best_score, best_hit = score, (rule.dialect, rule.pattern)
    return best_hit


def classify_project_name(
        project_name: str | None) -> tuple[CommitDialect, str] | None:
    """Maps a Gerrit project name/URL to `(CommitDialect, matched_rule)`."""
    norm = normalize_project_name(project_name)
    return _best_rule_match(norm, PROJECT_DIALECT_RULES) if norm else None


def classify_repo_path(
        rel_path: Path | str | None,
        *,
        allow_suffix: bool = False) -> tuple[CommitDialect, str] | None:
    """Maps a superproject-relative path (or trailing suffix) to a dialect."""
    norm = normalize_rel_path(rel_path)
    if not norm:
        return None
    if not allow_suffix:
        return _best_rule_match(norm, REL_PATH_DIALECT_RULES)
    parts = norm.split("/")
    best_score: tuple[int, int, int, int, int] | None = None
    best_hit: tuple[CommitDialect, str] | None = None
    for idx in range(len(parts)):
        suffix = "/".join(parts[idx:])
        trailing = len(parts) - idx
        prev = parts[idx - 1] if idx > 0 else ""
        for rule in REL_PATH_DIALECT_RULES:
            if rule.pattern in _GENERIC_SINGLE_SEG_DIRS and (
                    trailing > 3 or
                    suffix.startswith(_HOST_NON_ANDROID_PREFIXES) or
                (rule.pattern == "frameworks" and prev == "library")):
                continue
            score = _match_score(suffix, rule)
            if score is None:
                continue
            is_leaf = 1 if score[2] >= 2 else 0
            ranked = (is_leaf, score[0], score[1], score[2], idx)
            if best_score is None or ranked > best_score:
                best_score, best_hit = ranked, (rule.dialect, rule.pattern)
    return best_hit


def _empty_manifest(ws_root: Path) -> RepoManifestSnapshot:
    return RepoManifestSnapshot(workspace_root=ws_root,
                                manifest_files=(),
                                remotes=MappingProxyType({}),
                                default=RepoDefault(),
                                projects=MappingProxyType({}))


def _lookup_remote_project(root: Path, remote_name: str | None) -> str | None:
    """Reads Gerrit project name from `.git/config` bypassing XML loading."""
    try:
        return lookup_gerrit_project_name(
            root,
            manifest_snapshot=_empty_manifest(root),
            remote_name=remote_name)
    except (GitRefSnapshotError, RepoManifestError, OSError):
        return None


def _resolve_workspace_identity(
    candidates: Sequence[Path],
    layout: GitWorktreeLayout,
    manifest_snapshot: RepoManifestSnapshot | None,
) -> tuple[str | None, str | None]:
    """Resolves `(manifest_project, rel_path)` within a `.repo` workspace."""
    info = discover_repo_project_from_commondir(layout.commondir)
    rel_path = info[1] if info is not None else None
    ws_root: Path | None = (
        info[0] if info is not None else manifest_snapshot.workspace_root
        if manifest_snapshot is not None else next(
            (ws for c in candidates
             if (ws := find_repo_workspace_root(c)) is not None), None))
    if ws_root is None:
        return None, None
    res_ws = ws_root.resolve(strict=False)
    if rel_path is None:
        for cand in candidates:
            res_c = cand.resolve(strict=False)
            if res_c.is_relative_to(res_ws):
                rel_posix = res_c.relative_to(res_ws).as_posix().strip("/")
                if rel_posix and rel_posix != ".":
                    rel_path = rel_posix
                    break
    snap = manifest_snapshot
    if snap is None:
        try:
            snap = load_repo_manifest_snapshot(ws_root)
        except (RepoManifestError, GitRefSnapshotError, OSError):
            snap = None
    if snap is None:
        return None, rel_path
    proj = next(
        (p for c in candidates
         if (p := resolve_manifest_project_for_path(snap, c)) is not None),
        None)
    if proj is None and rel_path:
        proj = snap.project_by_path(rel_path)
    if proj is None:
        return None, rel_path
    return proj.name or None, proj.path or rel_path


def _discover_repo_identities(
    root: Path,
    manifest_snapshot: RepoManifestSnapshot | None,
    remote_name: str | None,
) -> _RepoIdentity:
    """Extracts manifest, remote, relative-path, and anchor-root metadata."""
    try:
        layout = discover_worktree_layout(root)
    except (GitRefSnapshotError, OSError, ValueError):
        return _RepoIdentity()
    cands = [p for p in (layout.worktree_root, layout.commondir.parent) if p]
    anchor = cands[0] if cands else layout.commondir
    m_proj, rel_path = _resolve_workspace_identity(cands, layout,
                                                   manifest_snapshot)
    r_proj = _lookup_remote_project(root, remote_name)
    return _RepoIdentity(manifest_project=m_proj,
                         remote_project=r_proj,
                         rel_path=rel_path,
                         anchor_root=anchor)


def _res(dialect: CommitDialect,
         source: ResolutionSource,
         proj: str | None = None,
         rel: str | None = None,
         rule: str | None = None) -> DialectResolution:
    return DialectResolution(dialect, DIALECT_SPECS[dialect], source, proj, rel,
                             rule)


def resolve_commit_dialect(
    repo_root: Path | str | None = None,
    *,
    project_name: str | None = None,
    rel_path: str | None = None,
    remote_name: str | None = None,
    manifest_snapshot: RepoManifestSnapshot | None = None,
    default: CommitDialect = DEFAULT_COMMIT_DIALECT,
) -> DialectResolution:
    """Resolves commit dialect strictly from Gerrit project or repo path.

    Precedence (Git branch names and revisions are never consulted):
    1. explicit `project_name`  2. explicit `rel_path`
    3. `.repo` manifest `<project>` (skipped if `remote_name` is set)
    4. `.git/config` remote `projectname`/URL (`remote_config`)
    5. `.repo`-relative project path (skipped if `remote_name` is set)
    6. trailing path-suffix heuristic (skipped if `remote_name` is set)
    7. caller `default` dialect.
    """
    if project_name is not None and (hit :=
                                     classify_project_name(project_name)):
        return _res(hit[0], "explicit_project", project_name.strip(), rel_path,
                    hit[1])
    if rel_path is not None and (hit := classify_repo_path(rel_path)):
        return _res(hit[0], "explicit_rel_path", project_name,
                    normalize_rel_path(rel_path), hit[1])
    if repo_root is None:
        return _res(default, "default", project_name, rel_path)
    raw = os.fspath(repo_root)
    if "\x00" in raw:
        raise ValueError(f"Invalid NUL byte in repo_root: {raw!r}.")
    if not raw.strip():
        return _res(default, "default", project_name, rel_path)
    root_path = Path(raw)
    ident = _discover_repo_identities(root_path, manifest_snapshot, remote_name)
    m_proj, r_proj, disc_rel = (ident.manifest_project, ident.remote_project,
                                ident.rel_path)
    allow_ambient = remote_name is None
    if allow_ambient and m_proj and (hit := classify_project_name(m_proj)):
        return _res(hit[0], "manifest_project", m_proj, disc_rel, hit[1])
    if r_proj and (hit := classify_project_name(r_proj)):
        return _res(hit[0], "remote_config", r_proj, disc_rel, hit[1])
    if allow_ambient and disc_rel and (hit := classify_repo_path(disc_rel)):
        return _res(hit[0], "repo_rel_path", m_proj or r_proj, disc_rel, hit[1])
    if allow_ambient:
        target = ident.anchor_root or root_path
        if (hit := classify_repo_path(target, allow_suffix=True)):
            return _res(hit[0], "path_suffix", m_proj or r_proj, disc_rel,
                        hit[1])
    best_proj = m_proj or r_proj if allow_ambient else r_proj
    return _res(default, "default", best_proj or project_name, disc_rel or
                rel_path)


def validate_commit_message(
        message: str,
        dialect: CommitDialect | DialectSpec | str | None = None,
        *,
        repo_root: Path | str | None = None,
        project_name: str | None = None,
        rel_path: str | None = None,
        manifest_snapshot: RepoManifestSnapshot | None = None,
        expected_change_id: str | None = None,
        require_change_id: bool = False,
        extra_banned_terms: Sequence[str] = (),
) -> list[str]:
    """Returns blocking validation error strings for `message`."""
    if dialect is not None:
        spec = coerce_commit_dialect(dialect)
    elif repo_root is not None or project_name is not None or rel_path is not None:
        spec = resolve_commit_dialect(repo_root,
                                      project_name=project_name,
                                      rel_path=rel_path,
                                      manifest_snapshot=manifest_snapshot).spec
    else:
        spec = DIALECT_SPECS[DEFAULT_COMMIT_DIALECT]
    res = audit_commit_message(message,
                               dialect=spec,
                               expected_change_id=expected_change_id,
                               require_change_id=require_change_id,
                               check_imperative=False,
                               extra_banned_terms=extra_banned_terms)
    return list(res.error_messages)


def validate_commit_message_file(
    filepath: os.PathLike[str] | str,
    dialect: CommitDialect | DialectSpec | str | None = None,
    *,
    repo_root: Path | str | None = None,
    expected_change_id: str | None = None,
    require_change_id: bool = False,
) -> list[str]:
    """Reads a UTF-8 commit message file and validates it against a dialect."""
    path = Path(filepath)
    if not path.is_file():
        return [f"Commit message file '{filepath}' does not exist."]
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"Error reading commit message file '{filepath}': {exc}"]
    if not content.strip():
        return [f"Commit message file '{filepath}' is empty."]
    return validate_commit_message(content,
                                   dialect=dialect,
                                   repo_root=repo_root,
                                   expected_change_id=expected_change_id,
                                   require_change_id=require_change_id)


__all__ = [
    "ALLOWED_SEMANTIC_TYPES", "BRACKET_SUBJECT_PATTERN", "BUG_LINE_PATTERN",
    "CHANGE_ID_LINE_PATTERN", "CHANGE_ID_PATTERN", "CommitDialect",
    "CommitIssue", "CommitMessageParts", "CommitValidationResult",
    "DEFAULT_COMMIT_DIALECT", "DIALECT_SPECS", "DialectResolution",
    "DialectRule", "DialectSpec", "IMPERATIVE_EXCEPTIONS", "IssueSeverity",
    "ORIGINAL_AUTHOR_LINE_PATTERN", "PROJECT_DIALECT_RULES",
    "REL_PATH_DIALECT_RULES", "ResolutionSource",
    "SEMANTIC_SUBJECT_PATTERN", "SubjectFormat", "TEST_LINE_PATTERN",
    "UNIVERSAL_FORBIDDEN_EQ_TRAILERS", "audit_commit_message",
    "build_semantic_subject_pattern", "classify_project_name",
    "classify_repo_path", "coerce_commit_dialect", "contains_banned_codename",
    "extract_all_change_ids", "extract_change_id", "find_banned_codename_lines",
    "get_dialect_spec", "non_imperative_lead_word", "normalize_project_name",
    "normalize_rel_path", "parse_commit_message", "resolve_commit_dialect",
    "strip_subject_prefix", "validate_commit_message",
    "validate_commit_message_file"
]
