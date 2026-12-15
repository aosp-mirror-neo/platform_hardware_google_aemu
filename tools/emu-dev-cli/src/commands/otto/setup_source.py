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

"""Source/Build/Gerrit onboarding stage for `emu-dev-cli otto setup`."""

from __future__ import annotations

import shlex

from commands.otto.access_parsers import (
    STATE_ERROR,
    STATE_PROPAGATING,
    STATE_SERVING,
)
from commands.otto.cli_tools import (
    LONG_CLI_TIMEOUT_SEC,
    OttoToolPaths,
    run_cli,
)
from commands.otto.doctor_redaction import sanitize_text_snippet
from commands.otto.roster import AgentEntry, OttoRoster
from commands.otto.setup_groups import AccessSnapshot
from commands.otto.setup_models import (
    ManualAction,
    SetupOptions,
    SetupStepResult,
    build_source_precheck_comment,
    is_pdeio_access_spec,
)
from core.process import ProcessRunner


def _source_warnings(
    agent: AgentEntry, roster: OttoRoster, snapshot: AccessSnapshot
) -> list[str]:
    warnings: list[str] = []
    cap = roster.fleet.max_source_workers_per_hub
    if cap > 0 and len(snapshot.hub_source_workers) > cap:
        warnings.append(
            f"hub '{agent.hub}' has {len(snapshot.hub_source_workers)}/{cap} "
            "source-requiring workers (exceeds cap)"
        )
    ctrl = snapshot.controllers
    if ctrl is not None and ctrl.status in ("missing", "error"):
        missing = ", ".join(ctrl.missing_controllers) or (ctrl.error or "check failed")
        warnings.append(
            f"controller compliance {ctrl.status} on mdb/{ctrl.required_group}: {missing}"
        )
    return warnings


def _build_pdeio_onboard_cmd(
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    bug_id: str,
    *,
    dry_run: bool,
) -> list[str]:
    src_cfg = roster.fleet.source_access
    access_by_id = roster.fleet.access_by_id()
    cloud_spec = access_by_id.get("cloud_access")
    cloud_via_pdeio = (
        "cloud_access" in agent.required_access
        and cloud_spec is not None
        and cloud_spec.provisioning == "pdeio"
    )
    cmd = [tools.bash, src_cfg.onboard_script]
    if src_cfg.access_id in agent.required_access:
        cmd.append("--need-source")
    if "build_api" in agent.required_access:
        cmd.append("--need-build-api")
    cmd.append("--need-acloud" if "acloud" in agent.required_access else "--no-acloud")
    cmd.append("--need-cloud-access" if cloud_via_pdeio else "--no-cloud-access")
    if dry_run:
        cmd.append("--dry-run")
    cmd.extend([agent.ldap, bug_id])
    return cmd


def step_source_onboarding(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    snapshot: AccessSnapshot,
    options: SetupOptions,
    identity_exists: bool,
) -> tuple[SetupStepResult, list[ManualAction]]:
    """Checks or runs PDEIO source/build/Gerrit onboarding and builds pre-check text."""
    src_cfg = roster.fleet.source_access
    pdeio_specs = [
        spec
        for spec in roster.fleet.access
        if spec.id in agent.required_access and is_pdeio_access_spec(spec, roster)
    ]
    if not pdeio_specs:
        return (
            SetupStepResult(
                "source_onboarding",
                "skipped",
                f"Agent '{agent.id}' does not require source/build/acloud onboarding.",
            ),
            [],
        )

    gerrit_configured = bool(src_cfg.gerrit_host.strip())
    probe_errors: list[str] = []
    for spec in pdeio_specs:
        probe = snapshot.access_by_id.get(spec.id)
        if probe is not None and probe.state == STATE_ERROR:
            detail = sanitize_text_snippet(probe.detail or "") or "probe error"
            probe_errors.append(f"{spec.id}: {detail}")
    if gerrit_configured and snapshot.gerrit.error:
        probe_errors.append(f"gerrit: {sanitize_text_snippet(snapshot.gerrit.error)}")
    if probe_errors:
        return (
            SetupStepResult(
                "source_onboarding",
                "error",
                f"Source/Gerrit access probe failed for {agent.ldap}.",
                detail="; ".join(probe_errors),
            ),
            [],
        )

    gerrit_ready = (not gerrit_configured) or (snapshot.gerrit.exists is True)
    states = {
        spec.id: (
            snapshot.access_by_id[spec.id].state
            if spec.id in snapshot.access_by_id
            else None
        )
        for spec in pdeio_specs
    }
    all_serving = all(st == STATE_SERVING for st in states.values())
    if all_serving and gerrit_ready:
        summary = (
            "Source/build groups serving and Gerrit account exists."
            if gerrit_configured
            else "Source/build groups serving (gerrit_host not configured)."
        )
        return (
            SetupStepResult(
                "source_onboarding",
                "ok",
                summary,
                data={"gerrit_account_id": snapshot.gerrit.account_id},
            ),
            [],
        )

    all_serving_or_propagating = all(
        st in (STATE_SERVING, STATE_PROPAGATING) for st in states.values()
    )
    if gerrit_ready and all_serving_or_propagating:
        prop_urls = tuple(
            dict.fromkeys(
                probe.proposal_url
                for spec in pdeio_specs
                if (probe := snapshot.access_by_id.get(spec.id)) is not None
                and probe.state == STATE_PROPAGATING
                and probe.proposal_url
            )
        )
        propagating_ids = ", ".join(
            spec.id for spec in pdeio_specs if states[spec.id] == STATE_PROPAGATING
        )
        return (
            SetupStepResult(
                "source_onboarding",
                "wait",
                f"Source/build proposals propagating ({propagating_ids}); waiting for serving.",
                urls=prop_urls,
            ),
            [],
        )

    warnings = _source_warnings(agent, roster, snapshot)
    precheck = build_source_precheck_comment(
        agent,
        roster,
        controllers=snapshot.controllers,
        hub_source_workers=snapshot.hub_source_workers,
    )
    bug_id = options.source_bug or (
        snapshot.ticket.issue_id if snapshot.ticket else None
    )
    if not bug_id:
        form_urls = (src_cfg.request_form_url,) if src_cfg.request_form_url else ()
        summary = (
            f"No source-access tracking ticket found for {agent.ldap}; "
            "submit the official source-access request form and re-run setup."
        )
        if warnings:
            summary = f"{summary} Warnings: {'; '.join(warnings)}."
        action = ManualAction(
            title="Submit source-access form & pre-check comment",
            summary=summary,
            urls=form_urls,
            paste_text=precheck,
        )
        return (
            SetupStepResult(
                "source_onboarding",
                "manual",
                summary,
                urls=form_urls,
                detail=snapshot.ticket_error,
                data={"precheck_comment": precheck},
            ),
            [action],
        )

    if not identity_exists and not options.dry_run:
        return (
            SetupStepResult(
                "source_onboarding",
                "wait",
                f"Waiting for {agent.ldap}.prod in Ganpati before onboarding b/{bug_id}.",
            ),
            [],
        )

    if options.skip_pdeio or not src_cfg.onboard_script:
        reason = (
            "skipped via --skip-pdeio"
            if options.skip_pdeio
            else "fleet.source_access.onboard_script is not configured"
        )
        return (
            SetupStepResult(
                "source_onboarding",
                "wait",
                f"Source ticket b/{bug_id} found ({reason}); paste pre-check comment if not posted.",
                data={"bug_id": bug_id, "precheck_comment": precheck},
            ),
            [
                ManualAction(
                    title=f"Post pre-check comment on b/{bug_id}",
                    summary=f"Ticket b/{bug_id} tracks source/Gerrit onboarding for {agent.ldap}.",
                    paste_text=precheck,
                )
            ],
        )

    cmd = _build_pdeio_onboard_cmd(
        tools, roster, agent, bug_id, dry_run=options.dry_run
    )
    cmd_str = shlex.join(cmd)
    if options.dry_run:
        return (
            SetupStepResult(
                "source_onboarding",
                "would_run",
                f"Would run PDEIO onboarding for {agent.ldap} using ticket b/{bug_id}.",
                commands=(cmd_str,),
                detail="; ".join(warnings) if warnings else None,
                data={"bug_id": bug_id, "precheck_comment": precheck},
            ),
            [],
        )

    res = run_cli(runner, cmd, timeout_sec=LONG_CLI_TIMEOUT_SEC)
    if not res.ok:
        detail = sanitize_text_snippet(res.stderr) or sanitize_text_snippet(res.stdout)
        return (
            SetupStepResult(
                "source_onboarding",
                "error",
                f"PDEIO onboarding failed for {agent.ldap} (b/{bug_id}, exit {res.returncode}).",
                commands=(cmd_str,),
                detail=detail,
            ),
            [],
        )
    return (
        SetupStepResult(
            "source_onboarding",
            "applied",
            f"Ran PDEIO onboarding for {agent.ldap} (b/{bug_id}).",
            commands=(cmd_str,),
            detail="; ".join(warnings) if warnings else None,
            data={"bug_id": bug_id},
        ),
        [],
    )
