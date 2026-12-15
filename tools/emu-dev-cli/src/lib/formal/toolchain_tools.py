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
"""Lean 4 layout verification and local Z3 / `libz3.so.4` capability probes."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
from pathlib import Path
import shutil
from typing import Final

from core.errors import redact_sensitive_text
from core.process import ProcessRunner
from lib.formal.toolchain_lock import resolve_override_path
from lib.formal.toolchain_models import (
    HostPlatform,
    LeanResolution,
    Z3Resolution,
)
from lib.formal.toolchain_parsing import (parse_lean_version_output,
                                          parse_z3_version_output)
from lib.formal.toolchain_types import (DEFAULT_TOOL_VERSION_TIMEOUT_SEC,
                                        ENV_Z3_LIB_OVERRIDE, ENV_Z3_OVERRIDE,
                                        ResolutionSource, ToolchainError,
                                        ToolchainIntegrityError,
                                        validate_positive_float)

_LINUX_X64_Z3_DIRS: Final[tuple[str, ...]] = (
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib64",
    "/usr/lib",
    "/usr/local/lib",
)
_LINUX_ARM64_Z3_DIRS: Final[tuple[str, ...]] = (
    "/usr/lib/aarch64-linux-gnu",
    "/usr/lib64",
    "/usr/lib",
    "/usr/local/lib",
)
_MACOS_ARM64_Z3_DIRS: Final[tuple[str, ...]] = ("/opt/homebrew/lib",
                                                "/usr/local/lib")
_MACOS_X64_Z3_DIRS: Final[tuple[str,
                                ...]] = ("/usr/local/lib", "/opt/homebrew/lib")


def find_lean_root_in_dir(
    base_dir: Path,
    platform_info: HostPlatform,
    *,
    expected_root_name: str | None = None,
) -> Path | None:
    """Locates the Lean installation root preserving sibling `{bin,lib}`."""
    exe = f"lean{platform_info.exe_suffix}"
    if base_dir.is_symlink() or not base_dir.is_dir():
        return None
    if (base_dir / "bin" / exe).is_file() and (base_dir / "lib").is_dir():
        return base_dir
    if expected_root_name:
        nested = base_dir / expected_root_name
        if (not nested.is_symlink() and nested.is_dir() and
            (nested / "bin" / exe).is_file() and (nested / "lib").is_dir()):
            return nested
    for sub in sorted(base_dir.iterdir()):
        if (sub.is_dir() and not sub.is_symlink() and
                not sub.name.startswith(".") and
            (sub / "bin" / exe).is_file() and (sub / "lib").is_dir()):
            return sub
    return None


_OUTPUT_PREVIEW_CHARS: Final[int] = 200


def _preview_output(text: str) -> str:
    """Collapses whitespace, redacts secrets, and bounds diagnostic previews."""
    single = " ".join(redact_sensitive_text(text).split())
    if len(single) <= _OUTPUT_PREVIEW_CHARS:
        return single
    return single[:_OUTPUT_PREVIEW_CHARS] + "..."


def probe_lean_version(
    lean_bin: Path,
    runner: ProcessRunner,
    timeout_sec: float = DEFAULT_TOOL_VERSION_TIMEOUT_SEC,
) -> str:
    """Runs `lean --version` and fails closed on errors/timeout/bad output."""
    timeout = validate_positive_float(timeout_sec, "timeout_sec")
    try:
        res = runner.run([str(lean_bin), "--version"],
                         check=False,
                         timeout_sec=timeout)
    except (OSError, ValueError, ToolchainError) as exc:
        raise ToolchainIntegrityError(
            f"Failed to execute Lean binary '{lean_bin}': {exc}",
            remediation="Verify execute bits and shared libraries in 'lib/'.",
            cause=exc) from exc
    if res.timed_out:
        raise ToolchainIntegrityError(
            f"Lean binary '{lean_bin}' timed out after {timeout:g}s during "
            "'--version' probe.",
            remediation=("Verify the Lean binary is not hanging and increase "
                         "tool_version_timeout_sec if needed."))
    if not res.ok:
        err_preview = _preview_output(res.stderr or res.stdout)
        detail = f" ({err_preview})" if err_preview else ""
        raise ToolchainIntegrityError(
            f"Lean binary '{lean_bin}' exited with code {res.returncode} "
            f"during '--version' probe{detail}.",
            remediation=("Verify sibling shared libraries in 'lib/' match the "
                         "host OS/architecture or re-extract the archive."))
    combined = f"{res.stdout}\n{res.stderr}"
    parsed = parse_lean_version_output(combined)
    if parsed is None:
        snippet = _preview_output(combined) or "<empty>"
        raise ToolchainIntegrityError(
            f"Lean binary '{lean_bin}' returned unparseable '--version' "
            f"output: {snippet!r}.",
            remediation=("Verify the path points to a valid Lean 4 binary "
                         "supporting '--version'."))
    return parsed


def validate_lean_installation(
    root_or_bin: Path,
    *,
    platform_info: HostPlatform,
    platform_tag: str,
    source: ResolutionSource,
    version: str,
    sha256: str | None = None,
    require_cadical: bool = True,
    runner: ProcessRunner | None = None,
    probe_version: bool = False,
    timeout_sec: float = DEFAULT_TOOL_VERSION_TIMEOUT_SEC,
) -> LeanResolution:
    """Verifies a Lean 4 layout has `bin/lean[.exe]`, `lib/`, and `cadical`."""
    timeout = validate_positive_float(timeout_sec, "timeout_sec")
    exe = platform_info.exe_suffix
    lean_name = f"lean{exe}"
    cadical_name = f"cadical{exe}"
    if root_or_bin.is_file():
        if root_or_bin.parent.name != "bin":
            raise ToolchainIntegrityError(
                f"Lean binary '{root_or_bin}' must reside inside a 'bin/' "
                "directory with a sibling 'lib/' directory.",
                remediation="Keep extracted lean-<ver>-<plat>/{bin,lib} intact."
            )
        root_dir = root_or_bin.parent.parent
        lean_bin = root_or_bin
    elif root_or_bin.is_dir():
        found = find_lean_root_in_dir(
            root_or_bin,
            platform_info,
            expected_root_name=f"lean-{version}-{platform_tag}")
        root_dir = root_or_bin if found is None else found
        lean_bin = root_dir / "bin" / lean_name
    else:
        raise ToolchainIntegrityError(
            f"Lean path does not exist: '{root_or_bin}'.",
            remediation="Provide a valid Lean root dir or bin/lean binary.")

    if not lean_bin.is_file():
        raise ToolchainIntegrityError(
            f"Missing Lean executable '{lean_bin}'.",
            remediation="Re-extract the Lean archive cleanly.")
    lib_dir = root_dir / "lib"
    if not lib_dir.is_dir():
        raise ToolchainIntegrityError(
            f"Lean binary '{lean_bin}' is missing required sibling 'lib/' "
            f"directory at '{lib_dir}'.",
            remediation=f"Keep both 'bin/' and 'lib/' from lean-{version} "
            "archive.")
    cadical_path = root_dir / "bin" / cadical_name
    cadical_bin = str(cadical_path) if cadical_path.is_file() else None
    if require_cadical and cadical_bin is None:
        raise ToolchainIntegrityError(
            f"Lean installation at '{root_dir}' is missing sibling "
            f"'bin/{cadical_name}' required for `bv_decide`.",
            remediation=(f"Re-extract the full Lean {version} archive "
                         f"preserving `bin/{cadical_name}`."))

    resolved_version = (probe_lean_version(lean_bin, runner, timeout)
                        if probe_version and runner is not None else version)

    return LeanResolution(lean_bin=str(lean_bin),
                          root_dir=str(root_dir),
                          lib_dir=str(lib_dir),
                          cadical_bin=cadical_bin,
                          version=resolved_version,
                          platform_tag=platform_tag,
                          sha256=sha256,
                          source=source)


def default_z3_lib_dirs(platform_info: HostPlatform) -> tuple[Path, ...]:
    """Returns arch-appropriate shared-library probe dirs for `libz3`."""
    if platform_info.is_windows:
        return ()
    if platform_info.is_macos:
        dirs = (_MACOS_ARM64_Z3_DIRS if platform_info.lean_tag
                == "darwin_aarch64" else _MACOS_X64_Z3_DIRS)
        return tuple(Path(p) for p in dirs)
    dirs = (_LINUX_ARM64_Z3_DIRS if platform_info.lean_tag == "linux_aarch64"
            else _LINUX_X64_Z3_DIRS)
    return tuple(Path(p) for p in dirs)


def default_z3_fallback_hint(platform_info: HostPlatform) -> str:
    """Returns fallback guidance when local Z3 / `libz3` is absent."""
    if platform_info.is_macos:
        return ("Local Z3 / libz3.dylib not found on macOS. Fall back to "
                "Lean 4 `bv_decide` / `decide` (via `bin/cadical`), or install "
                "Z3 with `brew install z3` and retry.")
    if platform_info.is_windows:
        return ("Local Z3 / libz3.dll not found on Windows. Fall back to "
                "Lean 4 `bv_decide` / `decide` (via `bin/cadical.exe`), or set "
                f"{ENV_Z3_OVERRIDE} / {ENV_Z3_LIB_OVERRIDE}.")
    return ("Local Z3 / libz3.so.4 not found on Linux. Fall back to Lean 4 "
            "`bv_decide` / `decide`, install `z3` / `libz3-4`, or set "
            f"{ENV_Z3_OVERRIDE} / {ENV_Z3_LIB_OVERRIDE}.")


def _probe_z3_version(z3_bin: Path, runner: ProcessRunner,
                      timeout_sec: float) -> str | None:
    try:
        res = runner.run([str(z3_bin), "--version"],
                         check=False,
                         timeout_sec=timeout_sec)
    except (OSError, ValueError, ToolchainError):
        return None
    if not res.ok:
        return None
    return parse_z3_version_output(f"{res.stdout}\n{res.stderr}")


def _find_libz3(platform_info: HostPlatform,
                search_dirs: Sequence[Path]) -> Path | None:
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for lib_name in platform_info.z3_lib_names:
            cand = directory / lib_name
            if cand.is_file():
                return cand
    return None


def _resolve_existing_override(
    explicit: str | os.PathLike[str] | None,
    env: Mapping[str, str],
    env_var: str,
    label: str,
    missing_prefix: str,
    platform_info: HostPlatform,
) -> tuple[Path, ResolutionSource] | None:
    hit = resolve_override_path(explicit, env, env_var, label)
    if hit is None:
        return None
    cand, src, used_label = hit
    if not cand.is_file():
        desc = (f"Explicit {missing_prefix}" if src is ResolutionSource.EXPLICIT
                else f"{missing_prefix} override {used_label}")
        raise ToolchainError(
            f"{desc} not found: '{cand}'.",
            remediation=default_z3_fallback_hint(platform_info))
    return cand, src


def probe_z3(
    *,
    platform_info: HostPlatform,
    runner: ProcessRunner,
    env: Mapping[str, str],
    explicit_z3_bin: str | os.PathLike[str] | None = None,
    explicit_libz3: str | os.PathLike[str] | None = None,
    lib_search_dirs: Sequence[Path] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    probe_version: bool = True,
    required: bool = False,
    timeout_sec: float = DEFAULT_TOOL_VERSION_TIMEOUT_SEC,
) -> Z3Resolution:
    """Probes `z3` executable and `libz3` shared library with fallback hints."""
    timeout = validate_positive_float(timeout_sec, "timeout_sec")
    z3_bin_path: Path | None = None
    bin_src = ResolutionSource.UNAVAILABLE
    bin_ov = _resolve_existing_override(explicit_z3_bin, env, ENV_Z3_OVERRIDE,
                                        "z3_bin", "Z3 executable",
                                        platform_info)
    if bin_ov is not None:
        z3_bin_path, bin_src = bin_ov
    else:
        hit = which_fn(f"z3{platform_info.exe_suffix}")
        if hit and Path(hit).is_file():
            z3_bin_path, bin_src = Path(hit), ResolutionSource.SYSTEM_PATH

    lib_path: Path | None = None
    lib_src = ResolutionSource.UNAVAILABLE
    lib_ov = _resolve_existing_override(explicit_libz3, env,
                                        ENV_Z3_LIB_OVERRIDE, "libz3_path",
                                        "libz3 library", platform_info)
    if lib_ov is not None:
        lib_path, lib_src = lib_ov
    else:
        dirs = (default_z3_lib_dirs(platform_info)
                if lib_search_dirs is None else lib_search_dirs)
        found = _find_libz3(platform_info, dirs)
        if found is not None:
            lib_path, lib_src = found, ResolutionSource.SYSTEM_LIBRARY

    source = bin_src if z3_bin_path is not None else lib_src
    if z3_bin_path is None and lib_path is None:
        hint = default_z3_fallback_hint(platform_info)
        if required:
            raise ToolchainError(
                "Z3 solver (CLI binary or libz3 library) is not available.",
                remediation=hint)
        return Z3Resolution(available=False,
                            z3_bin=None,
                            libz3_path=None,
                            version=None,
                            source=ResolutionSource.UNAVAILABLE,
                            fallback_hint=hint)
    version = (_probe_z3_version(z3_bin_path, runner, timeout)
               if probe_version and z3_bin_path is not None else None)
    return Z3Resolution(
        available=True,
        z3_bin=None if z3_bin_path is None else str(z3_bin_path),
        libz3_path=None if lib_path is None else str(lib_path),
        version=version,
        source=source,
        fallback_hint=None)
