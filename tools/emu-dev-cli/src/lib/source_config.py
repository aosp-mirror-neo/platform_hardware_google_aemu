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
"""Layer-2 persistence and query API for `emu-dev-cli.json` configuration."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import logging
import os
from pathlib import Path
from types import MappingProxyType
from typing import Any

from core.context import DEFAULT_BRANCH_MAIN_NEXT, DEFAULT_CODESEARCH_URLS
from core.errors import ExecutionError
from lib.path_utils import atomic_write_text

LOGGER = logging.getLogger(__name__)

# TODO(b/485291270): Remove ImportError fallback once installed pre-CL
# `emu-dev-cli update` binaries have rolled past this CL.
try:
    from core.context import (
        BAZEL_REPO_DIRS,
        ENV_CONFIG_PATH,
        load_user_config_dict,
        normalize_user_config_dict,
        resolve_user_config_path,
    )
except ImportError:
    ENV_CONFIG_PATH = "EMU_DEV_CLI_CONFIG_PATH"
    BAZEL_REPO_DIRS = MappingProxyType({
        "@goldfish//": ("hardware/generic/goldfish",),
        "@aemu//": ("hardware/google/aemu",),
        "@gfxstream//": ("hardware/google/gfxstream",),
        "@goldfish_build//": ("build/bazel",),
        "@qemu//": ("third_party/qemu", "external/qemu"),
        "@goldfish_test//": ("third_party/adt-infra",),
    })

    def normalize_user_config_dict(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            raise ValueError(
                f"Expected JSON object at root, got {type(raw).__name__}")
        normalized = dict(raw)
        sd = normalized.get("source_directories")
        normalized["source_directories"] = (dict(sd)
                                            if isinstance(sd, Mapping) else {})
        cu = normalized.get("codesearch_urls")
        normalized["codesearch_urls"] = (dict(cu)
                                         if isinstance(cu, Mapping) else {})
        return normalized

    def resolve_user_config_path(
        config_file: str | os.PathLike[str] | None = None,
        *,
        home_dir: str | os.PathLike[str] | None = None,
    ) -> Path:
        if config_file is not None:
            return Path(os.path.expanduser(os.fspath(config_file)))
        if home_dir is not None:
            return (Path(os.path.expanduser(os.fspath(home_dir))) / ".android" /
                    "emu-dev-cli.json")
        env_path = os.environ.get(ENV_CONFIG_PATH, "").strip()
        if env_path:
            return Path(os.path.expanduser(env_path))
        return Path.home() / ".android" / "emu-dev-cli.json"

    def load_user_config_dict(
        config_path: str | os.PathLike[str],
        *,
        strict: bool = False,
    ) -> dict[str, Any]:
        primary = Path(os.fspath(config_path))
        backup = Path(f"{primary}.bak")
        if not primary.exists():
            if backup.exists():
                try:
                    return normalize_user_config_dict(
                        json.loads(backup.read_text(encoding="utf-8-sig")))
                except (OSError, ValueError, UnicodeDecodeError):
                    pass
            return {"source_directories": {}, "codesearch_urls": {}}
        try:
            return normalize_user_config_dict(
                json.loads(primary.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            LOGGER.warning(
                "Failed to parse configuration file '%s' (%s).",
                primary,
                exc,
            )
            if backup.exists():
                try:
                    recovered = normalize_user_config_dict(
                        json.loads(backup.read_text(encoding="utf-8-sig")))
                    LOGGER.warning(
                        "Recovered configuration from backup '%s'.",
                        backup,
                    )
                    return recovered
                except (OSError, ValueError, UnicodeDecodeError) as bak_exc:
                    LOGGER.warning(
                        "Backup configuration '%s' is also unreadable (%s).",
                        backup,
                        bak_exc,
                    )
            if strict:
                remediation = (
                    f"Fix the JSON syntax in '{primary}' or restore "
                    f"'{backup}' before modifying configuration."
                )
                raise ExecutionError(
                    f"Failed to parse configuration file '{primary}': {exc}. "
                    f"{remediation}",
                    remediation=remediation,
                    error_code="CORRUPT_CONFIG_FILE",
                ) from exc
            return {"source_directories": {}, "codesearch_urls": {}}

PathLike = str | os.PathLike[str]
TextWriter = Callable[[Path, str], None]

DEFAULT_BRANCHES: tuple[str, ...] = ("emu-main-dev", "emu-main-next",
                                     "git_main", "trunk-release")
DEFAULT_CONFIG_PATH: str = os.path.expanduser("~/.android/emu-dev-cli.json")
CONFIG_FILE_PATH: str = DEFAULT_CONFIG_PATH
_MAX_ANCESTOR_SEARCH_DEPTH: int = 7


def resolve_config_file_path(config_path: PathLike | None = None,
                             *,
                             home_dir: PathLike | None = None) -> Path:
    """Resolves the active `emu-dev-cli.json` path."""
    if config_path is not None or home_dir is not None:
        return resolve_user_config_path(config_path, home_dir=home_dir)
    if CONFIG_FILE_PATH != DEFAULT_CONFIG_PATH:
        return resolve_user_config_path(CONFIG_FILE_PATH)
    return resolve_user_config_path()


def load_config(strict: bool = False,
                *,
                config_path: PathLike | None = None,
                home_dir: PathLike | None = None) -> dict[str, Any]:
    """Loads `emu-dev-cli.json`, falling back to `.bak` on corruption."""
    resolved = resolve_config_file_path(config_path, home_dir=home_dir)
    return load_user_config_dict(resolved, strict=strict)


def _json_default(obj: Any) -> Any:
    """Serializes read-only Mapping values (e.g. MappingProxyType) as dicts."""
    if isinstance(obj, Mapping):
        return dict(obj)
    raise TypeError(
        f"Object of type {type(obj).__name__} is not JSON serializable")


def save_config(config_data: Mapping[str, Any],
                *,
                config_path: PathLike | None = None,
                home_dir: PathLike | None = None,
                text_writer: TextWriter = atomic_write_text) -> None:
    """Atomically writes `config_data` after backing up prior valid state."""
    payload = json.dumps(
        dict(config_data),
        indent=2,
        ensure_ascii=False,
        default=_json_default,
    )
    resolved = resolve_config_file_path(config_path, home_dir=home_dir)
    backup_path = Path(f"{resolved}.bak")
    if resolved.is_file():
        try:
            prior_text = resolved.read_text(encoding="utf-8-sig")
            normalize_user_config_dict(json.loads(prior_text))
            text_writer(backup_path, prior_text)
        except (ValueError, UnicodeDecodeError) as exc:
            LOGGER.debug(
                "Skipping backup of corrupt config '%s': %s",
                resolved,
                exc,
            )
        except OSError as exc:
            LOGGER.warning(
                "Failed to back up '%s' to '%s' (%s); proceeding to write "
                "primary configuration.",
                resolved,
                backup_path,
                exc,
            )

    text_writer(resolved, payload + "\n")


def get_source_directory(branch_name: str,
                         *,
                         config_path: PathLike | None = None,
                         home_dir: PathLike | None = None) -> str | None:
    """Returns the configured local source directory for `branch_name`."""
    config = load_config(config_path=config_path, home_dir=home_dir)
    value = config.get("source_directories", {}).get(branch_name)
    return str(value) if value else None


def set_source_directory(branch_name: str,
                         source_path: PathLike,
                         *,
                         config_path: PathLike | None = None,
                         home_dir: PathLike | None = None,
                         text_writer: TextWriter = atomic_write_text) -> str:
    """Maps `branch_name` to `source_path` and persists it atomically."""
    config = load_config(strict=True,
                         config_path=config_path,
                         home_dir=home_dir)
    abs_path = os.path.abspath(os.path.expanduser(os.fspath(source_path)))
    config.setdefault("source_directories", {})[branch_name] = abs_path
    save_config(config,
                config_path=config_path,
                home_dir=home_dir,
                text_writer=text_writer)
    return abs_path


def get_codesearch_url_prefix(branch_name: str = DEFAULT_BRANCH_MAIN_NEXT,
                              *,
                              config_path: PathLike | None = None,
                              home_dir: PathLike | None = None) -> str:
    """Returns the Code Search URL prefix for `branch_name`."""
    config = load_config(config_path=config_path, home_dir=home_dir)
    value = config.get("codesearch_urls", {}).get(branch_name)
    if value:
        return str(value)
    return DEFAULT_CODESEARCH_URLS.get(
        branch_name, DEFAULT_CODESEARCH_URLS[DEFAULT_BRANCH_MAIN_NEXT])


def set_codesearch_url_prefix(
        branch_name: str,
        url_prefix: str,
        *,
        config_path: PathLike | None = None,
        home_dir: PathLike | None = None,
        text_writer: TextWriter = atomic_write_text) -> str:
    """Persists a custom Code Search URL prefix for `branch_name`."""
    config = load_config(strict=True,
                         config_path=config_path,
                         home_dir=home_dir)
    config.setdefault("codesearch_urls", {})[branch_name] = url_prefix
    save_config(config,
                config_path=config_path,
                home_dir=home_dir,
                text_writer=text_writer)
    return url_prefix


def ensure_codesearch_urls_config(
        *,
        config_path: PathLike | None = None,
        home_dir: PathLike | None = None,
        text_writer: TextWriter = atomic_write_text) -> dict[str, str]:
    """Ensures default `codesearch_urls` without wiping corrupt configs."""
    resolved = resolve_config_file_path(config_path, home_dir=home_dir)
    try:
        config = load_config(strict=True, config_path=resolved)
    except ExecutionError as exc:
        LOGGER.warning(
            "Skipping codesearch_urls refresh for corrupt config: %s", exc)
        return dict(DEFAULT_CODESEARCH_URLS)

    desired_urls = dict(DEFAULT_CODESEARCH_URLS)
    if config.get("codesearch_urls") != desired_urls or not resolved.exists():
        config["codesearch_urls"] = desired_urls
        save_config(config, config_path=resolved, text_writer=text_writer)
    return dict(config["codesearch_urls"])


def build_codesearch_url(relative_path: str,
                         branch_name: str = DEFAULT_BRANCH_MAIN_NEXT,
                         *,
                         config_path: PathLike | None = None,
                         home_dir: PathLike | None = None) -> str:
    """Builds a full Code Search URL for `relative_path` on `branch_name`."""
    prefix = get_codesearch_url_prefix(branch_name,
                                       config_path=config_path,
                                       home_dir=home_dir)
    if not prefix.endswith((":", "/")):
        prefix += ":"
    return f"{prefix}{relative_path}"


def get_all_source_directories(*,
                               config_path: PathLike | None = None,
                               home_dir: PathLike | None = None,
                               start_dir: PathLike | None = None) -> list[str]:
    """Returns deduplicated registered and ancestor workspace root paths."""
    config = load_config(config_path=config_path, home_dir=home_dir)
    source_dirs = config.get("source_directories", {})
    dirs: list[str] = []

    for path in source_dirs.values():
        if isinstance(
                path,
                str) and path and os.path.isdir(path) and path not in dirs:
            dirs.append(path)

    base = os.getcwd() if start_dir is None else os.fspath(start_dir)
    curr = os.path.abspath(base)
    for _ in range(_MAX_ANCESTOR_SEARCH_DEPTH):
        if os.path.isdir(curr) and curr not in dirs:
            if (os.path.exists(os.path.join(curr, "hardware")) or
                    os.path.exists(os.path.join(curr, "third_party"))):
                dirs.append(curr)
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent

    return dirs


def find_file_in_source_directories(
        relative_path: PathLike,
        *,
        config_path: PathLike | None = None,
        home_dir: PathLike | None = None,
        start_dir: PathLike | None = None) -> str | None:
    """Finds `relative_path` in registered source dirs or workspace roots."""
    rel = os.fspath(relative_path)
    for src_dir in get_all_source_directories(config_path=config_path,
                                              home_dir=home_dir,
                                              start_dir=start_dir):
        candidate = os.path.join(src_dir, rel)
        if os.path.exists(candidate):
            return candidate
    return None


__all__ = [
    "BAZEL_REPO_DIRS", "CONFIG_FILE_PATH", "DEFAULT_BRANCHES",
    "DEFAULT_BRANCH_MAIN_NEXT", "DEFAULT_CODESEARCH_URLS",
    "DEFAULT_CONFIG_PATH", "ENV_CONFIG_PATH", "build_codesearch_url",
    "ensure_codesearch_urls_config", "find_file_in_source_directories",
    "get_all_source_directories", "get_codesearch_url_prefix",
    "get_source_directory", "load_config", "resolve_config_file_path",
    "save_config", "set_codesearch_url_prefix", "set_source_directory"
]
