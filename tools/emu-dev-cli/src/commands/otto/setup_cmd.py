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

"""`emu-dev-cli otto setup` subcommand implementation."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import os
from pathlib import Path
import time
from typing import Any

from commands.otto.cli_tools import OttoToolPaths
from commands.otto.doctor_redaction import (
    redact_marina_payload,
    redact_text_secrets,
)
from commands.otto.roster import (
    AgentEntry,
    ENV_OTTO_ROSTER,
    OttoRoster,
    load_roster,
    resolve_roster_path,
)
from commands.otto.setup_deploy import (
    discover_google3_dir,
    step_deploy_otto_settings,
)
from commands.otto.setup_gcs import step_setup_gcs_folder
from commands.otto.setup_groups import (
    probe_setup_access_snapshot,
    step_propose_groups,
)
from commands.otto.setup_identity import (
    get_ganpati_gaia_id,
    resolve_setup_caller,
    step_create_identity,
    wait_for_ganpati_user,
)
from commands.otto.setup_models import (
    ManualAction,
    SetupCaller,
    SetupOptions,
    SetupStepResult,
    normalize_bug_id,
    render_setup_markdown,
)
from commands.otto.setup_source import step_source_onboarding
from commands.otto.setup_state import (
    load_setup_state,
    resolve_state_path,
    step_clone_memory,
)
from core.actor_principal import UidProvider
from core.command import Command, CommandResult
from core.context import (
    ExecutionContext,
    SERVICE_BUGANIZER,
    SERVICE_PROCESS_RUNNER,
)


def _overall_setup_status(steps: Sequence[SetupStepResult], *, dry_run: bool) -> str:
    statuses = [s.status for s in steps]
    if any(s == "error" for s in statuses):
        return "error"
    if dry_run:
        return "dry_run"
    if any(s in ("manual", "wait") for s in statuses):
        return "in_progress"
    return "ready"


def _options_from_args(args: argparse.Namespace) -> SetupOptions:
    raw_state = getattr(args, "state_file", None)
    return SetupOptions(
        agent_selector=str(args.agent).strip(),
        dry_run=bool(getattr(args, "dry_run", False)),
        json_output=bool(getattr(args, "json", False)),
        source_bug=normalize_bug_id(
            getattr(args, "source_bug", None), flag_name="--source-bug"
        ),
        crash_bug=normalize_bug_id(
            getattr(args, "crash_bug", None), flag_name="--crash-bug"
        ),
        skip_pdeio=bool(getattr(args, "skip_pdeio", False)),
        skip_gcs=bool(getattr(args, "skip_gcs", False)),
        skip_deploy=bool(getattr(args, "skip_deploy", False)),
        skip_gerrit_watcher=bool(getattr(args, "skip_gerrit_watcher", False)),
        skip_setup_script=bool(getattr(args, "skip_setup_script", False)),
        update_hub=bool(getattr(args, "update_hub", False)),
        clone_memory=bool(getattr(args, "clone_memory", False)),
        clone_memory_from=getattr(args, "clone_memory_from", None),
        google3_dir=getattr(args, "google3_dir", None),
        state_file=Path(raw_state) if raw_state else None,
        wait_for_ganpati=bool(getattr(args, "wait_for_ganpati", False)),
        wait_for_lfa=bool(getattr(args, "wait_for_lfa", False)),
    )


def _validate_setup_inputs(
    options: SetupOptions,
    roster: OttoRoster,
    caller: SetupCaller,
    state_path: Path,
    *,
    cloud_root: Path,
) -> None:
    """Validates selectors, paths, and state file before any mutating step runs."""
    if options.clone_memory_from:
        roster.select_agents([options.clone_memory_from])
    if options.google3_dir and not options.skip_deploy:
        discover_google3_dir(
            options.google3_dir, caller.principal, cloud_root=cloud_root
        )
    load_setup_state(state_path)


def _skipped_after_identity_error(
    steps: list[SetupStepResult],
) -> None:
    note = "Skipped because the identity step failed."
    for step_name in (
        "groups",
        "source_onboarding",
        "gcs_folder",
        "clone_memory",
        "deploy_otto",
    ):
        steps.append(SetupStepResult(step_name, "skipped", note))


class OttoSetupCommand(Command):
    """Idempotent human-run provisioning and configuration for one fleet Otto."""

    name = "setup"
    help_text = "Provision, permission, and configure a fleet Otto agent (re-runnable)"
    description = (
        "Idempotently sets up one agent from `agent_roster.json`: creates the "
        "Marina identity, proposes missing Ganpati groups (printing prefilled "
        "AccessNow `npuser` links with `type=include` and no expiration), runs "
        "or guides source/Gerrit onboarding, creates the isolated GCS managed "
        "folder, optionally clones hub memory, and applies Otto blueprint "
        "settings (including Gerrit watcher sidecar in-place once Gerrit "
        "account exists). Mutating runs require a human controller; pass "
        "--dry-run to preview from any machine."
    )

    def __init__(
        self,
        *,
        tool_paths: OttoToolPaths | None = None,
        environ: Mapping[str, str] | None = None,
        uid_provider: UidProvider | None = None,
        cloud_root: Path = Path("/google/src/cloud"),
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._tool_paths = tool_paths
        self._environ = environ
        self._uid_provider = uid_provider
        self._cloud_root = cloud_root
        self._sleep_fn = sleep_fn

    def configure_parser(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "agent",
            help="Agent ID, name, alias, or LDAP from agent_roster.json.",
        )
        parser.add_argument(
            "--roster",
            default=None,
            help=(
                f"Path to agent_roster.json (overrides {ENV_OTTO_ROSTER} and "
                "the default head snapshot)."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Run read-only checks and preview all commands/URLs without mutating.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit machine-readable JSON output.",
        )
        parser.add_argument(
            "--source-bug",
            default=None,
            help="Optional source-access tracking bug ID (numeric or b/<id>).",
        )
        parser.add_argument(
            "--crash-bug",
            default=None,
            help="Optional crash-access bug ID (numeric or b/<id>) for crash groups.",
        )
        parser.add_argument(
            "--skip-pdeio",
            action="store_true",
            help="Skip running the PDEIO source/Gerrit onboarding script.",
        )
        parser.add_argument(
            "--skip-gcs",
            action="store_true",
            help="Skip creating/binding the agent's GCS managed folder.",
        )
        parser.add_argument(
            "--skip-deploy",
            action="store_true",
            help="Skip applying Marina Otto blueprint settings and Gerrit sidecar.",
        )
        parser.add_argument(
            "--skip-gerrit-watcher",
            action="store_true",
            help="Do not attach the roster-configured Gerrit watcher sidecar.",
        )
        parser.add_argument(
            "--skip-setup-script",
            action="store_true",
            help="Do not attach the roster-configured capsule bootstrap setup_script.",
        )
        parser.add_argument(
            "--update-hub",
            action="store_true",
            help="Also additively add this agent to its reports_to hub's team list.",
        )
        parser.add_argument(
            "--clone-memory",
            action="store_true",
            help="Clone the parent hub's `default` memory group into this agent.",
        )
        parser.add_argument(
            "--clone-memory-from",
            default=None,
            help="Explicit roster agent selector to clone `default` memory from.",
        )
        parser.add_argument(
            "--google3-dir",
            default=None,
            help="Path to CitC google3 directory for running blueprint patches.",
        )
        parser.add_argument(
            "--state-file",
            default=None,
            help="Override local JSON file tracking Marina create-identity operations.",
        )
        parser.add_argument(
            "--wait-for-ganpati",
            action="store_true",
            help="Poll Ganpati until a newly created identity appears (~15m).",
        )
        parser.add_argument(
            "--wait-for-lfa",
            action="store_true",
            help="Poll LFA ACL propagation until ready before deploying Otto.",
        )

    def execute(
        self, args: argparse.Namespace, ctx: ExecutionContext
    ) -> CommandResult:
        env = os.environ if self._environ is None else self._environ
        tools = self._tool_paths or OttoToolPaths.discover(environ=env)
        runner = ctx.services.resolve(SERVICE_PROCESS_RUNNER)
        buganizer = (
            ctx.services.resolve(SERVICE_BUGANIZER)
            if ctx.services.has(SERVICE_BUGANIZER)
            else None
        )

        options = _options_from_args(args)
        roster_path = resolve_roster_path(getattr(args, "roster", None), environ=env)
        roster = load_roster(roster_path)
        agent = roster.select_agents([options.agent_selector])[0]
        caller = resolve_setup_caller(
            runner,
            tools,
            roster,
            dry_run=options.dry_run,
            environ=env,
            uid_provider=self._uid_provider,
        )
        state_path = resolve_state_path(options.state_file, environ=env)
        _validate_setup_inputs(
            options, roster, caller, state_path, cloud_root=self._cloud_root
        )

        steps: list[SetupStepResult] = []
        manual_actions: list[ManualAction] = []
        accessnow_url = ""

        id_step, gaia_id, id_manual = step_create_identity(
            runner,
            tools,
            roster,
            agent,
            caller=caller,
            options=options,
            state_path=state_path,
        )
        steps.append(id_step)
        manual_actions.extend(id_manual)

        if (
            id_step.status in ("applied", "wait")
            and gaia_id is None
            and options.wait_for_ganpati
            and not options.dry_run
        ):
            waited_gaia, wait_err = wait_for_ganpati_user(
                runner, tools, agent.ldap, sleep_fn=self._sleep_fn
            )
            if wait_err:
                steps.append(SetupStepResult("ganpati_wait", "error", wait_err))
            else:
                gaia_id = waited_gaia
                if id_step.status == "wait":
                    suffix = f" (Gaia ID {waited_gaia})" if waited_gaia else ""
                    steps[0] = SetupStepResult(
                        "identity",
                        "ok",
                        f"{agent.ldap}.prod appeared in Ganpati{suffix}.",
                        commands=id_step.commands,
                        data={**id_step.data, "gaia_id": waited_gaia or None},
                    )

        if id_step.status == "error":
            _skipped_after_identity_error(steps)
        else:
            identity_exists = gaia_id is not None
            snapshot = probe_setup_access_snapshot(
                runner,
                tools,
                buganizer,
                roster,
                agent,
                identity_exists=identity_exists,
            )
            grp_step, grp_manual, accessnow_url = step_propose_groups(
                runner,
                tools,
                roster,
                agent,
                snapshot=snapshot,
                options=options,
                identity_exists=identity_exists,
            )
            steps.append(grp_step)
            manual_actions.extend(grp_manual)

            src_step, src_manual = step_source_onboarding(
                runner,
                tools,
                roster,
                agent,
                snapshot=snapshot,
                options=options,
                identity_exists=identity_exists,
            )
            steps.append(src_step)
            manual_actions.extend(src_manual)

            gcs_step, gcs_manual = step_setup_gcs_folder(
                runner,
                tools,
                roster,
                agent,
                options=options,
                identity_exists=identity_exists,
                base_env=env,
            )
            steps.append(gcs_step)
            manual_actions.extend(gcs_manual)

            steps.append(
                step_clone_memory(
                    runner,
                    tools,
                    roster,
                    agent,
                    target_gaia_id=gaia_id,
                    lookup_gaia_id=lambda ldap: get_ganpati_gaia_id(
                        runner, tools, ldap
                    ),
                    options=options,
                )
            )
            deploy_step, deploy_manual = step_deploy_otto_settings(
                runner,
                tools,
                roster,
                agent,
                caller=caller,
                gerrit_status=snapshot.gerrit,
                identity_exists=identity_exists,
                options=options,
                state_path=state_path,
                cloud_root=self._cloud_root,
                sleep_fn=self._sleep_fn,
            )
            steps.append(deploy_step)
            manual_actions.extend(deploy_manual)

        if roster.fleet.setup.identities_doc_note:
            manual_actions.append(
                ManualAction(
                    title="Update team identities documentation",
                    summary=roster.fleet.setup.identities_doc_note,
                )
            )

        overall = _overall_setup_status(steps, dry_run=options.dry_run)
        markdown = redact_text_secrets(
            render_setup_markdown(
                agent,
                roster,
                caller=caller,
                options=options,
                steps=steps,
                manual_actions=manual_actions,
                accessnow_url=accessnow_url,
                overall=overall,
            )
        )
        raw_payload: dict[str, Any] = {
            "action": "otto setup",
            "status": "error" if overall == "error" else "success",
            "overall_status": overall,
            "dry_run": options.dry_run,
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "agent": {
                "id": agent.id,
                "name": agent.name,
                "ldap": agent.ldap,
                "email": agent.email(roster.fleet.email_domain),
                "role": agent.role,
                "hub": agent.hub,
                "mention_only": agent.mention_only,
            },
            "caller": {
                "principal": caller.principal,
                "is_agent": caller.is_agent,
                "is_controller": caller.is_controller,
            },
            "steps": [s.to_dict() for s in steps],
            "accessnow_url": accessnow_url or None,
            "manual_actions": [m.to_dict() for m in manual_actions],
            "markdown_table": markdown,
        }
        payload = redact_marina_payload(raw_payload)
        summary = f"Otto setup ({agent.id}): {overall}"
        if overall == "error":
            return CommandResult.failure(
                summary,
                data=payload,
                action="otto setup",
                markdown_table=markdown,
            )
        return CommandResult.success(
            payload,
            action="otto setup",
            summary=summary,
            markdown_table=markdown,
        )
