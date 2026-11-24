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
"""Wiki document discovery, metadata extraction, and Bazel label resolution.

Provides Layer-2 filesystem discovery for `ARCHITECTURE.md`, `DESIGN.md`,
`AGENTS.md`, and `docs/playbooks/*.md` along with shared regex constants,
Markdown link extraction, and Bazel label/package lookup helpers re-exported
through the `lib.wiki_doc_lint` facade (for `commands.docs`,
`commands.harness.guardrails`, and `commands.harness.code_guardrails`).
"""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
from typing import Final

from lib.source_config import BAZEL_REPO_DIRS, get_all_source_directories

SKIP_DIRS: Final[frozenset[str]] = frozenset({
    ".agents",
    ".gemini",
    ".git",
    ".repo",
    "__pycache__",
    "node_modules",
    "objs",
    "target",
})

REPO_SUBPATHS: Final[tuple[str, ...]] = (
    "hardware/generic/goldfish",
    "hardware/google/aemu",
    "external/qemu",
)

# Bazel repository aliases checked during lint via `BAZEL_REPO_DIRS`.
LINTED_REPO_ALIASES: Final[tuple[str, ...]] = (
    "@goldfish//",
    "@aemu//",
    "@qemu//",
)

MACRO_TARGET_SUFFIXES: Final[tuple[str, ...]] = (
    "_cc_grpc",
    "_cc_proto",
    "_py_pb2_grpc",
    "_py_pb2",
    "_java_grpc",
    "_java_proto",
    "_ts_proto",
    "_proto",
    "_x86_64",
    "_aarch64",
)

IGNORED_LINK_PREFIXES: Final[tuple[str, ...]] = (
    "http://",
    "https://",
    "mailto:",
    "file://",
    "conversation://",
    "#",
    "b/",
    "go/",
    "g3doc/",
    "crbug/",
    "cs/",
    "//cs/",
)

_WIKI_DOC_FILENAMES: Final[frozenset[str]] = frozenset({
    "AGENTS.md",
    "ARCHITECTURE.md",
    "DESIGN.md",
})

TITLE_RE: Final[re.Pattern[str]] = re.compile(r"^#\s+(.+)$", re.MULTILINE)
ROLE_RE: Final[re.Pattern[str]] = re.compile(r"\*\*Role:\*\*\s*(.+)$",
                                             re.MULTILINE)
LOCATION_RE: Final[re.Pattern[str]] = re.compile(
    r"\*\*Location:\*\*\s*`([^`]+)`")
SCOPE_RE: Final[re.Pattern[str]] = re.compile(r"\*\*Scope:\*\*\s*`([^`]+)`")
BAZEL_LABEL_RE: Final[re.Pattern[str]] = re.compile(
    r"`((?:@(?:goldfish|aemu|qemu))?//"
    r"(?:[A-Za-z0-9_./+-]+(?::[A-Za-z0-9_./+-]+)?|:[A-Za-z0-9_./+-]+))`")
MARKDOWN_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_FENCED_CODE_RE: Final[re.Pattern[str]] = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_LINK_RE: Final[re.Pattern[str]] = re.compile(
    r"`[^`\n]*\[[^\]]*\]\([^)]*\)[^`\n]*`")
_TRAILING_SCOPE_GLOB_RE: Final[re.Pattern[str]] = re.compile(r"(?:^|/)\*+$")


def read_text_or_empty(file_path: Path) -> str:
    """Reads UTF-8 text from `file_path`, returning `''` on read/decode errors."""
    try:
        return file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def normalize_source_dirs(
    source_dirs: Sequence[str | os.PathLike[str]] | None,) -> list[str]:
    """Validates and converts `source_dirs` to concrete path strings."""
    if source_dirs is None:
        return get_all_source_directories()
    if isinstance(source_dirs, (str, bytes, os.PathLike)):
        raise TypeError(
            "Expected a sequence of directory paths for 'source_dirs', "
            f"got {type(source_dirs).__name__} ({source_dirs!r}). "
            f"Wrap a single path in a list, e.g. [{source_dirs!r}].")
    roots: list[str] = []
    for index, entry in enumerate(source_dirs):
        if isinstance(entry, bytes) or not isinstance(entry,
                                                      (str, os.PathLike)):
            raise TypeError(
                f"Expected str or PathLike at source_dirs[{index}], "
                f"got {type(entry).__name__} ({entry!r}). "
                "Pass filesystem path strings or pathlib.Path objects.")
        roots.append(os.fspath(entry))
    return roots


def normalize_scope_header(declared_scope: str) -> str:
    """Normalizes a `**Scope:**` header by stripping trailing wildcard globs."""
    return _TRAILING_SCOPE_GLOB_RE.sub("", declared_scope.strip()).strip("/")


def _is_playbooks_dir(rel_dir: str) -> bool:
    """Returns True when `rel_dir` is `docs/playbooks` or a descendant dir."""
    return (rel_dir == "docs/playbooks" or
            rel_dir.endswith("/docs/playbooks") or
            rel_dir.startswith("docs/playbooks/") or
            "/docs/playbooks/" in rel_dir)


def _is_excluded_doc_dir(rel_dir: str) -> bool:
    """Returns True for template, plugin scaffold, and agent-asset folders."""
    return ("tools/emu-dev-cli/src/templates" in rel_dir or
            "tools/emu-dev-cli/harness/plugin" in rel_dir or
            rel_dir.endswith("hardware/google/aemu/agents") or
            rel_dir == "agents")


def _path_matches_repo_subpath(repo_root: Path, subpath: str) -> bool:
    """Returns True when `repo_root` corresponds to `subpath`."""
    norm = repo_root.as_posix().rstrip("/")
    return (norm == subpath or norm.endswith("/" + subpath) or
            repo_root.name == Path(subpath).name)


def label_has_parent_traversal(label: str) -> bool:
    """Returns True if `label`'s package part contains a `..` path segment."""
    if "//" not in label:
        return False
    pkg_part = label.split("//", 1)[1].split(":", 1)[0]
    return ".." in pkg_part.replace("\\", "/").split("/")


def get_repo_root_for_file(file_path: Path, workspace_root: Path) -> Path:
    """Returns the enclosing repo subpath under `workspace_root`, if any."""
    rel = file_path.relative_to(workspace_root).as_posix()
    for sub in REPO_SUBPATHS:
        if rel == sub or rel.startswith(sub + "/"):
            return workspace_root / sub
    return workspace_root


def is_goldfish_repo(repo_root: Path, file_path: Path) -> bool:
    """Returns True when `repo_root` or `file_path` belongs to `goldfish`."""
    norm_repo = repo_root.as_posix()
    norm_file = file_path.as_posix()
    return (norm_repo.endswith("hardware/generic/goldfish") or
            repo_root.name == "goldfish" or "/goldfish/" in norm_file)


def find_build_file(pkg_dir: Path) -> Path | None:
    """Returns `BUILD.bazel` or `BUILD` inside `pkg_dir`, or None."""
    for name in ("BUILD.bazel", "BUILD"):
        candidate = pkg_dir / name
        if candidate.is_file():
            return candidate
    return None


def strip_markdown_code_spans(text: str) -> str:
    """Removes fenced code blocks and inline code spans with `[...](...)`."""
    stripped = _FENCED_CODE_RE.sub("", text)
    return _INLINE_CODE_LINK_RE.sub("", stripped)


def iter_relative_markdown_links(text: str) -> list[tuple[str, str]]:
    """Extracts `(raw_target, target_path)` for relative Markdown links."""
    links: list[tuple[str, str]] = []
    non_code_text = strip_markdown_code_spans(text)
    for match in MARKDOWN_LINK_RE.finditer(non_code_text):
        raw_target = match.group(1).strip()
        if not raw_target or raw_target.startswith(IGNORED_LINK_PREFIXES):
            continue
        if "<" in raw_target or ">" in raw_target:
            continue
        target_path_str = raw_target.split("#", 1)[0].strip()
        links.append((raw_target, target_path_str))
    return links


def extract_doc_metadata(
    file_path: Path,
    workspace_root: Path,
) -> dict[str, str]:
    """Parses heading metadata and category for a discovered wiki document."""
    text = read_text_or_empty(file_path)
    rel_path = file_path.relative_to(workspace_root).as_posix()
    rel_parent = file_path.parent.relative_to(workspace_root).as_posix()
    title_match = TITLE_RE.search(text)
    title = title_match.group(1).strip() if title_match else file_path.name
    role_match = ROLE_RE.search(text)
    role = role_match.group(1).strip() if role_match else ""
    loc_match = LOCATION_RE.search(text)
    declared_location = loc_match.group(1).strip() if loc_match else ""
    scope_match = SCOPE_RE.search(text)
    declared_scope = scope_match.group(1).strip() if scope_match else ""

    if _is_playbooks_dir(rel_parent):
        category = "playbook"
    elif file_path.name == "ARCHITECTURE.md":
        category = "architecture"
    elif file_path.name == "DESIGN.md":
        category = "design"
    elif file_path.name == "AGENTS.md":
        category = "agents"
    else:
        category = "doc"

    return {
        "title": title,
        "role": role,
        "declared_location": declared_location,
        "declared_scope": declared_scope,
        "category": category,
        "relative_path": rel_path,
        "path": str(file_path),
    }


def discover_wiki_documents(
    source_dirs: Sequence[str | os.PathLike[str]] | None = None,
) -> list[dict[str, str]]:
    """Discovers wiki documents across `source_dirs` or registered workspaces.

    Matches `ARCHITECTURE.md`, `DESIGN.md`, `AGENTS.md`, and
    `docs/playbooks/*.md` sorted by `(category, relative_path)`.
    """
    roots = normalize_source_dirs(source_dirs)
    seen_rel_paths: set[str] = set()
    documents: list[dict[str, str]] = []

    for root_str in roots:
        workspace_root = Path(root_str).resolve()
        if not workspace_root.is_dir():
            continue

        scan_roots = [
            workspace_root / sub
            for sub in REPO_SUBPATHS
            if (workspace_root / sub).is_dir()
        ]
        if not scan_roots:
            scan_roots = [workspace_root]

        for scan_root in scan_roots:
            for dirpath, dirnames, filenames in os.walk(scan_root):
                rel_dir = Path(dirpath).relative_to(workspace_root).as_posix()
                if _is_excluded_doc_dir(rel_dir):
                    dirnames[:] = []
                    continue
                dirnames[:] = [
                    d for d in sorted(dirnames)
                    if d not in SKIP_DIRS and not d.startswith("bazel-")
                ]
                in_playbooks = _is_playbooks_dir(rel_dir)
                for fname in sorted(filenames):
                    if not (fname in _WIKI_DOC_FILENAMES or
                            (in_playbooks and fname.endswith(".md"))):
                        continue
                    fpath = Path(dirpath) / fname
                    rel_file = fpath.relative_to(workspace_root).as_posix()
                    if rel_file in seen_rel_paths:
                        continue
                    seen_rel_paths.add(rel_file)
                    documents.append(extract_doc_metadata(
                        fpath, workspace_root))

    documents.sort(key=lambda d: (d["category"], d["relative_path"]))
    return documents


def resolve_bazel_pkg_dir(
    label: str,
    doc_repo_root: Path,
    workspace_root: Path,
) -> Path | None:
    """Resolves a backticked Bazel `label` to its package directory on disk."""
    if not isinstance(label, str):
        raise TypeError(
            f"Expected str for Bazel label, got {type(label).__name__} "
            f"({label!r}). Pass a label such as '//pkg:target' or "
            "'@goldfish//pkg:target'.")
    if "..." in label or "*" in label or "<" in label or ">" in label:
        return None
    if label_has_parent_traversal(label):
        return None

    alias = next(
        (a for a in LINTED_REPO_ALIASES if label.startswith(a)),
        None,
    )
    if alias is not None:
        repo_dirs = BAZEL_REPO_DIRS[alias]
        existing = next(
            (workspace_root / rd
             for rd in repo_dirs
             if (workspace_root / rd).is_dir()),
            None,
        )
        if existing is not None:
            repo_root = existing
        elif any(
                _path_matches_repo_subpath(doc_repo_root, rd)
                for rd in repo_dirs):
            repo_root = doc_repo_root
        else:
            repo_root = workspace_root / repo_dirs[0]
        pkg_part = label[len(alias):].split(":", 1)[0].strip("/")
        return repo_root / pkg_part if pkg_part else repo_root

    if not label.startswith("//"):
        return None

    pkg_candidate = label[2:].split(":", 1)[0].strip("/")
    if not pkg_candidate:
        if find_build_file(doc_repo_root) is not None:
            return doc_repo_root
        if find_build_file(workspace_root) is not None:
            return workspace_root
        return doc_repo_root
    if (workspace_root / pkg_candidate).exists():
        return workspace_root / pkg_candidate
    for sub in REPO_SUBPATHS:
        if pkg_candidate == sub or pkg_candidate.startswith(sub + "/"):
            if not _path_matches_repo_subpath(doc_repo_root, sub):
                return workspace_root / pkg_candidate
            if pkg_candidate == sub:
                return doc_repo_root
            stripped = pkg_candidate[len(sub) + 1:]
            return (doc_repo_root / stripped if
                    (doc_repo_root /
                     stripped).exists() else doc_repo_root / pkg_candidate)
    return doc_repo_root / pkg_candidate


def bazel_target_exists_in_build_file(
    target_name: str,
    build_text: str,
) -> bool:
    """Returns True if `target_name` (or its macro stem) appears in `build_text`."""
    if not target_name or target_name in ("all", "*"):
        return True
    if "name" not in build_text:
        # Synthetic/stub BUILD file in unit tests without rule declarations.
        return True
    if f'"{target_name}"' in build_text or f"'{target_name}'" in build_text:
        return True
    for suffix in MACRO_TARGET_SUFFIXES:
        if target_name.endswith(suffix) and len(target_name) > len(suffix):
            stem = target_name[:-len(suffix)]
            if (f'"{stem}"' in build_text or f"'{stem}'" in build_text or
                    f'"{stem}_"' in build_text or f"'{stem}_'" in build_text):
                return True
    return False


def bazel_label_target_exists(
    target_name: str,
    build_text: str,
    pkg_dir: Path,
) -> bool:
    """Returns True if `target_name` is declared or exists as a file in `pkg_dir`.

    A label can name a source file of the package, such as `defs.bzl` in a
    `load()` label, instead of a rule. Absolute paths and `..` segments are
    rejected so the fallback never inspects files outside `pkg_dir`.
    """
    norm_target = target_name.replace("\\", "/")
    if (norm_target.startswith("/") or Path(target_name).is_absolute() or
            ".." in norm_target.split("/")):
        return False
    if bazel_target_exists_in_build_file(target_name, build_text):
        return True
    try:
        resolved_pkg = pkg_dir.resolve()
        candidate = (pkg_dir / target_name).resolve()
        return candidate.is_relative_to(resolved_pkg) and candidate.is_file()
    except (OSError, RuntimeError):
        return False


__all__ = [
    "BAZEL_LABEL_RE",
    "IGNORED_LINK_PREFIXES",
    "LINTED_REPO_ALIASES",
    "LOCATION_RE",
    "MACRO_TARGET_SUFFIXES",
    "MARKDOWN_LINK_RE",
    "REPO_SUBPATHS",
    "ROLE_RE",
    "SCOPE_RE",
    "SKIP_DIRS",
    "TITLE_RE",
    "bazel_label_target_exists",
    "bazel_target_exists_in_build_file",
    "discover_wiki_documents",
    "extract_doc_metadata",
    "find_build_file",
    "get_repo_root_for_file",
    "is_goldfish_repo",
    "iter_relative_markdown_links",
    "label_has_parent_traversal",
    "normalize_scope_header",
    "normalize_source_dirs",
    "read_text_or_empty",
    "resolve_bazel_pkg_dir",
    "strip_markdown_code_spans",
]
