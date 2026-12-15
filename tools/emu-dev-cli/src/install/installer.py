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
"""Installs the global emu-dev-cli launcher, skills, and aemu-harness plugin."""

from __future__ import annotations

import argparse
import importlib.util
import logging
import os
from pathlib import Path
import platform
import subprocess
import sys
import types
from typing import Any

from core.command import Command, CommandResult
from core.context import ExecutionContext
from install.installer_fs_ops import (
    collect_skill_candidates,
    ensure_managed_dir,
    is_managed_path,
    proc_pid_matches_uid,
    read_first_skill_content,
    reconcile_plugin_asset,
    resolve_session_user_fs,
    safe_copy_file,
    safe_symlink,
    safe_write_text,
)
from install.installer_runfiles import (
    copy_src_tree_to_release_lib,
    extract_built_runfiles,
    install_companion_binary,
)
from install.user_home_fs import (
    TargetUserIdentity,
    UserHomeFs,
    build_plugin_bundle_fs_adapter,
    resolve_target_user_identity,
)
from lib.bazel import BAZEL_RUNNER_SUBPROCESS_KWARGS_API, BazelRunner
from lib.output import print_result
from lib.source_config import (
    SOURCE_CONFIG_USER_HOME_FS_API,
    ensure_codesearch_urls_config,
    get_all_source_directories,
    get_source_directory,
)
from install.resource_monitor_bundle import (
    built_runfiles_candidates, copy_resource_monitor_to_release_lib,
)
from lib.version import (
    UNKNOWN_COMMIT,
    VERSION_TEXT_WRITER_API_VERSION,
    inspect_source_version,
    write_installed_version,
)

logger = logging.getLogger(__name__)
_LIB_API_SENTINELS = (
    BAZEL_RUNNER_SUBPROCESS_KWARGS_API, SOURCE_CONFIG_USER_HOME_FS_API, VERSION_TEXT_WRITER_API_VERSION
)


def _exec_fresh_module(mod_name: str, spec) -> types.ModuleType:
    """Pre-registers `mod_name` for `@dataclass` and rolls back `sys.modules` on failure."""
    if spec.loader is None:
        raise ImportError(f"Module spec for '{mod_name}' has no loader")
    mod = importlib.util.module_from_spec(spec)
    prev = sys.modules.get(mod_name)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
        return mod
    except BaseException:
        sys.modules.pop(mod_name, None)
        if prev is not None:
            sys.modules[mod_name] = prev
        raise


def _load_install_sibling(module_name: str) -> types.ModuleType:
    """Loads an `install` sibling from this file's directory during dynamic self-update."""
    sibling_path = Path(__file__).resolve().parent / f"{module_name}.py"
    fresh_name = f"_emu_dev_cli_source_install_{module_name}"
    spec = importlib.util.spec_from_file_location(fresh_name, str(sibling_path))
    if spec is None or spec.loader is None:
        raise ImportError(
            f"Could not load sibling module '{sibling_path}': import spec or loader unavailable. "
            "Verify the file exists or re-run 'emu-dev-cli update'."
        )
    return _exec_fresh_module(fresh_name, spec)


if __name__ == "install.installer":
    from install import env_setup as _env_setup
    from install import legacy_cleanup as _legacy_cleanup
    from install import release_copy as _release_copy
    from install import sidecar_restart as _sidecar_restart
    from install import staging_flow as _staging_flow
else:
    _env_setup = _load_install_sibling("env_setup")
    _legacy_cleanup = _load_install_sibling("legacy_cleanup")
    _release_copy = _load_install_sibling("release_copy")
    _sidecar_restart = _load_install_sibling("sidecar_restart")
    _staging_flow = _load_install_sibling("staging_flow")

if hasattr(_env_setup, "configure_user_fs_ops"):
    _env_setup.configure_user_fs_ops(
        resolve_session_user_fs=resolve_session_user_fs,
        resolve_target_user_identity=resolve_target_user_identity,
        ensure_managed_dir=ensure_managed_dir,
        collect_skill_candidates=collect_skill_candidates,
        read_first_skill_content=read_first_skill_content,
        safe_write_text=safe_write_text,
    )

RELEASE_SRC_ASSET_EXTENSIONS: tuple[str, ...] = getattr(
    _release_copy,
    "RELEASE_SRC_ASSET_EXTENSIONS",
    (".py", ".html", ".md", ".css", ".js", ".json"),
)
_STAGING_FS_OPS = {
    "built_runfiles_candidates": built_runfiles_candidates,
    "copy_resource_monitor_to_release_lib": copy_resource_monitor_to_release_lib,
    "ensure_managed_dir": ensure_managed_dir,
    "extract_built_runfiles": extract_built_runfiles,
    "install_companion_binary": install_companion_binary,
    "is_managed_path": is_managed_path,
    "safe_copy_file": safe_copy_file,
    "safe_symlink": safe_symlink,
}
_default_user_release_dir = _env_setup.default_user_release_dir
detect_default_install_path = _env_setup.detect_default_install_path
get_fallback_install_path = _env_setup.get_fallback_install_path
get_release_package_directory = _env_setup.get_release_package_directory
install_skill = _env_setup.install_skill
print_path_instructions = _env_setup.print_path_instructions
resolve_launcher_binary = _env_setup.resolve_launcher_binary
resolve_source_directory = _env_setup.resolve_source_directory
cleanup_legacy_workspace_files = _legacy_cleanup.cleanup_legacy_workspace_files


def copy_src_to_release_lib(
    src_dir: str,
    release_lib_dir: str,
    user_fs: UserHomeFs | None = None,
) -> None:
    """Copies Python sources, workflows, docs, skills, and harness assets."""
    if _staging_flow.is_same_dir_target(src_dir, release_lib_dir):
        return
    if is_managed_path(release_lib_dir, user_fs):
        copy_src_tree_to_release_lib(
            src_dir, release_lib_dir, RELEASE_SRC_ASSET_EXTENSIONS, user_fs=user_fs
        )
        return
    _release_copy.copy_src_to_release_lib(src_dir, release_lib_dir)


def resolve_built_artifact(
    source_workspace: str | Path,
    target: str,
    binary_name: str | None = None,
    *,
    target_identity: TargetUserIdentity | None = None,
) -> str | None:
    """Dynamically resolves a built executable artifact via `BazelRunner.query_artifacts`."""
    del binary_name
    is_windows = platform.system().lower() == "windows"
    src_path = Path(source_workspace)
    try:
        ident = target_identity or resolve_target_user_identity()
        sub_kwargs = ident.build_subprocess_kwargs()
        runner_kwargs = {"subprocess_kwargs": sub_kwargs} if sub_kwargs else {}
        runner = BazelRunner(source_dir=src_path, **runner_kwargs)
        for art in runner.query_artifacts([target], cwd=src_path):
            if art.is_file() and (is_windows or os.access(art, os.X_OK)):
                return str(art)
    except Exception as exc:
        logger.info("Dynamic Bazel cquery for %s failed: %s", target, exc)
    return None


def _resolve_version_source_dir(
    source_dir: str | None, *, target_identity: TargetUserIdentity | None = None
) -> str | None:
    if source_dir is not None:
        return source_dir
    module_dir = str(Path(__file__).resolve().parent)
    if inspect_source_version(module_dir)["commit"] != UNKNOWN_COMMIT:
        return module_dir
    ident = target_identity or resolve_target_user_identity()
    return get_source_directory("emu-main-next", home_dir=ident.home_dir)


def _stage_release_package(
    built_bin: str, dest_path: str, source_dir: str | None,
    ident: TargetUserIdentity, ufs: UserHomeFs,
) -> tuple[str, str]:
    """Stages the compiled launcher, `lib/` tree, runfiles, aux tools, and version metadata."""
    release_dir = get_release_package_directory(dest_path, target_identity=ident)
    release_bin = _staging_flow.stage_release_tree(
        built_bin, release_dir, source_dir, ident, ufs, _release_copy, _STAGING_FS_OPS,
        copy_src_fn=copy_src_to_release_lib, resolve_artifact_fn=resolve_built_artifact,
        resolve_source_fn=resolve_source_directory,
        resolve_version_source_fn=_resolve_version_source_dir,
        write_version_fn=write_installed_version,
    )
    return release_dir, release_bin


def restart_running_harness_sidecars(
    plugin_dir: Path,
    proc_root: Path | None = None,
    kill_fn=None,
    popen_fn=None,
    sleep_fn=None,
    *,
    target_identity: TargetUserIdentity | None = None,
) -> list[int]:
    """Terminates running `aemu-harness` sidecars owned by `target_identity`."""
    ident = target_identity or resolve_target_user_identity()
    pid_filter = (
        (lambda root, pid: proc_pid_matches_uid(root, pid, ident.uid))
        if sys.platform != "win32"
        else None
    )
    return _sidecar_restart.restart_running_harness_sidecars(
        plugin_dir,
        proc_root=proc_root,
        kill_fn=kill_fn or os.kill,
        popen_fn=popen_fn or subprocess.Popen,
        sleep_fn=sleep_fn,
        pid_filter_fn=pid_filter,
        spawn_kwargs_fn=lambda env: ident.build_subprocess_kwargs(base_env=env),
    )


def _load_fresh_plugin_installer_module(release_dir: str | None) -> types.ModuleType:
    """Loads updated `plugin_bundle_installer.py` from `release_dir/lib`."""
    fresh_py = (
        Path(release_dir) / "lib" / "install" / "plugin_bundle_installer.py"
        if release_dir else None
    )
    if fresh_py and fresh_py.is_file():
        mod_name = "_emu_dev_cli_fresh_plugin_installer"
        spec = importlib.util.spec_from_file_location(mod_name, str(fresh_py))
        if spec and spec.loader:
            return _exec_fresh_module(mod_name, spec)
    from install import plugin_bundle_installer as mod
    return mod


def _safe_restart_sidecars(plugin_dir: Path, ident: TargetUserIdentity) -> list[int]:
    try:
        return restart_running_harness_sidecars(plugin_dir, target_identity=ident)
    except Exception as exc:
        logger.warning(
            "Installed harness plugin in '%s', but could not restart sidecars (%s); "
            "restart running sidecars or reload Jetski.",
            plugin_dir, exc,
        )
        return []


def refresh_installed_harness_plugin(
    dest_path: str,
    source_dir: str | None = None,
    release_dir: str | None = None,
    target_plugin_dir: Path | None = None,
    *,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
    pstack_skills: str | None = None,
) -> dict[str, Any]:
    """Re-installs `aemu-harness` if already present and restarts sidecars."""
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    return _staging_flow.refresh_harness_plugin_asset(
        _load_fresh_plugin_installer_module, dest_path, source_dir, release_dir,
        target_plugin_dir, ident.home_dir, build_plugin_bundle_fs_adapter(ufs),
        lambda pdir: _safe_restart_sidecars(pdir, ident), pstack_skills=pstack_skills,
    )


def _should_refresh_default_plugin(
    release_dir: str, refresh_plugin: bool, ident: TargetUserIdentity
) -> bool:
    if not refresh_plugin:
        return False
    default_dir = _default_user_release_dir(target_identity=ident)
    return _staging_flow.should_refresh_plugin(release_dir, True, default_dir)


def install_launcher_wrapper(
    built_bin: str,
    dest_path: str,
    source_dir: str | None = None,
    *,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
    refresh_plugin: bool = True,
    pstack_skills: str | None = None,
) -> dict[str, Any] | None:
    """Installs the compiled launcher, `src/` tree, runfiles, and version metadata."""
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    release_dir, release_bin = _stage_release_package(
        built_bin, dest_path, source_dir, ident, ufs
    )
    _staging_flow.link_launcher_destination(
        release_bin, str(dest_path), ufs, _release_copy, _STAGING_FS_OPS,
        symlink_fn=os.symlink,
    )
    if _should_refresh_default_plugin(release_dir, refresh_plugin, ident):
        extra = {"pstack_skills": pstack_skills} if pstack_skills is not None else {}
        return refresh_installed_harness_plugin(
            str(dest_path), source_dir=source_dir, release_dir=release_dir,
            target_identity=ident, user_fs=ufs, **extra,
        )
    return None


def _sudo_link_launcher(release_bin: str, dest_path: str) -> bool:
    """Runs `mkdir -p` + `ln -sfn` via `sudo`, unlinking before `cp` fallback."""
    plan = _staging_flow.build_sudo_link_shell_cmd(release_bin, dest_path, _release_copy)
    if isinstance(plan, bool):
        return plan
    try:
        return subprocess.run(["sudo", "sh", "-c", plan], check=False).returncode == 0
    except OSError as exc:
        logger.debug("Could not invoke sudo to link %s: %s", dest_path, exc)
        return False


def install_launcher_with_sudo(
    built_bin: str,
    dest_path: str,
    source_dir: str | None = None,
    *,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
    refresh_plugin: bool = True,
) -> bool:
    """Stages the release package and links `dest_path` using `sudo` on POSIX hosts."""
    if platform.system().lower() == "windows":
        return False
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    release_dir, release_bin = _stage_release_package(
        built_bin, dest_path, source_dir, ident, ufs
    )
    ok = _sudo_link_launcher(release_bin, str(dest_path))
    if ok and _should_refresh_default_plugin(release_dir, refresh_plugin, ident):
        refresh_installed_harness_plugin(
            str(dest_path), source_dir=source_dir, release_dir=release_dir,
            target_identity=ident, user_fs=ufs,
        )
    return ok


def reconcile_agent_assets(
    dest_path: str | Path,
    *,
    release_dir: str | None = None,
    refresh_plugin_only: bool = False,
    target_identity: TargetUserIdentity | None = None,
    user_fs: UserHomeFs | None = None,
    pstack_skills: str | None = None,
) -> dict[str, Any]:
    """Reconciles skills, `aemu-harness` plugin, sidecars, and user config."""
    ident, ufs = resolve_session_user_fs(target_identity, user_fs)
    dest_str = str(dest_path) if dest_path else ""
    rel_dir = (
        str(release_dir) if release_dir is not None
        else get_release_package_directory(dest_str, target_identity=ident)
    )
    return _staging_flow.reconcile_user_agent_assets(
        dest_str, rel_dir, ident, ufs,
        refresh_plugin_only=refresh_plugin_only,
        install_skill_fn=install_skill,
        refresh_plugin_fn=refresh_installed_harness_plugin,
        reconcile_plugin_fn=reconcile_plugin_asset,
        plugin_loader=_load_fresh_plugin_installer_module,
        fs_adapter=build_plugin_bundle_fs_adapter(ufs),
        restart_fn=lambda pdir: _safe_restart_sidecars(pdir, ident),
        ensure_codesearch_fn=ensure_codesearch_urls_config,
        pstack_skills=pstack_skills,
    )


class InstallCommand(Command):
    """Installs the global emu-dev-cli launcher, agent skills, and harness plugin."""

    name = "install"
    help = "Install emu-dev-cli global launcher and agent SKILL.md into user environment"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--path", type=str, default=None,
            help="Destination executable path (defaults to ~/.android/bin/emu-dev-cli)",
        )
        from install.pstack_skills_preference import add_pstack_skills_argument
        add_pstack_skills_argument(parser)

    def execute(self, args: argparse.Namespace, ctx: ExecutionContext) -> CommandResult:
        del ctx
        return run_install_cmd(args)


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Registers the `install` subcommand parser."""
    return InstallCommand().register(subparsers)


def _install_launcher_with_fallback(
    built_bin: str, dest_path: str,
    ident: TargetUserIdentity | None = None, ufs: UserHomeFs | None = None,
) -> str:
    ident, ufs = resolve_session_user_fs(ident, ufs)
    try:
        install_launcher_wrapper(
            built_bin, dest_path, target_identity=ident, user_fs=ufs, refresh_plugin=False
        )
        return dest_path
    except PermissionError:
        if install_launcher_with_sudo(
            built_bin, dest_path, target_identity=ident, user_fs=ufs, refresh_plugin=False
        ):
            return dest_path
        fallback = get_fallback_install_path(target_identity=ident)
        install_launcher_wrapper(
            built_bin, fallback, target_identity=ident, user_fs=ufs, refresh_plugin=False
        )
        return fallback


def run_install_cmd(args: argparse.Namespace) -> CommandResult:
    """Executes the `emu-dev-cli install` workflow and renders the install report."""
    json_mode = getattr(args, "json", False)
    ident, ufs = resolve_session_user_fs()
    dest_path = getattr(args, "path", None) or detect_default_install_path(
        target_identity=ident, user_fs=ufs
    )
    final_installed = _install_launcher_with_fallback(
        resolve_launcher_binary(), dest_path, ident, ufs
    )
    from install.pstack_skills_preference import persist_pstack_skills_if_explicit
    pstack_skills = getattr(args, "pstack_skills", None)
    dest_for_rel = str(final_installed or dest_path)
    rel_dir = get_release_package_directory(dest_for_rel, target_identity=ident)
    extra_kw = {"pstack_skills": pstack_skills} if pstack_skills is not None else {}
    reconciled = reconcile_agent_assets(
        dest_for_rel, release_dir=rel_dir, target_identity=ident, user_fs=ufs, **extra_kw
    )
    skill_files, harness_report = reconciled["skill_files"], reconciled["harness_plugin"]
    persist_pstack_skills_if_explicit(
        harness_report, pstack_skills, user_fs=ufs, home_dir=ident.home_dir
    )
    cleanup_reports = _staging_flow.cleanup_registered_workspaces(
        get_all_source_directories(home_dir=ident.home_dir),
        cleanup_legacy_workspace_files, quiet=json_mode,
    )
    payload, is_error = _staging_flow.build_install_report_payload(
        str(final_installed), skill_files, harness_report, cleanup_reports
    )
    result = print_result(payload, json_mode=json_mode, is_error=is_error)
    if final_installed and not json_mode:
        print_path_instructions(final_installed)
    return result
