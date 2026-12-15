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

"""Named constants and static trust metadata for emu-dev-cli code-health."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lib.dashboard_sidebar import SIDEBAR_NAV_PAGES

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "emu-dev-cli" / "code-health"
DEFAULT_ADH_CACHE_DIR = Path.home() / ".cache" / "adh-coverage"

DEFAULT_GCS_BUCKET = "android-devtools-emulator-archive"
DEFAULT_GCS_OBJECT = "code-health/index.html"
DEFAULT_GCS_HISTORY_OBJECT = "code-health/emu_coverage_history.json"
DEFAULT_GCS_MACOS_HISTORY_OBJECT = "code-health/emu_macos_coverage_history.json"

DEFAULT_EMU_BRANCH = "git_emu-main-next"
DEFAULT_EMU_LINUX_TARGET = "emulator_linux_x64"
DEFAULT_EMU_MACOS_TARGET = "emulator_mac_aarch64"
DEFAULT_EMU_TARGET = DEFAULT_EMU_LINUX_TARGET
COVERAGE_ARTIFACT_NAME = "coverage_report.dat"
MIN_EMU_COVERAGE_BUILD_ID = 16638344
MIN_EMU_MACOS_COVERAGE_BUILD_ID = 16673459
DEFAULT_HISTORY_LIMIT = 50

REPO_EMU_MAIN_NEXT = "emu-main-next"
REPO_STUDIO_MAIN = "studio-main"
SUPPORTED_REPOS = (REPO_EMU_MAIN_NEXT, REPO_STUDIO_MAIN)

PLATFORM_LINUX = "linux"
PLATFORM_MACOS = "macos"
PLATFORM_WINDOWS = "windows"
SUPPORTED_PLATFORMS = (PLATFORM_LINUX, PLATFORM_MACOS, PLATFORM_WINDOWS)

EMU_TARGET_BY_PLATFORM: dict[str, str] = {
    PLATFORM_LINUX: DEFAULT_EMU_LINUX_TARGET,
    PLATFORM_MACOS: DEFAULT_EMU_MACOS_TARGET,
}

MIN_EMU_COVERAGE_BUILD_ID_BY_PLATFORM: dict[str, int] = {
    PLATFORM_LINUX: MIN_EMU_COVERAGE_BUILD_ID,
    PLATFORM_MACOS: MIN_EMU_MACOS_COVERAGE_BUILD_ID,
}

GCS_HISTORY_OBJECT_BY_PLATFORM: dict[str, str] = {
    PLATFORM_LINUX: DEFAULT_GCS_HISTORY_OBJECT,
    PLATFORM_MACOS: DEFAULT_GCS_MACOS_HISTORY_OBJECT,
}

SUITE_UNIT = "unit"
SUITE_E2E = "e2e"
SUITE_VITEST = "vitest"
SUITE_PLAYWRIGHT = "playwright"
SUPPORTED_SUITES = (SUITE_UNIT, SUITE_E2E, SUITE_VITEST, SUITE_PLAYWRIGHT)

DEFAULT_SUITE_BY_REPO: dict[str, str] = {
    REPO_EMU_MAIN_NEXT: SUITE_UNIT,
    REPO_STUDIO_MAIN: SUITE_VITEST,
}

EMU_UNIT_TRUST_INFO: dict[str, Any] = {
    "heading": "Unit Tests Coverage",
    "stage_badge": "Stage: Fast-Fail Unit Tests",
    "summary_badge": "244 unit test suites ran · 0 E2E tests included",
    "command": (
        "bazel coverage \\\n"
        "  --config=release --config=debug_symbols --config=ci --config=dynamic \\\n"
        "  --features=-thin_lto --build_tests_only --test_tag_filters=-tidy-test \\\n"
        "  --combined_report=lcov --experimental_use_llvm_covmap --experimental_generate_llvm_lcov \\\n"
        "  --instrumentation_filter='//emulator[/:],@goldfish//emulator[/:],//common[/:],//host[/:]' \\\n"
        "  -- @goldfish//... -@goldfish//:clang_tidy_report \\\n"
        "     @gfxstream//:gfxstream_unit_tests @goldfish//emulator:external_unit_tests"
    ),
    "command_notes": [
        {
            "label": "Pipeline stage",
            "text": "UnitTestStage in tools/buildSrc/servers/pipeline/stages.py (runs on Linux postsubmit builds).",
            "url": "https://android.googlesource.com/platform/tools/buildSrc/+/refs/heads/emu-main-next/servers/pipeline/stages.py",
        },
        {
            "label": "Coverage flags",
            "text": "Defined in build/bazel/toplevel.bazelrc (--combined_report=lcov, --instrumentation_filter).",
            "url": "https://android.googlesource.com/platform/build/bazel/+/refs/heads/emu-main-next/toplevel.bazelrc",
        },
        {
            "label": "Tests included",
            "text": "219 unit test targets in @goldfish//... and 25 unit test targets in @gfxstream//:gfxstream_unit_tests (with ANGLE GLES + Lavapipe software Vulkan).",
            "url": "",
        },
    ],
    "excluded_groups": [
        {
            "title": "@aemu unit tests (20 targets excluded)",
            "detail": (
                "@aemu//... is not passed to UnitTestStage, and @aemu (//base, //host-common) is not in "
                "--instrumentation_filter yet. Excludes @aemu//base:aemu-base_unittests, "
                "@aemu//base:event-support-test, @aemu//host-common:aemu-host-logging_unittests, "
                "@aemu//windows:dirent_test, 2 benchmarks, and 14 Python tests."
            ),
        },
        {
            "title": "Excluded @gfxstream tests (2 targets not in gfxstream_unit_tests)",
            "detail": (
                "Omitted from @gfxstream//:gfxstream_unit_tests: //tests/end2end:gfxstream_end2end_tests "
                "and //host:gfxstream_virtio_gpu_resource_tests (the 5 previously disabled GLES/Vulkan "
                "unit tests were enabled in #16665335 via ANGLE + Lavapipe)."
            ),
        },
        {
            "title": "Windows & macOS @goldfish C++ unit tests (8 targets excluded on Linux)",
            "detail": (
                "Filtered out on Linux via target_compatible_with: whpx_test, win32_utils_test, "
                "win32_security_test, mf_video_encoder_h264_test, mf_hardware_test, "
                "codec_factories_mac_test, videotoolbox_hardware_test, and codec_factories_dylib_test."
            ),
        },
        {
            "title": "Manual & Python @goldfish tests (11 targets excluded from LCOV)",
            "detail": (
                "3 manual-tagged tests (buganizer_e2e_test, release_zip_test, release_zip_internal_test) "
                "are skipped by @goldfish//..., and 8 py_test targets (symbol_verification_test, "
                "advisor_test, buganizer_test, gen_breadcrumb_metadata_test, process_monitor_test, "
                "emulator_lib_test, symbol_zipper_test, upload_fishtank_test) run without emitting C++ LCOV."
            ),
        },
        {
            "title": "Third-party tests & zero-test directories",
            "detail": (
                "@goldfish//emulator:external_unit_tests (@boringssl, @crashpad, @ffmpeg, @libsrtp2) run "
                "outside --instrumentation_filter. Directories with zero unit tests (e.g. "
                "emulator/plugin/battery, emulator/launcher/mksdcard, gfxstream/host/gl) are skipped by "
                "--build_tests_only. Files showing '—' (0 / 0) were compiled as library dependencies "
                "but never linked into an executed test binary."
            ),
        },
    ],
}

EMU_MACOS_UNIT_TRUST_INFO: dict[str, Any] = {
    "heading": "Unit Tests Coverage (macOS arm64)",
    "stage_badge": "Stage: Fast-Fail Unit Tests (emulator_mac_aarch64)",
    "summary_badge": "238 unit test suites ran · 0 E2E tests included",
    "command": (
        "bazel coverage \\\n"
        "  --config=release --config=debug_symbols --config=ci --config=dynamic \\\n"
        "  --features=-thin_lto --build_tests_only --test_tag_filters=-tidy-test \\\n"
        "  --combined_report=lcov --experimental_use_llvm_covmap --experimental_generate_llvm_lcov \\\n"
        "  --instrumentation_filter='//emulator[/:],@goldfish//emulator[/:],//common[/:],//host[/:]' \\\n"
        "  -- @goldfish//... -@goldfish//:clang_tidy_report \\\n"
        "     @goldfish//emulator:external_unit_tests"
    ),
    "command_notes": [
        {
            "label": "Pipeline stage",
            "text": "UnitTestStage in tools/buildSrc/servers/pipeline/stages.py (runs on macOS arm64 postsubmit builds since #16673459).",
            "url": "https://android.googlesource.com/platform/tools/buildSrc/+/refs/heads/emu-main-next/servers/pipeline/stages.py",
        },
        {
            "label": "Toolchain & flags",
            "text": "mac_clang toolchain in build/bazel/toolchains/cc/mac_clang/ (llvm-profdata + llvm-cov with -fprofile-instr-generate -fcoverage-mapping -fcoverage-compilation-dir=.).",
            "url": "https://android.googlesource.com/platform/build/bazel/+/refs/heads/emu-main-next/toolchains/cc/mac_clang/features.bzl",
        },
        {
            "label": "Tests included",
            "text": "213 unit test targets in @goldfish//... (including macOS-specific codec_factories_mac_test, codec_factories_dylib_test, and videotoolbox_hardware_test) and 25 unit test targets in @gfxstream//:gfxstream_unit_tests (pulled in via @goldfish//emulator:gfxstream_unit_tests).",
            "url": "",
        },
    ],
    "excluded_groups": [
        {
            "title": "@aemu unit tests (20 targets excluded)",
            "detail": (
                "@aemu//... is not passed to UnitTestStage, and @aemu (//base, //host-common) is not in "
                "--instrumentation_filter yet. Excludes @aemu//base:aemu-base_unittests, "
                "@aemu//base:event-support-test, @aemu//host-common:aemu-host-logging_unittests, "
                "@aemu//windows:dirent_test, 2 benchmarks, and 14 Python tests."
            ),
        },
        {
            "title": "Excluded @gfxstream tests (2 targets not in gfxstream_unit_tests)",
            "detail": (
                "Omitted from @gfxstream//:gfxstream_unit_tests: //tests/end2end:gfxstream_end2end_tests "
                "and //host:gfxstream_virtio_gpu_resource_tests."
            ),
        },
        {
            "title": "Windows & Linux/x86_64 @goldfish C++ unit tests (14 targets excluded on macOS arm64)",
            "detail": (
                "Filtered out on macOS arm64 via target_compatible_with: 5 Windows tests (whpx_test, "
                "win32_utils_test, win32_security_test, mf_video_encoder_h264_test, mf_hardware_test) "
                "and 9 Linux/x86_64 tests (crash_generator_test, x86_cpuid_test, codec_factories_linux_test, "
                "nvenc_hardware_test, nvenc_loader_test, nvenc_video_encoder_test, vaapi_hardware_test, "
                "vaapi_loader_test, vaapi_video_encoder_test)."
            ),
        },
        {
            "title": "Manual & Python @goldfish tests (11 targets excluded from LCOV)",
            "detail": (
                "3 manual-tagged tests (buganizer_e2e_test, release_zip_test, release_zip_internal_test) "
                "are skipped by @goldfish//..., and 8 py_test targets run without emitting C++ LCOV."
            ),
        },
        {
            "title": "Third-party tests & zero-test directories",
            "detail": (
                "@goldfish//emulator:external_unit_tests (@boringssl, @crashpad, @ffmpeg, @libsrtp2) run "
                "outside --instrumentation_filter. Directories with zero unit tests (e.g. "
                "emulator/plugin/battery, emulator/launcher/mksdcard, gfxstream/host/gl) are skipped by "
                "--build_tests_only."
            ),
        },
    ],
}

STUDIO_VITEST_TRUST_INFO: dict[str, Any] = {
    "heading": "Vitest Unit Tests Coverage",
    "stage_badge": "Target: //tools/vendor/google/cli/android-device-hub/electron:test",
    "summary_badge": "53 unit test suites (194 tests) · 0 E2E tests included",
    "command": (
        "bazel test //tools/vendor/google/cli/android-device-hub/electron:test\n"
        "# Under the hood (AST-aware V8 coverage):\n"
        "pnpm test --coverage --coverage.experimentalAstAwareRemapping=true"
    ),
    "command_notes": [
        {
            "label": "Runner",
            "text": "Vitest unit test runner with ast-v8-to-istanbul remapping on studio-main.",
            "url": "",
        },
        {
            "label": "Scope",
            "text": "Covers 82 production TypeScript/TSX source files under cli/android-device-hub/electron/src/.",
            "url": "",
        },
    ],
    "excluded_groups": [
        {
            "title": "Playwright Electron E2E tests (:e2e_test)",
            "detail": (
                "Kept strictly separate from unit test coverage. Switch to the 'Playwright (E2E)' "
                "suite tab above to view E2E coverage (3 suites / 13 tests)."
            ),
        },
        {
            "title": "Packaging verification test (:package_test)",
            "detail": (
                "Tests the packaged Electron binary bundle rather than unit-level source modules."
            ),
        },
    ],
}

STUDIO_PLAYWRIGHT_TRUST_INFO: dict[str, Any] = {
    "heading": "Playwright E2E Tests Coverage",
    "stage_badge": "Target: //tools/vendor/google/cli/android-device-hub/electron:e2e_test",
    "summary_badge": "3 E2E test suites (13 tests) · 0 unit tests included",
    "command": (
        "bazel test //tools/vendor/google/cli/android-device-hub/electron:e2e_test\n"
        "# Under the hood:\n"
        "NODE_V8_COVERAGE=<dir> pnpm exec playwright test"
    ),
    "command_notes": [
        {
            "label": "Runner",
            "text": "Playwright Electron E2E runner collecting main-process NODE_V8_COVERAGE and renderer CDP Profiler.takePreciseCoverage.",
            "url": "",
        },
        {
            "label": "Scope",
            "text": "Covers 82 production TypeScript/TSX source files under cli/android-device-hub/electron/src/.",
            "url": "",
        },
    ],
    "excluded_groups": [
        {
            "title": "Vitest unit tests (:test)",
            "detail": (
                "Kept strictly separate from E2E test coverage. Switch to the 'Vitest (Unit)' "
                "suite tab above to view unit test coverage (53 suites / 194 tests)."
            ),
        },
    ],
}

TRUST_INFO_BY_SUITE: dict[tuple[str, str], dict[str, Any]] = {
    (REPO_EMU_MAIN_NEXT, SUITE_UNIT): EMU_UNIT_TRUST_INFO,
    (REPO_STUDIO_MAIN, SUITE_VITEST): STUDIO_VITEST_TRUST_INFO,
    (REPO_STUDIO_MAIN, SUITE_PLAYWRIGHT): STUDIO_PLAYWRIGHT_TRUST_INFO,
}


def get_trust_info(
    repo: str, suite: str, platform: str = PLATFORM_LINUX
) -> dict[str, Any] | None:
    """Returns trust and command metadata for the given repo, suite, and platform."""
    if repo == REPO_EMU_MAIN_NEXT and suite == SUITE_UNIT:
        if platform == PLATFORM_MACOS:
            return EMU_MACOS_UNIT_TRUST_INFO
        if platform == PLATFORM_LINUX:
            return EMU_UNIT_TRUST_INFO
        return None
    if platform != PLATFORM_LINUX:
        return None
    return TRUST_INFO_BY_SUITE.get((repo, suite))


__all__ = [
    "COVERAGE_ARTIFACT_NAME",
    "DEFAULT_ADH_CACHE_DIR",
    "DEFAULT_CACHE_DIR",
    "DEFAULT_EMU_BRANCH",
    "DEFAULT_EMU_LINUX_TARGET",
    "DEFAULT_EMU_MACOS_TARGET",
    "DEFAULT_EMU_TARGET",
    "DEFAULT_GCS_BUCKET",
    "DEFAULT_GCS_HISTORY_OBJECT",
    "DEFAULT_GCS_MACOS_HISTORY_OBJECT",
    "DEFAULT_GCS_OBJECT",
    "DEFAULT_HISTORY_LIMIT",
    "DEFAULT_SUITE_BY_REPO",
    "EMU_MACOS_UNIT_TRUST_INFO",
    "EMU_TARGET_BY_PLATFORM",
    "EMU_UNIT_TRUST_INFO",
    "GCS_HISTORY_OBJECT_BY_PLATFORM",
    "MIN_EMU_COVERAGE_BUILD_ID",
    "MIN_EMU_COVERAGE_BUILD_ID_BY_PLATFORM",
    "MIN_EMU_MACOS_COVERAGE_BUILD_ID",
    "PLATFORM_LINUX",
    "PLATFORM_MACOS",
    "PLATFORM_WINDOWS",
    "REPO_EMU_MAIN_NEXT",
    "REPO_STUDIO_MAIN",
    "SIDEBAR_NAV_PAGES",
    "STUDIO_PLAYWRIGHT_TRUST_INFO",
    "STUDIO_VITEST_TRUST_INFO",
    "SUITE_E2E",
    "SUITE_PLAYWRIGHT",
    "SUITE_UNIT",
    "SUITE_VITEST",
    "SUPPORTED_PLATFORMS",
    "SUPPORTED_REPOS",
    "SUPPORTED_SUITES",
    "TRUST_INFO_BY_SUITE",
    "get_trust_info",
]
