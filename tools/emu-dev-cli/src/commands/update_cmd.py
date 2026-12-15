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

"""Self-update command (`emu-dev-cli update`) with git version comparison."""

import argparse
import importlib.util
import inspect
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from commands.source_directory import (
    ensure_codesearch_urls_config,
    get_source_directory,
)
from core.command import Command, CommandResult
from core.context import ExecutionContext
from install.installer import (
    detect_default_install_path,
    get_release_package_directory,
    install_launcher_wrapper,
    install_skill,
    resolve_built_artifact,
)
from lib.bazel import find_bazel_cmd
from lib.output import ensure_utf8_stdio, print_result, print_status
from lib.version import (
    compare_versions,
    format_commit_label,
    inspect_source_version,
    read_installed_version,
    write_installed_version,
)

logger = logging.getLogger(__name__)

BAZEL_TARGET: str = "@aemu//tools/emu-dev-cli:emu-dev-cli"
ADVISOR_BAZEL_TARGET: str = "@goldfish//emulator/crashreport/tool/advisor:advisor"
CRASHREPORT_BAZEL_TARGET: str = "@goldfish//emulator/crashreport/tool:crashreport"
DEFAULT_SOURCE_BRANCH: str = "emu-main-next"
DEFAULT_WORK_ROOT: str = "/work/emu-main-next"
CLI_BUILD_REL_PATH: tuple[str, ...] = (
    "hardware",
    "google",
    "aemu",
    "tools",
    "emu-dev-cli",
    "BUILD.bazel",
)


def _resolve_installer_hooks(source_dir: str):
    """Loads `(install_launcher_wrapper, install_skill)` from `source_dir` when present."""
    wrapper_fn = install_launcher_wrapper
    skill_fn = install_skill

    source_src_dir = os.path.join(
        source_dir, "hardware", "google", "aemu", "tools", "emu-dev-cli", "src"
    )
    source_installer = os.path.join(source_src_dir, "install", "installer.py")
    if not os.path.isfile(source_installer):
        return wrapper_fn, skill_fn

    try:
        if source_src_dir not in sys.path:
            sys.path.insert(0, source_src_dir)
        for pkg_name in ("commands", "install", "lib", "targets"):
            pkg_mod = sys.modules.get(pkg_name)
            pkg_dir = os.path.join(source_src_dir, pkg_name)
            if (
                pkg_mod is not None
                and hasattr(pkg_mod, "__path__")
                and os.path.isdir(pkg_dir)
                and pkg_dir not in pkg_mod.__path__
            ):
                pkg_mod.__path__.insert(0, pkg_dir)

        spec = importlib.util.spec_from_file_location(
            "_emu_dev_cli_source_installer", source_installer
        )
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            wrapper_fn = getattr(mod, "install_launcher_wrapper", wrapper_fn)
            skill_fn = getattr(mod, "install_skill", skill_fn)
    except Exception as exc:
        logger.debug(
            "Falling back to bundled installer hooks after loading '%s' failed: %s",
            source_installer,
            exc,
        )
    return wrapper_fn, skill_fn


def _resolve_update_source_dir() -> str | None:
    """Resolves the local source workspace directory for `emu-dev-cli update`."""
    source_dir = get_source_directory(DEFAULT_SOURCE_BRANCH)
    if source_dir and os.path.exists(source_dir):
        return source_dir

    pwd = os.getcwd()
    if os.path.exists(os.path.join(pwd, *CLI_BUILD_REL_PATH)):
        return pwd
    if os.path.exists(os.path.join(DEFAULT_WORK_ROOT, *CLI_BUILD_REL_PATH)):
        return DEFAULT_WORK_ROOT
    return None


def _run_bazel_build(
    source_dir: str, verbose: bool, json_mode: bool
) -> CommandResult | None:
    """Compiles emu-dev-cli and companion crash tools via Bazel."""
    bazel_cmd = find_bazel_cmd(source_dir)
    print_status(
        f"🔨 Building {BAZEL_TARGET}, {ADVISOR_BAZEL_TARGET}, and "
        f"{CRASHREPORT_BAZEL_TARGET} in {source_dir}...",
        json_mode=json_mode,
    )
    cmd = [
        bazel_cmd,
        "build",
        "--build_runfile_links",
        BAZEL_TARGET,
        ADVISOR_BAZEL_TARGET,
        CRASHREPORT_BAZEL_TARGET,
    ]
    try:
        if verbose and not json_mode:
            res = subprocess.run(cmd, cwd=source_dir, check=False)
        else:
            res = subprocess.run(
                cmd,
                cwd=source_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return print_result(
            {
                "status": "error",
                "action": "update",
                "source_directory": source_dir,
                "error_message": (
                    f"Failed to invoke Bazel binary '{bazel_cmd}' in '{source_dir}': {exc}. "
                    "Verify Bazel is installed or prebuilts/bazel is synced in the workspace."
                ),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    if res.returncode != 0:
        err_msg = (
            getattr(res, "stderr", None)
            or f"Bazel build exited with code {res.returncode}"
        )
        return print_result(
            {
                "status": "error",
                "action": "update",
                "source_directory": source_dir,
                "error_message": (
                    f"Failed to build {BAZEL_TARGET} in '{source_dir}' "
                    f"(exit code {res.returncode}): {err_msg}. "
                    "Run 'emu-dev-cli --verbose update' to inspect full compiler output."
                ),
                "exit_code": res.returncode,
            },
            json_mode=json_mode,
            is_error=True,
        )
    return None


class UpdateCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Rebuilds emu-dev-cli from local emu-main-next source directory and re-installs."""

    name = "update"
    help = "Rebuild emu-dev-cli from local emu-main-next source directory and re-install executable"

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--path",
            type=str,
            default=None,
            help="Destination executable path override",
        )
        parser.add_argument(
            "-f",
            "--force",
            action="store_true",
            help="Rebuild and re-install even when emu-dev-cli is already up to date",
        )
        from install.pstack_skills_preference import add_pstack_skills_argument
        add_pstack_skills_argument(parser)

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_update_cmd(args)


def _installer_accepts_pstack_skills(wrapper_fn: Any) -> bool:
    """Returns True if `wrapper_fn` accepts a `pstack_skills` keyword argument."""
    try:
        sig = inspect.signature(wrapper_fn)
    except (TypeError, ValueError):
        return False
    return "pstack_skills" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def register_parser(subparsers):
    return UpdateCommand().register(subparsers)


def run_update_cmd(args) -> CommandResult[dict[str, Any]]:
    ensure_utf8_stdio()
    json_mode = getattr(args, "json", False)
    verbose = getattr(args, "verbose", False)
    force = getattr(args, "force", False)
    dest_path = getattr(args, "path", None) or detect_default_install_path()

    source_dir = _resolve_update_source_dir()
    if not source_dir:
        return print_result(
            {
                "status": "error",
                "action": "update",
                "error_message": (
                    f"No valid source directory found for branch '{DEFAULT_SOURCE_BRANCH}'. "
                    f"Use 'emu-dev-cli source-directory set {DEFAULT_SOURCE_BRANCH} <path>' first."
                ),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    release_dir = get_release_package_directory(dest_path)
    installed_version = read_installed_version(release_dir)
    source_version = inspect_source_version(source_dir)
    update_needed, reason = compare_versions(installed_version, source_version)

    if not update_needed:
        print_status(f"ℹ️ No update was needed: {reason}.", json_mode=json_mode)
        if not force:
            print_status("Use --force to rebuild anyway.", json_mode=json_mode)
            return print_result(
                {
                    "status": "success",
                    "action": "update",
                    "update_needed": False,
                    "updated": False,
                    "summary": f"No update was needed ({reason})",
                    "source_directory": source_dir,
                    "launcher_path": str(dest_path),
                    "commit": source_version["commit"],
                    "commit_short": source_version["commit_short"],
                    "installed_version": installed_version,
                    "source_version": source_version,
                },
                json_mode=json_mode,
            )
        print_status(
            "🔄 Proceeding with forced rebuild (--force)...", json_mode=json_mode
        )
    else:
        print_status(f"ℹ️ Update is needed: {reason}.", json_mode=json_mode)

    build_err = _run_bazel_build(source_dir, verbose=verbose, json_mode=json_mode)
    if build_err is not None:
        return build_err

    built_bin = resolve_built_artifact(source_dir, BAZEL_TARGET, "emu-dev-cli")
    if not built_bin or not os.path.exists(built_bin):
        return print_result(
            {
                "status": "error",
                "action": "update",
                "source_directory": source_dir,
                "built_bin": str(built_bin) if built_bin else None,
                "error_message": (
                    f"Built executable for {BAZEL_TARGET} in '{source_dir}' could not be resolved "
                    f"via Bazel cquery (resolved={built_bin!r}). Verify '{BAZEL_TARGET}' produces "
                    "an executable binary on this host."
                ),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    print_status(
        f"📦 Re-installing compiled emu-dev-cli release package from {built_bin}...",
        json_mode=json_mode,
    )
    from install.pstack_skills_preference import persist_pstack_skills_if_explicit

    pstack_skills = getattr(args, "pstack_skills", None)
    wrapper_fn, skill_fn = _resolve_installer_hooks(source_dir)
    wrapper_kwargs: dict[str, Any] = {"source_dir": source_dir}
    if pstack_skills is not None:
        if _installer_accepts_pstack_skills(wrapper_fn):
            wrapper_kwargs["pstack_skills"] = pstack_skills
        else:
            warn_msg = (
                f"Ignoring --pstack-skills={pstack_skills!r}: installer in "
                f"'{source_dir}' does not support the 'pstack_skills' "
                f"parameter. Update the checkout in '{source_dir}' or run "
                f"'emu-dev-cli harness install --pstack-skills={pstack_skills}' "
                "after updating."
            )
            logger.warning("%s", warn_msg)
            print_status(f"⚠️ {warn_msg}", json_mode=json_mode)
    refresh_report = wrapper_fn(built_bin, dest_path, **wrapper_kwargs)
    if isinstance(refresh_report, dict) and "pstack_skills" in wrapper_kwargs:
        persist_pstack_skills_if_explicit(refresh_report, pstack_skills)
    skill_files = skill_fn(source_dir=source_dir)
    ensure_codesearch_urls_config()
    updated_version = write_installed_version(
        release_dir, source_dir=source_dir, source_version=source_version
    )

    commit_label = format_commit_label(updated_version)
    print_status(
        f"✅ emu-dev-cli updated to {commit_label}.",
        json_mode=json_mode,
    )
    return print_result(
        {
            "status": "success",
            "action": "update",
            "update_needed": update_needed,
            "updated": True,
            "reason": reason,
            "summary": (
                f"Successfully updated and re-installed emu-dev-cli ({commit_label}) "
                f"from {source_dir}"
            ),
            "source_directory": source_dir,
            "built_bin": built_bin,
            "launcher_path": str(dest_path),
            "commit": updated_version["commit"],
            "commit_short": updated_version["commit_short"],
            "dirty": updated_version["dirty"],
            "skill_files": skill_files,
            "version": updated_version,
        },
        json_mode=json_mode,
    )
