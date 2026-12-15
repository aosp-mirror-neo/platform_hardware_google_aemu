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
"""Session action handlers (list/help, UI, approve, resume) for workflow CLI."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import sys

from core.command import CommandResult, META_KEY_ALREADY_RENDERED
from lib.output import print_result
from workflows.core.yaml_runner import (
    approve_workflow_session,
    resume_workflow_session,
)


def _emit_session_action_result(
    action: str,
    ok: bool,
    msg: str,
    continuation_cmd: str = "",
) -> CommandResult:
    if ok:
        print(msg)
        if continuation_cmd:
            print(f"Continuation command: {continuation_cmd}")
        return CommandResult.success(
            summary=msg,
            action=action,
            metadata={META_KEY_ALREADY_RENDERED: True},
        )
    print(f"Error: {msg}", file=sys.stderr)
    return CommandResult.failure(
        msg,
        action=action,
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_workflow_help(
    args: argparse.Namespace,
    list_workflows_fn: Callable[[], dict[str, dict[str, str]]],
) -> CommandResult:
    """Renders available workflows as JSON, parser help, or aligned table."""
    if getattr(args, "json", False):
        workflows = list_workflows_fn()
        return print_result(
            {
                "status": "success",
                "workflows": [
                    {"name": wf["name"], "description": wf["description"]}
                    for wf in workflows.values()
                ],
            },
            json_mode=True,
        )
    if hasattr(args, "parser"):
        args.parser.print_help()
        return CommandResult.success(
            action="workflow",
            metadata={META_KEY_ALREADY_RENDERED: True},
        )
    workflows = list_workflows_fn()
    print("Available workflows:")
    max_len = max((len(name) for name in workflows), default=10)
    for wf in sorted(workflows.values(), key=lambda item: item["name"]):
        print(f"  {wf['name'].ljust(max_len + 4)}{wf['description']}")
    return CommandResult.success(
        action="workflow list",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_workflow_ui(args: argparse.Namespace) -> CommandResult:
    """Launches the workflow web UI visualizer."""
    from workflows.ui.server import start_server

    start_server(
        host=getattr(args, "host", "127.0.0.1"),
        port=getattr(args, "port", 8080),
        open_browser=not getattr(args, "no_browser", False),
        block=True,
    )
    return CommandResult.success(
        action="workflow ui",
        metadata={META_KEY_ALREADY_RENDERED: True},
    )


def run_workflow_approve(args: argparse.Namespace) -> CommandResult:
    """Approves a workflow session paused at a human verification barrier."""
    ok, msg = approve_workflow_session(
        state_id=getattr(args, "state_id", ""),
        workflow_name=getattr(args, "workflow_name", None),
        feedback=getattr(args, "feedback", None),
    )
    return _emit_session_action_result("workflow approve", ok, msg)


def run_workflow_resume(args: argparse.Namespace) -> CommandResult:
    """Resumes a workflow session and optionally wakes its linked Jetski conversation."""
    ok, msg, info = resume_workflow_session(
        state_id=getattr(args, "state_id", ""),
        workflow_name=getattr(args, "workflow_name", None),
        target_step=int(getattr(args, "step", 0) or 0),
        custom_prompt=getattr(args, "prompt", None),
        wake_conversation=not bool(getattr(args, "no_wake", False)),
    )
    if getattr(args, "json", False):
        return print_result(
            {
                "status": "success" if ok else "error",
                "message": msg,
                "session": info,
            },
            json_mode=True,
            is_error=not ok,
        )
    return _emit_session_action_result(
        "workflow resume",
        ok,
        msg,
        continuation_cmd=info.get("continuation_cmd", ""),
    )


__all__ = [
    "run_workflow_approve",
    "run_workflow_help",
    "run_workflow_resume",
    "run_workflow_ui",
]
