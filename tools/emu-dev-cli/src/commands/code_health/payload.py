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

"""Builds go/aemu-code-health dashboard payloads and uploads HTML to GCS."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from core.errors import AuthError, EmuCliError
from lib.dashboard_sidebar import upload_gcs_object, utc_now_z

from .ab_history import collect_emu_coverage_history
from .constants import (
    DEFAULT_ADH_CACHE_DIR,
    DEFAULT_CACHE_DIR,
    DEFAULT_EMU_LINUX_TARGET,
    DEFAULT_EMU_MACOS_TARGET,
    DEFAULT_GCS_BUCKET,
    DEFAULT_GCS_OBJECT,
    DEFAULT_HISTORY_LIMIT,
    EMU_MACOS_UNIT_TRUST_INFO,
    EMU_UNIT_TRUST_INFO,
    PLATFORM_LINUX,
    PLATFORM_MACOS,
    REPO_EMU_MAIN_NEXT,
    REPO_STUDIO_MAIN,
    SIDEBAR_NAV_PAGES,
    STUDIO_PLAYWRIGHT_TRUST_INFO,
    STUDIO_VITEST_TRUST_INFO,
    SUITE_PLAYWRIGHT,
    SUITE_UNIT,
    SUITE_VITEST,
)
from .fetcher import read_json_dict_safe, resolve_emu_lcov_path
from .lcov_parser import normalize_adh_path, normalize_emu_path, parse_lcov
from .lcov_rollup import summarize_lcov_for_history

LOGGER = logging.getLogger(__name__)


def _build_emu_platform_payload(
    platform: str,
    build_id: str | None,
    local_lcov: Path | None,
    token: str | None,
    cache_dir: Path,
    history_limit: int,
    upload_history_gcs: bool,
    gcs_bucket: str,
    pending_on_artifact_error: bool = False,
) -> dict[str, Any]:
    """Resolves LCOV and history for a single emu-main-next platform.

    With `pending_on_artifact_error`, a missing or unreadable coverage artifact
    marks the platform pending; auth, history and upload failures still raise.
    """
    is_macos = platform == PLATFORM_MACOS
    target = (
        DEFAULT_EMU_MACOS_TARGET if is_macos else DEFAULT_EMU_LINUX_TARGET
    )
    trust_info = (
        EMU_MACOS_UNIT_TRUST_INFO if is_macos else EMU_UNIT_TRUST_INFO
    )
    suite_pill = "238 suites" if is_macos else "244 suites"

    try:
        emu_lcov, emu_meta = resolve_emu_lcov_path(
            build_id=build_id,
            local_lcov=local_lcov,
            target=target,
            token=token,
            cache_dir=cache_dir,
        )
        emu_files = parse_lcov(emu_lcov, normalize_emu_path)
    except AuthError:
        raise
    except (EmuCliError, RuntimeError, OSError, ValueError) as exc:
        if not pending_on_artifact_error:
            raise
        label = "macOS" if is_macos else "Linux"
        LOGGER.warning("Marking %s coverage pending: %s", label, exc)
        return {
            "status": "pending",
            "message": f"{label} coverage artifact could not be loaded: {exc}",
        }
    current_hist_entry = summarize_lcov_for_history(
        emu_files,
        build_id=str(emu_meta["build_id"]),
        completed_at=emu_meta.get("completed_at", ""),
    )
    if local_lcov is not None:
        emu_history = [current_hist_entry]
    else:
        emu_history = collect_emu_coverage_history(
            limit=history_limit,
            target=target,
            current_entry=current_hist_entry,
            token=token,
            cache_dir=cache_dir,
            upload_gcs=upload_history_gcs,
            gcs_bucket=gcs_bucket,
        )

    return {
        "status": "ready",
        "build_id": emu_meta["build_id"],
        "branch": REPO_EMU_MAIN_NEXT,
        "target": emu_meta["target"],
        "completed_at": emu_meta["completed_at"],
        "suites": {
            SUITE_UNIT: {
                "status": "ready",
                "label": "Unit Tests",
                "pill": suite_pill,
                "files": emu_files,
                "history": emu_history,
                "trust": trust_info,
            },
            "e2e": {
                "status": "pending",
                "label": "E2E Tests",
                "pill": "Not collected",
                "title": "E2E Test Coverage Not Collected Yet",
                "message": (
                    "The 'ETS Integration Tests' stage (@goldfish_test//ets:postsubmit and "
                    "@goldfish_test//xts:postsubmit) currently runs 'bazel test' against the "
                    "stripped @goldfish//emulator:release package, so it does not emit C++ coverage "
                    "profiles. Everything shown under 'Unit Tests' comes strictly from unit tests."
                ),
                "files": [],
            },
        },
    }


def _build_studio_linux_payload(
    adh_dir: Path, adh_meta: dict[str, Any]
) -> dict[str, Any]:
    vitest_lcov = (
        adh_dir
        / "workspace/cli/android-device-hub/electron/coverage-vitest-ast/lcov.info"
    )
    playwright_lcov = (
        adh_dir
        / "workspace/cli/android-device-hub/electron/coverage-playwright/lcov.info"
    )
    vitest_files = (
        parse_lcov(vitest_lcov, normalize_adh_path)
        if vitest_lcov.exists()
        else []
    )
    playwright_files = (
        parse_lcov(playwright_lcov, normalize_adh_path)
        if playwright_lcov.exists()
        else []
    )

    status = "ready" if (vitest_files or playwright_files) else "pending"
    studio_linux: dict[str, Any] = {
        "status": status,
        "suites": {
            SUITE_VITEST: {
                "status": "ready" if vitest_files else "pending",
                "label": "Vitest (Unit)",
                "pill": "53 suites",
                "files": vitest_files,
                "trust": STUDIO_VITEST_TRUST_INFO,
            },
            SUITE_PLAYWRIGHT: {
                "status": "ready" if playwright_files else "pending",
                "label": "Playwright (E2E)",
                "pill": "3 suites",
                "files": playwright_files,
                "trust": STUDIO_PLAYWRIGHT_TRUST_INFO,
            },
        },
    }
    if isinstance(adh_meta.get("pass_rate_trend"), dict):
        studio_linux["pass_rate_trend"] = adh_meta["pass_rate_trend"]
    if status == "pending":
        studio_linux["message"] = (
            "Android Device Hub LCOV files were not found in the local cache directory."
        )
    return studio_linux


def build_dashboard_payload(
    build_id: str | None = None,
    local_lcov: Path | None = None,
    adh_dir: Path = DEFAULT_ADH_CACHE_DIR,
    token: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    history_limit: int = DEFAULT_HISTORY_LIMIT,
    upload_history_gcs: bool = False,
    gcs_bucket: str = DEFAULT_GCS_BUCKET,
    macos_build_id: str | None = None,
    macos_local_lcov: Path | None = None,
) -> dict[str, Any]:
    """Builds the complete JSON payload embedded in the static go/aemu-code-health page."""
    emu_linux = _build_emu_platform_payload(
        platform=PLATFORM_LINUX,
        build_id=build_id,
        local_lcov=local_lcov,
        token=token,
        cache_dir=cache_dir,
        history_limit=history_limit,
        upload_history_gcs=upload_history_gcs,
        gcs_bucket=gcs_bucket,
    )

    emu_macos = _build_emu_platform_payload(
        platform=PLATFORM_MACOS,
        build_id=macos_build_id,
        local_lcov=macos_local_lcov,
        token=token,
        cache_dir=cache_dir,
        history_limit=history_limit,
        upload_history_gcs=upload_history_gcs,
        gcs_bucket=gcs_bucket,
        pending_on_artifact_error=True,
    )

    adh_meta = read_json_dict_safe(adh_dir / "adh_coverage_summary.json")
    studio_linux = _build_studio_linux_payload(adh_dir, adh_meta)

    return {
        "generated_at": utc_now_z(),
        "current_page": "code-health",
        "nav_pages": list(SIDEBAR_NAV_PAGES),
        "repos": {
            REPO_EMU_MAIN_NEXT: {
                "label": REPO_EMU_MAIN_NEXT,
                "platforms": {
                    "linux": emu_linux,
                    "macos": emu_macos,
                    "windows": {
                        "status": "pending",
                        "message": (
                            "Windows Clang (windows_clang) coverage toolchain wiring "
                            "is pending on emu-main-next postsubmit builds."
                        ),
                    },
                },
            },
            REPO_STUDIO_MAIN: {
                "label": REPO_STUDIO_MAIN,
                "commit_short_sha": adh_meta.get("commit_short_sha", "HEAD"),
                "commit_sha": adh_meta.get("commit_sha", ""),
                "commit_time": adh_meta.get("commit_time", ""),
                "generated_at": adh_meta.get("generated_at", ""),
                "platforms": {
                    "linux": studio_linux,
                    "macos": {
                        "status": "pending",
                        "message": (
                            "Android Device Hub coverage is currently collected "
                            "on Linux (studio-linux). macOS coverage is pending."
                        ),
                    },
                    "windows": {
                        "status": "pending",
                        "message": (
                            "Android Device Hub coverage is currently collected "
                            "on Linux (studio-linux). Windows coverage is pending."
                        ),
                    },
                },
            },
        },
    }


def upload_html_to_gcs(
    html_path: Path,
    bucket: str = DEFAULT_GCS_BUCKET,
    object_name: str = DEFAULT_GCS_OBJECT,
    token: str | None = None,
) -> str:
    """Uploads generated HTML file to Google Cloud Storage via JSON API."""
    return upload_gcs_object(
        data=html_path.read_bytes(),
        gcs_object_name=object_name,
        content_type="text/html; charset=utf-8",
        bucket=bucket,
        token=token,
    )
