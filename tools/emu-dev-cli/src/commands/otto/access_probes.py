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

"""3-state Ganpati/aclcheck, troubleshoot script, and Gerrit probes for `otto`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import os
import re
from urllib.parse import quote

from commands.otto.access_parsers import (
    AccessProbeResult,
    GerritAccountStatus,
    ProposalRef,
    STATE_ERROR,
    STATE_MISSING,
    STATE_PROPAGATING,
    STATE_SERVING,
    TroubleshootParsed,
    parse_aclcheck_output,
    parse_ganpati_ancestors,
    parse_ganpati_membership_show,
    parse_ganpati_proposals,
    parse_troubleshoot_output,
)
from commands.otto.cli_tools import (
    MEDIUM_CLI_TIMEOUT_SEC,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    first_non_empty_line,
    run_cli,
    summarize_gob_curl_error_body,
)
from commands.otto.roster import AgentEntry, OttoRoster
from core.process import ProcessRunner

_GERRIT_ACCOUNT_ID_RE = re.compile(r'"_account_id"\s*:\s*([0-9]+)')


def run_aclcheck_batch(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    group: str,
    ldaps: Sequence[str],
) -> tuple[dict[str, str], str | None]:
    """Runs one batched `aclcheck mdb/<group> <ldaps...>` invocation."""
    if not ldaps:
        return {}, None
    clean_group = group.removeprefix("mdb/").removeprefix("%").removesuffix(".prod")
    res = run_cli(
        runner,
        [tools.aclcheck, f"mdb/{clean_group}", *ldaps],
        timeout_sec=MEDIUM_CLI_TIMEOUT_SEC,
    )
    if res.timed_out:
        return (
            {ldap: "Error" for ldap in ldaps},
            f"aclcheck timed out for mdb/{clean_group}",
        )
    return parse_aclcheck_output(res.stdout, res.stderr, res.returncode, ldaps)


def _probe_gerrit_via_gob_curl(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    agent: AgentEntry,
    gerrit_host: str,
    email_domain: str,
) -> GerritAccountStatus:
    if not gerrit_host:
        return GerritAccountStatus(exists=None, source="unconfigured")
    encoded_email = quote(agent.email(email_domain), safe="")
    url = f"https://{gerrit_host}-review.googlesource.com/accounts/{encoded_email}/"
    res = run_cli(
        runner, [tools.gob_curl, "-s", url], timeout_sec=SHORT_CLI_TIMEOUT_SEC
    )
    if not res.ok:
        detail = first_non_empty_line(res.stderr) or first_non_empty_line(res.stdout)
        return GerritAccountStatus(
            exists=None,
            source="gob_curl",
            error=detail or f"gob-curl exited {res.returncode}",
        )
    match = _GERRIT_ACCOUNT_ID_RE.search(res.stdout)
    if match:
        return GerritAccountStatus(
            exists=True, account_id=match.group(1), source="gob_curl"
        )
    if '"_account_id"' in res.stdout:
        return GerritAccountStatus(exists=True, source="gob_curl")
    body = first_non_empty_line(res.stdout)
    if body.lower().endswith("not found"):
        return GerritAccountStatus(exists=False, source="gob_curl")
    detail = summarize_gob_curl_error_body(res.stdout)
    error = f"unexpected Gerrit response from {url} ({detail}); check gerrit_host and gob-curl auth"
    return GerritAccountStatus(exists=None, source="gob_curl", error=error)


def _show_single_membership(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    agent_ldap: str,
    group: str,
    in_ancestors: bool,
) -> tuple[tuple[bool, str | None] | None, str | None]:
    """Queries `ganpati2 membership show` for one `(group, agent_ldap)` pair."""
    show_res = run_cli(
        runner,
        [
            tools.ganpati2,
            "--deadline=30",
            "membership",
            "show",
            f"--parent=%{group}.prod",
            f"--child={agent_ldap}.prod",
        ],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    if show_res.ok:
        exists, created = parse_ganpati_membership_show(show_res.stdout)
        if exists:
            return (True, created), None
        return ((True, None) if in_ancestors else (False, None)), None
    if in_ancestors:
        return (True, None), None
    if "not found" in f"{show_res.stdout}\n{show_res.stderr}".lower():
        return None, None
    err = (
        first_non_empty_line(show_res.stderr)
        or first_non_empty_line(show_res.stdout)
        or f"ganpati2 membership show failed for %{group}.prod / {agent_ldap}.prod (exit {show_res.returncode})"
    )
    return None, err


def _probe_ganpati_for_agent(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    agent: AgentEntry,
    denied_groups: Sequence[str],
    required_denied_groups: frozenset[str],
    existing_proposals: Mapping[str, ProposalRef],
) -> tuple[dict[str, tuple[bool, str | None]], dict[str, ProposalRef], str | None]:
    """Queries Ganpati proposals, ancestors, and `membership show` for Denied groups."""
    proposals = dict(existing_proposals)
    ganpati_err: str | None = None

    prop_res = run_cli(
        runner,
        [
            tools.ganpati2,
            "--deadline=30",
            "proposal",
            "list",
            f"--directly_affects={agent.ldap}.prod",
            "--state=PROPOSED",
            "--object_type=MEMBERSHIP",
        ],
        timeout_sec=MEDIUM_CLI_TIMEOUT_SEC,
    )
    if prop_res.ok:
        proposals.update(parse_ganpati_proposals(prop_res.stdout))
    elif "not found" not in f"{prop_res.stdout}\n{prop_res.stderr}".lower():
        ganpati_err = (
            first_non_empty_line(prop_res.stderr)
            or first_non_empty_line(prop_res.stdout)
            or f"ganpati2 proposal list exited {prop_res.returncode}"
        )

    anc_res = run_cli(
        runner,
        [tools.ganpati2, "--deadline=30", "ancestors", f"--id={agent.ldap}.prod"],
        timeout_sec=MEDIUM_CLI_TIMEOUT_SEC,
    )
    ancestors = parse_ganpati_ancestors(anc_res.stdout) if anc_res.ok else frozenset()
    anc_errored = (
        not anc_res.ok
        and "not found" not in f"{anc_res.stdout}\n{anc_res.stderr}".lower()
    )
    if anc_errored:
        anc_err = (
            first_non_empty_line(anc_res.stderr)
            or first_non_empty_line(anc_res.stdout)
            or f"ganpati2 ancestors exited {anc_res.returncode}"
        )
        ganpati_err = ganpati_err or anc_err

    # Skip the serial `membership show` fallback when `ancestors` errored out
    # against an unhealthy/unauthorized Ganpati backend to avoid RPC storms.
    groups_to_show = [
        group
        for group in denied_groups
        if group in ancestors
        or (not ancestors and not anc_errored and group in required_denied_groups)
    ]
    memberships: dict[str, tuple[bool, str | None]] = {}
    for group in groups_to_show:
        entry, show_err = _show_single_membership(
            runner, tools, agent.ldap, group, group in ancestors
        )
        if entry is not None:
            memberships[group] = entry
        if show_err:
            ganpati_err = ganpati_err or show_err

    return memberships, proposals, ganpati_err


def _resolve_single_access(
    *,
    access_id: str,
    label: str,
    group: str,
    legacy_group: str,
    required: bool,
    acl_by_group: Mapping[str, str],
    acl_errors: Mapping[str, str],
    memberships: Mapping[str, tuple[bool, str | None]],
    proposals: Mapping[str, ProposalRef],
    ganpati_err: str | None,
) -> AccessProbeResult:
    candidate_groups = [group]
    if legacy_group and legacy_group != group:
        candidate_groups.append(legacy_group)

    for grp in candidate_groups:
        if acl_by_group.get(grp) == "OK":
            detail = f"via legacy group mdb/{grp}" if grp != group else None
            return AccessProbeResult(
                access_id=access_id,
                label=label,
                group=group,
                required=required,
                state=STATE_SERVING,
                aclcheck="OK",
                detail=detail,
            )

    primary_acl = acl_by_group.get(group, "Error")
    for grp in candidate_groups:
        in_ganpati, created_at = memberships.get(grp, (False, None))
        if in_ganpati:
            when = f"since {created_at}" if created_at else "transitive"
            return AccessProbeResult(
                access_id=access_id,
                label=label,
                group=group,
                required=required,
                state=STATE_PROPAGATING,
                aclcheck=primary_acl,
                created_at=created_at,
                detail=f"in Ganpati ({when}); aclcheck still {primary_acl}",
            )
        if grp in proposals:
            prp = proposals[grp]
            return AccessProbeResult(
                access_id=access_id,
                label=label,
                group=group,
                required=required,
                state=STATE_PROPAGATING,
                aclcheck=primary_acl,
                proposal_id=prp.proposal_id,
                proposal_url=prp.url,
                detail=f"PROPOSED {prp.proposal_id}; aclcheck still {primary_acl}",
            )

    if primary_acl == "Error":
        return AccessProbeResult(
            access_id=access_id,
            label=label,
            group=group,
            required=required,
            state=STATE_ERROR,
            aclcheck="Error",
            detail=acl_errors.get(group) or f"aclcheck failed for mdb/{group}",
        )
    if ganpati_err:
        return AccessProbeResult(
            access_id=access_id,
            label=label,
            group=group,
            required=required,
            state=STATE_ERROR,
            aclcheck=primary_acl,
            detail=f"aclcheck {primary_acl}; {ganpati_err}",
        )
    return AccessProbeResult(
        access_id=access_id,
        label=label,
        group=group,
        required=required,
        state=STATE_MISSING,
        aclcheck=primary_acl,
    )


def _collect_denied_groups(
    roster: OttoRoster,
    agent: AgentEntry,
    agent_acl: Mapping[str, str],
) -> tuple[list[str], frozenset[str]]:
    """Collects denied/eligible groups for `agent`, plus the required subset."""
    src_cfg = roster.fleet.source_access
    denied_groups: list[str] = []
    seen_denied: set[str] = set()
    required_denied: set[str] = set()
    for spec in roster.fleet.access:
        check_groups = [spec.group]
        has_legacy = (
            spec.id == src_cfg.access_id
            and src_cfg.legacy_group
            and src_cfg.legacy_group != spec.group
        )
        if has_legacy:
            check_groups.append(src_cfg.legacy_group)
        if any(agent_acl.get(g) == "OK" for g in check_groups):
            continue
        denied_for_spec = [
            grp for grp in check_groups if agent_acl.get(grp) in ("Denied", "Eligible")
        ]
        new_denied = [grp for grp in denied_for_spec if grp not in seen_denied]
        denied_groups.extend(new_denied)
        seen_denied.update(new_denied)
        if spec.id in agent.required_access:
            required_denied.update(denied_for_spec)
    return denied_groups, frozenset(required_denied)


def _apply_group_verdicts(
    group: str,
    verdicts: Mapping[str, str],
    err: str | None,
    acl_matrix: dict[str, dict[str, str]],
    acl_errors: dict[str, dict[str, str]],
) -> None:
    for ldap, verdict in verdicts.items():
        if ldap not in acl_matrix:
            continue
        acl_matrix[ldap][group] = verdict
        if verdict == "Error" and err:
            acl_errors[ldap][group] = err


def _fill_missing_acl_matrix(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    all_groups: Sequence[str],
    agents: Sequence[AgentEntry],
    acl_matrix: dict[str, dict[str, str]],
    acl_errors: dict[str, dict[str, str]],
) -> None:
    """Runs batched `aclcheck` calls for any `(agent, group)` not already probed."""
    for group in all_groups:
        missing_ldaps = [
            agent.ldap for agent in agents if group not in acl_matrix[agent.ldap]
        ]
        if not missing_ldaps:
            continue
        verdicts, err = run_aclcheck_batch(runner, tools, group, missing_ldaps)
        _apply_group_verdicts(group, verdicts, err, acl_matrix, acl_errors)


def probe_fleet_access(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agents: Sequence[AgentEntry],
    *,
    max_workers: int = 6,
) -> tuple[dict[str, dict[str, AccessProbeResult]], dict[str, GerritAccountStatus]]:
    """Probes all roster access groups and Gerrit accounts for `agents`."""
    src_cfg = roster.fleet.source_access
    script_path = src_cfg.troubleshoot_script
    use_script = bool(script_path and os.path.isfile(script_path))

    def _run_troubleshoot(agent: AgentEntry) -> TroubleshootParsed:
        if not use_script:
            return TroubleshootParsed()
        res = run_cli(
            runner,
            [tools.bash, script_path, "--groupagent", agent.ldap],
            timeout_sec=MEDIUM_CLI_TIMEOUT_SEC,
        )
        return parse_troubleshoot_output(res.stdout)

    if max_workers > 1 and len(agents) > 1 and use_script:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(agents))) as pool:
            ts_list = list(pool.map(_run_troubleshoot, agents))
    else:
        ts_list = [_run_troubleshoot(agent) for agent in agents]
    ts_by_ldap = {agent.ldap: parsed for agent, parsed in zip(agents, ts_list)}

    all_groups: list[str] = [spec.group for spec in roster.fleet.access]
    if src_cfg.legacy_group and src_cfg.legacy_group not in all_groups:
        all_groups.append(src_cfg.legacy_group)

    acl_matrix: dict[str, dict[str, str]] = {
        agent.ldap: dict(ts_by_ldap[agent.ldap].acl_verdicts) for agent in agents
    }
    acl_errors: dict[str, dict[str, str]] = {
        agent.ldap: dict(ts_by_ldap[agent.ldap].acl_errors) for agent in agents
    }
    _fill_missing_acl_matrix(
        runner, tools, all_groups, agents, acl_matrix, acl_errors
    )

    def _finish_agent(
        agent: AgentEntry,
    ) -> tuple[dict[str, AccessProbeResult], GerritAccountStatus]:
        parsed = ts_by_ldap[agent.ldap]
        gerrit = parsed.gerrit or _probe_gerrit_via_gob_curl(
            runner, tools, agent, src_cfg.gerrit_host, roster.fleet.email_domain
        )
        agent_acl = acl_matrix[agent.ldap]
        denied_groups, required_denied = _collect_denied_groups(
            roster, agent, agent_acl
        )

        memberships: dict[str, tuple[bool, str | None]] = {}
        proposals: dict[str, ProposalRef] = dict(parsed.proposals)
        ganpati_err: str | None = None
        if denied_groups:
            memberships, proposals, ganpati_err = _probe_ganpati_for_agent(
                runner,
                tools,
                agent,
                denied_groups,
                required_denied,
                parsed.proposals,
            )

        access_results = {
            spec.id: _resolve_single_access(
                access_id=spec.id,
                label=spec.label,
                group=spec.group,
                legacy_group=(
                    src_cfg.legacy_group if spec.id == src_cfg.access_id else ""
                ),
                required=spec.id in agent.required_access,
                acl_by_group=agent_acl,
                acl_errors=acl_errors[agent.ldap],
                memberships=memberships,
                proposals=proposals,
                ganpati_err=ganpati_err,
            )
            for spec in roster.fleet.access
        }
        return access_results, gerrit

    if max_workers > 1 and len(agents) > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(agents))) as pool:
            finished = list(pool.map(_finish_agent, agents))
    else:
        finished = [_finish_agent(agent) for agent in agents]

    access_by_agent: dict[str, dict[str, AccessProbeResult]] = {}
    gerrit_by_agent: dict[str, GerritAccountStatus] = {}
    for agent, (acc, ger) in zip(agents, finished):
        access_by_agent[agent.id] = acc
        gerrit_by_agent[agent.id] = ger
    return access_by_agent, gerrit_by_agent
