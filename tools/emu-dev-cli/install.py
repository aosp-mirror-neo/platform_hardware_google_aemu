#!/usr/bin/env python3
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

"""Installation script for emu-dev-cli developer helper and agent skills."""

import argparse
import os
from pathlib import Path
import subprocess
import sys

MIN_PYTHON = (3, 10)
if sys.version_info < MIN_PYTHON:
    sys.exit(
        f"Error: emu-dev-cli installation requires Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer "
        f"(matching the Bazel hermetic runtime).\n"
        f"Detected Python {sys.version.split()[0]} at {sys.executable}.\n"
        "Please run with Python 3.10+ (e.g. via 'python3.11' or 'python3.12')."
    )


def find_source_root(start_dir: Path) -> Path:
    """Finds the root of the repo checkout containing hardware/google/aemu/tools/emu-dev-cli."""
    cur = start_dir.resolve()
    for parent in [cur] + list(cur.parents):
        if (parent / "hardware" / "google" / "aemu" / "tools" / "emu-dev-cli").exists():
            return parent
        if (parent / ".repo").exists():
            return parent
    if len(cur.parents) >= 5:
        return cur.parents[4]
    return cur


_SCRIPT_DIR = Path(__file__).resolve().parent
_SOURCE_ROOT = find_source_root(_SCRIPT_DIR)
_EMU_DEV_CLI_SRC = _SCRIPT_DIR / "src"
if _EMU_DEV_CLI_SRC.exists():
    sys.path.insert(0, str(_EMU_DEV_CLI_SRC))
    __path__ = [str(_EMU_DEV_CLI_SRC / "install")]

_IMPORT_ERROR = None
try:
    from core.errors import EmuCliError, UsageError
    from install import installer
    from install import no_bazel
    from install.user_home_fs import (
        create_installer_user_home_fs,
        resolve_target_user_identity,
    )
    from lib.bazel import find_bazel_cmd
    from lib.source_config import ensure_codesearch_urls_config
except ImportError as exc:
    EmuCliError = None
    UsageError = None
    installer = None
    no_bazel = None
    create_installer_user_home_fs = None
    resolve_target_user_identity = None
    find_bazel_cmd = None
    ensure_codesearch_urls_config = None
    _IMPORT_ERROR = exc


def run_install(argv=None):
    parser = argparse.ArgumentParser(
        description="Build and install emu-dev-cli developer helper and skill."
    )
    parser.add_argument(
        "--install-path",
        "--install-emu-dev-cli",
        dest="install_path",
        nargs="?",
        const="",
        default=None,
        help="Install path for emu-dev-cli executable (defaults to auto-detected path).",
    )
    parser.add_argument(
        "--no-skill",
        "--skip-skill",
        action="store_true",
        dest="skip_skill",
        help="Skip installing the emu_dev_cli agent skill.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        "--force",
        action="store_true",
        dest="force_yes",
        help="Skip interactive confirmation prompts.",
    )
    parser.add_argument(
        "--no-bazel",
        action="store_true",
        dest="no_bazel",
        help=(
            "Install without Bazel using system python3, protoc, and "
            "grpc_python_plugin (POSIX only)."
        ),
    )
    parser.add_argument(
        "--commit",
        type=str,
        default=None,
        help="Override git commit SHA recorded in version.json (requires --no-bazel).",
    )
    parser.add_argument(
        "--extra-bin-dir",
        action="append",
        default=[],
        dest="extra_bin_dirs",
        help=(
            "Additional directory in which to link emu-dev-cli "
            "(repeatable; missing directories are created)."
        ),
    )
    parser.add_argument(
        "--protoc",
        type=str,
        default=None,
        help="Explicit path to protoc binary (requires --no-bazel).",
    )
    parser.add_argument(
        "--grpc-python-plugin",
        type=str,
        default=None,
        dest="grpc_python_plugin",
        help="Explicit path to grpc_python_plugin binary (requires --no-bazel).",
    )
    parser.add_argument(
        "--level",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--emu-dev-cli-only",
        "--only-emu-dev-cli",
        action="store_true",
        dest="emu_dev_cli_only",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--disable-agents-skills",
        "--disable-all",
        action="store_true",
        dest="disable_agents_skills",
        help=argparse.SUPPRESS,
    )
    persist_pstack_skills_if_explicit = None
    if _IMPORT_ERROR is None:
        from install.pstack_skills_preference import (
            add_pstack_skills_argument,
            persist_pstack_skills_if_explicit,
        )
        add_pstack_skills_argument(parser)
    args = parser.parse_args(argv)

    source_root = _SOURCE_ROOT

    if not installer or not no_bazel:
        sys.stderr.write(f"ERROR: Could not import emu-dev-cli installer modules from: {_EMU_DEV_CLI_SRC}\n")
        if _IMPORT_ERROR:
            sys.stderr.write(f"Cause: {_IMPORT_ERROR}\n")
        return 1

    try:
        if not args.no_bazel and (
            args.commit is not None
            or args.protoc is not None
            or args.grpc_python_plugin is not None
        ):
            raise UsageError(
                "--commit, --protoc, and --grpc-python-plugin require --no-bazel.",
                remediation="Pass --no-bazel alongside those flags, or omit them for Bazel builds.",
            )

        display_root = (
            no_bazel.resolve_aemu_root(_SCRIPT_DIR)
            if args.no_bazel
            else source_root
        )
        print("-" * 50)
        print(f"Setting up emu-dev-cli at: {display_root}")
        print("-" * 50)

        target_identity = resolve_target_user_identity()
        user_fs = create_installer_user_home_fs(target_identity)

        bazel_kwargs = target_identity.build_subprocess_kwargs()

        if args.install_path is not None and args.install_path != "":
            install_path_str = str(
                no_bazel.expand_user_path(
                    args.install_path, target_identity.home_dir, flag_name="--install-path"
                )
            )
        else:
            default_install_path = installer.detect_default_install_path(
                target_identity=target_identity, user_fs=user_fs)
            if args.install_path == "":
                install_path_str = default_install_path
            elif args.force_yes or args.no_bazel or not sys.stdin.isatty():
                install_path_str = default_install_path
            else:
                print("\nInstall emu-dev-cli developer helper globally?")
                try:
                    prompt = f"Specify installation binary path [{default_install_path}] (or press Enter to accept): "
                    user_input = input(prompt).strip()
                    install_path_str = (
                        str(
                            no_bazel.expand_user_path(
                                user_input, target_identity.home_dir, flag_name="--install-path"
                            )
                        )
                        if user_input
                        else default_install_path
                    )
                except EOFError:
                    install_path_str = default_install_path

        if args.no_bazel:
            print("\nInstalling emu-dev-cli without Bazel...")
            result = no_bazel.install_without_bazel(
                display_root,
                Path(install_path_str),
                extra_bin_dirs=args.extra_bin_dirs,
                commit=args.commit,
                skip_skill=args.skip_skill,
                protoc_path=args.protoc,
                grpc_plugin_path=args.grpc_python_plugin,
                target_identity=target_identity,
                user_fs=user_fs,
            )
            print(
                f"  + Compiled {result.proto_count} service proto(s) into "
                f"{result.release_dir / 'lib'}"
            )
            print(f"  + Installed emu-dev-cli release package to {result.release_dir}")
            for linked_path in result.installed_paths:
                print(f"  + Linked emu-dev-cli to {linked_path}")
            for sf in result.skill_files:
                print(f"  + Installed skill: {sf}")
            installer.print_path_instructions(str(result.installed_paths[0]))
            print("-" * 50)
            print(f"Done. emu-dev-cli installed to {result.installed_paths[0]}")
            print("-" * 50)
            return 0

        print("\nBuilding emu-dev-cli with Bazel...")
        bazel_cmd = find_bazel_cmd(
            str(source_root)) if find_bazel_cmd else "bazel"
        targets = [
            "@aemu//tools/emu-dev-cli:emu-dev-cli",
            "@goldfish//emulator/crashreport/tool/advisor:advisor",
            "@goldfish//emulator/crashreport/tool:crashreport",
        ]
        res = subprocess.run(
            [bazel_cmd, "build", "--build_runfile_links"] + targets,
            cwd=source_root,
            check=False,
            **bazel_kwargs,
        )
        if res.returncode != 0:
            print("Retrying build with primary emu-dev-cli target...")
            res = subprocess.run(
                [
                    bazel_cmd, "build", "--build_runfile_links",
                    "@aemu//tools/emu-dev-cli:emu-dev-cli"
                ],
                cwd=source_root,
                check=False,
                **bazel_kwargs,
            )
            if res.returncode != 0:
                sys.stderr.write(
                    "  ! Error: Bazel build failed for emu-dev-cli.\n")
                return res.returncode

        built_bin = None
        if hasattr(installer, "resolve_built_artifact"):
            resolved = installer.resolve_built_artifact(
                str(source_root),
                "@aemu//tools/emu-dev-cli:emu-dev-cli",
                "emu-dev-cli",
                target_identity=target_identity,
            )
            if resolved and os.path.exists(resolved):
                built_bin = Path(resolved)

        if not built_bin or not built_bin.exists():
            sys.stderr.write(
                "  ! Error: Could not locate built emu-dev-cli artifact via Bazel cquery.\n"
            )
            return 1

        dest_path = Path(install_path_str)
        final_installed = None
        refresh_report = None
        pstack_skills = getattr(args, "pstack_skills", None)
        wrapper_extra = ({"pstack_skills": pstack_skills}
                         if pstack_skills is not None else {})
        try:
            refresh_report = installer.install_launcher_wrapper(
                str(built_bin),
                str(dest_path),
                source_dir=str(source_root),
                target_identity=target_identity,
                user_fs=user_fs,
                **wrapper_extra,
            )
            final_installed = dest_path
            print(f"  + Installed emu-dev-cli global launcher to {dest_path}")
        except PermissionError:
            print(
                f"  + Permission denied for {dest_path}. Attempting to escalate with sudo..."
            )
            if installer.install_launcher_with_sudo(
                    str(built_bin),
                    str(dest_path),
                    source_dir=str(source_root),
                    target_identity=target_identity,
                    user_fs=user_fs,
            ):
                final_installed = dest_path
                print(
                    f"  + Installed emu-dev-cli global launcher to {dest_path} (via sudo)"
                )
            else:
                fallback_path = Path(
                    installer.get_fallback_install_path(
                        target_identity=target_identity))
                refresh_report = installer.install_launcher_wrapper(
                    str(built_bin),
                    str(fallback_path),
                    source_dir=str(source_root),
                    target_identity=target_identity,
                    user_fs=user_fs,
                    **wrapper_extra,
                )
                final_installed = fallback_path
                print(
                    f"  ! Sudo escalation failed; installed to fallback location: {fallback_path}"
                )

        if args.extra_bin_dirs and final_installed:
            rel_dir = Path(
                installer.get_release_package_directory(
                    str(final_installed), target_identity=target_identity
                )
            )
            exe_name = "emu-dev-cli.exe" if sys.platform.startswith("win") else "emu-dev-cli"
            extra_links = no_bazel.link_launcher_targets(
                rel_dir / exe_name,
                None,
                args.extra_bin_dirs,
                user_fs=user_fs,
                home_dir=target_identity.home_dir,
            )
            for linked_path in extra_links:
                print(f"  + Linked emu-dev-cli to {linked_path}")

        if persist_pstack_skills_if_explicit is not None:
            persist_pstack_skills_if_explicit(
                refresh_report,
                pstack_skills,
                user_fs=user_fs,
                home_dir=target_identity.home_dir,
            )

        plugin_failed = (isinstance(refresh_report, dict) and
                         "installed" in refresh_report and
                         not refresh_report.get("installed"))
        if plugin_failed:
            err_msg = refresh_report.get("error", "Unknown plugin error")
            sys.stderr.write(
                f"  ! Error: Failed to refresh installed aemu-harness plugin: {err_msg}\n"
            )

        if not args.skip_skill:
            skill_files = installer.install_skill(
                source_dir=str(source_root),
                target_identity=target_identity,
                user_fs=user_fs,
            )
            for sf in skill_files:
                print(f"  + Installed skill: {sf}")

        if hasattr(installer, "cleanup_legacy_workspace_files"):
            installer.cleanup_legacy_workspace_files(source_root)

        if ensure_codesearch_urls_config:
            ensure_codesearch_urls_config(
                home_dir=target_identity.home_dir,
                text_writer=user_fs.atomic_write_text,
            )
    except Exception as exc:
        if EmuCliError is not None and isinstance(exc, EmuCliError):
            sys.stderr.write(f"ERROR: {exc.format_human()}\n")
            return exc.exit_code
        raise

    if final_installed:
        installer.print_path_instructions(final_installed)

    if plugin_failed:
        print("-" * 50)
        print(f"Installed launcher to {final_installed or dest_path}, "
              "but aemu-harness plugin refresh failed.")
        print("-" * 50)
        return 1

    print("-" * 50)
    print(f"Done. emu-dev-cli installed to {final_installed or dest_path}")
    print("-" * 50)
    return 0


if __name__ == "__main__":
    sys.exit(run_install())
