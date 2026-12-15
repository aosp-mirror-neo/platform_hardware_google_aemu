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
"""Workflow Subcommand Group for emu-dev-cli.

Dispatches and manages automated workflows to guide agents.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from typing import Any

from commands.source_directory import get_source_directory
from commands.workflow.actions import (
    run_workflow_approve,
    run_workflow_help as _run_workflow_help_impl,
    run_workflow_resume,
    run_workflow_ui,
)
from commands.workflow.discovery import (
    discover_workflow_directories as _discover_workflow_directories_impl,
    scan_workflow_directories as _scan_workflow_directories,
)
from core.command import (
    Command,
    CommandGroup,
    CommandResult,
    META_KEY_ALREADY_RENDERED,
)
from core.context import ExecutionContext
from lib.output import print_result
from workflows.core.yaml_runner import (
    WorkflowRegistry,
    _build_subprocess_env,
    run_yaml_workflow,
)


def discover_workflow_directories() -> list[str]:
    """Finds all candidate workflow directories across registered sources and sys.path."""
    return _discover_workflow_directories_impl(source_dir_fn=get_source_directory)


def list_available_workflows() -> dict[str, dict[str, str]]:
    """Discovers all available workflows and returns a dict mapping name to metadata."""
    return WorkflowRegistry.get_or_scan(
        discover_workflow_directories(),
        _scan_workflow_directories,
    )


def find_workflow_target(workflow_name: str) -> tuple[str, str] | None:
    """Resolves (target_type, target_path) for an exact workflow name."""
    workflows = list_available_workflows()
    if workflow_name in workflows:
        wf = workflows[workflow_name]
        return wf.get("target_type", "script"), wf.get(
            "target_path", wf.get("main_script", "")
        )
    return None


def find_workflow_main(workflow_name: str) -> str | None:
    """Resolves target path for a given workflow name (backwards-compatible)."""
    target = find_workflow_target(workflow_name)
    return target[1] if target else None


def run_workflow_main(main_script: str, args: list[str]) -> int:
    """Executes workflow script or YAML with forwarded arguments."""
    if main_script.endswith((".yaml", ".yml")):
        return run_yaml_workflow(main_script, args)
    cmd = [sys.executable, main_script] + args
    result = subprocess.run(cmd, env=_build_subprocess_env())
    return result.returncode


def register_parser(subparsers: Any) -> None:
    """Registers the `workflow` subcommand group and inserts `--` before workflow flags."""
    for i, arg in enumerate(sys.argv):
        if arg != "workflow" or i + 1 >= len(sys.argv):
            continue
        next_arg = sys.argv[i + 1]
        if next_arg.startswith("-") or next_arg in (
            "list",
            "ui",
            "approve",
            "resume",
        ):
            break
        if (
            i + 2 < len(sys.argv)
            and sys.argv[i + 2] != "--"
            and sys.argv[i + 2].startswith("-")
            and sys.argv[i + 2] not in ("-h", "--help")
        ):
            sys.argv.insert(i + 2, "--")
        break

    WorkflowCommand().register(subparsers)


class WorkflowListCommand(Command[argparse.Namespace, Any]):
    """Lists available development workflows."""

    name = "list"
    help_text = "List available development workflows"

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult:
        return run_workflow_help(args)


class WorkflowUiCommand(Command[argparse.Namespace, Any]):
    """Launches the workflow web visualizer UI."""

    name = "ui"
    help_text = (
        "Launch the web visualizer to inspect running and past workflow sessions"
    )
    description = (
        "Launch the single-page web visualizer for emu-dev-cli workflows."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--port",
            type=int,
            default=8080,
            help=(
                "Port to run the web visualizer server on "
                "(default: 8080, auto-finds next available)"
            ),
        )
        parser.add_argument(
            "--host",
            default="127.0.0.1",
            help="Host to bind the web server to (default: 127.0.0.1)",
        )
        parser.add_argument(
            "--no-browser",
            action="store_true",
            help="Do not automatically open the web browser upon startup",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult:
        return run_workflow_ui(args)


class WorkflowApproveCommand(Command[argparse.Namespace, Any]):
    """Approves a workflow session paused at a human verification barrier."""

    name = "approve"
    help_text = (
        "Approve a workflow session paused at a human verification barrier"
    )
    description = (
        "Approve a workflow session paused at a human verification barrier."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--state",
            dest="state_id",
            required=True,
            help="State ID of the workflow session to approve",
        )
        parser.add_argument(
            "--workflow",
            dest="workflow_name",
            default=None,
            help="Optional workflow name if disambiguating state ID",
        )
        parser.add_argument(
            "--feedback",
            default=None,
            help="Optional feedback message to pass to the agent for the next step",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult:
        return run_workflow_approve(args)


class WorkflowResumeCommand(Command[argparse.Namespace, Any]):
    """Resumes a workflow session and optionally wakes its linked Jetski conversation."""

    name = "resume"
    help_text = (
        "Resume a completed, paused, or stuck workflow session and wake its Jetski conversation"
    )
    description = (
        "Reset a workflow session to RUNNING and wake its linked Jetski conversation."
    )

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--state",
            dest="state_id",
            required=True,
            help="State ID of the workflow session to resume",
        )
        parser.add_argument(
            "--workflow",
            dest="workflow_name",
            default=None,
            help="Optional workflow name if disambiguating state ID",
        )
        parser.add_argument(
            "--step",
            type=int,
            default=0,
            help="Step index to resume from (default: 0)",
        )
        parser.add_argument(
            "--prompt",
            default=None,
            help="Optional custom wake prompt to send to the linked Jetski conversation",
        )
        parser.add_argument(
            "--no-wake",
            action="store_true",
            help="Only reset workflow state without waking the background Jetski conversation",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult:
        return run_workflow_resume(args)


class WorkflowTargetCommand(Command[argparse.Namespace, Any]):
    """Executes a discovered development workflow by name."""

    def __init__(
        self,
        workflow_name: str,
        description_text: str,
        target_path: str | None,
        target_type: str,
    ) -> None:
        self.name = workflow_name
        self.help_text = description_text
        self._target_path = target_path
        self._target_type = target_type

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        if self._target_path:
            path = self._target_path
            ttype = self._target_type

            def _help(file: Any = None) -> None:
                if ttype == "yaml" or path.endswith((".yaml", ".yml")):
                    run_yaml_workflow(path, ["--help"])
                else:
                    subprocess.run(
                        [sys.executable, path, "--help"],
                        env=_build_subprocess_env(),
                    )

            parser.print_help = _help

        parser.add_argument(
            "workflow_args",
            nargs=argparse.REMAINDER,
            help=argparse.SUPPRESS,
        )
        parser.set_defaults(workflow_target_name=self.name)

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult:
        args.workflow_target_name = self.name
        return run_workflow_direct(args)


class WorkflowCommand(CommandGroup):
    """Top-level command group for automated development workflows."""

    name = "workflow"
    help_text = "Hook-enforced automated workflows to guide agents"
    description = "Run and manage hook-enforced automated workflows to guide agents."
    subcommand_dest = "workflow_cmd"

    def register(
        self,
        subparsers: argparse._SubParsersAction,
    ) -> argparse.ArgumentParser:
        parser = subparsers.add_parser(
            self.name,
            help=self.help_text,
            description=self.description or self.help_text,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        parser.set_defaults(parser=parser)
        self._parser = parser
        self.bind_parser(parser)
        child_subparsers = parser.add_subparsers(
            dest=self.subcommand_dest,
            metavar="<workflow>",
            help="Available workflows",
        )
        static_commands: list[Command[Any, Any]] = [
            WorkflowListCommand(),
            WorkflowUiCommand(),
            WorkflowApproveCommand(),
            WorkflowResumeCommand(),
        ]
        all_children: list[Command[Any, Any]] = []
        for child in static_commands:
            child.register(child_subparsers)
            all_children.append(child)
            self._by_name[child.name] = child
        for wf_name, wf in list_available_workflows().items():
            desc = wf.get("description", "Automated development workflow")
            target_path = wf.get("target_path", wf.get("main_script"))
            target_type = wf.get("target_type", "script")
            wf_cmd = WorkflowTargetCommand(
                wf_name, desc, target_path, target_type
            )
            wf_cmd.register(child_subparsers)
            all_children.append(wf_cmd)
            self._by_name[wf_cmd.name] = wf_cmd
        self._subcommands = tuple(all_children)
        self.subcommands = self._subcommands
        return parser

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext | None = None
    ) -> CommandResult:
        sub_cmd = self.resolve_subcommand(args)
        if sub_cmd is not None:
            return sub_cmd.execute(args, ctx)
        return run_workflow_help(args)


def run_workflow_help(args: argparse.Namespace) -> CommandResult:
    """Renders the list of discovered workflows in text or JSON format."""
    return _run_workflow_help_impl(args, list_available_workflows)


def run_workflow_direct(args: argparse.Namespace) -> CommandResult:
    """Dispatches a discovered workflow target by name with forwarded arguments."""
    wf_name = getattr(args, "workflow_target_name", None) or getattr(
        args, "workflow_cmd", ""
    )
    target_args = [
        a for a in (getattr(args, "workflow_args", []) or []) if a != "--"
    ]
    main_script = find_workflow_main(wf_name)
    if not main_script:
        available = ", ".join(list_available_workflows().keys()) or "none"
        msg = f"Unknown workflow '{wf_name}'. Available workflows: {available}"
        return print_result(
            {
                "status": "error",
                "error_message": msg,
                "exit_code": 1,
            },
            json_mode=getattr(args, "json", False),
            is_error=True,
        )
    target = find_workflow_target(wf_name)
    if target and target[0] == "yaml":
        code = run_yaml_workflow(target[1], target_args)
    else:
        code = run_workflow_main(main_script, target_args)
    return CommandResult(
        status="success" if code == 0 else "error",
        action=f"workflow {wf_name}",
        exit_code=int(code),
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_workflow_command(args: argparse.Namespace) -> CommandResult:
    """Backwards-compatible dispatcher for unit tests and direct callers."""
    cmd = getattr(args, "workflow_cmd", None)
    if not cmd or cmd == "list":
        return run_workflow_help(args)
    if cmd == "ui":
        return run_workflow_ui(args)
    if cmd == "approve":
        return run_workflow_approve(args)
    if cmd == "resume":
        return run_workflow_resume(args)
    if cmd == "run":
        wf_name = getattr(args, "target_workflow", "")
        if not wf_name and getattr(args, "workflow_args", []):
            wf_name = args.workflow_args[0]
            args.workflow_args = args.workflow_args[1:]
        args.workflow_target_name = wf_name
        return run_workflow_direct(args)
    return run_workflow_direct(args)


__all__ = [
    "WorkflowApproveCommand",
    "WorkflowCommand",
    "WorkflowListCommand",
    "WorkflowResumeCommand",
    "WorkflowTargetCommand",
    "WorkflowUiCommand",
    "discover_workflow_directories",
    "find_workflow_main",
    "find_workflow_target",
    "list_available_workflows",
    "register_parser",
    "run_workflow_approve",
    "run_workflow_command",
    "run_workflow_direct",
    "run_workflow_help",
    "run_workflow_main",
    "run_workflow_resume",
    "run_workflow_ui",
]
