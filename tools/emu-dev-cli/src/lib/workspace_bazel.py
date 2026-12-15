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
"""Bazel target label normalization and BUILD AST source file lookup helpers."""

from __future__ import annotations

import ast
from collections.abc import Iterator
import itertools
import logging
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
from typing import Final

from lib.source_config import BAZEL_REPO_DIRS

logger = logging.getLogger(__name__)

_SOURCE_EXTENSIONS: Final[tuple[str, ...]] = (
    ".cpp", ".cc", ".c", ".py", ".rs", ".go", ".ts", ".tsx", ".mjs", ".js",
)

_CANONICAL_REPO_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^@@?([a-zA-Z0-9_\-.]+)(?:[+~][a-zA-Z0-9_\-.]*)?//"
)
_ANY_REPO_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^@@?[a-zA-Z0-9_\-.+~]*//"
)


def parse_bazel_target_label(
    target_label: str,
) -> tuple[str, tuple[str, ...], str, str]:
    """Parses a Bazel target label into `(normalized, preferred_repo_dirs, pkg_rel, target)`.

    Preserves canonical Bzlmod extension prefixes (`@@+ext+repo//...`) in `normalized`
    because `bazel cquery` requires the double-`@` canonical form for module-extension
    repos, while normalizing root (`@@//`) and versioned canonical module prefixes
    (`@@aemu+//`, `@@aemu~//`, `@@aemu+1.0//`) for `BAZEL_REPO_DIRS` lookup and
    stripping all repo prefixes from `clean_target` for filesystem fallback.
    """
    raw = target_label.strip()
    if raw.startswith("@@//"):
        normalized = raw[2:]
    elif raw.startswith(("@@+", "@@~")):
        normalized = raw
    else:
        normalized = _CANONICAL_REPO_PREFIX_RE.sub(r"@\1//", raw)

    preferred_repo_dirs: tuple[str, ...] = ()
    for prefix, repo_dirs in BAZEL_REPO_DIRS.items():
        if normalized.startswith(prefix):
            preferred_repo_dirs = tuple(repo_dirs)
            break

    clean_target = _ANY_REPO_PREFIX_RE.sub("", normalized).lstrip("/")
    if ":" in clean_target:
        pkg_rel, target_name = clean_target.split(":", 1)
    else:
        pkg_rel = clean_target
        target_name = clean_target.split("/")[-1]
    return normalized, preferred_repo_dirs, pkg_rel, target_name


def _iter_src_strings_in_node(srcs_node: ast.AST | None) -> Iterator[str]:
    """Yields `srcs` string literals left-to-right via reversed-stack iterative DFS."""
    if srcs_node is None:
        return
    stack: list[ast.AST] = [srcs_node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Constant) and isinstance(cur.value, str):
            yield cur.value
        elif isinstance(cur, (ast.List, ast.Tuple)):
            stack.extend(reversed(cur.elts))
        elif isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Add):
            stack.append(cur.right)
            stack.append(cur.left)
        elif (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Name)
            and cur.func.id == "select"
            and cur.args
            and isinstance(cur.args[0], ast.Dict)
        ):
            stack.extend(reversed(cur.args[0].values))


def _safe_package_join(package_dir: Path, rel: str) -> Path | None:
    """Joins a package-relative path while rejecting absolute paths and `..` escapes."""
    if not rel or rel.startswith(("/", "\\")):
        return None
    posix_rel = PurePosixPath(rel)
    win_rel = PureWindowsPath(rel)
    if posix_rel.is_absolute() or win_rel.is_absolute() or win_rel.drive:
        return None
    if ".." in posix_rel.parts or ".." in win_rel.parts:
        return None
    return package_dir / rel


def _first_existing_src_in_node(
    package_dir: Path, srcs_node: ast.AST | None
) -> Path | None:
    """Returns the first existing package file referenced by a BUILD `srcs` AST expression."""
    for raw_label in _iter_src_strings_in_node(srcs_node):
        if raw_label.startswith(("//", "@")):
            continue
        rel = raw_label[1:] if raw_label.startswith(":") else raw_label
        cand_file = _safe_package_join(package_dir, rel)
        if cand_file is not None and cand_file.is_file():
            return cand_file
    return None


def find_target_src_in_build_file(
    package_dir: Path, target_name: str
) -> Path | None:
    """Looks up the primary source file for `target_name` via BUILD AST inspection.

    Inspects only top-level `Expr(Call)` rule declarations so targets without a `srcs`
    attribute (such as `alias(...)`) return `None` and fall through to convention lookup
    rather than accidentally matching a subsequent rule's `srcs` list.
    """
    build_bazel = package_dir / "BUILD.bazel"
    if not build_bazel.is_file():
        build_bazel = package_dir / "BUILD"
    if not build_bazel.is_file():
        return None
    try:
        tree = ast.parse(build_bazel.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError) as exc:
        logger.debug("Failed to parse BUILD file %s: %s", build_bazel, exc)
        return None
    for stmt in tree.body:
        if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
            continue
        kw = {k.arg: k.value for k in stmt.value.keywords if k.arg}
        name_node = kw.get("name")
        if isinstance(name_node, ast.Constant) and name_node.value == target_name:
            return _first_existing_src_in_node(package_dir, kw.get("srcs"))
    return None


def find_target_src_by_convention(
    package_dir: Path, target_name: str
) -> Path | None:
    """Resolves a target's source file by stem priority across common source extensions."""
    stems = tuple(
        dict.fromkeys((
            target_name,
            target_name.replace("_unittests", "_test"),
            target_name.replace("_test", ""),
            "command_test",
        ))
    )
    for stem, ext in itertools.product(stems, _SOURCE_EXTENSIONS):
        cand = _safe_package_join(package_dir, f"{stem}{ext}")
        if cand is not None and cand.is_file():
            return cand
    return None


__all__ = [
    "find_target_src_by_convention",
    "find_target_src_in_build_file",
    "parse_bazel_target_label",
]
