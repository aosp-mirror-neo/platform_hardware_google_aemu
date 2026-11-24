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
"""Pure Layer-1 user configuration loader & host-platform defaults (`:emu_core`).

Internal helper module; callers should import via `core.context`.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import logging
import os
from pathlib import Path
import platform
from types import MappingProxyType
from typing import Any

from core.errors import ExecutionError

LOGGER = logging.getLogger(__name__)

HOST_LINUX_X64 = "linux-x64"
HOST_MAC_ARM64 = "mac-arm64"
HOST_MAC_X64 = "mac-x64"
HOST_WINDOWS_X64 = "windows-x64"

ENV_CONFIG_PATH = "EMU_DEV_CLI_CONFIG_PATH"
CONFIG_ERROR_CODE_CORRUPT = "CORRUPT_CONFIG_FILE"
DEFAULT_BRANCH_MAIN_NEXT = "emu-main-next"
DEFAULT_CODESEARCH_URLS: Mapping[str, str] = MappingProxyType({
    "emu-main-next":
        ("https://source.corp.google.com/h/googleplex-android/platform/"
         "superproject/emu-main-next/+/emu-main-next:"),
    "emu-main-dev":
        ("https://source.corp.google.com/h/googleplex-android/platform/"
         "superproject/emu-main-dev/+/emu-main-dev:"),
    "git_main": ("https://source.corp.google.com/h/googleplex-android/platform/"
                 "superproject/main/+/main:"),
    "trunk-release":
        ("https://source.corp.google.com/h/googleplex-android/platform/"
         "superproject/main/+/main:"),
})
# Workspace-relative checkout directories for each Bazel repository alias, in
# lookup order. qemu-next lives in third_party/qemu (emu-main-next) and QEMU2
# lives in external/qemu (emu-main-dev).
BAZEL_REPO_DIRS: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "@goldfish//": ("hardware/generic/goldfish",),
    "@aemu//": ("hardware/google/aemu",),
    "@gfxstream//": ("hardware/google/gfxstream",),
    "@goldfish_build//": ("build/bazel",),
    "@qemu//": ("third_party/qemu", "external/qemu"),
    "@goldfish_test//": ("third_party/adt-infra",),
})


def detect_host_platform(
    system_name: str | None = None,
    machine_name: str | None = None,
) -> str:
    """Detects the canonical host platform identifier (`linux-x64`, `mac-arm64`, etc.)."""
    sys_lower = (system_name
                 if system_name is not None else platform.system()).lower()
    mach_lower = (machine_name
                  if machine_name is not None else platform.machine()).lower()
    if sys_lower == "darwin":
        return (HOST_MAC_ARM64 if mach_lower in ("arm64",
                                                 "aarch64") else HOST_MAC_X64)
    if sys_lower == "windows":
        return HOST_WINDOWS_X64
    return HOST_LINUX_X64


def empty_user_config_dict() -> dict[str, Any]:
    """Returns a fresh normalized default user config dictionary."""
    return {"source_directories": {}, "codesearch_urls": {}}


def normalize_user_config_dict(data: object) -> dict[str, Any]:
    """Normalizes parsed JSON into the canonical config dict structure."""
    if not isinstance(data, Mapping):
        raise ValueError(
            f"Expected JSON object at root, got {type(data).__name__}")
    normalized = dict(data)
    raw_dirs = normalized.get("source_directories")
    normalized["source_directories"] = (dict(raw_dirs) if isinstance(
        raw_dirs, Mapping) else {})
    raw_urls = normalized.get("codesearch_urls")
    normalized["codesearch_urls"] = (dict(raw_urls) if isinstance(
        raw_urls, Mapping) else {})
    return normalized


def resolve_user_config_path(
    config_file: str | os.PathLike[str] | None = None,
    *,
    home_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolves `emu-dev-cli.json` honoring `EMU_DEV_CLI_CONFIG_PATH`.

    When both `config_file` and `home_dir` are `None`, checks the
    `EMU_DEV_CLI_CONFIG_PATH` environment variable before falling back to
    `Path.home() / ".android" / "emu-dev-cli.json"`.
    """
    if config_file is not None:
        return Path(os.path.expanduser(os.fspath(config_file)))
    if home_dir is not None:
        base = Path(os.path.expanduser(os.fspath(home_dir)))
        return base / ".android" / "emu-dev-cli.json"
    env_path = os.environ.get(ENV_CONFIG_PATH, "").strip()
    if env_path:
        return Path(os.path.expanduser(env_path))
    return Path.home() / ".android" / "emu-dev-cli.json"


def _read_user_config_file(path: Path) -> dict[str, Any]:
    """Reads, parses, and normalizes UTF-8 (optional BOM) JSON from `path`."""
    raw_text = path.read_text(encoding="utf-8-sig")
    return normalize_user_config_dict(json.loads(raw_text))


def load_user_config_dict(
    config_path: str | os.PathLike[str],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Loads a normalized config dict, recovering from `.bak` on error.

    When `strict=True`, raises `ExecutionError` (`CORRUPT_CONFIG_FILE`) if
    `config_path` exists but cannot be parsed and no valid `.bak` backup is
    available.
    """
    primary = Path(os.fspath(config_path))
    backup = Path(f"{primary}.bak")
    if not primary.exists():
        if backup.exists():
            try:
                return _read_user_config_file(backup)
            except (OSError, ValueError, UnicodeDecodeError):
                pass
        return empty_user_config_dict()

    try:
        return _read_user_config_file(primary)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        LOGGER.warning("Failed to parse configuration file '%s' (%s).", primary,
                       exc)
        if backup.exists():
            try:
                recovered = _read_user_config_file(backup)
                LOGGER.warning("Recovered configuration from backup '%s'.",
                               backup)
                return recovered
            except (OSError, ValueError, UnicodeDecodeError) as bak_exc:
                LOGGER.warning(
                    "Backup configuration '%s' is also unreadable (%s).",
                    backup,
                    bak_exc,
                )
        if strict:
            remediation = (
                f"Fix the JSON syntax in '{primary}' or restore '{backup}' "
                "before modifying configuration.")
            raise ExecutionError(
                f"Failed to parse configuration file '{primary}': {exc}. "
                f"{remediation}",
                remediation=remediation,
                error_code=CONFIG_ERROR_CODE_CORRUPT,
            ) from exc
        return empty_user_config_dict()
