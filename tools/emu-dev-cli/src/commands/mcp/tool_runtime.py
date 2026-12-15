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
"""Pure MCP tool specification, execution, and result runtime primitives."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass, field
import functools
import io
import json
from typing import Any

from commands.mcp.arguments import (
    ToolArgumentParser,
    ToolParameter,
    parse_tool_arguments,
    tool_parameters,
)
from core.command import Command, CommandGroup
from core.context import ExecutionContext
from core.dispatcher import CliDispatcher, OutputRenderer
from core.errors import UsageError

SleepFn = Callable[[float], None]

# Output is always JSON, and credentials do not belong in tool arguments.
ALWAYS_HIDDEN: frozenset[str] = frozenset({
    "json",
    "token",
    "access_token",
    "auth_token",
    "api_key",
    "password",
    "secret",
    "cookie",
})


@dataclass(frozen=True)
class ToolSpec:
    """An MCP tool that runs one emu-dev-cli command."""

    name: str
    title: str
    description: str
    command: Callable[..., Command[Any, Any]]
    # Command group whose own arguments the command reads, such as `gerrit --host`.
    group: type[CommandGroup] | None = None
    hidden: frozenset[str] = frozenset()
    # Overrides of CLI defaults, so that tools only change state when asked to.
    defaults: Mapping[str, Any] = field(default_factory=dict)
    read_only: bool = True
    destructive: bool = False
    open_world: bool = True
    # The command polls with an injectable `sleep_fn`, which lets a cancelled call stop.
    takes_sleep_fn: bool = False

    def create_command(self,
                       sleep_fn: SleepFn | None = None) -> Command[Any, Any]:
        """Returns a new command instance for one call."""
        if self.takes_sleep_fn and sleep_fn is not None:
            return self.command(sleep_fn=sleep_fn)
        return self.command()

    def build_parser(self, command: Command[Any, Any]) -> ToolArgumentParser:
        """Returns the command's CLI parser, with the group arguments it relies on."""
        # "resolve" lets a command redefine a group argument, as `gerrit stack` does with --host.
        parser = ToolArgumentParser(prog=self.name,
                                    add_help=False,
                                    conflict_handler="resolve")
        if self.group is not None:
            self.group().configure_group_parser(parser)
        command.configure_parser(parser)
        command.bind_parser(parser)
        return parser

    @functools.cached_property
    def parameters(self) -> dict[str, ToolParameter]:
        """The CLI arguments this tool accepts, keyed by name."""
        parser = self.build_parser(self.create_command())
        return tool_parameters(parser, hidden=ALWAYS_HIDDEN | self.hidden)

    def definition(self) -> dict[str, Any]:
        """Returns the MCP `Tool` object that tools/list reports for this tool."""
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {
                name: param.schema(self.defaults.get(name, param.default))
                for name, param in self.parameters.items()
            },
            "additionalProperties": False,
        }
        required = [
            name for name, param in self.parameters.items() if param.required
        ]
        if required:
            schema["required"] = required
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "openWorldHint": self.open_world,
            },
        }

    def parse_arguments(self, command: Command[Any, Any],
                        arguments: Mapping[str, Any]) -> argparse.Namespace:
        """Validates `arguments` with the command's parser and returns the CLI namespace."""
        given = {
            name: value
            for name, value in arguments.items()
            if value is not None
        }
        namespace = parse_tool_arguments(
            self.name,
            self.build_parser(command),
            self.parameters,
            {
                **self.defaults,
                **given
            },
        )
        # Commands that print their own output decide the format from args.json.
        namespace.json = True
        return namespace


def _json_object(text: str) -> dict[str, Any] | None:
    """Returns the JSON object in `text`, skipping lines a command logged before it."""
    lines = text.split("\n")
    for start, line in enumerate(lines):
        if not line.startswith("{"):
            continue
        try:
            value = json.loads("\n".join(lines[start:]))
        except ValueError:
            continue
        return value if isinstance(value, dict) else None
    return None


@dataclass(frozen=True)
class ToolResult:
    """The outcome of one tool call."""

    text: str
    is_error: bool
    structured: dict[str, Any] | None = None
    stderr: str = ""

    @classmethod
    def from_payload(cls, payload: dict[str, Any], *,
                     is_error: bool) -> ToolResult:
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        return cls(text=text, is_error=is_error, structured=payload)

    @classmethod
    def from_output(cls, stdout: str, stderr: str,
                    exit_code: int) -> ToolResult:
        """Builds the result from what the command printed; failures print JSON to stderr."""
        out, err = stdout.strip(), stderr.strip()
        return cls(
            text=(
                out or err or
                f"The command printed nothing and exited with code {exit_code}."
            ),
            is_error=exit_code != 0,
            structured=_json_object(out) or _json_object(err),
            stderr=err if out else "",
        )

    def to_mcp(self) -> dict[str, Any]:
        """Returns the MCP `CallToolResult` object."""
        content = [{"type": "text", "text": self.text}]
        if self.stderr:
            content.append({"type": "text", "text": f"stderr:\n{self.stderr}"})
        result: dict[str, Any] = {"content": content, "isError": self.is_error}
        if self.structured is not None:
            result["structuredContent"] = self.structured
        return result


def run_tool(
    spec: ToolSpec,
    arguments: Mapping[str, Any],
    ctx: ExecutionContext,
    *,
    sleep_fn: SleepFn | None = None,
) -> ToolResult:
    """Runs the tool's command like `emu-dev-cli --json <command>` and returns its output."""
    command = spec.create_command(sleep_fn)
    try:
        args = spec.parse_arguments(command, arguments)
    except UsageError as err:
        return ToolResult.from_payload(err.to_dict(action=spec.name),
                                       is_error=True)
    stdout, stderr = io.StringIO(), io.StringIO()
    dispatcher = CliDispatcher(context=ctx,
                               renderer=OutputRenderer(stdout=stdout,
                                                       stderr=stderr))
    # Older commands print their JSON instead of returning it. The server runs one tool
    # call at a time, so redirecting the process-wide streams cannot mix up two calls.
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        exit_code = dispatcher.dispatch(args)
    return ToolResult.from_output(stdout.getvalue(), stderr.getvalue(),
                                  exit_code)
