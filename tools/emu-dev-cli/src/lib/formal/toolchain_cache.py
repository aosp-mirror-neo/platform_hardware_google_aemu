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
"""Lock-guarded atomic download-and-cache installers for TLA+ and Lean 4."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
import errno
from pathlib import Path
import shutil

from core.process import ProcessRunner
from lib.formal.toolchain_archive import (compute_file_sha256, safe_extract_zip,
                                          verify_file_sha256)
from lib.formal.toolchain_gcs import GcsFetcher
from lib.formal.toolchain_java import validate_tla2tools_jar
from lib.formal.toolchain_lock import (advisory_file_lock, atomic_replace_dir,
                                       atomic_replace_file,
                                       cleanup_stale_staging,
                                       complete_marker_path, ensure_not_symlink,
                                       make_staging_path, read_complete_marker,
                                       write_complete_marker)
from lib.formal.toolchain_models import (ArtifactSpec, HostPlatform,
                                         JavaResolution, LeanResolution,
                                         TlaToolsResolution, ZipSafetyLimits,
                                         require_pinned_sha256)
from lib.formal.toolchain_tools import (find_lean_root_in_dir,
                                        probe_lean_version,
                                        validate_lean_installation)
from lib.formal.toolchain_types import (
    DEFAULT_TOOL_VERSION_TIMEOUT_SEC, ENV_LEAN_OVERRIDE, ENV_TLA2TOOLS_OVERRIDE,
    ResolutionSource, STAGING_PREFIX, STALE_PREFIX, ToolchainError,
    ToolchainIntegrityError, validate_sha256_hex)


@dataclass(frozen=True)
class CacheFetchConfig:
    """Shared lock, extraction, and download parameters for cache installs."""

    fetcher: GcsFetcher
    limits: ZipSafetyLimits
    lock_timeout_sec: float
    allow_download: bool
    force_refresh: bool
    user_token: str | None = None
    probe_timeout_sec: float = DEFAULT_TOOL_VERSION_TIMEOUT_SEC


def _check_tla_cache_symlinks(jar_path: Path) -> None:
    ensure_not_symlink(jar_path.parent.parent, "toolchain cache directory")
    ensure_not_symlink(jar_path.parent, "tla2tools cache directory")
    ensure_not_symlink(jar_path, "cached JAR")


def try_cached_tla2tools(
    jar_path: Path,
    spec: ArtifactSpec,
    java: JavaResolution | None,
    *,
    max_entries: int,
) -> TlaToolsResolution | None:
    """Returns a validated `CACHE_HIT` `tla2tools.jar`, or `None` if absent."""
    if spec.sha256 is None:
        return None
    _check_tla_cache_symlinks(jar_path)
    marker = complete_marker_path(jar_path.parent, spec.sha256)
    if read_complete_marker(marker, spec.sha256) is None:
        return None
    if not jar_path.is_file():
        return None
    return validate_tla2tools_jar(
        jar_path,
        version=spec.version,
        source=ResolutionSource.CACHE_HIT,
        expected_sha256=spec.sha256,
        expected_max_classfile=spec.expected_classfile_max,
        java=java,
        max_bytes=spec.max_bytes,
        max_entries=max_entries)


def fetch_and_cache_tla2tools(
    tla_dir: Path,
    spec: ArtifactSpec,
    java: JavaResolution | None,
    cfg: CacheFetchConfig,
) -> TlaToolsResolution:
    """Resolves cached `tla2tools.jar`, fetching from GCS under file lock."""
    jar_path = tla_dir / spec.name
    _check_tla_cache_symlinks(jar_path)
    if not cfg.force_refresh:
        cached = try_cached_tla2tools(jar_path,
                                      spec,
                                      java,
                                      max_entries=cfg.limits.max_entries)
        if cached is not None:
            return cached
    if not cfg.allow_download:
        raise ToolchainError(
            f"Cached tla2tools JAR not found at '{jar_path}' and download is "
            "disabled.",
            remediation=(f"Re-run with allow_download=True or set "
                         f"{ENV_TLA2TOOLS_OVERRIDE}."),
            details={
                "cache_path": str(jar_path),
                "gcs_uri": spec.gcs_uri
            })
    pinned_sha = require_pinned_sha256(
        spec,
        remediation=(f"Supply a verified SHA-256 or set "
                     f"{ENV_TLA2TOOLS_OVERRIDE}."))
    lock_path = tla_dir / ".tla2tools.lock"
    with advisory_file_lock(lock_path, timeout_sec=cfg.lock_timeout_sec):
        if not cfg.force_refresh:
            cached = try_cached_tla2tools(jar_path,
                                          spec,
                                          java,
                                          max_entries=cfg.limits.max_entries)
            if cached is not None:
                return cached
        cleanup_stale_staging(tla_dir)
        staged = cfg.fetcher.download_pinned(spec,
                                             tla_dir,
                                             user_token=cfg.user_token)
        try:
            checked = validate_tla2tools_jar(
                staged,
                version=spec.version,
                source=ResolutionSource.GCS_DOWNLOAD,
                expected_sha256=pinned_sha,
                expected_max_classfile=spec.expected_classfile_max,
                java=java,
                max_bytes=spec.max_bytes,
                max_entries=cfg.limits.max_entries)
            atomic_replace_file(staged, jar_path)
        except BaseException:
            with contextlib.suppress(OSError):
                staged.unlink()
            raise
        write_complete_marker(
            complete_marker_path(tla_dir, checked.sha256), {
                "artifact": spec.name,
                "version": spec.version,
                "sha256": checked.sha256,
                "tlc_classfile_major": checked.tlc_classfile_major,
                "tlc_classfile_minor": checked.tlc_classfile_minor,
                "max_classfile_major": checked.max_classfile_major
            })
        return TlaToolsResolution(
            path=str(jar_path),
            version=checked.version,
            sha256=checked.sha256,
            tlc_classfile_major=checked.tlc_classfile_major,
            tlc_classfile_minor=checked.tlc_classfile_minor,
            max_classfile_major=checked.max_classfile_major,
            source=ResolutionSource.GCS_DOWNLOAD)


def _require_marker_sha256(data: dict[str, object], key: str,
                           dest_dir: Path) -> str:
    raw = data.get(key)
    if not isinstance(raw, str) or not raw:
        raise ToolchainIntegrityError(
            f"Cached Lean marker missing required '{key}' in '{dest_dir}'.",
            remediation="Delete the cache dir or re-run with force_refresh.")
    return validate_sha256_hex(raw, label=key)


def _check_lean_cache_symlinks(dest_dir: Path) -> None:
    ensure_not_symlink(dest_dir.parent.parent, "toolchain cache directory")
    ensure_not_symlink(dest_dir.parent, "lean4 cache directory")
    ensure_not_symlink(dest_dir, "cached Lean directory")


def _missing_lean_error(dest_dir: Path, spec: ArtifactSpec) -> ToolchainError:
    return ToolchainError(
        f"Cached Lean install not found at '{dest_dir}' and download is "
        "disabled.",
        remediation=(f"Re-run with allow_download=True or set "
                     f"{ENV_LEAN_OVERRIDE}."),
        details={
            "cache_dir": str(dest_dir),
            "gcs_uri": spec.gcs_uri
        })


def _is_readonly_lock_error(exc: ToolchainError) -> bool:
    cause = exc.__cause__
    if not isinstance(cause, OSError):
        return False
    return (isinstance(cause, PermissionError) or
            cause.errno in (errno.EACCES, errno.EPERM, errno.EROFS))


def try_cached_lean(
    dest_dir: Path,
    spec: ArtifactSpec,
    target_plat: HostPlatform,
    tag: str,
    *,
    require_cadical: bool,
    runner: ProcessRunner,
    probe_version: bool,
    probe_timeout_sec: float = DEFAULT_TOOL_VERSION_TIMEOUT_SEC,
) -> LeanResolution | None:
    """Returns a validated `CACHE_HIT` Lean installation, or `None`."""
    if spec.sha256 is None:
        return None
    _check_lean_cache_symlinks(dest_dir)
    data = read_complete_marker(complete_marker_path(dest_dir, spec.sha256),
                                spec.sha256)
    if data is None or not dest_dir.is_dir():
        return None
    ensure_not_symlink(dest_dir / "bin", "cached Lean bin directory")
    # Check layout without executing the binary until symlinks + SHA-256 pass.
    res = validate_lean_installation(dest_dir,
                                     platform_info=target_plat,
                                     platform_tag=tag,
                                     source=ResolutionSource.CACHE_HIT,
                                     version=spec.version,
                                     sha256=spec.sha256,
                                     require_cadical=require_cadical,
                                     probe_version=False,
                                     timeout_sec=probe_timeout_sec)
    ensure_not_symlink(Path(res.root_dir), "cached Lean root directory")
    ensure_not_symlink(Path(res.root_dir) / "bin", "cached Lean bin directory")
    ensure_not_symlink(Path(res.lean_bin), "cached Lean executable")
    ensure_not_symlink(Path(res.lib_dir), "cached Lean lib directory")
    lean_sha = _require_marker_sha256(data, "lean_bin_sha256", dest_dir)
    verify_file_sha256(Path(res.lean_bin),
                       lean_sha,
                       label="cached lean executable")
    if res.cadical_bin is not None:
        ensure_not_symlink(Path(res.cadical_bin), "cached cadical executable")
        cad_sha = _require_marker_sha256(data, "cadical_bin_sha256", dest_dir)
        verify_file_sha256(Path(res.cadical_bin),
                           cad_sha,
                           label="cached cadical executable")
    if probe_version:
        ver = probe_lean_version(Path(res.lean_bin), runner, probe_timeout_sec)
        return replace(res, version=ver)
    return res


def _install_lean_from_gcs(
    lean_root: Path,
    dest_dir: Path,
    spec: ArtifactSpec,
    pinned_sha: str,
    target_plat: HostPlatform,
    tag: str,
    cfg: CacheFetchConfig,
    *,
    require_cadical: bool,
    runner: ProcessRunner,
    probe_version: bool,
) -> LeanResolution:
    """Downloads, safely extracts, markers, and swaps a Lean 4 archive."""
    tag_prefixes = (
        f"{STAGING_PREFIX}work-{tag}-",
        f"{STAGING_PREFIX}extract-{tag}-",
        f"{STALE_PREFIX}{dest_dir.name}-",
    )
    cleanup_stale_staging(lean_root, prefixes=tag_prefixes)
    work_dir = make_staging_path(lean_root, f"work-{tag}")
    stage_dir = make_staging_path(lean_root, f"extract-{tag}")
    try:
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ToolchainError(
                f"Failed to create Lean staging directory '{work_dir}': {exc}",
                error_code="TOOLCHAIN_STORAGE_ERROR",
                remediation=("Check cache directory permissions and free disk "
                             "space."),
                cause=exc) from exc
        staged_zip = cfg.fetcher.download_pinned(spec,
                                                 work_dir,
                                                 user_token=cfg.user_token)
        entries = safe_extract_zip(staged_zip, stage_dir, limits=cfg.limits)
        inner = find_lean_root_in_dir(
            stage_dir,
            target_plat,
            expected_root_name=f"lean-{spec.version}-{tag}")
        if inner is None:
            raise ToolchainIntegrityError(
                f"Extracted archive '{spec.name}' lacks expected sibling "
                "'{bin/lean, lib}' layout.")
        validated = validate_lean_installation(
            inner,
            platform_info=target_plat,
            platform_tag=tag,
            source=ResolutionSource.GCS_DOWNLOAD,
            version=spec.version,
            sha256=pinned_sha,
            require_cadical=require_cadical)
        marker_payload: dict[str, object] = {
            "artifact": spec.name,
            "version": spec.version,
            "platform_tag": tag,
            "sha256": pinned_sha,
            "lean_bin_sha256": compute_file_sha256(Path(validated.lean_bin)),
            "entry_count": len(entries),
        }
        if validated.cadical_bin is not None:
            marker_payload["cadical_bin_sha256"] = compute_file_sha256(
                Path(validated.cadical_bin))
        # Stage `.complete_<sha256>` before swap so content and marker appear
        # atomically together under the file lock.
        write_complete_marker(complete_marker_path(inner, pinned_sha),
                              marker_payload)
        atomic_replace_dir(inner, dest_dir)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        shutil.rmtree(stage_dir, ignore_errors=True)
    exe = target_plat.exe_suffix
    final_lean = dest_dir / "bin" / f"lean{exe}"
    final_cadical = (None if validated.cadical_bin is None else str(
        dest_dir / "bin" / f"cadical{exe}"))
    ver = (probe_lean_version(final_lean, runner, cfg.probe_timeout_sec)
           if probe_version else spec.version)
    return LeanResolution(lean_bin=str(final_lean),
                          root_dir=str(dest_dir),
                          lib_dir=str(dest_dir / "lib"),
                          cadical_bin=final_cadical,
                          version=ver,
                          platform_tag=tag,
                          sha256=pinned_sha,
                          source=ResolutionSource.GCS_DOWNLOAD)


def _read_cached_lean_locked(
    dest_dir: Path,
    lock_path: Path,
    spec: ArtifactSpec,
    target_plat: HostPlatform,
    tag: str,
    cfg: CacheFetchConfig,
    *,
    require_cadical: bool,
    runner: ProcessRunner,
    probe_version: bool,
) -> LeanResolution | None:
    """Reads cached Lean under lock, falling back on read-only cache trees."""
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(
                advisory_file_lock(lock_path, timeout_sec=cfg.lock_timeout_sec))
        except ToolchainError as exc:
            if not _is_readonly_lock_error(exc):
                raise
        return try_cached_lean(dest_dir,
                               spec,
                               target_plat,
                               tag,
                               require_cadical=require_cadical,
                               runner=runner,
                               probe_version=probe_version,
                               probe_timeout_sec=cfg.probe_timeout_sec)


def fetch_and_cache_lean(
    lean_root: Path,
    spec: ArtifactSpec,
    target_plat: HostPlatform,
    tag: str,
    cfg: CacheFetchConfig,
    *,
    require_cadical: bool,
    runner: ProcessRunner,
    probe_version: bool,
) -> LeanResolution:
    """Resolves cached Lean 4 install, fetching and extracting under lock."""
    dest_dir = lean_root / f"lean-{spec.version}-{tag}"
    _check_lean_cache_symlinks(dest_dir)
    lock_path = lean_root / f".lean-{tag}.lock"
    if not cfg.allow_download:
        if cfg.force_refresh or (not dest_dir.exists() and
                                 not lock_path.exists()):
            raise _missing_lean_error(dest_dir, spec)
        cached = _read_cached_lean_locked(dest_dir,
                                          lock_path,
                                          spec,
                                          target_plat,
                                          tag,
                                          cfg,
                                          require_cadical=require_cadical,
                                          runner=runner,
                                          probe_version=probe_version)
        if cached is not None:
            return cached
        raise _missing_lean_error(dest_dir, spec)
    pinned_sha = require_pinned_sha256(
        spec,
        remediation=("Provide a verified SHA-256 checksum in "
                     "`default_toolchain_manifest` or set "
                     f"{ENV_LEAN_OVERRIDE}."))
    with advisory_file_lock(lock_path, timeout_sec=cfg.lock_timeout_sec):
        if not cfg.force_refresh:
            cached = try_cached_lean(dest_dir,
                                     spec,
                                     target_plat,
                                     tag,
                                     require_cadical=require_cadical,
                                     runner=runner,
                                     probe_version=probe_version,
                                     probe_timeout_sec=cfg.probe_timeout_sec)
            if cached is not None:
                return cached
        return _install_lean_from_gcs(lean_root,
                                      dest_dir,
                                      spec,
                                      pinned_sha,
                                      target_plat,
                                      tag,
                                      cfg,
                                      require_cadical=require_cadical,
                                      runner=runner,
                                      probe_version=probe_version)
