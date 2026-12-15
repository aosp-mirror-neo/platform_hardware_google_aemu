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
"""Emulator artifact download, zip selection, and extraction helpers."""

from __future__ import annotations

from dataclasses import dataclass
import glob
import logging
import os
from pathlib import Path
import platform
import shutil
import zipfile
import zlib

from clients.artifact_service import ArtifactService, ProdArtifactService
from core.process import ProcessRunner

logger = logging.getLogger(__name__)
_DEFAULT_OUTPUT_ROOT = "/tmp"


@dataclass(frozen=True)
class EmulatorFetchRequest:
    """Parameters describing an emulator artifact download request."""

    host: str
    branch: str
    build_id: str | None
    is_latest: bool
    dest_dir: str
    token: str | None = None


@dataclass(frozen=True)
class EmulatorFetchResult:
    """Outcome of an emulator artifact download attempt."""

    target: str | None
    branch: str | None
    build_id: str | None
    error: str = ""

HOST_BRANCH_TARGET_MAP = {
    "linux-x64": {
        "emu-main-dev": "emulator-linux_x64_gfxstream",
        "emu-main-next": "emulator_linux_x64",
    },
    "mac-arm64": {
        "emu-main-dev": "emulator-mac_aarch64_gfxstream",
        "emu-main-next": "emulator_mac_aarch64",
    },
    "mac-x64": {
        "emu-main-dev": "emulator-mac_x64_gfxstream",
        "emu-main-next": "emulator_mac_x64",
    },
    "windows-x64": {
        "emu-main-dev": "emulator-windows_x64_gfxstream",
        "emu-main-next": "emulator_windows_x64",
    },
}

HOST_ARTIFACT_PATTERNS = {
    "linux-x64": {
        "latest": [
            "sdk-repo-linux-emulator-[0-9]*.zip",
            "sdk-repo-linux-emulator-*.zip",
        ],
        "build_id": "sdk-repo-linux-emulator-{build_id}.zip",
    },
    "mac-arm64": {
        "latest": [
            "sdk-repo-darwin_aarch64-emulator-[0-9]*.zip",
            "sdk-repo-darwin_aarch64-emulator-*.zip",
        ],
        "build_id": "sdk-repo-darwin_aarch64-emulator-{build_id}.zip",
    },
    "mac-x64": {
        "latest": [
            "sdk-repo-darwin-emulator-[0-9]*.zip",
            "sdk-repo-darwin-emulator-*.zip",
        ],
        "build_id": "sdk-repo-darwin-emulator-{build_id}.zip",
    },
    "windows-x64": {
        "latest": [
            "sdk-repo-windows-emulator-[0-9]*.zip",
            "sdk-repo-windows-emulator-*.zip",
        ],
        "build_id": "sdk-repo-windows-emulator-{build_id}.zip",
    },
}

HOST_CANDIDATES = {
    "linux-x64": [
        {"target": "emulator-linux_x64_gfxstream", "branch": "emu-main-dev"},
        {"target": "emulator_linux_x64", "branch": "emu-main-next"},
        {"target": "sdk_tools_linux", "branch": "unknown"},
    ],
    "mac-arm64": [
        {"target": "emulator-mac_aarch64_gfxstream", "branch": "emu-main-dev"},
        {"target": "emulator_mac_aarch64", "branch": "emu-main-next"},
    ],
    "mac-x64": [
        {"target": "emulator-mac_x64_gfxstream", "branch": "emu-main-dev"},
        {"target": "emulator_mac_x64", "branch": "emu-main-next"},
    ],
    "windows-x64": [
        {"target": "emulator-windows_x64_gfxstream", "branch": "emu-main-dev"},
        {"target": "emulator_windows_x64", "branch": "emu-main-next"},
    ],
}

_EXECUTABLE_PREFIXES = ("emulator", "qemu-", "e2fsprogs")
_EXTRACTED_BINARY_RELPATHS = (
    os.path.join("emulator", "emulator.exe"),
    os.path.join("emulator", "emulator"),
    "emulator.exe",
    "emulator",
)


def _resolve_latest_spec(host: str, branch: str) -> tuple[str, list[str]]:
    target_map = HOST_BRANCH_TARGET_MAP.get(host, HOST_BRANCH_TARGET_MAP["linux-x64"])
    target_name = target_map.get(branch, target_map["emu-main-next"])
    patterns = HOST_ARTIFACT_PATTERNS.get(host, HOST_ARTIFACT_PATTERNS["linux-x64"])[
        "latest"
    ]
    return target_name, patterns


def _resolve_build_id_spec(
    host: str, build_id: str
) -> tuple[str, list[dict[str, str]]]:
    pattern = HOST_ARTIFACT_PATTERNS.get(host, HOST_ARTIFACT_PATTERNS["linux-x64"])[
        "build_id"
    ].format(build_id=build_id)
    candidates = HOST_CANDIDATES.get(host, HOST_CANDIDATES["linux-x64"])
    return pattern, candidates


def _fetch_latest_via_cli(
    fetch_tool: str,
    proc_runner: ProcessRunner,
    request: EmulatorFetchRequest,
) -> EmulatorFetchResult:
    target_name, patterns = _resolve_latest_spec(request.host, request.branch)
    last_err = ""
    for pattern in patterns:
        cmd = [
            fetch_tool,
            "--branch",
            request.branch,
            "--target",
            target_name,
            "--latest",
            pattern,
            request.dest_dir,
        ]
        res = proc_runner.run(cmd, check=False)
        if res.returncode == 0 and glob.glob(os.path.join(request.dest_dir, "*.zip")):
            return EmulatorFetchResult(target_name, request.branch, request.build_id)
        last_err = res.stderr.strip() or res.stdout.strip()
    return EmulatorFetchResult(None, None, request.build_id, last_err)


def _fetch_build_id_via_cli(
    fetch_tool: str,
    proc_runner: ProcessRunner,
    request: EmulatorFetchRequest,
) -> EmulatorFetchResult:
    build_id = request.build_id or ""
    pattern, candidates = _resolve_build_id_spec(request.host, build_id)
    last_err = ""
    for cand in candidates:
        target_name, branch_name = cand["target"], cand["branch"]
        cmd = [
            fetch_tool,
            "--bid",
            build_id,
            "--target",
            target_name,
            pattern,
            request.dest_dir,
        ]
        res = proc_runner.run(cmd, check=False)
        if res.returncode == 0 and glob.glob(os.path.join(request.dest_dir, "*.zip")):
            return EmulatorFetchResult(target_name, branch_name, request.build_id)
        last_err = res.stderr.strip() or res.stdout.strip()
    return EmulatorFetchResult(None, None, request.build_id, last_err)


def _find_latest_artifact_name(
    service: ArtifactService,
    build_id: str,
    target_name: str,
    patterns: list[str],
) -> str | None:
    matched = service.find_matching_artifact(build_id, target_name, patterns)
    if matched:
        return matched
    for art_meta in service.list_artifacts(build_id, target_name):
        art = art_meta.name if hasattr(art_meta, "name") else str(art_meta)
        if (
            "emulator" in art
            and art.endswith(".zip")
            and "symbols" not in art
            and "breakpad" not in art
        ):
            return art
    return None


def _fetch_latest_via_service(
    service: ArtifactService,
    request: EmulatorFetchRequest,
) -> EmulatorFetchResult:
    target_name, patterns = _resolve_latest_spec(request.host, request.branch)
    resolved_bid = service.resolve_build_id(request.branch, target_name)
    matched_art = _find_latest_artifact_name(
        service, resolved_bid, target_name, patterns
    )
    if not matched_art:
        return EmulatorFetchResult(
            None,
            None,
            resolved_bid,
            f"No matching emulator artifact found in build {resolved_bid} on {target_name}",
        )
    service.download_artifact(resolved_bid, target_name, matched_art, request.dest_dir)
    return EmulatorFetchResult(target_name, request.branch, resolved_bid)


def _try_download_build_id_candidate(
    service: ArtifactService,
    build_id: str,
    target_name: str,
    branch_name: str,
    pattern: str,
    dest_dir: str,
) -> tuple[EmulatorFetchResult | None, str]:
    try:
        matched_art = service.find_matching_artifact(
            build_id, target_name, [pattern, f"*-emulator-{build_id}.zip"]
        )
        if not matched_art:
            return None, ""
        service.download_artifact(build_id, target_name, matched_art, dest_dir)
        return EmulatorFetchResult(target_name, branch_name, build_id), ""
    except Exception as exc:
        logger.debug(
            "Build %s candidate target %s failed: %s", build_id, target_name, exc
        )
        return None, str(exc)


def _fetch_build_id_via_service(
    service: ArtifactService,
    request: EmulatorFetchRequest,
) -> EmulatorFetchResult:
    build_id = request.build_id or ""
    pattern, candidates = _resolve_build_id_spec(request.host, build_id)
    last_err = ""
    for cand in candidates:
        res, err = _try_download_build_id_candidate(
            service,
            build_id,
            cand["target"],
            cand["branch"],
            pattern,
            request.dest_dir,
        )
        if res is not None:
            return EmulatorFetchResult(res.target, res.branch, request.build_id)
        if err:
            last_err = err
    return EmulatorFetchResult(None, None, request.build_id, last_err)


def download_emulator_artifact(
    request: EmulatorFetchRequest,
    *,
    fetch_tool: str | None,
    proc_runner: ProcessRunner,
    artifact_service: ArtifactService | None = None,
) -> EmulatorFetchResult:
    """Downloads an emulator zip via `fetch_artifact` CLI or ArtifactService API."""
    if fetch_tool:
        if request.is_latest:
            return _fetch_latest_via_cli(fetch_tool, proc_runner, request)
        return _fetch_build_id_via_cli(fetch_tool, proc_runner, request)

    try:
        service = artifact_service or ProdArtifactService(
            proc_runner, token=request.token, use_fetch_artifact_cli=False
        )
        if request.is_latest:
            return _fetch_latest_via_service(service, request)
        return _fetch_build_id_via_service(service, request)
    except Exception as exc:
        logger.warning(
            "Emulator artifact service download failed for host=%s branch=%s "
            "build_id=%s dest_dir=%s: %s. Verify credentials, build ID/branch, "
            "and destination permissions, then retry.",
            request.host,
            request.branch,
            request.build_id or "latest",
            request.dest_dir,
            exc,
            exc_info=True,
        )
        return EmulatorFetchResult(
            None, None, request.build_id, str(exc) or type(exc).__name__
        )


def select_main_zips(dest_dir: str) -> list[str]:
    """Returns non-symbol emulator archives in `dest_dir`, falling back to all zips."""
    all_zips = glob.glob(os.path.join(dest_dir, "*.zip"))
    main_zips = [
        z
        for z in all_zips
        if "symbols" not in os.path.basename(z)
        and "breakpad" not in os.path.basename(z)
    ]
    return main_zips or all_zips


def _same_path(first: str, second: str) -> bool:
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(
        os.path.realpath(second)
    )


def finalize_output_dir(
    dest_dir: str,
    custom_output_dir: str | None,
    host: str,
    resolved_build_id: str | None,
    zips: list[str],
) -> tuple[str, list[str]]:
    """Moves temporary download directory to its canonical build-ID path."""
    if custom_output_dir or not resolved_build_id:
        return dest_dir, zips
    final_dir = os.path.join(_DEFAULT_OUTPUT_ROOT, f"emulator-{host}-{resolved_build_id}")
    if _same_path(dest_dir, final_dir):
        return dest_dir, zips
    if os.path.exists(final_dir):
        shutil.rmtree(final_dir)
    shutil.move(dest_dir, final_dir)
    return final_dir, select_main_zips(final_dir)


def _should_mark_executable(filename: str, is_bin_dir: bool) -> bool:
    return (
        is_bin_dir
        or filename.startswith(_EXECUTABLE_PREFIXES)
        or filename.endswith(".sh")
    )


def _safe_chmod_exec(file_path: str) -> None:
    try:
        os.chmod(file_path, 0o755)
    except OSError as exc:
        logger.debug("Ignored chmod error in _safe_chmod_exec(%s): %s", file_path, exc)


def _chmod_extracted_binaries(extracted_dir: str) -> None:
    if platform.system().lower() == "windows":
        return
    for cand in Path(extracted_dir).rglob("*"):
        if cand.is_file() and _should_mark_executable(
            cand.name, cand.parent.name == "bin"
        ):
            _safe_chmod_exec(str(cand))


def _find_extracted_binary(extracted_dir: str) -> str | None:
    for rel_bin in _EXTRACTED_BINARY_RELPATHS:
        cand = os.path.join(extracted_dir, rel_bin)
        if os.path.isfile(cand):
            return cand
    return None


def extract_emulator_archive(
    zip_path: str, dest_dir: str
) -> tuple[str, str | None]:
    """Extracts `zip_path` into `<dest_dir>/extracted` and locates the emulator binary."""
    extracted_dir = os.path.join(dest_dir, "extracted")
    os.makedirs(extracted_dir, exist_ok=True)
    binary_path: str | None = None
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            archive.extractall(extracted_dir)
        _chmod_extracted_binaries(extracted_dir)
        binary_path = _find_extracted_binary(extracted_dir)
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        EOFError,
        RuntimeError,
        OSError,
    ) as exc:
        logger.warning(
            "Failed to extract emulator archive %s into %s: %s. "
            "Omitting emulator_binary from result; verify or re-download the archive.",
            zip_path,
            extracted_dir,
            exc,
        )
    return extracted_dir, binary_path


__all__ = [
    "EmulatorFetchRequest",
    "EmulatorFetchResult",
    "HOST_ARTIFACT_PATTERNS",
    "HOST_BRANCH_TARGET_MAP",
    "HOST_CANDIDATES",
    "download_emulator_artifact",
    "extract_emulator_archive",
    "finalize_output_dir",
    "select_main_zips",
]
