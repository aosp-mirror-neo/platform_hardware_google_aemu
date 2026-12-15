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

"""Named constants and static branch/platform metadata for emu-dev-cli distribution."""

from pathlib import Path
from typing import Any, Dict, List

DEFAULT_DIST_CACHE_DIR = Path.home() / ".cache" / "emu-dev-cli" / "distribution"
DEFAULT_DIST_GCS_BUCKET = "android-devtools-emulator-archive"
DEFAULT_DIST_GCS_HTML_OBJECT = "dist-size/index.html"
DEFAULT_DIST_GCS_SUMMARY_OBJECT = "dist-size/dist_size_summary.json"
DEFAULT_DIST_GCS_HISTORY_PREFIX = "dist-size/history"

DEFAULT_HISTORY_LIMIT = 20

BRANCH_EMU_MAIN_NEXT = "emu-main-next"
BRANCH_EMU_MAIN_DEV = "emu-main-dev"
BRANCH_STUDIO_MAIN = "studio-main"
BRANCH_COMPARE = "compare"
SUPPORTED_BRANCHES = (
    BRANCH_EMU_MAIN_NEXT,
    BRANCH_EMU_MAIN_DEV,
    BRANCH_STUDIO_MAIN,
    BRANCH_COMPARE,
)

PLATFORM_LINUX_X64 = "linux_x64"
PLATFORM_LINUX_AARCH64 = "linux_aarch64"
PLATFORM_MAC_AARCH64 = "mac_aarch64"
PLATFORM_MAC_X64 = "mac_x64"
PLATFORM_WINDOWS_X64 = "windows_x64"
SUPPORTED_DIST_PLATFORMS = (
    PLATFORM_LINUX_X64,
    PLATFORM_LINUX_AARCH64,
    PLATFORM_MAC_AARCH64,
    PLATFORM_MAC_X64,
    PLATFORM_WINDOWS_X64,
)

VARIANT_SDK = "sdk"
VARIANT_G3 = "g3"
SUPPORTED_VARIANTS = (VARIANT_SDK, VARIANT_G3)

PLATFORMS_ORDER: List[Dict[str, str]] = [
    {"id": PLATFORM_LINUX_X64, "label": "Linux x64", "short": "Linux x64"},
    {"id": PLATFORM_LINUX_AARCH64, "label": "Linux ARM64", "short": "Linux ARM64"},
    {"id": PLATFORM_MAC_AARCH64, "label": "macOS ARM64", "short": "macOS ARM64"},
    {"id": PLATFORM_MAC_X64, "label": "macOS x64", "short": "macOS x64"},
    {"id": PLATFORM_WINDOWS_X64, "label": "Windows x64", "short": "Windows x64"},
]

STUDIO_PACK_COMMAND = (
    "bazel build //tools/vendor/google/cli/android-device-hub/electron:device-hub_pack"
)

STUDIO_PACK_BUILD_URL = (
    "https://googleplex-android.googlesource.com/platform/tools/vendor/google/"
    "+/refs/heads/studio-main/cli/android-device-hub/electron/BUILD.bazel"
)

BRANCH_SPECS: Dict[str, Dict[str, Any]] = {
    BRANCH_EMU_MAIN_NEXT: {
        "label": "emu-main-next",
        "sublabel": "QEMU-next",
        "ab_branch": "git_emu-main-next",
        "build_system": "Bazel (@goldfish//emulator:release)",
        "platforms": {
            PLATFORM_LINUX_X64: {
                "status": "ready",
                "target": "emulator_linux_x64",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator_linux_x64",
                        "zip_prefix": "sdk-repo-linux-emulator-",
                        "command": "bazel build --config=release @goldfish//emulator:release",
                        "notes": [
                            {
                                "label": "Pipeline Stage",
                                "text": "Stage 1 (Release Packaging & Boot Tests) in tools/buildSrc/servers/pipeline/stages.py",
                                "url": "https://android.googlesource.com/platform/tools/buildSrc/+/refs/heads/emu-main-next/servers/pipeline/stages.py",
                            },
                            {
                                "label": "Packaging Rule",
                                "text": "parallel_pkg_zip(name = 'release') in hardware/generic/goldfish/emulator/BUILD.bazel (studio-main)",
                                "url": "https://googleplex-android.googlesource.com/platform/hardware/generic/goldfish/+/refs/heads/studio-main/emulator/BUILD.bazel",
                            },
                            {
                                "label": "Contents",
                                "text": "Stripped QEMU + Goldfish plugins + Android Device Hub (Electron) + EGL and Vulkan ICDs (Lavapipe, SwiftShader). The Qt/QtWebEngine Fishtank UI is no longer packaged.",
                            },
                        ],
                    },
                    VARIANT_G3: {
                        "label": "G3 Internal",
                        "pill": "Same contents",
                        "target": "emulator_linux_x64",
                        "zip_prefix": "G3-sdk-repo-linux-emulator-",
                        "command": "bazel build --config=release @goldfish//emulator:release_internal",
                        "notes": [
                            {
                                "label": "Packaging Rule",
                                "text": "parallel_pkg_zip(name = 'release_internal') packages the same srcs as 'release' (emulator-dir + :security); only the zip name differs.",
                                "url": "https://googleplex-android.googlesource.com/platform/hardware/generic/goldfish/+/refs/heads/studio-main/emulator/BUILD.bazel",
                            },
                        ],
                    },
                },
            },
            PLATFORM_LINUX_AARCH64: {
                "status": "ready",
                "target": "emulator_linux_aarch64",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator_linux_aarch64",
                        "zip_prefix": "sdk-repo-linux_aarch64-emulator-",
                        "command": "bazel build --config=release @goldfish//emulator:release",
                        "notes": [
                            {
                                "label": "Postsubmit Target",
                                "text": "emulator_linux_aarch64 on git_emu-main-next (QEMU platform file platform/BUILD.linux-aarch64).",
                            },
                            {
                                "label": "Contents",
                                "text": "emulator-dir leaves out Android Device Hub, EGL and Vulkan on Linux ARM64 (select on is_linux_aarch64).",
                                "url": "https://googleplex-android.googlesource.com/platform/hardware/generic/goldfish/+/refs/heads/studio-main/emulator/BUILD.bazel",
                            },
                        ],
                    },
                },
            },
            PLATFORM_MAC_AARCH64: {
                "status": "ready",
                "target": "emulator_mac_aarch64",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator_mac_aarch64",
                        "zip_prefix": "sdk-repo-darwin_aarch64-emulator-",
                        "command": "bazel build --config=release @goldfish//emulator:release",
                        "notes": [
                            {
                                "label": "Pipeline Stage",
                                "text": "Stage 1 (Release Packaging & Boot Tests) on Apple Silicon BYOB builders",
                                "url": "https://android.googlesource.com/platform/tools/buildSrc/+/refs/heads/emu-main-next/servers/pipeline/stages.py",
                            },
                            {
                                "label": "Graphics Stack",
                                "text": "Includes KosmicKrisp, MoltenVK, SwiftShader and Lavapipe Vulkan ICDs, libEGL/libGLESv2, and Android Device Hub.",
                            },
                        ],
                    },
                },
            },
            PLATFORM_MAC_X64: {
                "status": "pending",
                "title": "macOS x64 (Intel) Deprecated on emu-main-next",
                "message": (
                    "Intel macOS (darwin_x86_64) is deprecated for API 37+ and is not built "
                    "on git_emu-main-next. Use macOS ARM64 on emu-main-next, or switch to "
                    "emu-main-dev for legacy macOS x64."
                ),
            },
            PLATFORM_WINDOWS_X64: {
                "status": "ready",
                "target": "emulator_windows_x64",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator_windows_x64",
                        "zip_prefix": "sdk-repo-windows-emulator-",
                        "command": "bazel build --config=release @goldfish//emulator:release",
                        "notes": [
                            {
                                "label": "Pipeline Stage",
                                "text": "Stage 1 (Release Packaging & Boot Tests) on Windows x64 GCE builders",
                                "url": "https://android.googlesource.com/platform/tools/buildSrc/+/refs/heads/emu-main-next/servers/pipeline/stages.py",
                            },
                            {
                                "label": "Toolchain",
                                "text": "Built with clang-cl and lld-link (--config=release), stripping PDB debug symbols into native-symbols.",
                            },
                        ],
                    },
                },
            },
        },
    },
    BRANCH_EMU_MAIN_DEV: {
        "label": "emu-main-dev",
        "sublabel": "QEMU-now",
        "ab_branch": "git_emu-main-dev",
        "build_system": "CMake (tools/buildSrc/servers/build_tools.py)",
        "platforms": {
            PLATFORM_LINUX_X64: {
                "status": "ready",
                "target": "emulator-linux_x64_gfxstream",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator-linux_x64_gfxstream",
                        "zip_prefix": "sdk-repo-linux-emulator-",
                        "command": "tools/buildSrc/servers/build_tools.py --out_dir out --dist_dir $DIST_DIR --build-id $BID --qtwebengine --gfxstream",
                        "notes": [
                            {
                                "label": "Busytown Target",
                                "text": "emulator-linux_x64_gfxstream in git_emu-main-dev.gcl (--qtwebengine --gfxstream)",
                                "url": "https://source.corp.google.com/piper///depot/google3/configs/wireless/android/busytown/platform/emu/git_emu-main-dev.gcl",
                            },
                            {
                                "label": "Contents",
                                "text": "Full Linux x64 SDK release including QtWebEngine (Location / Extended Controls web views) and Gfxstream.",
                            },
                        ],
                    },
                    VARIANT_G3: {
                        "label": "G3 Internal",
                        "pill": "No QtWebEngine",
                        "target": "emulator-linux_x64_gfxstream_internal",
                        "zip_prefix": "sdk-repo-linux-emulator-",
                        "command": "tools/buildSrc/servers/build_tools.py --out_dir out --dist_dir $DIST_DIR --build-id $BID --gfxstream",
                        "notes": [
                            {
                                "label": "Busytown Target",
                                "text": "emulator-linux_x64_gfxstream_internal in git_emu-main-dev.gcl (built without --qtwebengine)",
                                "url": "https://source.corp.google.com/piper///depot/google3/configs/wireless/android/busytown/platform/emu/git_emu-main-dev.gcl",
                            },
                            {
                                "label": "Difference vs SDK Release",
                                "text": "Internal Google3 emulator build without QtWebEngine / Location UI (b/416535208).",
                            },
                        ],
                    },
                },
            },
            PLATFORM_LINUX_AARCH64: {
                "status": "ready",
                "target": "emulator-linux_aarch64_gfxstream",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator-linux_aarch64_gfxstream",
                        "zip_prefix": "sdk-repo-linux_aarch64-emulator-",
                        "command": "tools/buildSrc/servers/build_tools.py --out_dir out --dist_dir $DIST_DIR --build-id $BID --target linux_aarch64 --gfxstream",
                        "notes": [
                            {
                                "label": "Busytown Target",
                                "text": "emulator-linux_aarch64_gfxstream (cross-compiled on Linux x64 host for Linux ARM64).",
                            },
                        ],
                    },
                },
            },
            PLATFORM_MAC_AARCH64: {
                "status": "ready",
                "target": "emulator-mac_aarch64_gfxstream",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator-mac_aarch64_gfxstream",
                        "zip_prefix": "sdk-repo-darwin_aarch64-emulator-",
                        "command": "tools/buildSrc/servers/build_tools.py --out_dir out --dist_dir $DIST_DIR --build-id $BID --target darwin_aarch64 --gfxstream --enable_system_rust",
                        "notes": [
                            {
                                "label": "Busytown Target",
                                "text": "emulator-mac_aarch64_gfxstream on Apple Silicon physical BYOB builders.",
                            },
                        ],
                    },
                },
            },
            PLATFORM_MAC_X64: {
                "status": "ready",
                "target": "emulator-mac_x64_gfxstream",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator-mac_x64_gfxstream",
                        "zip_prefix": "sdk-repo-darwin-emulator-",
                        "command": "tools/buildSrc/servers/build_tools.py --out_dir out --dist_dir $DIST_DIR --build-id $BID --gfxstream",
                        "notes": [
                            {
                                "label": "Busytown Target",
                                "text": "emulator-mac_x64_gfxstream on Intel macOS physical BYOB builders.",
                            },
                        ],
                    },
                },
            },
            PLATFORM_WINDOWS_X64: {
                "status": "ready",
                "target": "emulator-windows_x64_gfxstream",
                "variants": {
                    VARIANT_SDK: {
                        "label": "SDK Release",
                        "pill": "External",
                        "target": "emulator-windows_x64_gfxstream",
                        "zip_prefix": "sdk-repo-windows-emulator-",
                        "command": r"tools\buildSrc\servers\build_tools.py --out_dir out --dist_dir %DIST_DIR% --build-id %BID% --target Windows --gfxstream",
                        "notes": [
                            {
                                "label": "Busytown Target",
                                "text": "emulator-windows_x64_gfxstream on Windows x64 GCE builders.",
                            },
                        ],
                    },
                },
            },
        },
    },
    BRANCH_STUDIO_MAIN: {
        "label": "studio-main",
        "sublabel": "Device Hub",
        "ab_branch": "git_studio-main",
        "build_system": "Bazel (//tools/vendor/google/cli/android-device-hub/electron:device-hub_pack)",
        "platforms": {
            PLATFORM_LINUX_X64: {
                "status": "ready",
                "target": "studio-linux",
                "variants": {
                    VARIANT_SDK: {
                        "label": "Device Hub Pack",
                        "pill": "Electron",
                        "target": "studio-linux",
                        "outer_zip": "artifacts/android-cli.zip",
                        "inner_zip_entry": "device-hub_pack.zip",
                        "command": STUDIO_PACK_COMMAND,
                        "notes": [
                            {
                                "label": "Packaging Rule",
                                "text": "pkg_zip(name = 'pack_linux_x64') -> device-hub_pack.zip inside artifacts/android-cli.zip on studio-linux",
                                "url": STUDIO_PACK_BUILD_URL,
                            },
                            {
                                "label": "Prebuilt Sync",
                                "text": "Installed into prebuilts/android-emulator-build/common/android-device-hub/linux-x64 via emu-dev-cli update-prebuilt android-device-hub.",
                            },
                        ],
                    },
                },
            },
            PLATFORM_LINUX_AARCH64: {
                "status": "ready",
                "target": "studio-linux",
                "variants": {
                    VARIANT_SDK: {
                        "label": "Device Hub Pack",
                        "pill": "Electron",
                        "target": "studio-linux",
                        "outer_zip": "artifacts/android-cli-linux-arm64.zip",
                        "inner_zip_entry": "device-hub_pack.zip",
                        "command": STUDIO_PACK_COMMAND,
                        "notes": [
                            {
                                "label": "Packaging Rule",
                                "text": "device-hub_pack.zip inside artifacts/android-cli-linux-arm64.zip on studio-linux",
                                "url": STUDIO_PACK_BUILD_URL,
                            },
                        ],
                    },
                },
            },
            PLATFORM_MAC_AARCH64: {
                "status": "ready",
                "target": "studio-mac-arm",
                "variants": {
                    VARIANT_SDK: {
                        "label": "Device Hub Pack",
                        "pill": "Electron",
                        "target": "studio-mac-arm",
                        "outer_zip": "android-cli.zip",
                        "inner_zip_entry": "device-hub_pack.zip",
                        "command": STUDIO_PACK_COMMAND,
                        "notes": [
                            {
                                "label": "Packaging Rule",
                                "text": "pkg_zip(name = 'pack_darwin_arm64') -> device-hub_pack.zip inside android-cli.zip on studio-mac-arm",
                                "url": STUDIO_PACK_BUILD_URL,
                            },
                            {
                                "label": "Prebuilt Sync",
                                "text": "Installed into prebuilts/android-emulator-build/common/android-device-hub/darwin-arm64.",
                            },
                        ],
                    },
                },
            },
            PLATFORM_MAC_X64: {
                "status": "ready",
                "target": "studio-mac",
                "variants": {
                    VARIANT_SDK: {
                        "label": "Device Hub Pack",
                        "pill": "Electron",
                        "target": "studio-mac",
                        "outer_zip": "android-cli.zip",
                        "inner_zip_entry": "device-hub_pack.zip",
                        "command": STUDIO_PACK_COMMAND,
                        "notes": [
                            {
                                "label": "Packaging Rule",
                                "text": "pkg_zip(name = 'pack_darwin_x64') -> device-hub_pack.zip inside android-cli.zip on studio-mac",
                                "url": STUDIO_PACK_BUILD_URL,
                            },
                        ],
                    },
                },
            },
            PLATFORM_WINDOWS_X64: {
                "status": "ready",
                "target": "studio-win",
                "variants": {
                    VARIANT_SDK: {
                        "label": "Device Hub Pack",
                        "pill": "Electron",
                        "target": "studio-win",
                        "outer_zip": "android-cli.zip",
                        "inner_zip_entry": "device-hub_pack.zip",
                        "command": STUDIO_PACK_COMMAND,
                        "notes": [
                            {
                                "label": "Packaging Rule",
                                "text": "pkg_zip(name = 'pack_win32_x64') -> device-hub_pack.zip inside android-cli.zip on studio-win",
                                "url": STUDIO_PACK_BUILD_URL,
                            },
                            {
                                "label": "Prebuilt Sync",
                                "text": "Installed into prebuilts/android-emulator-build/common/android-device-hub/win32-x64.",
                            },
                        ],
                    },
                },
            },
        },
    },
}
