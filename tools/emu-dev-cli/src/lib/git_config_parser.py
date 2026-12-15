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
"""Layer-2 `.git/config` parser, URL rewrites, and self-remote checks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import posixpath
import re
from types import MappingProxyType
from typing import Final
from urllib.parse import unquote, urlparse

from lib.git_primitives import (
    GitRefSnapshotError,
    UrlRewriteRule,
    rewrite_url_instead_of,
    rewrite_url_instead_of_match,
    scan_git_config_logical_lines,
    scan_git_config_section_header,
    unquote_git_config_value,
)

MAX_CONFIG_INCLUDE_DEPTH: Final[int] = 8
MAX_CONFIG_INCLUDE_FILES: Final[int] = 64
MAX_CONFIG_BYTES: Final[int] = 1 * 1024 * 1024

_URL_SCHEME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_SCP_STYLE_RE: Final[re.Pattern[str]] = re.compile(r"^[^/\\]+@[^:/\\]+:(.+)$")
_WIN_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z]:[/\\]")
_GIT_INT_BOOL_RE: Final[re.Pattern[str]] = re.compile(
    r"^[+-]?(?:0x[0-9a-f]+|0[0-7]*|[1-9][0-9]*)[kmg]?$")
_FALSY_GIT_BOOL_TEXT: Final[frozenset[str]] = frozenset({
    "",
    "0",
    "false",
    "no",
    "off",
})
_TRUTHY_GIT_BOOL_TEXT: Final[frozenset[str]] = frozenset({
    "1",
    "on",
    "true",
    "yes",
})


def _apply_empty_resets(values: Sequence[str]) -> tuple[str, ...]:
    """Applies Git multi-valued empty-string reset semantics (e.g. `url =`)."""
    active: list[str] = []
    for item in values:
        if item == "":
            active.clear()
        else:
            active.append(item)
    return tuple(active)


@dataclass(frozen=True)
class GitRemoteConfig:
    """Normalized `.git/config` remote stanza preserving all active URLs."""

    name: str
    urls: tuple[str, ...] = ()
    push_urls: tuple[str, ...] = ()
    fetch_refspecs: tuple[str, ...] = ()
    push_refspecs: tuple[str, ...] = ()
    review: str | None = None
    projectname: str | None = None

    @property
    def url(self) -> str | None:
        """Returns the last active `remote.<name>.url`, if any."""
        return self.urls[-1] if self.urls else None


@dataclass(frozen=True)
class GitBranchConfig:
    """Normalized `.git/config` branch stanza."""

    name: str
    remote: str | None = None
    push_remote: str | None = None
    merge: str | None = None


@dataclass(frozen=True)
class GitConfigSnapshot:
    """Parsed, immutable representation of a repository's `.git/config`."""

    entries: Mapping[tuple[str, str, str], tuple[str, ...]]
    remotes: Mapping[str, GitRemoteConfig]
    branches: Mapping[str, GitBranchConfig]
    url_instead_of: tuple[UrlRewriteRule, ...] = ()
    url_push_instead_of: tuple[UrlRewriteRule, ...] = ()
    push_default: str | None = None
    push_auto_setup_remote: bool = False
    remote_push_default: str | None = None
    extensions_ref_storage: str | None = None
    extensions_worktree_config: bool = False
    core_bare: bool = False

    def get_all(self,
                section: str,
                key: str,
                subsection: str = "") -> tuple[str, ...]:
        """Returns all values configured for `(section, subsection, key)`."""
        return self.entries.get((section.lower(), subsection, key.lower()), ())

    def get(self,
            section: str,
            key: str,
            subsection: str = "",
            default: str | None = None) -> str | None:
        """Returns the last-wins value for `(section, subsection, key)`."""
        vals = self.get_all(section, key, subsection)
        return vals[-1] if vals else default


def _parse_bool(raw: str | None, *, fail_closed: bool = False) -> bool:
    """Parses `git_config_bool` (`true/yes/on`, signed octal/hex/suffix int).

    When `fail_closed=True`, non-`None` unrecognized tokens return `True` so
    security-sensitive loaders (e.g. `extensions.worktreeConfig`) do not skip
    config files on ambiguous values.
    """
    if raw is None:
        return False
    cleaned = raw.strip().lower()
    if cleaned in _FALSY_GIT_BOOL_TEXT:
        return False
    if cleaned in _TRUTHY_GIT_BOOL_TEXT:
        return True
    if _GIT_INT_BOOL_RE.match(cleaned):
        digits = cleaned.lstrip("+-").rstrip("kmg")
        if digits.startswith("0x"):
            return int(digits, 16) != 0
        if digits.startswith("0") and len(digits) > 1:
            return int(digits, 8) != 0
        return int(digits, 10) != 0
    return fail_closed


def _parse_config_into(
    text: str,
    buckets: dict[tuple[str, str, str], list[str]],
    url_instead: list[UrlRewriteRule],
    url_push_instead: list[UrlRewriteRule],
    on_include: Callable[[str], None] | None = None,
) -> None:
    section = ""
    subsection = ""
    for raw_line in scan_git_config_logical_lines(text):
        rest = raw_line.strip()
        while rest:
            if rest.startswith("["):
                parsed_hdr = scan_git_config_section_header(rest)
                if parsed_hdr is None:
                    break
                section, subsection, rest = parsed_hdr
                continue
            if not section:
                break
            if "=" in rest:
                raw_key, raw_val = rest.split("=", 1)
                key = raw_key.strip().lower()
                val = unquote_git_config_value(raw_val)
            else:
                key = rest.strip().lower()
                val = "true"
            if key:
                buckets.setdefault((section, subsection, key), []).append(val)
                if section == "url" and subsection and val:
                    if key == "insteadof":
                        url_instead.append(UrlRewriteRule(subsection, val))
                    elif key == "pushinsteadof":
                        url_push_instead.append(UrlRewriteRule(subsection, val))
                if (section == "include" and key == "path" and val and
                        on_include is not None):
                    on_include(val)
            break


def _build_config_snapshot(
    buckets: Mapping[tuple[str, str, str], list[str]],
    url_instead: Sequence[UrlRewriteRule],
    url_push_instead: Sequence[UrlRewriteRule],
) -> GitConfigSnapshot:
    entries = {k: tuple(v) for k, v in buckets.items()}
    remotes: dict[str, GitRemoteConfig] = {}
    for name in sorted({s for sec, s, _ in entries if sec == "remote" and s}):
        rev = entries.get(("remote", name, "review"), ())
        proj = entries.get(("remote", name, "projectname"), ())
        remotes[name] = GitRemoteConfig(
            name=name,
            urls=_apply_empty_resets(entries.get(("remote", name, "url"), ())),
            push_urls=_apply_empty_resets(
                entries.get(("remote", name, "pushurl"), ())),
            fetch_refspecs=_apply_empty_resets(
                entries.get(("remote", name, "fetch"), ())),
            push_refspecs=_apply_empty_resets(
                entries.get(("remote", name, "push"), ())),
            review=rev[-1] if rev else None,
            projectname=proj[-1] if proj else None)
    branches: dict[str, GitBranchConfig] = {}
    for name in sorted({s for sec, s, _ in entries if sec == "branch" and s}):
        rv = entries.get(("branch", name, "remote"), ())
        pv = entries.get(("branch", name, "pushremote"), ())
        mv = entries.get(("branch", name, "merge"), ())
        branches[name] = GitBranchConfig(name=name,
                                         remote=rv[-1] if rv else None,
                                         push_remote=pv[-1] if pv else None,
                                         merge=mv[-1] if mv else None)

    def _last(sec: str, key: str) -> str | None:
        vals = entries.get((sec, "", key), ())
        return vals[-1] if vals else None

    ref_storage = _last("extensions", "refstorage")
    push_def = _last("push", "default")
    return GitConfigSnapshot(
        entries=MappingProxyType(entries),
        remotes=MappingProxyType(remotes),
        branches=MappingProxyType(branches),
        url_instead_of=tuple(url_instead),
        url_push_instead_of=tuple(url_push_instead),
        push_default=push_def.strip().lower() if push_def else None,
        push_auto_setup_remote=_parse_bool(_last("push", "autosetupremote")),
        remote_push_default=_last("remote", "pushdefault"),
        extensions_ref_storage=(ref_storage.strip().lower()
                                if ref_storage else None),
        extensions_worktree_config=_parse_bool(_last("extensions",
                                                     "worktreeconfig"),
                                               fail_closed=True),
        core_bare=_parse_bool(_last("core", "bare")))


def parse_git_config_text(text: str) -> GitConfigSnapshot:
    """Parses raw `.git/config` INI text into an immutable snapshot."""
    buckets: dict[tuple[str, str, str], list[str]] = {}
    url_instead: list[UrlRewriteRule] = []
    url_push_instead: list[UrlRewriteRule] = []
    _parse_config_into(text, buckets, url_instead, url_push_instead)
    return _build_config_snapshot(buckets, url_instead, url_push_instead)


def load_git_config(
    config_path: Path | str,
    *,
    worktree_config_path: Path | str | None = None,
    max_include_depth: int = MAX_CONFIG_INCLUDE_DEPTH,
    max_files: int = MAX_CONFIG_INCLUDE_FILES,
    max_bytes: int = MAX_CONFIG_BYTES,
) -> GitConfigSnapshot:
    """Loads `.git/config` with in-order, bounded `[include] path` expansion.

    Matches Git's fail-silent handling for missing/unreadable/cyclic/over-depth
    `[include]` entries, expanding each `[include] path` at its exact encounter
    position to preserve last-wins precedence. Conditional `[includeIf]`
    stanzas are intentionally not evaluated.
    """
    buckets: dict[tuple[str, str, str], list[str]] = {}
    url_instead: list[UrlRewriteRule] = []
    url_push_instead: list[UrlRewriteRule] = []
    active: set[Path] = set()
    expanded_count = 0

    def _load(path: Path, depth: int) -> None:
        nonlocal expanded_count
        if depth > max_include_depth or expanded_count >= max_files:
            return
        try:
            if not path.exists():
                return
            if not path.is_file():
                if depth == 0:
                    raise GitRefSnapshotError(
                        f"Git config path {path} is not a regular file.",
                        error_code="CONFIG_READ_ERROR",
                        remediation="Verify the repository .git/config path is readable.",
                    )
                return
            resolved = path.resolve(strict=False)
            if resolved in active:
                return
            with resolved.open("rb") as handle:
                raw = handle.read(max_bytes + 1)
        except OSError as exc:
            if depth == 0:
                raise GitRefSnapshotError(
                    f"Unable to read Git config {path}: {exc}",
                    error_code="CONFIG_READ_ERROR",
                    remediation="Check filesystem permissions on the Git config file.",
                ) from exc
            return
        if len(raw) > max_bytes:
            raise GitRefSnapshotError(
                f"Git config {path} exceeds the {max_bytes}-byte safety limit.",
                error_code="CONFIG_TOO_LARGE",
                remediation="Inspect the config file for runaway entries or increase max_bytes.",
            )
        text = raw.decode("utf-8", errors="replace")
        expanded_count += 1
        active.add(resolved)
        try:

            def _on_include(inc: str) -> None:
                inc_path = Path(os.path.expanduser(inc))
                if not inc_path.is_absolute():
                    inc_path = resolved.parent / inc_path
                _load(inc_path, depth + 1)

            _parse_config_into(text, buckets, url_instead, url_push_instead,
                               _on_include)
        finally:
            active.discard(resolved)

    _load(Path(os.fspath(config_path)), 0)
    if worktree_config_path is not None:
        wt_enabled = (buckets.get(("extensions", "", "worktreeconfig")) or
                      [None])[-1]
        if _parse_bool(wt_enabled, fail_closed=True):
            _load(Path(os.fspath(worktree_config_path)), 0)
    return _build_config_snapshot(buckets, url_instead, url_push_instead)


def rewrite_url_for_push(
    url: str,
    config: GitConfigSnapshot,
    *,
    extra_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
    extra_push_instead_of: Sequence[UrlRewriteRule | tuple[str, str]] = (),
) -> str:
    """Rewrites a push URL using `pushInsteadOf` first, else `insteadOf`."""
    push_rules = (*config.url_push_instead_of, *extra_push_instead_of)
    rewritten_push, matched = rewrite_url_instead_of_match(url, push_rules)
    if matched:
        return rewritten_push
    return rewrite_url_instead_of(url,
                                  (*config.url_instead_of, *extra_instead_of))


def _collapse_file_url(spec: str) -> str | None:
    """Extracts a local filesystem path from a `file://` URL if local."""
    rest = unquote(spec[len("file://"):])
    if rest.lower().startswith("localhost/"):
        rest = rest[len("localhost"):]
    if len(rest) >= 4 and rest[0] == "/" and _WIN_DRIVE_RE.match(rest[1:]):
        return rest[1:]
    if _WIN_DRIVE_RE.match(rest) or rest.startswith(("/", ".", "~")):
        return rest
    return None


def is_self_remote_spec(
    spec: str,
    *,
    worktree_root: Path | None = None,
    gitdir: Path | None = None,
    commondir: Path | None = None,
) -> bool:
    """Returns True if `spec` targets the local repository itself."""
    cleaned = spec.strip()
    if not cleaned:
        return False
    lower = cleaned.lower()
    local_raw: str | None = None
    if lower.startswith("file://"):
        local_raw = _collapse_file_url(cleaned)
        if local_raw is None:
            return False
    elif not _URL_SCHEME_RE.match(cleaned) and not _SCP_STYLE_RE.match(cleaned):
        local_raw = cleaned
    if local_raw is None:
        return False
    posix_raw = local_raw.replace("\\", "/")
    collapsed = posixpath.normpath(posix_raw)
    if collapsed.lower() in (".", ".git"):
        return True
    base = worktree_root or gitdir or commondir
    local_path = Path(os.path.expanduser(posix_raw))
    if not local_path.is_absolute():
        if base is None:
            return False
        local_path = base / local_path
    resolved = local_path.resolve(strict=False)
    self_targets: list[Path] = []
    for cand in (worktree_root, gitdir, commondir):
        if cand is not None:
            self_targets.append(cand.resolve(strict=False))
    if worktree_root is not None:
        dot_git = worktree_root.resolve(strict=False) / ".git"
        self_targets.append(dot_git)
        self_targets.append(dot_git.resolve(strict=False))
    return resolved in self_targets


def extract_project_name_from_url(url: str) -> str | None:
    """Extracts a Gerrit project name from a remote URL (skips `file://`)."""
    cleaned = url.strip().rstrip("/")
    if not cleaned or cleaned.lower().startswith("file://"):
        return None
    if _URL_SCHEME_RE.match(cleaned):
        path = unquote(urlparse(cleaned).path).strip("/")
    else:
        scp = _SCP_STYLE_RE.match(cleaned)
        if not scp:
            return None
        path = scp.group(1).strip("/")
    if path.startswith("a/"):
        path = path[2:]
    if path.endswith(".git"):
        path = path[:-4]
    return path.strip("/") or None


__all__ = [
    "GitBranchConfig",
    "GitConfigSnapshot",
    "GitRemoteConfig",
    "MAX_CONFIG_BYTES",
    "MAX_CONFIG_INCLUDE_DEPTH",
    "MAX_CONFIG_INCLUDE_FILES",
    "extract_project_name_from_url",
    "is_self_remote_spec",
    "load_git_config",
    "parse_git_config_text",
    "rewrite_url_for_push",
]
