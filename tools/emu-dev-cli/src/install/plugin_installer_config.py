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
"""Discovery and `config.json` registration helpers for `aemu-harness`."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import json
import os
from pathlib import Path
from typing import Any, Protocol

_SIDECAR_IDS: tuple[str, ...] = ("aemu_harness_ui", "aemu_gerrit_ui")
_KNOWN_BRANCHES: tuple[str, ...] = ("emu-main-next", "emu-main-dev", "git_main")


class ConfigFs(Protocol):
    """Minimal filesystem seam consumed by `config.json` registration."""

    def read_bytes(self, path: Path) -> bytes:
        """Reads raw bytes from `path`."""

    def write_text(self, path: Path, text: str) -> None:
        """Writes UTF-8 `text` to `path`."""


def candidate_plugin_dirs_for_root(root: Path) -> list[Path]:
    """Returns candidate `harness/plugin` paths relative to `root`."""
    return [
        root / "hardware/google/aemu/tools/emu-dev-cli/harness/plugin",
        root / "tools/emu-dev-cli/harness/plugin",
        root / "harness/plugin",
        root,
    ]


def find_bundled_plugin_source_dir(
    explicit_source_dir: Path | str | None,
    *,
    module_file: Path,
    home_dir: Path,
    cwd_fn: Callable[[], Path],
    get_source_dir_fn: Callable[[str], str | None],
    get_all_source_dirs_fn: Callable[[], Iterable[Any]],
) -> Path | None:
    """Locates the bundled `harness/plugin` directory from explicit or workspace roots."""
    if explicit_source_dir is not None:
        explicit_str = str(explicit_source_dir)
        if not explicit_str:
            return None
        for cand in candidate_plugin_dirs_for_root(Path(explicit_str)):
            # Use lexists so broken-symlink or directory `plugin.json` entries
            # reach strict validation.
            if os.path.lexists(cand / "plugin.json"):
                return cand
        return None

    candidates: list[Path] = [
        module_file.parents[2] / "harness" / "plugin",
        module_file.parents[1] / "harness" / "plugin",
        home_dir / ".android/emu-dev-cli/lib/harness/plugin",
    ]
    try:
        cwd = cwd_fn().resolve()
        for parent in [cwd, *cwd.parents]:
            candidates.extend(candidate_plugin_dirs_for_root(parent))
    except OSError:
        pass

    for branch in _KNOWN_BRANCHES:
        try:
            branch_src = get_source_dir_fn(branch)
        except Exception:
            branch_src = None
        if branch_src:
            candidates.extend(candidate_plugin_dirs_for_root(Path(branch_src)))

    try:
        for entry in get_all_source_dirs_fn():
            src_str = entry.get("path") if isinstance(entry, dict) else entry
            if src_str and isinstance(src_str, str):
                candidates.extend(candidate_plugin_dirs_for_root(Path(src_str)))
    except Exception:
        pass

    for cand in candidates:
        if (cand / "plugin.json").is_file():
            return cand
    return None


def enable_plugin_and_sidecar_in_config(
    dest_dir: Path,
    fs: ConfigFs,
    plugin_dir_name: str,
) -> None:
    """Enables `aemu-harness` and its UI sidecars in `config.json`."""
    if dest_dir.parent.name != "plugins":
        return
    try:
        config_json = dest_dir.parents[1] / "config.json"
        data: dict[str, Any] = {}
        try:
            raw = fs.read_bytes(config_json).decode("utf-8").strip()
            if raw:
                loaded = json.loads(raw)
                if not isinstance(loaded, dict):
                    return
                data = loaded
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            pass
        sections = (
            ("plugins", (plugin_dir_name,)),
            ("sidecars", tuple(f"{plugin_dir_name}/{s}" for s in _SIDECAR_IDS)),
        )
        for section, keys in sections:
            cfg = data.setdefault(section, {})
            if not isinstance(cfg, dict):
                continue
            for key in keys:
                entry = cfg.setdefault(key, {})
                if not isinstance(entry, dict):
                    continue
                entry["enabled"] = True
        fs.write_text(config_json, json.dumps(data, indent=2) + "\n")
    except (OSError, ValueError, TypeError, RecursionError):
        # Best-effort so a corrupt or read-only user config never fails install.
        pass
