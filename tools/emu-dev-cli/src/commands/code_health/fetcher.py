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

"""Resolves and caches LCOV artifacts from Android Build and local ADH outputs."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import shutil
import tempfile
from typing import Any

from lib.dashboard_sidebar import utc_now_z
from lib.prebuilt_updater import fetch_ab_artifact, resolve_build_number

from .ab_history import (
    _ab_completion_time,
    _list_green_emu_builds,
    _select_representative_builds,
    _summarize_uncached_emu_build,
    collect_emu_coverage_history,
)
from .constants import (
    COVERAGE_ARTIFACT_NAME,
    DEFAULT_ADH_CACHE_DIR,
    DEFAULT_CACHE_DIR,
    DEFAULT_EMU_BRANCH,
    DEFAULT_EMU_TARGET,
    EMU_TARGET_BY_PLATFORM,
    PLATFORM_LINUX,
    REPO_EMU_MAIN_NEXT,
    REPO_STUDIO_MAIN,
    SUITE_PLAYWRIGHT,
    SUITE_UNIT,
    SUITE_VITEST,
    SUPPORTED_REPOS,
)

LOGGER = logging.getLogger(__name__)

__all__ = [
    "_ab_completion_time",
    "_list_green_emu_builds",
    "_select_representative_builds",
    "_summarize_uncached_emu_build",
    "collect_emu_coverage_history",
    "read_json_dict_safe",
    "resolve_emu_lcov_path",
    "resolve_studio_adh_lcov_path",
    "resolve_suite_lcov",
]


def read_json_dict_safe(path: Path) -> dict[str, Any]:
    """Reads a JSON object from `path`, returning `{}` if missing or malformed."""
    if not path.exists():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        LOGGER.warning("Ignoring malformed JSON metadata at '%s': %s", path, exc)
        return {}
    if not isinstance(parsed, dict):
        LOGGER.warning(
            "Ignoring non-object JSON metadata at '%s' (got %s).",
            path,
            type(parsed).__name__,
        )
        return {}
    return parsed


def _download_emu_lcov(
    *,
    resolved_bid: str,
    target: str,
    cached_lcov: Path,
    token: str | None,
) -> str:
    with tempfile.TemporaryDirectory(prefix="emu-code-health-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        err = fetch_ab_artifact(
            build_number=resolved_bid,
            ab_target=target,
            artifact=COVERAGE_ARTIFACT_NAME,
            out_dir=tmp_path,
            token=token,
        )
        downloaded = tmp_path / COVERAGE_ARTIFACT_NAME
        if err or not downloaded.exists():
            detail = err or "artifact file was not created by fetch_ab_artifact"
            raise RuntimeError(
                f"Failed to download '{COVERAGE_ARTIFACT_NAME}' from "
                f"go/ab/{resolved_bid} ({target}): {detail}. Check Android "
                "Build access ('gcert') and verify the build emitted coverage."
            )
        shutil.move(str(downloaded), str(cached_lcov))
    return _ab_completion_time(resolved_bid, target, token)


def resolve_emu_lcov_path(
    build_id: str | None = None,
    local_lcov: Path | None = None,
    branch: str = DEFAULT_EMU_BRANCH,
    target: str = DEFAULT_EMU_TARGET,
    token: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> tuple[Path, dict[str, Any]]:
    """Resolves or downloads coverage_report.dat for emu-main-next into local cache."""
    if local_lcov is not None:
        if not local_lcov.exists():
            raise FileNotFoundError(
                f"Local LCOV file was not found at '{local_lcov}'. "
                "Verify the path or omit --local-lcov to fetch from Android Build."
            )
        return local_lcov, {
            "build_id": build_id or "local",
            "branch": branch,
            "target": target,
            "completed_at": utc_now_z(),
        }

    resolved_bid = resolve_build_number(
        build_number=build_id,
        branch=branch,
        ab_target=target,
        token=token,
    )
    lcov_cache_dir = cache_dir / "lcov"
    lcov_cache_dir.mkdir(parents=True, exist_ok=True)
    cached_lcov = (
        lcov_cache_dir / f"{resolved_bid}_{target}_{COVERAGE_ARTIFACT_NAME}"
    )
    meta_file = lcov_cache_dir / f"{resolved_bid}_{target}_meta.json"

    if cached_lcov.exists() and cached_lcov.stat().st_size > 0:
        completed_at = str(read_json_dict_safe(meta_file).get("completed_at", ""))
        if not completed_at:
            completed_at = _ab_completion_time(resolved_bid, target, token)
        return cached_lcov, {
            "build_id": resolved_bid,
            "branch": branch,
            "target": target,
            "completed_at": completed_at,
        }

    completed_at = _download_emu_lcov(
        resolved_bid=resolved_bid,
        target=target,
        cached_lcov=cached_lcov,
        token=token,
    )
    meta_payload = {
        "build_id": resolved_bid,
        "branch": branch,
        "target": target,
        "completed_at": completed_at,
    }
    try:
        meta_file.write_text(json.dumps(meta_payload), encoding="utf-8")
    except OSError as exc:
        LOGGER.warning("Could not write LCOV metadata cache '%s': %s", meta_file, exc)
    return cached_lcov, meta_payload


def resolve_studio_adh_lcov_path(
    suite: str = SUITE_VITEST,
    adh_dir: Path = DEFAULT_ADH_CACHE_DIR,
    local_lcov: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Resolves local Vitest or Playwright LCOV paths for studio-main ADH."""
    meta = read_json_dict_safe(adh_dir / "adh_coverage_summary.json")
    if local_lcov is not None:
        if not local_lcov.exists():
            raise FileNotFoundError(
                f"Local LCOV file was not found at '{local_lcov}'. "
                "Verify --local-lcov or omit it to read from --adh-dir."
            )
        return local_lcov, meta

    rel_lcov = (
        "workspace/cli/android-device-hub/electron/coverage-vitest-ast/lcov.info"
        if suite == SUITE_VITEST
        else "workspace/cli/android-device-hub/electron/coverage-playwright/lcov.info"
    )
    lcov_path = adh_dir / rel_lcov
    if not lcov_path.exists():
        raise FileNotFoundError(
            f"Android Device Hub {suite} LCOV file was not found at '{lcov_path}'. "
            "Pass --local-lcov <path> or --adh-dir <dir> pointing to a studio-main coverage output."
        )
    return lcov_path, meta


def resolve_suite_lcov(
    repo: str,
    platform: str,
    suite: str,
    build_id: str | None = None,
    local_lcov: Path | None = None,
    adh_dir: Path = DEFAULT_ADH_CACHE_DIR,
    token: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> tuple[Path, dict[str, Any]]:
    """Resolves LCOV path and metadata for any supported (repo, platform, suite)."""
    if repo == REPO_EMU_MAIN_NEXT:
        if platform not in EMU_TARGET_BY_PLATFORM:
            raise RuntimeError(
                f"Code coverage is not yet collected for platform '{platform}' on '{repo}'. "
                "Currently --platform linux and --platform macos are available."
            )
        if suite != SUITE_UNIT:
            raise RuntimeError(
                f"Suite '{suite}' coverage is not collected yet on '{repo}'. "
                "Use --suite unit for emu-main-next."
            )
        return resolve_emu_lcov_path(
            build_id=build_id,
            local_lcov=local_lcov,
            target=EMU_TARGET_BY_PLATFORM[platform],
            token=token,
            cache_dir=cache_dir,
        )

    if repo == REPO_STUDIO_MAIN:
        if platform != PLATFORM_LINUX:
            raise RuntimeError(
                f"Code coverage is not yet collected for platform '{platform}' on '{repo}'. "
                "Currently only --platform linux is available."
            )
        if suite not in (SUITE_VITEST, SUITE_PLAYWRIGHT):
            raise RuntimeError(
                f"Suite '{suite}' is not supported on '{repo}'. "
                "Use --suite vitest or --suite playwright."
            )
        return resolve_studio_adh_lcov_path(
            suite=suite, adh_dir=adh_dir, local_lcov=local_lcov
        )

    supported = ", ".join(SUPPORTED_REPOS)
    raise ValueError(
        f"Unsupported repository '{repo}'. Pass --repo with one of: {supported}."
    )
