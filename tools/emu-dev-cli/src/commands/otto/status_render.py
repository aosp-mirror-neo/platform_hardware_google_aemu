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

"""Status evaluation, hub-cap summaries, and Markdown rendering for `otto`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from commands.otto.access_parsers import (
    AccessProbeResult,
    GerritAccountStatus,
    STATE_ERROR,
    STATE_MISSING,
    STATE_PROPAGATING,
    STATE_SERVING,
    STATE_UNCONFIGURED,
)
from commands.otto.fleet_probes import ControllerComplianceStatus, TicketStatus
from commands.otto.gcs_probes import GcsFolderStatus
from commands.otto.roster import AgentEntry, OttoRoster


def build_hub_caps(
    roster: OttoRoster,
    selected_agents: Sequence[AgentEntry],
    access_by_agent: Mapping[str, Mapping[str, AccessProbeResult]],
) -> list[dict[str, Any]]:
    """Evaluates the per-hub source-worker cap across the roster."""
    cap = roster.fleet.max_source_workers_per_hub
    source_id = roster.fleet.source_access.access_id
    req_by_hub = roster.hub_required_source_workers()
    selected_hubs = {agent.hub for agent in selected_agents if agent.hub}
    if len(selected_agents) == len(roster.agents):
        hub_order = list(req_by_hub.keys())
    else:
        hub_order = [hub for hub in req_by_hub if hub in selected_hubs]

    all_workers_by_hub: dict[str, list[str]] = {hub: [] for hub in hub_order}
    for agent in roster.agents:
        if agent.role == "worker" and agent.hub in all_workers_by_hub:
            all_workers_by_hub[agent.hub].append(agent.id)

    checked_by_hub: dict[str, list[str]] = {hub: [] for hub in hub_order}
    serving_by_hub: dict[str, list[str]] = {hub: [] for hub in hub_order}
    prop_by_hub: dict[str, list[str]] = {hub: [] for hub in hub_order}
    for agent in selected_agents:
        if agent.role != "worker" or agent.hub not in serving_by_hub:
            continue
        checked_by_hub[agent.hub].append(agent.id)
        probe = access_by_agent.get(agent.id, {}).get(source_id)
        if probe is None:
            continue
        if probe.state == STATE_SERVING:
            serving_by_hub[agent.hub].append(agent.id)
        elif probe.state == STATE_PROPAGATING:
            prop_by_hub[agent.hub].append(agent.id)

    rows: list[dict[str, Any]] = []
    for hub in hub_order:
        req_workers = list(req_by_hub.get(hub, ()))
        serv_workers = serving_by_hub.get(hub, [])
        prop_workers = prop_by_hub.get(hub, [])
        all_hub_workers = all_workers_by_hub.get(hub, [])
        checked_set = set(checked_by_hub.get(hub, []))
        unchecked_workers = [w for w in all_hub_workers if w not in checked_set]
        live_total = len(serv_workers) + len(prop_workers)
        exceeded = len(req_workers) > cap or live_total > cap
        rows.append(
            {
                "hub": hub,
                "max_source_workers": cap,
                "required_source_workers": req_workers,
                "required_count": len(req_workers),
                "serving_source_workers": serv_workers,
                "serving_count": len(serv_workers),
                "propagating_source_workers": prop_workers,
                "propagating_count": len(prop_workers),
                "partial": bool(unchecked_workers),
                "checked_workers": checked_by_hub.get(hub, []),
                "unchecked_workers": unchecked_workers,
                "status": "exceeded" if exceeded else "ok",
            }
        )
    return rows


def evaluate_agent_record(
    roster: OttoRoster,
    agent: AgentEntry,
    access: Mapping[str, AccessProbeResult],
    gerrit: GerritAccountStatus,
    ticket: TicketStatus | None,
    controllers: ControllerComplianceStatus,
    gcs: GcsFolderStatus,
) -> dict[str, Any]:
    """Combines all probe outcomes into one structured agent status record."""
    source_id = roster.fleet.source_access.access_id
    needs_source = bool(source_id and source_id in agent.required_access)

    missing_req: list[str] = []
    prop_req: list[str] = []
    err_req: list[str] = []
    for spec in roster.fleet.access:
        probe = access[spec.id]
        if not probe.required:
            continue
        if probe.state == STATE_MISSING:
            missing_req.append(spec.id)
        elif probe.state == STATE_PROPAGATING:
            prop_req.append(spec.id)
        elif probe.state == STATE_ERROR:
            err_req.append(spec.id)

    if needs_source:
        if gerrit.error:
            err_req.append("gerrit")
        elif gerrit.exists is False:
            missing_req.append("gerrit")
        if controllers.status == "missing":
            missing_req.append("controllers")
        elif controllers.status == "error":
            err_req.append("controllers")

    if gcs.status == "missing":
        missing_req.append("gcs_folder")
    elif gcs.status == "error":
        err_req.append("gcs_folder")

    if err_req:
        overall = STATE_ERROR
    elif missing_req:
        overall = STATE_MISSING
    elif prop_req:
        overall = STATE_PROPAGATING
    else:
        overall = "ready"

    return {
        "id": agent.id,
        "name": agent.name,
        "ldap": agent.ldap,
        "email": agent.email(roster.fleet.email_domain),
        "role": agent.role,
        "hub": agent.hub,
        "reports_to": agent.reports_to,
        "pod": agent.pod,
        "lane": agent.lane,
        "stewards": list(agent.stewards),
        "mention_only": agent.mention_only,
        "overall_state": overall,
        "missing_required": missing_req,
        "propagating_required": prop_req,
        "error_required": err_req,
        "access": {
            spec.id: access[spec.id].to_dict() for spec in roster.fleet.access
        },
        "gerrit": gerrit.to_dict(),
        "ticket": ticket.to_dict() if ticket else None,
        "controllers": controllers.to_dict(),
        "gcs": gcs.to_dict(),
    }


def _format_required_cell(record: Mapping[str, Any]) -> str:
    access_map = record["access"]
    req_items = [
        (aid, item) for aid, item in access_map.items() if item.get("required")
    ]
    total = len(req_items)
    serving = sum(1 for _, item in req_items if item["state"] == STATE_SERVING)
    parts: list[str] = [f"{serving}/{total}"]
    prop = [aid for aid, item in req_items if item["state"] == STATE_PROPAGATING]
    miss = [aid for aid, item in req_items if item["state"] == STATE_MISSING]
    errs = [aid for aid, item in req_items if item["state"] == STATE_ERROR]
    details: list[str] = []
    if prop:
        details.append(f"prop:{','.join(prop)}")
    if miss:
        details.append(f"miss:{','.join(miss)}")
    if errs:
        details.append(f"err:{','.join(errs)}")
    if details:
        parts.append(f"({'; '.join(details)})")
    return " ".join(parts)


def _format_optional_cell(record: Mapping[str, Any]) -> str:
    access_map = record["access"]
    tags: list[str] = []
    for aid, item in access_map.items():
        if item.get("required"):
            continue
        if item["state"] == STATE_SERVING:
            tags.append(aid)
        elif item["state"] == STATE_PROPAGATING:
            tags.append(f"{aid}(prop)")
    return ",".join(tags) if tags else "-"


def _format_gerrit_cell(record: Mapping[str, Any]) -> str:
    gerrit = record["gerrit"]
    if gerrit.get("error"):
        return "error"
    if gerrit.get("state") == STATE_UNCONFIGURED or gerrit.get("exists") is None:
        return "-"
    if gerrit.get("exists"):
        return str(gerrit.get("account_id") or "ok")
    return "missing"


def _format_ticket_cell(record: Mapping[str, Any]) -> str:
    ticket = record.get("ticket")
    if not ticket:
        return "-"
    return f"b/{ticket['issue_id']} {ticket['status']}"


def _format_controllers_cell(record: Mapping[str, Any]) -> str:
    ctrl = record["controllers"]
    status = ctrl["status"]
    if status == "skipped":
        return "-"
    if status == "error":
        return "error"
    base = f"{ctrl['compliant']}/{ctrl['count']}"
    missing = ctrl.get("missing") or []
    if missing:
        return f"{base} (-{','.join(missing)})"
    return base


def _format_gcs_cell(record: Mapping[str, Any]) -> str:
    gcs = record["gcs"]
    status = gcs["status"]
    src = gcs.get("source")
    if status == "present" and src == "doctor_report":
        return "present (doc)"
    if status == "present" and src == "managed_folder_describe":
        return "present (self)"
    return status


def _render_hub_caps_lines(
    hub_caps: Sequence[Mapping[str, Any]], max_source_workers_per_hub: int
) -> list[str]:
    if not hub_caps:
        return []
    lines = [
        "",
        f"Hub source-worker cap (<= {max_source_workers_per_hub} per hub):",
        "| Hub | Required | Serving | Propagating | Cap |",
        "| :--- | :---: | :---: | :---: | :--- |",
    ]
    any_partial = any(bool(cap_row.get("partial")) for cap_row in hub_caps)
    for cap_row in hub_caps:
        suffix = "*" if cap_row.get("partial") else ""
        lines.append(
            f"| {cap_row['hub']} | {cap_row['required_count']} "
            f"| {cap_row['serving_count']}{suffix} "
            f"| {cap_row['propagating_count']}{suffix} "
            f"| {cap_row['status']} |"
        )
    if any_partial:
        lines.append(
            "* Partial hub selection: live serving/propagating counts cover "
            "only the selected workers (run without agent filters for full hub counts)."
        )
    return lines


def render_status_markdown(
    records: Sequence[Mapping[str, Any]],
    hub_caps: Sequence[Mapping[str, Any]],
    *,
    max_source_workers_per_hub: int,
    gcs_visibility: str,
    warnings: Sequence[str],
) -> str:
    """Renders agent status rows and hub source-worker caps as Markdown."""
    lines = [
        "| Agent | Hub | State | Required Access | Gerrit | Ticket | Optional | Controllers | GCS |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for rec in records:
        lines.append(
            f"| {rec['id']} | {rec['hub'] or '-'} | {rec['overall_state']} "
            f"| {_format_required_cell(rec)} "
            f"| {_format_gerrit_cell(rec)} "
            f"| {_format_ticket_cell(rec)} "
            f"| {_format_optional_cell(rec)} "
            f"| {_format_controllers_cell(rec)} "
            f"| {_format_gcs_cell(rec)} |"
        )

    lines.extend(_render_hub_caps_lines(hub_caps, max_source_workers_per_hub))
    lines.append("")
    lines.append(f"GCS folder visibility: {gcs_visibility}")
    for note in warnings:
        lines.append(f"Warning: {note}")
    return "\n".join(lines)
