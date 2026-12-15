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
"""Bazel-free POSIX installer for `emu-dev-cli` using system Python and `protoc`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import re
import shutil
import tempfile
from typing import Any

from core.errors import UsageError
from core.process import ProcessRunner, SubprocessRunner
from install import installer
from install import release_copy as _release_copy
from install import staging_flow as _staging_flow
from install.installer_fs_ops import (
    ensure_managed_dir, is_managed_path, resolve_session_user_fs,
    safe_copy_file, safe_copytree, safe_symlink, safe_write_text,
)
from install.no_bazel_stage import (
    stage_smoke_and_swap_release, validate_release_dir_target,
)
from install.resource_monitor_bundle import copy_resource_monitor_to_release_lib
from install.user_home_fs import TargetUserIdentity, UserHomeFs
from lib.source_config import ensure_codesearch_urls_config
from lib.version import (
    SHORT_COMMIT_LEN, UNKNOWN_COMMIT, inspect_source_version, write_installed_version,
)

# Service proto directories referenced by `protos/aemu-grpc/src/aemu/proto/BUILD.bazel`.
PROTO_SERVICE_DIRS: tuple[str, ...] = (
    "adb", "bluetooth", "emulator-controller", "emulator-stats",
    "incubating/avd", "incubating/car", "incubating/modem",
    "incubating/recording", "incubating/sensor", "incubating/virtualscene",
    "snapshot", "ui-controller", "waterfall", "webrtc",
)

_PROTO_OUTPUT_SUFFIXES: tuple[str, ...] = ("_pb2.py", "_pb2_grpc.py")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_PROTOC_TIMEOUT_SEC: float = 120.0
_DEFAULT_PROTOC_PATHS: tuple[str, ...] = ("/usr/bin/protoc",)
_DEFAULT_GRPC_PLUGIN_PATHS: tuple[str, ...] = ("/usr/bin/grpc_python_plugin",)

POSIX_LAUNCHER_SCRIPT: str = """#!/usr/bin/env bash
set -euo pipefail

exe="$0"
hops=0
while [ -L "$exe" ] && [ "$hops" -lt 40 ]; do
  hops=$((hops + 1))
  link_dir="$(cd -P "$(dirname "$exe")" && pwd)"
  link_target="$(readlink "$exe")"
  case "$link_target" in
    /*) exe="$link_target" ;;
    *) exe="$link_dir/$link_target" ;;
  esac
done
exe_dir="$(cd -P "$(dirname "$exe")" && pwd)"
exe="$exe_dir/$(basename "$exe")"
lib="$exe_dir/lib"

if [ -z "${PYTHONPYCACHEPREFIX:-}" ] && [ -n "${HOME:-}" ]; then
  export PYTHONPYCACHEPREFIX="$HOME/.cache/emu-dev-cli/pycache"
fi
export PYTHONPATH="$lib${PYTHONPATH:+:$PYTHONPATH}"
export EMU_DEV_CLI_LAUNCHER_EXE="$exe"
exec python3 "$lib/__main__.py" "$@"
"""

_LINK_FS_OPS = {
    "ensure_managed_dir": ensure_managed_dir,
    "is_managed_path": is_managed_path,
    "safe_copy_file": safe_copy_file,
    "safe_symlink": safe_symlink,
}


@dataclass(frozen=True)
class NoBazelInstallResult:
    """Structured outcome of a `--no-bazel` `emu-dev-cli` installation."""

    release_dir: Path
    release_bin: Path
    installed_paths: tuple[Path, ...]
    proto_count: int
    version_record: dict[str, Any]
    skill_files: tuple[str, ...]


def resolve_aemu_root(start_dir: Path | str) -> Path:
    """Locates the `aemu` repository root containing `tools/emu-dev-cli` and `protos/`."""
    resolved = Path(start_dir).resolve()
    for cand in (resolved / "hardware" / "google" / "aemu", resolved, *resolved.parents):
        has_cli = (cand / "tools" / "emu-dev-cli" / "src" / "__main__.py").is_file()
        has_protos = (cand / "protos" / "services").is_dir() or (
            cand / "protos" / "aemu-grpc"
        ).is_dir()
        if has_cli and has_protos:
            return cand
    if resolved.name == "emu-dev-cli" and resolved.parent.name == "tools":
        parent_root = resolved.parents[1]
        if (parent_root / "tools" / "emu-dev-cli" / "src" / "__main__.py").is_file():
            return parent_root
    raise UsageError(
        f"Could not locate an aemu repository root from '{start_dir}'.",
        remediation=(
            "Run install.py from an aemu checkout containing tools/emu-dev-cli, "
            "protos/aemu-grpc/src/aemu, and protos/services."
        ),
    )


def validate_commit_sha(raw_commit: str | None) -> str | None:
    """Validates an optional `--commit` hexadecimal SHA override."""
    if raw_commit is None:
        return None
    cleaned = raw_commit.strip()
    if not _COMMIT_SHA_RE.match(cleaned):
        raise UsageError(
            f"Invalid --commit value {raw_commit!r}: expected a 7- to 64-char hex git SHA.",
            remediation="Pass a valid git commit SHA (e.g. --commit abcdef123456) or omit --commit.",
        )
    return cleaned.lower()


def _is_executable_file(path: str) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _resolve_tool_binary(
    explicit_path: str | None, tool_name: str, flag_name: str,
    fallback_paths: Sequence[str], *, which_fn: Callable[[str], str | None], install_hint: str,
) -> str:
    if explicit_path is not None:
        cleaned = explicit_path.strip()
        if not cleaned or not _is_executable_file(cleaned):
            raise UsageError(
                f"Specified {flag_name} executable is missing or not executable: {explicit_path!r}.",
                remediation=f"Pass a valid executable path to {flag_name}.",
            )
        return cleaned
    for candidate in (which_fn(tool_name) or "", *fallback_paths):
        if _is_executable_file(candidate):
            return candidate
    raise UsageError(
        f"Could not locate '{tool_name}' required for --no-bazel installation.",
        remediation=f"{install_hint}, pass {flag_name}, or run install.py without --no-bazel.",
    )


def resolve_protoc_tools(
    protoc_path: str | None = None, grpc_plugin_path: str | None = None,
    *, which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[str, str]:
    """Resolves system `protoc` and `grpc_python_plugin` executable paths."""
    protoc_bin = _resolve_tool_binary(
        protoc_path, "protoc", "--protoc", _DEFAULT_PROTOC_PATHS,
        which_fn=which_fn, install_hint="Install protobuf-compiler",
    )
    grpc_bin = _resolve_tool_binary(
        grpc_plugin_path, "grpc_python_plugin", "--grpc-python-plugin",
        _DEFAULT_GRPC_PLUGIN_PATHS,
        which_fn=which_fn, install_hint="Install protobuf-compiler-grpc",
    )
    return protoc_bin, grpc_bin


def collect_service_protos(
    aemu_root: Path, service_dirs: Sequence[str] = PROTO_SERVICE_DIRS,
) -> tuple[list[Path], list[Path]]:
    """Collects include directories and `.proto` sources under `protos/services`."""
    services_root = aemu_root / "protos" / "services"
    if not services_root.is_dir():
        raise UsageError(
            f"Missing service proto directory for --no-bazel install: {services_root}",
            remediation="Ensure 'protos/services' is present in the aemu checkout (or sparse-checkout).",
        )
    missing = [rel for rel in service_dirs if not (services_root / rel).is_dir()]
    if missing:
        raise UsageError(
            f"Missing service proto directories under '{services_root}': {', '.join(missing)}",
            remediation="Ensure all protos/services subdirectories are checked out before running --no-bazel.",
        )
    include_dirs = [services_root / rel for rel in service_dirs]
    proto_files = sorted(proto for inc_dir in include_dirs for proto in inc_dir.glob("*.proto"))
    if not proto_files:
        raise UsageError(
            f"No .proto files found under '{services_root}' for --no-bazel install.",
            remediation="Verify protos/services subdirectories are checked out before running --no-bazel.",
        )
    return include_dirs, proto_files


def stage_aemu_grpc_package(
    aemu_root: Path, release_lib_dir: Path, *, user_fs: UserHomeFs | None,
) -> None:
    """Copies `protos/aemu-grpc/src/aemu` into `<release_lib_dir>/aemu` via upstream helpers."""
    grpc_src = aemu_root / "protos" / "aemu-grpc" / "src" / "aemu"
    if not grpc_src.is_dir():
        raise UsageError(
            f"Missing aemu-grpc package directory for --no-bazel install: {grpc_src}",
            remediation="Ensure 'protos/aemu-grpc/src/aemu' is present in the aemu checkout.",
        )
    safe_copytree(
        grpc_src, release_lib_dir / "aemu", user_fs=user_fs, symlinks=False, dirs_exist_ok=True
    )


def _run_protoc_to_dir(
    include_dirs: Sequence[Path], proto_files: Sequence[Path], stage_dir: Path,
    *, runner: ProcessRunner, protoc_bin: str, grpc_plugin_bin: str,
) -> None:
    cmd = [
        protoc_bin, f"--plugin=protoc-gen-grpc_python={grpc_plugin_bin}",
        *(f"-I{inc}" for inc in include_dirs),
        f"--python_out={stage_dir}", f"--grpc_python_out={stage_dir}",
        *(str(proto) for proto in proto_files),
    ]
    runner.run(
        cmd, timeout_sec=_PROTOC_TIMEOUT_SEC, check=True,
        remediation=(
            "Verify protoc and grpc_python_plugin versions are compatible "
            "with protos/services, or install via Bazel."
        ),
    )


def _copy_compiled_protos(
    stage_dir: Path, release_lib_dir: Path, *, user_fs: UserHomeFs | None
) -> None:
    proto_out_dir = release_lib_dir / "aemu" / "proto"
    ensure_managed_dir(proto_out_dir, user_fs)
    for generated in sorted(stage_dir.iterdir()):
        if generated.is_file() and generated.name.endswith(_PROTO_OUTPUT_SUFFIXES):
            safe_copy_file(generated, proto_out_dir / generated.name, user_fs)
            safe_copy_file(generated, release_lib_dir / generated.name, user_fs)


def compile_service_protos(
    aemu_root: Path, release_lib_dir: Path, *,
    user_fs: UserHomeFs | None, runner: ProcessRunner, protoc_bin: str,
    grpc_plugin_bin: str, service_dirs: Sequence[str] = PROTO_SERVICE_DIRS,
) -> int:
    """Compiles `protos/services` into both `lib/aemu/proto` and top-level `lib/`."""
    include_dirs, proto_files = collect_service_protos(aemu_root, service_dirs)
    with tempfile.TemporaryDirectory(prefix="emu_dev_cli_protos_") as stage_tmp:
        stage_dir = Path(stage_tmp)
        _run_protoc_to_dir(
            include_dirs, proto_files, stage_dir,
            runner=runner, protoc_bin=protoc_bin, grpc_plugin_bin=grpc_plugin_bin,
        )
        _copy_compiled_protos(stage_dir, release_lib_dir, user_fs=user_fs)
    return len(proto_files)


def write_posix_launcher(release_bin: Path, *, user_fs: UserHomeFs | None) -> None:
    """Writes the executable bash launcher script to `release_bin`."""
    ensure_managed_dir(release_bin.parent, user_fs)
    managed = is_managed_path(release_bin, user_fs)
    if not managed and (release_bin.exists() or release_bin.is_symlink()):
        _release_copy.safe_unlink(str(release_bin))
        if release_bin.is_symlink():
            raise PermissionError(
                f"Refusing to write launcher through unremovable symlink: {release_bin}"
            )
    safe_write_text(release_bin, POSIX_LAUNCHER_SCRIPT, user_fs=user_fs, mode=0o755)
    if not managed:
        os.chmod(release_bin, 0o755)


def resolve_no_bazel_version_source(
    aemu_root: Path, *, commit_override: str | None = None,
) -> dict[str, Any]:
    """Builds version metadata from git history or an explicit `--commit` override."""
    validated = validate_commit_sha(commit_override)
    inspected = inspect_source_version(aemu_root)
    if validated is None:
        return inspected
    inspected_commit = str(inspected.get("commit") or UNKNOWN_COMMIT)
    if inspected_commit != UNKNOWN_COMMIT and inspected_commit.lower().startswith(validated):
        return inspected
    return {
        "commit": validated,
        "commit_short": validated[:SHORT_COMMIT_LEN],
        "commit_date": "",
        "commit_subject": "",
        "dirty": False,
        "source_dir": str(aemu_root.resolve()),
    }


def expand_user_path(
    raw_path: str | os.PathLike[str], home_dir: Path | None, *, flag_name: str = "--extra-bin-dir",
) -> Path:
    """Expands `~` against `home_dir` (when provided) instead of process `$HOME`."""
    text = os.fspath(raw_path).strip()
    if not text:
        raise UsageError(
            f"Empty {flag_name} value is not allowed.",
            remediation=f"Pass a non-empty path to {flag_name}.",
        )
    if home_dir is not None and (text == "~" or text.startswith(("~/", "~\\"))):
        suffix = text[2:] if len(text) > 1 else ""
        return Path(os.path.abspath(os.path.join(str(home_dir), suffix)))
    return Path(os.path.abspath(os.path.expanduser(text)))


def link_launcher_targets(
    release_bin: Path, primary_dest: Path | None,
    extra_bin_dirs: Sequence[str | os.PathLike[str]], *,
    user_fs: UserHomeFs | None, home_dir: Path | None = None,
) -> tuple[Path, ...]:
    """Creates missing bin directories and links `release_bin` to all target paths."""
    raw_targets: list[Path] = []
    if primary_dest is not None:
        raw_targets.append(expand_user_path(primary_dest, home_dir, flag_name="--install-path"))
    for raw_dir in extra_bin_dirs:
        raw_targets.append(expand_user_path(raw_dir, home_dir) / release_bin.name)

    deduped: list[Path] = []
    seen: set[str] = set()
    for target in raw_targets:
        key = os.path.abspath(str(target))
        if key not in seen:
            seen.add(key)
            deduped.append(target)

    for dest in deduped:
        ensure_managed_dir(dest.parent, user_fs)
        _staging_flow.link_launcher_destination(
            str(release_bin), str(dest), user_fs, _release_copy, _LINK_FS_OPS,
            symlink_fn=os.symlink,
        )
    return tuple(deduped)


def _validate_no_bazel_prereqs(
    aemu_root: Path | str, *, commit: str | None, protoc_path: str | None,
    grpc_plugin_path: str | None, platform_name: str | None,
    which_fn: Callable[[str], str | None],
) -> tuple[Path, Path, str | None, str, str, list[Path], list[Path]]:
    plat = (platform_name if platform_name is not None else platform.system()).lower()
    if plat.startswith("win"):
        raise UsageError(
            "--no-bazel installation is supported only on POSIX hosts (Linux/macOS).",
            remediation="Run install.py without --no-bazel on Windows.",
        )
    validated_commit = validate_commit_sha(commit)
    resolved_root = resolve_aemu_root(aemu_root)
    cli_src_dir = resolved_root / "tools" / "emu-dev-cli" / "src"
    if not (cli_src_dir / "__main__.py").is_file():
        raise UsageError(
            f"Missing emu-dev-cli source entry point: {cli_src_dir / '__main__.py'}",
            remediation="Ensure tools/emu-dev-cli/src is checked out before running --no-bazel.",
        )
    grpc_dir = resolved_root / "protos" / "aemu-grpc" / "src" / "aemu"
    if not grpc_dir.is_dir():
        raise UsageError(
            f"Missing aemu-grpc package directory for --no-bazel install: {grpc_dir}",
            remediation="Ensure 'protos/aemu-grpc/src/aemu' is present in the aemu checkout.",
        )
    include_dirs, proto_files = collect_service_protos(resolved_root)
    protoc_bin, grpc_plugin_bin = resolve_protoc_tools(
        protoc_path, grpc_plugin_path, which_fn=which_fn
    )
    return (
        resolved_root, cli_src_dir, validated_commit,
        protoc_bin, grpc_plugin_bin, include_dirs, proto_files,
    )


def install_without_bazel(
    aemu_root: Path | str, dest_path: Path | str, *,
    extra_bin_dirs: Sequence[str | os.PathLike[str]] = (), commit: str | None = None,
    skip_skill: bool = False, release_dir: Path | str | None = None,
    protoc_path: str | None = None, grpc_plugin_path: str | None = None,
    target_identity: TargetUserIdentity | None = None, user_fs: UserHomeFs | None = None,
    runner: ProcessRunner | None = None, platform_name: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> NoBazelInstallResult:
    """Installs `emu-dev-cli` without Bazel using system `python3` and `protoc`.

    Stages into a fresh sibling directory, runs `<staged>/emu-dev-cli --version`
    before atomically swapping `release_dir` and linking shims, leaving any
    existing install untouched on failure and removing stale `lib/` files.
    """
    (
        resolved_root, cli_src_dir, validated_commit, protoc_bin,
        grpc_plugin_bin, include_dirs, proto_files,
    ) = _validate_no_bazel_prereqs(
        aemu_root, commit=commit, protoc_path=protoc_path,
        grpc_plugin_path=grpc_plugin_path, platform_name=platform_name,
        which_fn=which_fn,
    )
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    resolved_dest = expand_user_path(dest_path, ident.home_dir, flag_name="--install-path")
    for raw_dir in extra_bin_dirs:
        expand_user_path(raw_dir, ident.home_dir)

    rel_dir = (
        Path(os.path.abspath(os.fspath(release_dir))) if release_dir is not None
        else Path(installer.get_release_package_directory(str(resolved_dest), target_identity=ident))
    )
    release_bin = rel_dir / "emu-dev-cli"
    validate_release_dir_target(rel_dir, cli_src_dir, home_dir=ident.home_dir, user_fs=ufs)
    active_runner = runner if runner is not None else SubprocessRunner()
    source_version = resolve_no_bazel_version_source(resolved_root, commit_override=validated_commit)

    with tempfile.TemporaryDirectory(prefix="emu_dev_cli_protos_") as stage_tmp:
        stage_tmp_path = Path(stage_tmp)
        proto_stage_dir = stage_tmp_path / "protos"
        proto_stage_dir.mkdir(parents=True, exist_ok=True)
        _run_protoc_to_dir(
            include_dirs, proto_files, proto_stage_dir,
            runner=active_runner, protoc_bin=protoc_bin, grpc_plugin_bin=grpc_plugin_bin,
        )

        def _populate_stage(stage_rel: Path) -> dict[str, Any]:
            stage_lib = stage_rel / "lib"
            installer.copy_src_to_release_lib(str(cli_src_dir), str(stage_lib), user_fs=ufs)
            copy_resource_monitor_to_release_lib(
                str(cli_src_dir), str(stage_lib), (),
                copy_fn=lambda src, dst: safe_copy_file(src, dst, ufs),
                mkdir_fn=lambda path: ensure_managed_dir(path, ufs),
            )
            stage_aemu_grpc_package(resolved_root, stage_lib, user_fs=ufs)
            _copy_compiled_protos(proto_stage_dir, stage_lib, user_fs=ufs)
            write_posix_launcher(stage_rel / "emu-dev-cli", user_fs=ufs)
            writer = ufs.atomic_write_text if is_managed_path(stage_rel, ufs) else None
            return write_installed_version(
                str(stage_rel), source_version=source_version, text_writer=writer
            )

        version_record = stage_smoke_and_swap_release(
            rel_dir, stage_tmp_path, _populate_stage, user_fs=ufs, runner=active_runner
        )

    linked_paths = link_launcher_targets(
        release_bin, resolved_dest, extra_bin_dirs, user_fs=ufs, home_dir=ident.home_dir
    )
    skill_files = (
        () if skip_skill else tuple(installer.install_skill(
            source_dir=str(cli_src_dir.parent), target_identity=ident, user_fs=ufs
        ))
    )
    ensure_codesearch_urls_config(home_dir=ident.home_dir, text_writer=ufs.atomic_write_text)
    return NoBazelInstallResult(
        release_dir=rel_dir, release_bin=release_bin, installed_paths=linked_paths,
        proto_count=len(proto_files), version_record=version_record, skill_files=skill_files,
    )


__all__ = [
    "NoBazelInstallResult", "POSIX_LAUNCHER_SCRIPT", "PROTO_SERVICE_DIRS",
    "collect_service_protos", "compile_service_protos", "expand_user_path",
    "install_without_bazel", "link_launcher_targets", "resolve_aemu_root",
    "resolve_no_bazel_version_source", "resolve_protoc_tools",
    "stage_aemu_grpc_package", "validate_commit_sha", "write_posix_launcher",
]
