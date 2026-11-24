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
"""Java runtime probing and `tla2tools.jar` compatibility checks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
from pathlib import Path
import shutil

from core.process import ProcessRunner
from lib.formal.toolchain_archive import (compute_file_sha256,
                                          inspect_jar_classfile_versions,
                                          verify_file_sha256)
from lib.formal.toolchain_lock import resolve_override_path, validate_path_arg
from lib.formal.toolchain_models import (HostPlatform, JavaResolution,
                                         TlaToolsResolution)
from lib.formal.toolchain_parsing import (classfile_major_to_java_label,
                                          java_major_to_max_classfile,
                                          parse_java_version_output)
from lib.formal.toolchain_types import (
    DEFAULT_JAVA_VERSION_TIMEOUT_SEC, DEFAULT_MAX_ARCHIVE_ENTRIES,
    DEFAULT_MIN_JAVA_MAJOR, ENV_JAVA_OVERRIDE, GLINUX_JAVA_BIN,
    JAVA_CLASSFILE_BASE, PREBUILT_JDK_SERIES, ResolutionSource, ToolchainError,
    ToolchainIntegrityError, validate_positive_float, validate_positive_int)


def _jdk_java_relpaths(subdir: str,
                       platform_info: HostPlatform) -> tuple[Path, ...]:
    exe = f"java{platform_info.exe_suffix}"
    if platform_info.is_macos:
        return (Path(subdir, "Contents", "Home", "bin",
                     exe), Path(subdir, "bin", exe))
    return (Path(subdir, "bin", exe),)


def iter_jdk_candidates(
    workspace_roots: Sequence[Path],
    platform_info: HostPlatform,
    *,
    glinux_java_bin: str | os.PathLike[str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[tuple[Path, ResolutionSource, str], ...]:
    """Returns deduplicated `(path, source, label)` Java probe candidates.

    Order: `jbr25` -> `jbr-next` (JDK 21) -> `jdk17` (per workspace root) ->
    gLinux `/usr/local/buildtools/java/jdk/bin/java` -> `PATH` `java`.
    """
    candidates: list[tuple[Path, ResolutionSource, str]] = []
    seen: set[str] = set()

    def _add(path: Path, source: ResolutionSource, label: str) -> None:
        key = os.path.normpath(os.fspath(path))
        if key not in seen:
            seen.add(key)
            candidates.append((path, source, label))

    for series in PREBUILT_JDK_SERIES:
        for root in workspace_roots:
            jdk_base = root / "prebuilts" / "studio" / "jdk" / series
            for subdir in platform_info.jdk_subdirs:
                for rel in _jdk_java_relpaths(subdir, platform_info):
                    _add(jdk_base / rel, ResolutionSource.WORKSPACE_PREBUILT,
                         f"{series}/{subdir}")
    if glinux_java_bin is None:
        if not platform_info.is_windows and not platform_info.is_macos:
            _add(Path(GLINUX_JAVA_BIN), ResolutionSource.GLINUX_SYSTEM,
                 "glinux-jdk")
    else:
        raw_gl = os.fspath(glinux_java_bin).strip()
        if raw_gl:
            _add(validate_path_arg(raw_gl, "glinux_java_bin"),
                 ResolutionSource.GLINUX_SYSTEM, "glinux-jdk")
    path_hit = which_fn(f"java{platform_info.exe_suffix}")
    if path_hit:
        _add(Path(path_hit), ResolutionSource.SYSTEM_PATH, "path-java")
    return tuple(candidates)


def _probe_single_java(
    candidate: Path,
    *,
    source: ResolutionSource,
    label: str,
    runner: ProcessRunner,
    min_major: int,
    required_classfile_major: int | None,
    timeout_sec: float,
) -> tuple[JavaResolution | None, str]:
    if not candidate.is_file():
        return None, f"{label} ({candidate}): not found"
    try:
        res = runner.run([str(candidate), "-version"],
                         check=False,
                         timeout_sec=timeout_sec)
    except (OSError, ValueError, ToolchainError) as exc:
        return None, f"{label} ({candidate}): launch error ({exc})"
    if res.timed_out:
        return None, f"{label} ({candidate}): timed out"
    if not res.ok:
        return None, f"{label} ({candidate}): exit code {res.returncode}"
    parsed = parse_java_version_output(f"{res.stderr}\n{res.stdout}")
    if parsed is None:
        return None, f"{label} ({candidate}): unparseable version output"
    major, ver_str = parsed
    max_cf = java_major_to_max_classfile(major)
    if major < min_major:
        return None, (f"{label} ({candidate}): Java {major} ({ver_str}) "
                      f"< required minimum {min_major}")
    if (required_classfile_major is not None and
            max_cf < required_classfile_major):
        return None, (f"{label} ({candidate}): max classfile {max_cf}.0 "
                      f"(Java {major}) < required {required_classfile_major}.0")
    return JavaResolution(path=str(candidate),
                          version=ver_str,
                          major=major,
                          max_classfile_major=max_cf,
                          source=source,
                          label=label), ""


def _recommended_jdk_hint(min_major: int) -> str:
    if min_major > 21:
        return "prebuilts/studio/jdk/jbr25"
    if min_major > 17:
        return "prebuilts/studio/jdk/jbr-next"
    return "prebuilts/studio/jdk/jdk17"


def resolve_java(
    *,
    workspace_roots: Sequence[Path],
    platform_info: HostPlatform,
    runner: ProcessRunner,
    env: Mapping[str, str],
    explicit_java_bin: str | os.PathLike[str] | None = None,
    glinux_java_bin: str | os.PathLike[str] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    min_major: int = DEFAULT_MIN_JAVA_MAJOR,
    required_classfile_major: int | None = None,
    timeout_sec: float = DEFAULT_JAVA_VERSION_TIMEOUT_SEC,
) -> JavaResolution:
    """Resolves a compatible modern Java runtime or raises `ToolchainError`."""
    req_major = validate_positive_int(min_major, "min_major")
    timeout = validate_positive_float(timeout_sec, "java_version_timeout_sec")
    req_cf = (validate_positive_int(required_classfile_major,
                                    "required_classfile_major")
              if required_classfile_major is not None else None)
    eff_major = (max(req_major, req_cf -
                     JAVA_CLASSFILE_BASE) if req_cf is not None else req_major)

    override = resolve_override_path(explicit_java_bin, env, ENV_JAVA_OVERRIDE,
                                     "java_bin")
    if override is not None:
        cand, src, label = override
        hit, reason = _probe_single_java(
            cand,
            source=src,
            label="explicit" if src is ResolutionSource.EXPLICIT else label,
            runner=runner,
            min_major=req_major,
            required_classfile_major=req_cf,
            timeout_sec=timeout)
        if hit is not None:
            return hit
        if src is ResolutionSource.EXPLICIT:
            raise ToolchainError(
                f"Explicit Java runtime rejected: {reason}.",
                remediation=f"Provide a valid Java >= {eff_major} executable.")
        raise ToolchainError(
            f"Java override {ENV_JAVA_OVERRIDE} rejected: {reason}.",
            remediation=(f"Unset {ENV_JAVA_OVERRIDE} or point it to a valid "
                         f"Java >= {eff_major} binary."))

    reasons: list[str] = []
    for cand, src, label in iter_jdk_candidates(workspace_roots,
                                                platform_info,
                                                glinux_java_bin=glinux_java_bin,
                                                which_fn=which_fn):
        hit, reason = _probe_single_java(cand,
                                         source=src,
                                         label=label,
                                         runner=runner,
                                         min_major=req_major,
                                         required_classfile_major=req_cf,
                                         timeout_sec=timeout)
        if hit is not None:
            return hit
        reasons.append(reason)
    summary = "; ".join(reasons) if reasons else "no candidate paths"
    jdk_hint = _recommended_jdk_hint(eff_major)
    raise ToolchainError(
        f"No compatible Java >= {eff_major} runtime found. Checked: {summary}",
        remediation=(f"Install JDK >= {eff_major}, check out {jdk_hint}, or "
                     f"set {ENV_JAVA_OVERRIDE}."),
        details={"rejected_candidates": reasons})


def assert_java_jar_compatible(
    java: JavaResolution,
    jar_max_classfile_major: int,
    *,
    jar_path: str,
    tlc_classfile_major: int | None = None,
    tlc_classfile_minor: int = 0,
) -> None:
    """Rejects pairing a JAR whose bytecode exceeds `java`'s ceiling."""
    if jar_max_classfile_major > java.max_classfile_major:
        jar_lbl = classfile_major_to_java_label(jar_max_classfile_major)
        java_lbl = classfile_major_to_java_label(java.max_classfile_major)
        detail = (f" (tlc2/TLC.class={tlc_classfile_major}."
                  f"{tlc_classfile_minor})"
                  if tlc_classfile_major is not None else "")
        raise ToolchainIntegrityError(
            f"Incompatible JVM/JAR bytecode for '{jar_path}': max classfile "
            f"version {jar_max_classfile_major}.0 ({jar_lbl}){detail} exceeds "
            f"runtime '{java.path}' ceiling {java.max_classfile_major}.0 "
            f"({java_lbl}, version {java.version}).",
            remediation=(
                "Use upstream classfile-52.0 tla2tools.jar (never pair "
                "Google3 classfile-69.0 libtlatools.jar with JDK 17/21), or "
                "select a newer Java runtime (e.g., jbr25 or JDK 27)."),
            details={
                "jar_path": jar_path,
                "jar_max_classfile_major": jar_max_classfile_major,
                "java_major": java.major,
                "java_max_classfile_major": java.max_classfile_major
            })


def validate_tla2tools_jar(
    jar_path: Path,
    *,
    version: str,
    source: ResolutionSource,
    expected_sha256: str | None = None,
    expected_max_classfile: int | None = None,
    java: JavaResolution | None = None,
    max_bytes: int | None = None,
    max_entries: int = DEFAULT_MAX_ARCHIVE_ENTRIES,
) -> TlaToolsResolution:
    """Validates SHA-256 and classfile versions of `tla2tools.jar`."""
    if not jar_path.is_file():
        raise ToolchainIntegrityError(
            f"tla2tools JAR not found: '{jar_path}'.",
            remediation="Provide an existing tla2tools.jar path.")
    if expected_sha256 is not None:
        digest = verify_file_sha256(jar_path,
                                    expected_sha256,
                                    label="tla2tools.jar",
                                    max_bytes=max_bytes)
    else:
        digest = compute_file_sha256(jar_path, max_bytes=max_bytes)
    tlc_major, tlc_minor, max_major = inspect_jar_classfile_versions(
        jar_path, max_entries=max_entries)
    if (expected_max_classfile is not None and
            max_major > expected_max_classfile):
        raise ToolchainIntegrityError(
            f"tla2tools JAR '{jar_path}' classfile major version {max_major}.0 "
            f"({classfile_major_to_java_label(max_major)}) exceeds pinned "
            f"limit {expected_max_classfile}.0 "
            f"({classfile_major_to_java_label(expected_max_classfile)}).",
            remediation=(f"Use upstream tla2tools.jar compiled to classfile "
                         f"<= {expected_max_classfile}.0 (not Google3 "
                         "classfile-69.0 libtlatools.jar)."),
            details={
                "jar_path": str(jar_path),
                "tlc_classfile_major": tlc_major,
                "max_classfile_major": max_major,
                "expected_max_classfile": expected_max_classfile
            })
    if java is not None:
        assert_java_jar_compatible(java,
                                   max_major,
                                   jar_path=str(jar_path),
                                   tlc_classfile_major=tlc_major,
                                   tlc_classfile_minor=tlc_minor)
    return TlaToolsResolution(path=str(jar_path),
                              version=version,
                              sha256=digest,
                              tlc_classfile_major=tlc_major,
                              tlc_classfile_minor=tlc_minor,
                              max_classfile_major=max_major,
                              source=source)
