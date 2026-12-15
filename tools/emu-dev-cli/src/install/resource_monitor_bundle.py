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
"""Bundles the standalone Python resource monitor into `emu-dev-cli` releases.

Kept as plain stdlib functions (no `@dataclass`) so `emu-dev-cli update` can
import this module cleanly when loading an updated `installer.py` by path.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import logging
import os
from pathlib import Path
import shutil

LOGGER = logging.getLogger(__name__)

# Duplicated from `lib.resource_monitor` so `emu-dev-cli update` works when
# older installed processes load checkout `install/` before `lib/` is updated.
MONITOR_SCRIPT_NAME = "emulator_resource_monitor.py"
BUNDLED_MONITOR_REL_PATH: tuple[str, str] = ("tools", MONITOR_SCRIPT_NAME)
_SIBLING_MONITOR_PARTS: tuple[str, ...] = (
    "android_emulator_resource_monitor",
    "python",
    MONITOR_SCRIPT_NAME,
)
_PREFERRED_SUFFIX = "/".join(_SIBLING_MONITOR_PARTS)


def _find_in_sibling_source(src_dir: str | os.PathLike[str] | None) -> Path | None:
    """Checks `../android_emulator_resource_monitor/python/` next to `emu-dev-cli`."""
    if not src_dir:
        return None
    raw_src = Path(os.path.abspath(os.fspath(src_dir)))
    bases = dict.fromkeys((raw_src, raw_src.resolve()))
    candidates = (
        base.parents[1].joinpath(*_SIBLING_MONITOR_PARTS)
        for base in bases
        if len(base.parents) >= 2
    )
    return next((cand for cand in candidates if cand.is_file()), None)


def _walk_runfiles_dir(rf_path: str) -> Iterator[Path]:
    """Yields candidate monitor scripts inside one Bazel runfiles directory."""
    for root, _, files in os.walk(rf_path):
        if MONITOR_SCRIPT_NAME in files:
            yield Path(root) / MONITOR_SCRIPT_NAME


def _find_in_runfiles(
    runfiles_dirs: Sequence[str | os.PathLike[str]],
) -> Path | None:
    """Searches Bazel runfiles trees for `emulator_resource_monitor.py`."""
    fallback: Path | None = None
    candidates = (
        cand
        for rf_dir in runfiles_dirs
        if (rf_path := os.fspath(rf_dir)) and os.path.isdir(rf_path)
        for cand in _walk_runfiles_dir(rf_path)
        if cand.is_file()
    )
    for cand in candidates:
        if cand.as_posix().endswith(_PREFERRED_SUFFIX):
            return cand
        if fallback is None:
            fallback = cand
    return fallback


def built_runfiles_candidates(built_bin: str | os.PathLike[str]) -> list[str]:
    """Returns candidate Bazel runfiles directories for a built CLI launcher."""
    bin_path = os.fspath(built_bin)
    candidates = [bin_path + ".runfiles"]
    if bin_path.endswith("emu-dev-cli"):
        candidates.append(bin_path + "-backend.runfiles")
    elif bin_path.endswith("emu-dev-cli.exe"):
        base_bin = bin_path[:-4]
        candidates.extend(
            [
                base_bin + ".runfiles",
                base_bin + "-backend.exe.runfiles",
                base_bin + "-backend.runfiles",
            ]
        )
    return candidates


def copy_resource_monitor_to_release_lib(
    src_dir: str | os.PathLike[str] | None,
    release_lib_dir: str | os.PathLike[str],
    runfiles_dirs: Sequence[str | os.PathLike[str]] = (),
    copy_fn: Callable[[str, str], object] | None = None,
    mkdir_fn: Callable[[str], object] | None = None,
) -> str | None:
    """Copies `emulator_resource_monitor.py` into `<release_lib_dir>/tools/`.

    Prefers the sibling source tree next to `src_dir` and falls back to
    `runfiles_dirs` (matching how `perf_probe.apk` is bundled during install).
    Returns the destination path on success, or `None` when no script was found
    or copying failed.
    """
    source = _find_in_sibling_source(src_dir) or _find_in_runfiles(runfiles_dirs)
    if source is None:
        LOGGER.debug(
            "Resource monitor script '%s' not found next to '%s' or in %d runfiles root(s).",
            MONITOR_SCRIPT_NAME,
            src_dir,
            len(runfiles_dirs),
        )
        return None

    dest_path = Path(os.fspath(release_lib_dir)).joinpath(*BUNDLED_MONITOR_REL_PATH)
    writer = shutil.copy2 if copy_fn is None else copy_fn
    try:
        if mkdir_fn is None:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            mkdir_fn(str(dest_path.parent))
        if os.path.abspath(str(source)) != os.path.abspath(str(dest_path)):
            writer(str(source), str(dest_path))
    except OSError as exc:
        LOGGER.debug(
            "Failed to copy resource monitor script from '%s' to '%s': %s",
            source,
            dest_path,
            exc,
        )
        return None
    return str(dest_path)
