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
"""Layer-2 wiki document discovery and deterministic lint engine.

Audits `ARCHITECTURE.md`, `DESIGN.md`, and `AGENTS.md` files across registered
or caller-supplied workspace roots without importing `commands.*` or legacy
unratcheted `lib.*` modules. Discovery and label-resolution primitives live in
`lib.wiki_doc_discovery` and are re-exported here as the single public facade.
"""

from __future__ import annotations

from collections.abc import Sequence
import logging
import os
from pathlib import Path
from typing import Any

from lib.wiki_doc_discovery import (
    BAZEL_LABEL_RE,
    IGNORED_LINK_PREFIXES,
    LINTED_REPO_ALIASES,
    LOCATION_RE,
    MACRO_TARGET_SUFFIXES,
    MARKDOWN_LINK_RE,
    REPO_SUBPATHS,
    ROLE_RE,
    SCOPE_RE,
    SKIP_DIRS,
    TITLE_RE,
    bazel_label_target_exists,
    bazel_target_exists_in_build_file,
    discover_wiki_documents,
    extract_doc_metadata,
    find_build_file,
    get_repo_root_for_file,
    is_goldfish_repo,
    iter_relative_markdown_links,
    label_has_parent_traversal,
    normalize_scope_header,
    normalize_source_dirs,
    read_text_or_empty,
    resolve_bazel_pkg_dir,
    strip_markdown_code_spans,
)

# Back-compat private aliases for direct module attributes; public callers
# should use `LOCATION_RE`, `SCOPE_RE`, `BAZEL_LABEL_RE`, `MARKDOWN_LINK_RE`.
_TITLE_RE = TITLE_RE
_ROLE_RE = ROLE_RE
_LOCATION_RE = LOCATION_RE
_SCOPE_RE = SCOPE_RE
_BAZEL_LABEL_RE = BAZEL_LABEL_RE
_MARKDOWN_LINK_RE = MARKDOWN_LINK_RE

_LOGGER = logging.getLogger(__name__)


def _add_issue(
    issues: list[dict[str, Any]],
    rel_path: str,
    kind: str,
    message: str,
    **extra: Any,
) -> None:
    """Appends a structured lint issue dictionary to `issues`."""
    entry: dict[str, Any] = {"file": rel_path, "kind": kind, "message": message}
    entry.update(extra)
    issues.append(entry)


def _relative_display(path: Path, workspace_root: Path) -> Path:
    """Returns `path` relative to `workspace_root` when contained, else `path`."""
    if path.is_relative_to(workspace_root):
        return path.relative_to(workspace_root)
    return path


def _resolve_workspace_root(
    file_path: Path,
    resolved_roots: Sequence[Path],
) -> Path:
    """Finds the first `resolved_roots` entry enclosing `file_path`."""
    return next(
        (rp for rp in resolved_roots if file_path.is_relative_to(rp)),
        file_path.parent,
    )


def _valid_location_strings(
    norm_expected: str,
    ws_expected: str,
    filename: str,
) -> set[str]:
    """Returns valid `**Location:**` / `**Scope:**` values for one doc."""
    valid = {
        norm_expected,
        ws_expected,
        f"{norm_expected}/{filename}".strip("/"),
    }
    if not norm_expected:
        valid.add(".")
    if ws_expected and ws_expected != ".":
        valid.add(f"{ws_expected}/{filename}")
    else:
        valid.add(filename)
    for sub in REPO_SUBPATHS:
        dir_path = f"{sub}/{norm_expected}".strip("/") if norm_expected else sub
        valid.add(dir_path)
        valid.add(f"{dir_path}/{filename}")
    return valid


def markdown_link_target_exists(
    target_path_str: str,
    doc_path: Path,
    repo_root: Path,
    workspace_root: Path,
) -> bool:
    """Checks `target_path_str` inside `doc_path`, `repo_root`, or `workspace_root`.

    Leading-slash targets resolve strictly from `repo_root` / `workspace_root`
    (never the host filesystem root), and resolved targets must stay inside the
    workspace or repo root so `..` traversal or external symlinks cannot pass.
    """
    resolved_ws = workspace_root.resolve()
    resolved_repo = repo_root.resolve()
    norm = target_path_str.replace("\\", "/")
    candidates: list[Path] = []
    if not norm.startswith("/") and not Path(target_path_str).is_absolute():
        candidates.append(doc_path.parent / target_path_str)
    stripped = norm.lstrip("/")
    if stripped and not Path(stripped).is_absolute():
        candidates.append(repo_root / stripped)
        candidates.append(workspace_root / stripped)
    for cand in candidates:
        try:
            resolved = cand.resolve()
            in_bounds = (resolved.is_relative_to(resolved_ws) or
                         resolved.is_relative_to(resolved_repo))
            if in_bounds and resolved.exists():
                return True
        except (OSError, RuntimeError):
            continue
    return False


def _check_location_and_scope(
    text: str,
    rel_path: str,
    filename: str,
    norm_expected: str,
    ws_expected: str,
    in_goldfish: bool,
    fix: bool,
    issues: list[dict[str, Any]],
) -> str:
    """Checks (and optionally fixes) `**Location:**` and `**Scope:**` headers."""
    updated = text
    valid_locations = _valid_location_strings(
        norm_expected,
        ws_expected,
        filename,
    )

    loc_match = LOCATION_RE.search(text)
    if loc_match:
        declared = loc_match.group(1).strip()
        if declared.strip("/") not in valid_locations:
            replacement_loc = f"{norm_expected}/" if norm_expected else "./"
            if fix:
                updated = LOCATION_RE.sub(
                    lambda _m: f"**Location:** `{replacement_loc}`",
                    updated,
                    count=1,
                )
            else:
                _add_issue(
                    issues,
                    rel_path,
                    "stale_location",
                    f"Declared **Location:** `{declared}` does not match "
                    f"actual directory `{replacement_loc}`",
                    declared=declared,
                    expected=replacement_loc)

    scope_match = SCOPE_RE.search(text)
    if scope_match:
        declared_scope = scope_match.group(1).strip()
        norm_scope = normalize_scope_header(declared_scope)
        if norm_scope not in valid_locations:
            if in_goldfish:
                replacement_scope = (
                    f"hardware/generic/goldfish/{norm_expected}/**"
                    if norm_expected else "hardware/generic/goldfish/**")
            elif norm_expected:
                replacement_scope = f"{norm_expected}/**"
            else:
                replacement_scope = "**"
            if fix:
                updated = SCOPE_RE.sub(
                    lambda _m: f"**Scope:** `{replacement_scope}`",
                    updated,
                    count=1,
                )
            else:
                _add_issue(
                    issues,
                    rel_path,
                    "stale_location",
                    f"Declared **Scope:** `{declared_scope}` does not match "
                    f"actual directory `{replacement_scope}`",
                    declared=declared_scope,
                    expected=replacement_scope)

    return updated


def _check_bazel_labels(
    text: str,
    rel_path: str,
    repo_root: Path,
    workspace_root: Path,
    in_goldfish: bool,
    issues: list[dict[str, Any]],
) -> None:
    """Checks backticked Bazel package and target labels against disk."""
    seen_labels: set[str] = set()
    for match in BAZEL_LABEL_RE.finditer(text):
        label = match.group(1)
        if label in seen_labels:
            continue
        seen_labels.add(label)
        if label_has_parent_traversal(label):
            _add_issue(issues,
                       rel_path,
                       "missing_bazel_package",
                       f"Bazel label `{label}` contains forbidden '..' path "
                       "traversal segment",
                       label=label)
            continue
        pkg_dir = resolve_bazel_pkg_dir(label, repo_root, workspace_root)
        if pkg_dir is None:
            continue
        build_file = find_build_file(pkg_dir)
        if build_file is None:
            disp_pkg = _relative_display(pkg_dir, workspace_root)
            _add_issue(issues,
                       rel_path,
                       "missing_bazel_package",
                       f"Bazel label `{label}` points to package without "
                       f"BUILD.bazel ({disp_pkg})",
                       label=label)
            continue
        if ":" in label and in_goldfish:
            target_name = label.split(":", 1)[1].strip()
            build_text = read_text_or_empty(build_file)
            if not bazel_label_target_exists(target_name, build_text, pkg_dir):
                rel_bf = _relative_display(build_file, workspace_root)
                _add_issue(issues,
                           rel_path,
                           "missing_bazel_target",
                           f"Bazel target `{label}` is neither declared in "
                           f"`{rel_bf}` nor a file in `{rel_bf.parent}`",
                           label=label)


def _check_markdown_links(
    text: str,
    rel_path: str,
    fpath: Path,
    repo_root: Path,
    workspace_root: Path,
    issues: list[dict[str, Any]],
) -> None:
    """Checks relative Markdown links against neighboring and repo paths."""
    for raw_target, target_path_str in iter_relative_markdown_links(text):
        if not markdown_link_target_exists(target_path_str, fpath, repo_root,
                                           workspace_root):
            _add_issue(issues,
                       rel_path,
                       "broken_link",
                       f"Broken relative link `{raw_target}`",
                       target=raw_target)


def _check_goldfish_agents_sync(
    fpath: Path,
    rel_path: str,
    repo_root: Path,
    workspace_root: Path,
    norm_expected: str,
    issues: list[dict[str, Any]],
) -> None:
    """Audits `AGENTS.md` cross-links with `ARCHITECTURE.md` and root routing."""
    co_arch = fpath.parent / "ARCHITECTURE.md"
    if co_arch.is_file() and "AGENTS.md" not in read_text_or_empty(co_arch):
        disp_arch = _relative_display(co_arch, workspace_root)
        _add_issue(issues, rel_path, "unlinked_agents_md",
                   f"Co-located `{disp_arch}` does not link to `AGENTS.md`")

    root_agents = repo_root / "AGENTS.md"
    if fpath.parent != repo_root and root_agents.is_file():
        rel_agents = (f"{norm_expected}/AGENTS.md"
                      if norm_expected else "AGENTS.md")
        if rel_agents not in read_text_or_empty(root_agents):
            disp_root = _relative_display(root_agents, workspace_root)
            _add_issue(
                issues, rel_path, "unrouted_agents_md",
                f"Subsystem playbook `{rel_agents}` is not registered in "
                f"`{disp_root}`")


def _write_fixed_doc(
    fpath: Path,
    rel_path: str,
    updated_text: str,
    workspace_root: Path,
    fixed_files: list[str],
    issues: list[dict[str, Any]],
) -> None:
    """Writes auto-fixed UTF-8 LF text if `fpath` stays within `workspace_root`."""
    try:
        resolved_ws = workspace_root.resolve()
        if fpath.is_symlink(
        ) and not fpath.resolve().is_relative_to(resolved_ws):
            _add_issue(
                issues, rel_path, "write_error",
                f"Refused to rewrite symlink `{rel_path}` whose target "
                f"escapes workspace `{resolved_ws}`.")
            return
        fpath.write_text(updated_text, encoding="utf-8", newline="\n")
        fixed_files.append(rel_path)
    except (OSError, RuntimeError) as exc:
        _LOGGER.debug(
            "Failed to write auto-fix in lint_wiki_documents for '%s': %s",
            fpath, exc)
        _add_issue(
            issues, rel_path, "write_error",
            f"Failed to write auto-fix for `{rel_path}`: {exc}. "
            "Verify the file is writable and re-run docs lint.")


def lint_wiki_documents(
    source_dirs: Sequence[str | os.PathLike[str]] | None = None,
    fix: bool = False,
) -> dict[str, Any]:
    """Audits `ARCHITECTURE.md`, `DESIGN.md`, and `AGENTS.md` files.

    Checks for:
      1. Stale `**Location:**` / `**Scope:**` headers (auto-fixed when `fix`).
      2. Missing/moved Bazel packages or target names in backticks.
      3. Broken relative Markdown links.
      4. Unlinked or unrouted `AGENTS.md` files in `hardware/generic/goldfish`.
    """
    roots = normalize_source_dirs(source_dirs)
    resolved_roots = [Path(r).resolve() for r in roots]
    docs_list = discover_wiki_documents(roots)
    issues: list[dict[str, Any]] = []
    fixed_files: list[str] = []
    files_checked = 0

    for doc in docs_list:
        if doc["category"] not in ("architecture", "design", "agents"):
            continue
        files_checked += 1
        fpath = Path(doc["path"])
        rel_path = doc["relative_path"]
        workspace_root = _resolve_workspace_root(fpath, resolved_roots)
        repo_root = get_repo_root_for_file(fpath, workspace_root)
        expected_rel_dir = fpath.parent.relative_to(repo_root).as_posix()
        norm_expected = ("" if expected_rel_dir == "." else
                         expected_rel_dir.strip("/"))
        ws_expected = fpath.parent.relative_to(workspace_root).as_posix().strip(
            "/")
        in_goldfish = is_goldfish_repo(repo_root, fpath)

        try:
            text = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            _add_issue(
                issues, rel_path, "invalid_utf8",
                f"File `{rel_path}` is not valid UTF-8: {exc}. "
                "Re-encode it as UTF-8 before linting.")
            continue
        except OSError as exc:
            _LOGGER.debug(
                "Ignored read error in lint_wiki_documents for '%s': %s",
                fpath,
                exc,
            )
            continue

        updated_text = _check_location_and_scope(text, rel_path, fpath.name,
                                                 norm_expected, ws_expected,
                                                 in_goldfish, fix, issues)
        _check_bazel_labels(updated_text, rel_path, repo_root, workspace_root,
                            in_goldfish, issues)
        _check_markdown_links(updated_text, rel_path, fpath, repo_root,
                              workspace_root, issues)
        if doc["category"] == "agents" and in_goldfish:
            _check_goldfish_agents_sync(fpath, rel_path, repo_root,
                                        workspace_root, norm_expected, issues)
        if fix and updated_text != text:
            _write_fixed_doc(fpath, rel_path, updated_text, workspace_root,
                             fixed_files, issues)

    return {
        "files_checked": files_checked,
        "issues": issues,
        "fixed_files": fixed_files,
    }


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
    "lint_wiki_documents",
    "markdown_link_target_exists",
    "normalize_scope_header",
    "read_text_or_empty",
    "resolve_bazel_pkg_dir",
    "strip_markdown_code_spans",
]
