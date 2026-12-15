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

"""Source-access ticket and human controller compliance probes for `otto`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import re
from typing import Any

from clients.buganizer_service import (
    BuganizerIssue,
    BuganizerService,
    DEFAULT_SEARCH_FIELDS,
    parse_issues_cli_output,
)
from commands.otto.access_probes import run_aclcheck_batch
from commands.otto.cli_tools import (
    MEDIUM_CLI_TIMEOUT_SEC,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    first_non_empty_line,
    run_cli,
)
from commands.otto.roster import AgentEntry, OttoRoster
from core.errors import EmuCliError
from core.process import ProcessRunner

TICKET_QUERY_CHUNK_SIZE = 25


@dataclass(frozen=True)
class TicketStatus:
    """Latest source-access onboarding ticket matched for an agent."""

    issue_id: str
    status: str
    assignee: str
    title: str
    url: str

    def to_dict(self) -> dict[str, Any]:
        """Serializes this ticket status for JSON output."""
        return {
            "issue_id": self.issue_id,
            "status": self.status,
            "assignee": self.assignee,
            "title": self.title,
            "url": self.url,
        }


@dataclass(frozen=True)
class ControllerComplianceStatus:
    """Human controller source-access compliance check for one agent."""

    status: str  # "ok" | "missing" | "error" | "skipped"
    required_group: str
    count: int = 0
    compliant: int = 0
    missing_controllers: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serializes this controller check for JSON output."""
        out: dict[str, Any] = {
            "status": self.status,
            "required_group": self.required_group,
            "count": self.count,
            "compliant": self.compliant,
            "missing": list(self.missing_controllers),
        }
        if self.error:
            out["error"] = self.error
        return out


def _issue_sort_key(issue: BuganizerIssue) -> int:
    return int(issue.issue_id) if issue.issue_id.isdigit() else 0


def _match_issue_for_agent(
    agent: AgentEntry, issues: Sequence[BuganizerIssue]
) -> TicketStatus | None:
    pattern = re.compile(
        rf"(?<![a-z0-9-]){re.escape(agent.ldap)}(?![a-z0-9-])",
        re.IGNORECASE,
    )
    matches = [issue for issue in issues if pattern.search(issue.title or "")]
    if not matches:
        return None
    latest = max(matches, key=_issue_sort_key)
    return TicketStatus(
        issue_id=latest.issue_id,
        status=latest.status,
        assignee=latest.assignee,
        title=latest.title,
        url=latest.url,
    )


def _search_tickets_direct_no_proxy(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    query: str,
) -> tuple[list[BuganizerIssue], str | None]:
    res = run_cli(
        runner,
        [
            tools.issues,
            "--enable_local_proxy=false",
            "readonly",
            "search",
            query,
            "--limit=100",
            "--fields",
            ",".join(DEFAULT_SEARCH_FIELDS),
        ],
        timeout_sec=MEDIUM_CLI_TIMEOUT_SEC,
    )
    if not res.ok:
        detail = first_non_empty_line(res.stderr) or first_non_empty_line(res.stdout)
        return [], detail or f"issues CLI exited {res.returncode}"
    return parse_issues_cli_output(res.stdout), None


def _fetch_ticket_chunk(
    buganizer: BuganizerService,
    runner: ProcessRunner,
    tools: OttoToolPaths,
    query: str,
) -> tuple[list[BuganizerIssue], str | None]:
    try:
        issues = buganizer.search_issues(
            query, limit=100, fields=DEFAULT_SEARCH_FIELDS
        )
        return list(issues), None
    except EmuCliError as exc:
        fallback_issues, fallback_err = _search_tickets_direct_no_proxy(
            runner, tools, query
        )
        if fallback_err:
            return [], f"{exc.message} (no-proxy fallback: {fallback_err})"
        return fallback_issues, None


def probe_source_tickets(
    buganizer: BuganizerService,
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agents: Sequence[AgentEntry],
) -> tuple[dict[str, TicketStatus | None], str | None]:
    """Queries source-access tracking tickets for `agents` in batches."""
    cid = roster.fleet.source_access.tracker_component_id
    if not cid or not agents:
        return {agent.id: None for agent in agents}, None

    collected: list[BuganizerIssue] = []
    errors: list[str] = []
    for offset in range(0, len(agents), TICKET_QUERY_CHUNK_SIZE):
        chunk = agents[offset : offset + TICKET_QUERY_CHUNK_SIZE]
        clauses = " | ".join(agent.ldap for agent in chunk)
        query = f"componentid:{cid} ({clauses})"
        issues, err = _fetch_ticket_chunk(buganizer, runner, tools, query)
        if err:
            errors.append(err)
        else:
            collected.extend(issues)

    by_agent = {
        agent.id: _match_issue_for_agent(agent, collected) for agent in agents
    }
    return by_agent, ("; ".join(errors) if errors else None)


def _resolve_agent_controllers(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    agent: AgentEntry,
) -> tuple[tuple[str, ...], str | None]:
    res = run_cli(
        runner,
        [
            tools.agent_identity,
            "resolve",
            f"--agent={agent.ldap}",
            "--all",
            "--json",
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    if not res.ok:
        detail = first_non_empty_line(res.stderr) or first_non_empty_line(res.stdout)
        return (), detail or f"agent_identity exited {res.returncode}"
    try:
        payload = json.loads(res.stdout)
    except ValueError as exc:
        return (), f"invalid JSON from agent_identity: {exc}"
    if not isinstance(payload, Mapping):
        return (
            (),
            f"unexpected agent_identity JSON shape for '{agent.ldap}': "
            f"expected object, got {type(payload).__name__}",
        )
    raw_users = payload.get("users")
    if isinstance(raw_users, list):
        users = tuple(sorted({str(u).strip() for u in raw_users if str(u).strip()}))
        return users, None
    single = str(payload.get("user") or "").strip()
    return ((single,), None) if single else ((), None)


def _build_controller_status(
    required_group: str,
    users: tuple[str, ...],
    resolve_err: str | None,
    acl_verdicts: Mapping[str, str],
    acl_err: str | None,
) -> ControllerComplianceStatus:
    if resolve_err:
        return ControllerComplianceStatus(
            status="error", required_group=required_group, error=resolve_err
        )
    if not users:
        return ControllerComplianceStatus(
            status="missing",
            required_group=required_group,
            error="no authorized human controllers resolved",
        )
    errored = tuple(u for u in users if acl_verdicts.get(u) == "Error")
    if errored:
        detail = acl_err or (
            f"aclcheck returned Error for {', '.join(errored)} on mdb/{required_group}"
        )
        return ControllerComplianceStatus(
            status="error",
            required_group=required_group,
            count=len(users),
            error=detail,
        )
    missing = tuple(u for u in users if acl_verdicts.get(u) != "OK")
    return ControllerComplianceStatus(
        status="ok" if not missing else "missing",
        required_group=required_group,
        count=len(users),
        compliant=len(users) - len(missing),
        missing_controllers=missing,
    )


def probe_controllers(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agents: Sequence[AgentEntry],
    *,
    max_workers: int = 6,
) -> dict[str, ControllerComplianceStatus]:
    """Resolves human controllers per source-requiring agent and checks group."""
    src_cfg = roster.fleet.source_access
    required_group = src_cfg.controller_required_group
    source_id = src_cfg.access_id
    if not required_group:
        return {
            agent.id: ControllerComplianceStatus(
                status="skipped", required_group=""
            )
            for agent in agents
        }

    source_agents = [
        agent for agent in agents if source_id and source_id in agent.required_access
    ]

    def _resolve(agent: AgentEntry) -> tuple[tuple[str, ...], str | None]:
        return _resolve_agent_controllers(runner, tools, agent)

    if max_workers > 1 and len(source_agents) > 1:
        with ThreadPoolExecutor(
            max_workers=min(max_workers, len(source_agents))
        ) as pool:
            resolved_list = list(pool.map(_resolve, source_agents))
    else:
        resolved_list = [_resolve(agent) for agent in source_agents]
    resolved_by_id = {
        agent.id: item for agent, item in zip(source_agents, resolved_list)
    }

    all_humans = sorted(
        {user for users, err in resolved_list if not err for user in users}
    )
    acl_verdicts: dict[str, str] = {}
    acl_err: str | None = None
    if all_humans:
        acl_verdicts, acl_err = run_aclcheck_batch(
            runner, tools, required_group, all_humans
        )

    results: dict[str, ControllerComplianceStatus] = {}
    for agent in agents:
        if agent.id not in resolved_by_id:
            results[agent.id] = ControllerComplianceStatus(
                status="skipped", required_group=required_group
            )
            continue
        users, err = resolved_by_id[agent.id]
        results[agent.id] = _build_controller_status(
            required_group, users, err, acl_verdicts, acl_err
        )
    return results
