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

"""`emu-dev-cli otto status` read-only fleet access and readiness command."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from commands.otto.access_parsers import (
    STATE_ERROR,
    STATE_MISSING,
    STATE_PROPAGATING,
)
from commands.otto.access_probes import probe_fleet_access
from commands.otto.cli_tools import OttoToolPaths
from commands.otto.fleet_probes import probe_controllers, probe_source_tickets
from commands.otto.gcs_probes import probe_gcs_folders
from commands.otto.roster import (
    ENV_OTTO_ROSTER,
    load_roster,
    resolve_roster_path,
)
from commands.otto.status_render import (
    build_hub_caps,
    evaluate_agent_record,
    render_status_markdown,
)
from core.command import Command, CommandResult
from core.context import ExecutionContext

DEFAULT_STATUS_CONCURRENCY = 6


class OttoStatusCommand(Command[argparse.Namespace, dict[str, Any]]):
    """Reports read-only access, ticket, controller, cap, and GCS status."""

    name = "status"
    help_text = "Show live access, ticket, controller, hub-cap, and GCS status for fleet agents"
    description = (
        "Reads the fleet agent_roster.json and checks each selected agent's live "
        "Ganpati + aclcheck group memberships (serving / propagating / missing), "
        "source-access troubleshoot script and Gerrit account, tracking ticket, "
        "human controllers' source-access compliance, per-hub source-worker cap, "
        "and GCS managed folder status."
    )

    def __init__(
        self,
        *,
        tool_resolver: Callable[[], OttoToolPaths] = OttoToolPaths.discover,
        roster_path_resolver: Callable[[str | None], Path] = resolve_roster_path,
        environ: Mapping[str, str] | None = None,
        max_workers: int = DEFAULT_STATUS_CONCURRENCY,
    ) -> None:
        self._tool_resolver = tool_resolver
        self._roster_path_resolver = roster_path_resolver
        self._environ = environ
        self._max_workers = max(1, int(max_workers))

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "agents",
            nargs="*",
            metavar="AGENT",
            help="Optional agent ID(s), name(s), alias(es), or LDAP(s) to inspect",
        )
        parser.add_argument(
            "--roster",
            dest="roster",
            default=None,
            help=(
                f"Path to agent_roster.json (overrides {ENV_OTTO_ROSTER} "
                "and default head snapshot)"
            ),
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Output results in machine-readable JSON format",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult[dict[str, Any]]:
        roster_path = self._roster_path_resolver(getattr(args, "roster", None))
        roster = load_roster(roster_path)
        selected = roster.select_agents(getattr(args, "agents", None) or ())
        tools = self._tool_resolver()

        access_by_agent, gerrit_by_agent = probe_fleet_access(
            ctx.process_runner,
            tools,
            roster,
            selected,
            max_workers=self._max_workers,
        )
        tickets_by_agent, ticket_warn = probe_source_tickets(
            ctx.buganizer_service, ctx.process_runner, tools, roster, selected
        )
        controllers_by_agent = probe_controllers(
            ctx.process_runner,
            tools,
            roster,
            selected,
            max_workers=self._max_workers,
        )
        gcs_by_agent, gcs_visibility, gcs_warn = probe_gcs_folders(
            ctx.process_runner,
            tools,
            roster,
            selected,
            base_env=self._environ,
        )

        warnings = [w for w in (ticket_warn, gcs_warn) if w]
        records = [
            evaluate_agent_record(
                roster,
                agent,
                access_by_agent[agent.id],
                gerrit_by_agent[agent.id],
                tickets_by_agent[agent.id],
                controllers_by_agent[agent.id],
                gcs_by_agent[agent.id],
            )
            for agent in selected
        ]
        hub_caps = build_hub_caps(roster, selected, access_by_agent)

        counts = {
            "agents_checked": len(records),
            "ready": sum(1 for r in records if r["overall_state"] == "ready"),
            "propagating": sum(
                1 for r in records if r["overall_state"] == STATE_PROPAGATING
            ),
            "missing": sum(
                1 for r in records if r["overall_state"] == STATE_MISSING
            ),
            "error": sum(1 for r in records if r["overall_state"] == STATE_ERROR),
            "cap_violations": sum(
                1 for c in hub_caps if c["status"] == "exceeded"
            ),
        }

        summary = (
            f"Otto fleet status ({roster.fleet.name}): "
            f"{counts['ready']}/{counts['agents_checked']} ready, "
            f"{counts['propagating']} propagating, "
            f"{counts['missing']} missing, {counts['error']} error"
            + (
                f", {counts['cap_violations']} hub cap violation(s)"
                if counts["cap_violations"]
                else ""
            )
        )
        markdown_table = render_status_markdown(
            records,
            hub_caps,
            max_source_workers_per_hub=roster.fleet.max_source_workers_per_hub,
            gcs_visibility=gcs_visibility,
            warnings=warnings,
        )
        payload: dict[str, Any] = {
            "fleet": {
                "name": roster.fleet.name,
                "roster_path": str(roster.source_path),
                "updated": roster.updated,
                "team_agents_group": roster.fleet.team_agents_group,
                "max_source_workers_per_hub": roster.fleet.max_source_workers_per_hub,
            },
            "gcs_visibility": gcs_visibility,
            "summary_counts": counts,
            "hub_caps": hub_caps,
            "warnings": warnings,
            "agents": records,
        }
        return CommandResult.success(
            payload,
            action="otto status",
            summary=summary,
            markdown_table=markdown_table,
        )
