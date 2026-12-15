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

"""Unified workspace and path resolution module for emu-dev-cli."""

from __future__ import annotations

from collections.abc import Iterator
import getpass
import itertools
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Final

from lib.bazel import BazelRunner
from lib.source_config import (
    BAZEL_REPO_DIRS,
    find_file_in_source_directories,
    get_all_source_directories,
    get_source_directory,
)
from lib.workspace_bazel import (
    find_target_src_by_convention,
    find_target_src_in_build_file,
    parse_bazel_target_label,
)

logger = logging.getLogger(__name__)

EMU_DEV_CLI_REPO_RELPATH: Final[tuple[str, ...]] = (
    "hardware",
    "google",
    "aemu",
    "tools",
    "emu-dev-cli",
)


def get_flakiness_sandbox_dir(sub_dir: str = "") -> Path:
    """Returns a user-isolated temporary sandbox directory outside the git repository tree.

    Path format: <tempdir>/flakiness_<user>/[sub_dir]
    """
    user = os.environ.get("USER") or getpass.getuser()
    base_dir = Path(tempfile.gettempdir()) / f"flakiness_{user}"
    target_dir = base_dir / sub_dir if sub_dir else base_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir


def _is_executable_file(path: Path, is_windows: bool) -> bool:
    return path.is_file() and (is_windows or os.access(path, os.X_OK))


def _is_bazel_workspace_root(root: Path) -> bool:
    return (root / "WORKSPACE").exists() or (root / "MODULE.bazel").exists()


def get_default_release_dir(
    is_windows: bool | None = None,
    *,
    home_dir: str | Path | None = None,
) -> Path:
    """Returns the platform default user release root for `emu-dev-cli`."""
    win = sys.platform.startswith("win") if is_windows is None else is_windows
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    if win:
        local_appdata = os.environ.get("LOCALAPPDATA") or str(
            base_home / "AppData" / "Local"
        )
        return Path(local_appdata) / "Google" / "EmuDevCLI"
    return base_home / ".android" / "emu-dev-cli"


def _iter_unique_ancestors(roots: list[Path]) -> Iterator[Path]:
    seen: set[Path] = set()
    ancestors = itertools.chain.from_iterable((r, *r.parents) for r in roots)
    for ancestor in ancestors:
        if ancestor not in seen:
            seen.add(ancestor)
            yield ancestor


def _first_better_binary_in_dir(
    root: str,
    files: list[str],
    cand_names: tuple[str, ...],
    best_rank: int,
    is_windows: bool,
) -> tuple[int, Path | None]:
    file_map = (
        {f.lower(): f for f in files}
        if is_windows
        else {f: f for f in files}
    )
    for rank in range(best_rank):
        key = cand_names[rank].lower() if is_windows else cand_names[rank]
        actual = file_map.get(key)
        if actual is None:
            continue
        cand = Path(root) / actual
        if _is_executable_file(cand, is_windows):
            return rank, cand
    return best_rank, None


def _find_binary_in_bazel_bin_dir(
    bazel_bin: Path,
    cand_names: tuple[str, ...],
    is_windows: bool,
) -> Path | None:
    if not cand_names:
        return None
    best_rank = len(cand_names)
    best_match: Path | None = None
    for root, _, files in os.walk(bazel_bin):
        rank, cand = _first_better_binary_in_dir(
            root, files, cand_names, best_rank, is_windows
        )
        if cand is None:
            continue
        best_rank, best_match = rank, cand
        if best_rank == 0:
            return best_match
    return best_match


def _installed_binary_candidates(
    exe_name: str,
    is_windows: bool,
    *,
    home_dir: Path | None = None,
) -> list[Path]:
    candidates = [
        get_default_release_dir(is_windows=is_windows, home_dir=home_dir)
        / "lib"
        / "bin"
        / exe_name,
        get_default_release_dir(is_windows=False, home_dir=home_dir)
        / "lib"
        / "bin"
        / exe_name,
    ]
    return list(dict.fromkeys(candidates))


class WorkspacePathResolver:
    """Unified locator for workspace repositories, components, and tools."""

    def __init__(
        self,
        default_workspace: str = "emu-main-next",
        custom_roots: list[str | Path] | None = None,
        *,
        home_dir: str | Path | None = None,
    ) -> None:
        self.default_workspace = default_workspace
        self.home_dir: Path | None = (
            Path(home_dir) if home_dir is not None else None
        )
        self.custom_roots: list[Path] = (
            [Path(r) for r in custom_roots]
            if custom_roots is not None
            else [Path(__file__).resolve()]
        )

    def _candidate_bazel_roots(self) -> list[Path]:
        src_dir = (
            get_source_directory(self.default_workspace, home_dir=self.home_dir)
            if self.default_workspace
            else None
        )
        roots = [Path(src_dir)] if src_dir else []
        roots.extend(self.custom_roots)
        return [
            root for root in dict.fromkeys(roots) if _is_bazel_workspace_root(root)
        ]

    def find_directory(self, rel_path: str | Path) -> Path | None:
        """Resolves a directory path across registered workspaces and tree roots.

        Args:
            rel_path: Relative directory path string or Path object.

        Returns:
            Resolved Path if directory exists, None otherwise.
        """
        rel = Path(rel_path)

        if self.default_workspace:
            src_dir = get_source_directory(
                self.default_workspace, home_dir=self.home_dir
            )
            if src_dir and (Path(src_dir) / rel).is_dir():
                return Path(src_dir) / rel

        for src_dir in get_all_source_directories(home_dir=self.home_dir):
            cand = Path(src_dir) / rel
            if cand.is_dir():
                return cand

        for parent in _iter_unique_ancestors(self.custom_roots):
            cand = parent / rel
            if cand.is_dir():
                return cand

        return None

    def find_file(self, rel_path: str | Path) -> Path | None:
        """Resolves a relative file path across registered workspaces and tree roots.

        Args:
            rel_path: Relative file path string or Path object.

        Returns:
            Resolved Path if file exists, None otherwise.
        """
        rel = Path(rel_path)

        if self.default_workspace:
            src_dir = get_source_directory(
                self.default_workspace, home_dir=self.home_dir
            )
            if src_dir and (Path(src_dir) / rel).is_file():
                return Path(src_dir) / rel

        found = find_file_in_source_directories(str(rel), home_dir=self.home_dir)
        if found and Path(found).is_file():
            return Path(found)

        for parent in _iter_unique_ancestors(self.custom_roots):
            cand = parent / rel
            if cand.is_file():
                return cand

        return None

    def _resolve_target_via_cquery(
        self, normalized_label: str
    ) -> tuple[Path, Path] | None:
        for root in self._candidate_bazel_roots():
            found = self._cquery_first_source(root, normalized_label)
            if found is not None:
                return found
        return None

    def _resolve_cquery_candidate(
        self,
        raw: str,
        root: Path,
        runner: BazelRunner,
        exec_root_cache: list[Path | None],
    ) -> Path | None:
        cand = Path(raw)
        if cand.is_absolute():
            return cand if cand.is_file() else None
        ws_cand = root / cand
        if ws_cand.is_file():
            return ws_cand
        if not exec_root_cache:
            try:
                exec_root_val = runner.get_info("execution_root", cwd=root)
                exec_root_cache.append(
                    Path(exec_root_val)
                    if isinstance(exec_root_val, str) and exec_root_val
                    else None
                )
            except Exception as exc:
                logger.debug(
                    "Ignored execution_root lookup error for root %s: %s",
                    root,
                    exc,
                )
                exec_root_cache.append(None)
        exec_root = exec_root_cache[0]
        if exec_root is None:
            return None
        exec_cand = exec_root / cand
        return exec_cand if exec_cand.is_file() else None

    def _cquery_first_source(
        self, root: Path, normalized_label: str
    ) -> tuple[Path, Path] | None:
        try:
            runner = BazelRunner(source_dir=root)
            proc = runner.cquery(
                f"labels(srcs, {normalized_label})",
                invocation_flags=["--output=files"],
                cwd=root,
                check=False,
            )
        except Exception as exc:
            logger.debug(
                "Ignored error in _cquery_first_source(%s, root=%s): %s",
                normalized_label,
                root,
                exc,
            )
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        exec_root_cache: list[Path | None] = []
        for line in proc.stdout.splitlines():
            raw = line.strip()
            if not raw:
                continue
            cand = self._resolve_cquery_candidate(
                raw, root, runner, exec_root_cache
            )
            if cand is not None:
                return cand.parent, cand
        return None

    def _find_package_dir(
        self, preferred_repo_dirs: tuple[str, ...], pkg_rel: str
    ) -> Path | None:
        pkg_path = Path(pkg_rel)
        candidates: list[Path] = [
            Path(repo_dir) / pkg_path for repo_dir in preferred_repo_dirs
        ]
        candidates.append(pkg_path)
        if pkg_rel.startswith("tools/vendor/google/"):
            candidates.append(Path(pkg_rel[len("tools/vendor/google/") :]))
        for repo_dir in itertools.chain.from_iterable(BAZEL_REPO_DIRS.values()):
            candidates.append(Path(repo_dir) / pkg_path)
        for rel in dict.fromkeys(candidates):
            found = self.find_directory(rel)
            if found:
                return found
        return None

    def resolve_bazel_target_source_path(
        self, target_label: str
    ) -> tuple[Path | None, Path | None]:
        """Resolves a Bazel target label to its package directory and primary source file.

        Args:
            target_label: Bazel target string.

        Returns:
            Tuple of (package_directory_path, primary_source_file_path)
        """
        normalized, preferred_repo_dirs, pkg_rel, target_name = (
            parse_bazel_target_label(target_label)
        )
        cquery_hit = self._resolve_target_via_cquery(normalized)
        if cquery_hit is not None:
            return cquery_hit

        package_dir = self._find_package_dir(preferred_repo_dirs, pkg_rel)
        if not package_dir:
            return None, None

        matched_file = find_target_src_in_build_file(package_dir, target_name)
        if matched_file is None:
            matched_file = find_target_src_by_convention(
                package_dir, target_name
            )
        return package_dir, matched_file

    def _find_tool_via_cquery(
        self, bazel_target: str, is_windows: bool
    ) -> Path | None:
        for root in self._candidate_bazel_roots():
            hit = self._query_single_root_artifact(root, bazel_target, is_windows)
            if hit is not None:
                return hit
        return None

    def _query_single_root_artifact(
        self, root: Path, bazel_target: str, is_windows: bool
    ) -> Path | None:
        try:
            artifacts = BazelRunner(source_dir=root).query_artifacts(
                [bazel_target], cwd=root
            )
        except Exception as exc:
            logger.debug(
                "Ignored error in _query_single_root_artifact(%s, root=%s): %s",
                bazel_target,
                root,
                exc,
            )
            return None
        for art in artifacts:
            if _is_executable_file(art, is_windows):
                return art
        return None

    def _find_tool_in_ancestor_bazel_bins(
        self, cand_names: tuple[str, ...], is_windows: bool
    ) -> Path | None:
        for ancestor in _iter_unique_ancestors(self.custom_roots):
            bazel_bin = ancestor / "bazel-bin"
            if not bazel_bin.is_dir():
                continue
            found = _find_binary_in_bazel_bin_dir(
                bazel_bin, cand_names, is_windows
            )
            if found is not None:
                return found
        return None

    def find_tool_binary(
        self,
        binary_name: str,
        bazel_target: str | None = None,
        bazel_bin_rel: str | None = None,
    ) -> Path | None:
        """Locates an executable tool binary across Bazel artifacts, lib/bin, and PATH.

        Args:
            binary_name: Name of the binary (e.g. 'advisor', 'crashreport').
            bazel_target: Optional Bazel target string.
            bazel_bin_rel: Optional fallback relative path within bazel-bin.

        Returns:
            Resolved Path to executable binary if found, None otherwise.
        """
        is_windows = sys.platform.startswith("win")
        exe_name = f"{binary_name}.exe" if is_windows else binary_name

        if bazel_target:
            found = self._find_tool_via_cquery(bazel_target, is_windows)
            if found is not None:
                return found

        src_dir = (
            get_source_directory(self.default_workspace, home_dir=self.home_dir)
            if bazel_bin_rel and self.default_workspace
            else None
        )
        if src_dir:
            cand = Path(src_dir) / bazel_bin_rel
            if _is_executable_file(cand, is_windows):
                return cand

        cand_names = (exe_name, binary_name) if is_windows else (binary_name,)
        glob_hit = self._find_tool_in_ancestor_bazel_bins(cand_names, is_windows)
        if glob_hit is not None:
            return glob_hit

        for installed_bin in _installed_binary_candidates(
            exe_name, is_windows, home_dir=self.home_dir
        ):
            if _is_executable_file(installed_bin, is_windows):
                return installed_bin

        on_path = shutil.which(binary_name)
        return Path(on_path) if on_path else None


__all__ = [
    "BAZEL_REPO_DIRS",
    "EMU_DEV_CLI_REPO_RELPATH",
    "WorkspacePathResolver",
    "get_default_release_dir",
    "get_flakiness_sandbox_dir",
]
