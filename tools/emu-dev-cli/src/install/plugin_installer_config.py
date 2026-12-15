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
import inspect
import json
import os
from pathlib import Path
import shutil
import stat
import sys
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


def _accepts_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    """Returns True when `fn` accepts keyword argument `kwarg_name`."""
    side_effect = getattr(fn, "side_effect", None)
    if callable(side_effect) and not isinstance(side_effect, type):
        return _accepts_kwarg(side_effect, kwarg_name)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kwarg_name and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def find_bundled_plugin_source_dir(
    explicit_source_dir: Path | str | None,
    *,
    module_file: Path,
    home_dir: Path,
    cwd_fn: Callable[[], Path],
    get_source_dir_fn: Callable[..., str | None],
    get_all_source_dirs_fn: Callable[..., Iterable[Any]],
) -> Path | None:
    """Locates the bundled `harness/plugin` directory from explicit or workspace roots."""
    if explicit_source_dir is not None:
        explicit_str = str(explicit_source_dir)
        if not explicit_str:
            return None
        for cand in candidate_plugin_dirs_for_root(Path(explicit_str)):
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

    pass_home_get = _accepts_kwarg(get_source_dir_fn, "home_dir")
    for branch in _KNOWN_BRANCHES:
        try:
            if pass_home_get:
                try:
                    branch_src = get_source_dir_fn(branch, home_dir=home_dir)
                except TypeError:
                    branch_src = get_source_dir_fn(branch)
            else:
                branch_src = get_source_dir_fn(branch)
        except Exception:
            branch_src = None
        if branch_src:
            candidates.extend(candidate_plugin_dirs_for_root(Path(branch_src)))

    try:
        if _accepts_kwarg(get_all_source_dirs_fn, "home_dir"):
            try:
                entries = get_all_source_dirs_fn(home_dir=home_dir)
            except TypeError:
                entries = get_all_source_dirs_fn()
        else:
            entries = get_all_source_dirs_fn()
        for entry in entries:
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
        pass


def uninstall_plugin_entry(dest_dir: Path, fs: Any) -> dict[str, Any]:
    """Removes installed plugin directory or symlink without following links."""
    try:
        st = fs.lstat(dest_dir)
    except (FileNotFoundError, NotADirectoryError):
        return {"removed": False, "plugin_dir": str(dest_dir)}
    if stat.S_ISLNK(st.st_mode):
        fs.unlink(dest_dir)
        return {"removed": True, "plugin_dir": str(dest_dir)}
    if stat.S_ISDIR(st.st_mode):
        fs.rmtree(dest_dir)
        return {"removed": True, "plugin_dir": str(dest_dir)}
    return {"removed": False, "plugin_dir": str(dest_dir)}


def resolve_emu_dev_cli_command_for_home(
    home_dir: Path,
    *,
    module_file: Path,
) -> str:
    """Resolves the best executable command for invoking `emu-dev-cli`."""
    which_bin = shutil.which("emu-dev-cli")
    if which_bin:
        return which_bin
    for rel in (
            ".android/bin/emu-dev-cli",
            ".local/bin/emu-dev-cli",
            ".android/emu-dev-cli/emu-dev-cli",
    ):
        candidate = home_dir / rel
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    main_py = module_file.parents[1] / "__main__.py"
    if main_py.is_file():
        return f"{sys.executable} {main_py}"
    return "emu-dev-cli"
