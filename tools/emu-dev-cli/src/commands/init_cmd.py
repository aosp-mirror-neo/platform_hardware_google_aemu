import argparse
from pathlib import Path
from typing import Any

from commands.harness.plugin_installer import install_harness_plugin
from commands.source_directory import (
    load_config,
    run_first_time_setup,
)
from core.command import Command, CommandResult, bind_command
from core.context import ExecutionContext
from install.installer import install_skill
from install.user_home_fs import (
    build_plugin_bundle_fs_adapter,
    create_installer_user_home_fs,
    resolve_target_user_identity,
)
from lib.output import print_result
from lib.source_config import resolve_config_file_path


class InitCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Installs global agent skills and runs first-time source directory setup."""

    name = "init"
    help = (
        "Install global agent skill (SKILL.md) and run first-time source directory "
        "setup if ~/.android/emu-dev-cli.json is missing"
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        from install.pstack_skills_preference import add_pstack_skills_argument
        add_pstack_skills_argument(parser)

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        del ctx
        return run_init(args)


def register_parser(subparsers):
    init_parser = subparsers.add_parser(
        "init",
        help=InitCommand.help,
    )
    bind_command(init_parser, InitCommand())
    return init_parser


def run_init(args) -> CommandResult[dict[str, Any]]:
    json_mode = getattr(args, "json", False)
    identity = resolve_target_user_identity()
    user_fs = create_installer_user_home_fs(identity)

    cfg = load_config(home_dir=identity.home_dir)
    if not cfg.get("source_directories"):
        run_first_time_setup(
            interactive=not json_mode,
            home_dir=identity.home_dir,
            text_writer=user_fs.atomic_write_text,
        )

    installed_files = install_skill(target_identity=identity, user_fs=user_fs)

    if not installed_files:
        return print_result(
            {
                "status": "error",
                "action": "init",
                "summary": "Failed to install SKILL.md into ~/.gemini",
                "error_message": (
                    "Could not locate source skills/SKILL.md or could not write to "
                    "~/.gemini/config/skills/ and ~/.gemini/skills/. Verify directory permissions "
                    "and ensure 'emu-main-next' is configured via 'emu-dev-cli source-directory set emu-main-next <path>'."
                ),
                "exit_code": 1,
            },
            json_mode=json_mode,
            is_error=True,
        )

    from install.pstack_skills_preference import persist_pstack_skills_if_explicit

    pstack_skills = getattr(args, "pstack_skills", None)
    home_dir = identity.home_dir
    target_plugin_dir = (home_dir / ".gemini" / "config" / "plugins" /
                         "aemu-harness" if home_dir.is_dir() else None)
    harness_report = install_harness_plugin(
        target_dir=target_plugin_dir,
        fs=build_plugin_bundle_fs_adapter(user_fs),
        **({"pstack_skills": pstack_skills} if pstack_skills is not None else {}),
    )
    config_file = str(resolve_config_file_path(home_dir=identity.home_dir))
    if not harness_report.get("installed"):
        plugin_err = harness_report.get(
            "error", "Failed to install aemu-harness plugin.")
        return print_result(
            {
                "status": "error",
                "action": "init",
                "summary": ("Installed agent SKILL.md, but failed to install "
                            f"aemu-harness plugin: {plugin_err}"),
                "error_message": plugin_err,
                "exit_code": 1,
                "config_file": config_file,
                "installed_locations": installed_files,
                "harness_plugin": harness_report,
            },
            json_mode=json_mode,
            is_error=True,
        )

    persist_pstack_skills_if_explicit(
        harness_report,
        pstack_skills,
        user_fs=user_fs,
        home_dir=identity.home_dir,
        fallback_dest_dir=target_plugin_dir,
    )
    return print_result(
        {
            "status":
                "success",
            "action":
                "init",
            "summary":
                "Successfully initialized emu-dev-cli environment, agent skills, and aemu-harness plugin",
            "config_file":
                config_file,
            "installed_locations":
                installed_files,
            "harness_plugin":
                harness_report,
        },
        json_mode=json_mode,
    )
