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

"""Access snapshot probing and Ganpati group proposal step for `otto setup`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
import shlex
from typing import Any

from clients.buganizer_service import BuganizerService
from commands.otto.access_parsers import (
    AccessProbeResult,
    GerritAccountStatus,
    STATE_ERROR,
    STATE_MISSING,
    STATE_PROPAGATING,
    STATE_SERVING,
)
from commands.otto.access_probes import probe_fleet_access
from commands.otto.cli_tools import (
    MEDIUM_CLI_TIMEOUT_SEC,
    OttoToolPaths,
    run_cli,
)
from commands.otto.doctor_redaction import sanitize_text_snippet
from commands.otto.fleet_probes import (
    ControllerComplianceStatus,
    TicketStatus,
    probe_controllers,
    probe_source_tickets,
)
from commands.otto.roster import AccessCheckSpec, AgentEntry, OttoRoster
from commands.otto.setup_models import (
    ManualAction,
    SetupOptions,
    SetupStepResult,
    build_accessnow_url,
    is_pdeio_access_spec,
    strip_group_name,
)
from core.process import ProcessRunner

_PROPOSAL_ID_RE = re.compile(r"Proposal\s+([0-9]+)")


@dataclass(frozen=True)
class AccessSnapshot:
    """Live (or synthetic pre-creation) access, Gerrit, ticket, and controller state."""

    access_by_id: dict[str, AccessProbeResult]
    gerrit: GerritAccountStatus
    ticket: TicketStatus | None
    ticket_error: str | None
    controllers: ControllerComplianceStatus | None
    hub_source_workers: tuple[str, ...]


def probe_setup_access_snapshot(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    buganizer: BuganizerService | None,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    identity_exists: bool,
) -> AccessSnapshot:
    """Probes live 3-state access, Gerrit account, ticket, and controllers."""
    hub_workers = roster.hub_required_source_workers().get(agent.hub, ())
    if not identity_exists:
        access_map = {
            spec.id: AccessProbeResult(
                access_id=spec.id,
                label=spec.label,
                group=spec.group,
                required=spec.id in agent.required_access,
                state=STATE_MISSING,
                aclcheck="NotCreated",
            )
            for spec in roster.fleet.access
        }
        return AccessSnapshot(
            access_by_id=access_map,
            gerrit=GerritAccountStatus(exists=False, source="not_created"),
            ticket=None,
            ticket_error=None,
            controllers=None,
            hub_source_workers=hub_workers,
        )

    access_by_agent, gerrit_by_agent = probe_fleet_access(
        runner, tools, roster, [agent], max_workers=1
    )
    ticket: TicketStatus | None = None
    ticket_err: str | None = None
    if buganizer is not None:
        tickets, ticket_err = probe_source_tickets(
            buganizer, runner, tools, roster, [agent]
        )
        ticket = tickets.get(agent.id)
    ctrl_map = probe_controllers(runner, tools, roster, [agent], max_workers=1)
    return AccessSnapshot(
        access_by_id=access_by_agent.get(agent.id, {}),
        gerrit=gerrit_by_agent.get(
            agent.id, GerritAccountStatus(exists=None, source="unknown")
        ),
        ticket=ticket,
        ticket_error=ticket_err,
        controllers=ctrl_map.get(agent.id),
        hub_source_workers=hub_workers,
    )


def _membership_reason(
    spec: AccessCheckSpec,
    agent: AgentEntry,
    *,
    crash_bug: str | None,
    source_bug: str | None,
) -> str:
    lane_note = agent.lane or agent.role
    if spec.provisioning == "crash_bug" and crash_bug:
        return f"b/{crash_bug} {spec.label} for Otto agent {agent.name} ({lane_note})"
    if spec.id == "cloud_access" and source_bug:
        return f"b/{source_bug} {spec.label} for Otto agent {agent.name} ({lane_note})"
    return f"Otto agent {spec.label} ({agent.name}, {lane_note})"


def _propose_single_group(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    spec: AccessCheckSpec,
    agent: AgentEntry,
    *,
    options: SetupOptions,
    source_bug: str | None,
) -> tuple[str, str, str | None, str | None]:
    """Proposes one Ganpati group membership; returns `(state, note, cmd, proposal_url)`."""
    bare = strip_group_name(spec.group)
    reason = _membership_reason(
        spec, agent, crash_bug=options.crash_bug, source_bug=source_bug
    )
    cmd = [
        tools.ganpati2,
        "--deadline=60",
        "membership",
        "add",
        f"--parent=%{bare}.prod",
        f"--child={agent.ldap}.prod",
        f"--reason={reason}",
    ]
    cmd_str = shlex.join(cmd)
    if options.dry_run:
        return "would_run", f"would propose {spec.id} (%{bare}.prod)", cmd_str, None

    res = run_cli(runner, cmd, timeout_sec=MEDIUM_CLI_TIMEOUT_SEC)
    combined = f"{res.stdout}\n{res.stderr}".strip()
    if not res.ok:
        lowered = combined.lower()
        if "already exists" in lowered or "already a member" in lowered:
            return "wait", f"{spec.id}: already in Ganpati or pending proposal", cmd_str, None
        detail = sanitize_text_snippet(combined) or f"exit {res.returncode}"
        return "error", f"{spec.id} (%{bare}.prod) failed: {detail}", cmd_str, None

    match = _PROPOSAL_ID_RE.search(combined)
    proposal_url = (
        f"https://ganpati2.corp.google.com/proposal/{match.group(1)}"
        if match
        else None
    )
    note = f"proposed {spec.id} (%{bare}.prod)"
    if proposal_url:
        note = f"{note} -> {proposal_url}"
    return "applied", note, cmd_str, proposal_url


def _manual_action_for_group(
    spec: AccessCheckSpec,
    agent: AgentEntry,
    *,
    proposal_url: str | None = None,
) -> ManualAction:
    accessnow = build_accessnow_url(agent.ldap, [spec.group])
    urls = tuple(u for u in (proposal_url, spec.request_url, accessnow) if u)
    bare = strip_group_name(spec.group)
    if spec.provisioning == "2pc":
        note = spec.approval_note or "Requires 2PC approval by a second group admin."
        return ManualAction(
            title=f"Approve 2PC proposal for {spec.label}",
            summary=f"{agent.ldap} -> %{bare}.prod: {note}",
            urls=urls,
        )
    if spec.provisioning == "crash_bug":
        note = spec.approval_note or "File crash-access request and re-run with --crash-bug <BUG_ID>."
        return ManualAction(
            title=f"Crash access approval ({spec.label})",
            summary=f"{agent.ldap} -> %{bare}.prod: {note}",
            urls=urls,
        )
    note = spec.approval_note or "Requires manual group approval."
    return ManualAction(
        title=f"Manual approval for {spec.label}",
        summary=f"{agent.ldap} -> %{bare}.prod: {note}",
        urls=urls,
    )


def _overall_group_status(counts: Mapping[str, int]) -> str:
    for key in ("error", "would_run", "applied", "manual", "wait"):
        if counts[key]:
            return key
    return "ok"


@dataclass(frozen=True)
class _GroupEvaluation:
    """Outcome for a single required access group during `step_propose_groups`."""

    status: str
    entry: dict[str, Any]
    note: str | None = None
    command: str | None = None
    urls: tuple[str, ...] = ()
    manual_action: ManualAction | None = None
    include_in_accessnow: bool = False


def _evaluate_required_group(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    spec: AccessCheckSpec,
    agent: AgentEntry,
    *,
    probe: AccessProbeResult | None,
    options: SetupOptions,
    source_bug: str | None,
) -> _GroupEvaluation:
    state = probe.state if probe is not None else STATE_MISSING
    if state == STATE_SERVING:
        return _GroupEvaluation(
            status="ok", entry={"group": spec.group, "status": "ok"}
        )
    if state == STATE_PROPAGATING:
        prop_url = probe.proposal_url if probe else None
        action = (
            _manual_action_for_group(spec, agent, proposal_url=prop_url)
            if spec.provisioning == "2pc" and prop_url
            else None
        )
        return _GroupEvaluation(
            status="wait",
            entry={"group": spec.group, "status": "wait", "proposal_url": prop_url},
            note=f"{spec.id}: propagating",
            urls=(prop_url,) if (spec.provisioning == "2pc" and prop_url) else (),
            manual_action=action,
        )
    if state == STATE_ERROR:
        detail = sanitize_text_snippet((probe.detail if probe else "") or "") or "probe error"
        return _GroupEvaluation(
            status="error",
            entry={"group": spec.group, "status": "error", "detail": detail},
            note=f"{spec.id}: {detail}",
            include_in_accessnow=True,
        )
    if spec.provisioning == "manual" or (
        spec.provisioning == "crash_bug" and not options.crash_bug
    ):
        return _GroupEvaluation(
            status="manual",
            entry={"group": spec.group, "status": "manual"},
            note=f"{spec.id}: manual approval needed",
            manual_action=_manual_action_for_group(spec, agent),
            include_in_accessnow=True,
        )

    action_state, note, cmd_str, prop_url = _propose_single_group(
        runner, tools, spec, agent, options=options, source_bug=source_bug
    )
    action = (
        _manual_action_for_group(spec, agent, proposal_url=prop_url)
        if spec.provisioning == "2pc" and action_state in ("applied", "would_run")
        else None
    )
    return _GroupEvaluation(
        status=action_state,
        entry={"group": spec.group, "status": action_state, "proposal_url": prop_url},
        note=note,
        command=cmd_str,
        urls=(prop_url,) if prop_url else (),
        manual_action=action,
        include_in_accessnow=action_state in ("manual", "error", "would_run"),
    )


def step_propose_groups(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    snapshot: AccessSnapshot,
    options: SetupOptions,
    identity_exists: bool,
) -> tuple[SetupStepResult, list[ManualAction], str]:
    """Proposes missing non-PDEIO required Ganpati groups and builds AccessNow URL."""
    required_specs = [
        spec
        for spec in roster.fleet.access
        if spec.id in agent.required_access and not is_pdeio_access_spec(spec, roster)
    ]
    if not required_specs:
        return SetupStepResult("groups", "ok", "No non-PDEIO required access groups."), [], ""

    if not identity_exists and not options.dry_run:
        batch_url = build_accessnow_url(agent.ldap, [s.group for s in required_specs])
        return (
            SetupStepResult(
                "groups",
                "wait",
                f"Waiting for {agent.ldap}.prod to appear in Ganpati before proposing groups.",
                urls=(batch_url,) if batch_url else (),
            ),
            [],
            batch_url,
        )

    source_bug = options.source_bug or (
        snapshot.ticket.issue_id if snapshot.ticket else None
    )
    missing_for_accessnow: list[str] = []
    commands: list[str] = []
    urls: list[str] = []
    notes: list[str] = []
    manual_actions: list[ManualAction] = []
    counts = {"ok": 0, "wait": 0, "applied": 0, "would_run": 0, "manual": 0, "error": 0}
    per_group: dict[str, dict[str, Any]] = {}

    for spec in required_specs:
        ev = _evaluate_required_group(
            runner,
            tools,
            spec,
            agent,
            probe=snapshot.access_by_id.get(spec.id),
            options=options,
            source_bug=source_bug,
        )
        counts[ev.status] += 1
        per_group[spec.id] = ev.entry
        if ev.note:
            notes.append(ev.note)
        if ev.command:
            commands.append(ev.command)
        urls.extend(ev.urls)
        if ev.manual_action is not None:
            manual_actions.append(ev.manual_action)
        if ev.include_in_accessnow:
            missing_for_accessnow.append(spec.group)

    batch_url = build_accessnow_url(agent.ldap, missing_for_accessnow)
    if batch_url:
        urls.append(batch_url)
    summary = (
        f"Groups: ok={counts['ok']}, propagating={counts['wait']}, "
        f"applied={counts['applied']}, would_run={counts['would_run']}, "
        f"manual={counts['manual']}, error={counts['error']}."
    )
    return (
        SetupStepResult(
            "groups",
            _overall_group_status(counts),
            summary,
            commands=tuple(commands),
            urls=tuple(dict.fromkeys(urls)),
            detail="; ".join(notes) if notes else None,
            data={"groups": per_group},
        ),
        manual_actions,
        batch_url,
    )
