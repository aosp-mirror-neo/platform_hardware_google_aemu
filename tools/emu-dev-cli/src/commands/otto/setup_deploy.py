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

"""Marina Otto blueprint deployment and Gerrit sidecar attachment for `otto setup`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
import shlex
import time
from typing import Any

from commands.otto.access_parsers import GerritAccountStatus
from commands.otto.cli_tools import (
    OttoToolPaths,
    run_cli,
)
from commands.otto.doctor_marina import load_agent_deployment
from commands.otto.doctor_redaction import sanitize_text_snippet
from commands.otto.roster import AgentEntry, OttoRoster
from commands.otto.setup_models import (
    ManualAction,
    SetupCaller,
    SetupOptions,
    SetupStepResult,
    build_otto_patch_command,
)
from commands.otto.setup_state import (
    check_lfa_ready,
    check_marina_operation,
    deployment_transition_wait,
    forget_setup_operation,
    wait_for_lfa,
)
from core.errors import UsageError
from core.process import ProcessRunner

OTTO_BUILD_RELPATH = Path("devtools/jetski/marina/otto/BUILD")
STOCK_DEPLOY_BLUEPRINT_TARGET = "//devtools/jetski/marina/otto:deploy_otto_blueprint"
DEPLOY_TIMEOUT_SEC = 900.0


def discover_google3_dir(
    explicit_dir: str | None,
    caller_principal: str,
    *,
    cloud_root: Path = Path("/google/src/cloud"),
) -> Path | None:
    """Finds a CitC `.../google3` directory containing Otto's blueprint `BUILD`."""
    if explicit_dir:
        candidate = Path(explicit_dir).expanduser().resolve()
        if candidate.name != "google3" and (candidate / "google3").is_dir():
            candidate = candidate / "google3"
        if not (candidate / OTTO_BUILD_RELPATH).is_file():
            raise UsageError(
                f"--google3-dir '{explicit_dir}' does not contain '{OTTO_BUILD_RELPATH}'.",
                remediation="Pass a synced CitC google3 path (e.g. /google/src/cloud/$USER/<ws>/google3).",
            )
        return candidate

    user_root = cloud_root / caller_principal
    if not user_root.is_dir():
        return None
    for child in sorted(user_root.iterdir()):
        g3 = child / "google3"
        if (g3 / OTTO_BUILD_RELPATH).is_file():
            return g3
    return None


def _summarize_blaze_error(stderr: str, stdout: str) -> str:
    """Extracts the most diagnostic sanitized line from a failed `blaze run`."""
    error_prefixes = ("ERROR:", "FATAL:", "ValueError:", "UsageError:", "RuntimeError:")
    for text in (stderr, stdout):
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        for ln in reversed(lines):
            if ln.startswith(error_prefixes):
                return sanitize_text_snippet(ln)
    for text in (stderr, stdout):
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if lines:
            return sanitize_text_snippet(lines[-1])
    return ""


def _stored_sidecar_paths(dep: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(dep, Mapping):
        return set()
    binding = dep.get("blueprintBinding")
    if not isinstance(binding, Mapping):
        return set()
    user_cfg = binding.get("userConfig")
    if not isinstance(user_cfg, Mapping):
        return set()
    raw = user_cfg.get("customSidecars")
    if not isinstance(raw, list):
        return set()
    return {
        str(item.get("path") or "").strip().rstrip("/")
        for item in raw
        if isinstance(item, Mapping) and str(item.get("path") or "").strip().rstrip("/")
    }


def _has_stored_audience(dep: Mapping[str, Any] | None) -> bool:
    if not isinstance(dep, Mapping):
        return False
    binding = dep.get("blueprintBinding")
    if not isinstance(binding, Mapping):
        return False
    user_cfg = binding.get("userConfig")
    if isinstance(user_cfg, Mapping):
        audience = str(user_cfg.get("audience") or "").strip()
        if audience and audience != "AUDIENCE_UNSPECIFIED":
            return True
        if bool(user_cfg.get("allowUnauthorized")):
            return True
    params = binding.get("params")
    if isinstance(params, Mapping):
        if str(params.get("allow_unauthorized") or "").strip().lower() == "true":
            return True
    return False


def _build_patch_command(
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    dep: Mapping[str, Any] | None,
    attach_gerrit_sidecar: bool,
    attach_setup_script: bool,
    dry_run: bool,
) -> tuple[list[str], list[ManualAction]]:
    """Builds the narrow-mask Otto blueprint patch command (never force-renews)."""
    return build_otto_patch_command(
        tools.blaze,
        roster,
        agent,
        has_stored_audience=_has_stored_audience(dep),
        attach_gerrit_sidecar=attach_gerrit_sidecar,
        attach_setup_script=attach_setup_script,
        dry_run=dry_run,
        stock_target=STOCK_DEPLOY_BLUEPRINT_TARGET,
    )


def build_hub_trust_command(
    blaze_cmd: str,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    dry_run: bool,
) -> list[str] | None:
    """Builds the additive parent-hub team patch command when `--update-hub` is set."""
    if not agent.reports_to:
        return None
    parent = next((e for e in roster.agents if e.id == agent.reports_to), None)
    if parent is None:
        return None
    target = roster.fleet.setup.blueprint_patch_target
    if not target:
        return None
    cmd = [
        blaze_cmd,
        "run",
        target,
        "--",
        f"--identity={parent.ldap}",
        f"--add_team_user={agent.ldap}",
    ]
    if dry_run:
        cmd.append("--dry_run")
    return cmd


def _format_deploy_attachments(
    *, verb: str, attach_gerrit: bool, attach_setup_script: bool
) -> str:
    parts: list[str] = []
    if attach_gerrit:
        parts.append("Gerrit watcher sidecar")
    if attach_setup_script:
        parts.append("capsule bootstrap setup_script")
    if not parts:
        return ""
    return f" {verb} {' and '.join(parts)}."


def _verify_deploy_readiness(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    identity_exists: bool,
    dep: Mapping[str, Any] | None,
    options: SetupOptions,
    state_path: Path,
    commands: tuple[str, ...],
    sleep_fn: Callable[[float], None],
) -> SetupStepResult | None:
    if not identity_exists:
        return SetupStepResult(
            "deploy_otto",
            "wait",
            f"Waiting for {agent.ldap}.prod to appear in Ganpati before deploying Otto.",
            commands=commands,
        )
    if options.wait_for_lfa:
        lfa_ready, cells, lfa_err = wait_for_lfa(
            runner, tools, roster, agent.ldap, sleep_fn=sleep_fn
        )
    else:
        lfa_ready, cells, lfa_err = check_lfa_ready(runner, tools, roster, agent.ldap)
    if lfa_err:
        return SetupStepResult("deploy_otto", "error", lfa_err)
    if not lfa_ready:
        min_cells = roster.fleet.setup.min_lfa_cells
        return SetupStepResult(
            "deploy_otto",
            "wait",
            f"LFA propagation at {cells}/{min_cells} cells; re-run once ready (or pass --wait-for-lfa).",
            commands=commands,
        )
    if dep is not None:
        forget_setup_operation(state_path, agent.id)
        return deployment_transition_wait(dep, agent.ldap, commands)
    op_done, op_msg, op_err = check_marina_operation(
        runner,
        tools,
        state_path,
        agent.id,
        dry_run=False,
        ganpati_and_lfa_ready=True,
    )
    if op_err:
        return SetupStepResult("deploy_otto", "error", op_err)
    if not op_done:
        return SetupStepResult(
            "deploy_otto",
            "wait",
            f"Marina create-identity operation still running ({op_msg}); re-run once done.",
            commands=commands,
        )
    return None


def step_deploy_otto_settings(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    caller: SetupCaller,
    gerrit_status: GerritAccountStatus,
    identity_exists: bool,
    options: SetupOptions,
    state_path: Path,
    cloud_root: Path = Path("/google/src/cloud"),
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[SetupStepResult, list[ManualAction]]:
    """Applies roster-driven Otto settings and attaches Gerrit watcher in-place."""
    if options.skip_deploy:
        return SetupStepResult("deploy_otto", "skipped", "Skipped via --skip-deploy."), []

    setup_cfg = roster.fleet.setup
    src_id = roster.fleet.source_access.access_id
    wants_gerrit = bool(
        not options.skip_gerrit_watcher
        and setup_cfg.gerrit_sidecar_path
        and src_id in agent.required_access
    )

    dep, _, load_err = load_agent_deployment(
        runner, tools, principal=agent.ldap, exclude_terminal=True
    )
    if load_err and load_err.get("status") == "fail":
        return (
            SetupStepResult(
                "deploy_otto",
                "error",
                f"Failed to inspect Marina deployment for {agent.ldap}.",
                detail=sanitize_text_snippet(str(load_err.get("detail") or "")),
            ),
            [],
        )
    existing_sidecars = _stored_sidecar_paths(dep)
    norm_gerrit_path = setup_cfg.gerrit_sidecar_path.strip().rstrip("/")
    gerrit_already_set = bool(norm_gerrit_path and norm_gerrit_path in existing_sidecars)
    attach_gerrit = wants_gerrit and gerrit_status.exists is True and not gerrit_already_set
    wants_setup_script = bool(
        not options.skip_setup_script and setup_cfg.capsule_bootstrap_script
    )
    attach_setup_script = bool(wants_setup_script and setup_cfg.blueprint_patch_target)

    gerrit_note = ""
    if wants_gerrit and gerrit_status.exists is not True:
        gerrit_note = (
            "Gerrit account not found yet; re-run `otto setup` once Gerrit account "
            "exists to attach the persistent Gerrit watcher sidecar in-place."
        )
    elif wants_gerrit and gerrit_already_set:
        gerrit_note = "Gerrit watcher sidecar already present in stored custom_sidecars."

    cmd, manual_actions = _build_patch_command(
        tools,
        roster,
        agent,
        dep=dep,
        attach_gerrit_sidecar=attach_gerrit,
        attach_setup_script=wants_setup_script,
        dry_run=options.dry_run,
    )
    hub_cmd = (
        build_hub_trust_command(tools.blaze, roster, agent, dry_run=options.dry_run)
        if options.update_hub
        else None
    )
    if options.update_hub and agent.reports_to and hub_cmd is None:
        manual_actions.append(
            ManualAction(
                title="Update parent hub team trust",
                summary=(
                    f"Roster has no fleet.setup.blueprint_patch_target; add "
                    f"user/{agent.ldap} to hub '{agent.reports_to}' via "
                    "otto_blueprint.deploy(..., update_mask=['team'])."
                ),
            )
        )
    commands = tuple(
        [shlex.join(cmd)] + ([shlex.join(hub_cmd)] if hub_cmd is not None else [])
    )

    if options.dry_run:
        summary = (
            f"Would apply Otto settings to {agent.ldap} (in-place, no capsule renewal)."
            + _format_deploy_attachments(
                verb="Includes",
                attach_gerrit=attach_gerrit,
                attach_setup_script=attach_setup_script,
            )
        )
        return (
            SetupStepResult(
                "deploy_otto",
                "would_run",
                summary,
                commands=commands,
                detail=gerrit_note or None,
                data={
                    "attach_gerrit_sidecar": attach_gerrit,
                    "attach_setup_script": attach_setup_script,
                },
            ),
            manual_actions,
        )

    blocked = _verify_deploy_readiness(
        runner,
        tools,
        roster,
        agent,
        identity_exists=identity_exists,
        dep=dep,
        options=options,
        state_path=state_path,
        commands=commands,
        sleep_fn=sleep_fn,
    )
    if blocked is not None:
        return blocked, manual_actions

    g3_dir = discover_google3_dir(
        options.google3_dir, caller.principal, cloud_root=cloud_root
    )
    if g3_dir is None:
        return (
            SetupStepResult(
                "deploy_otto",
                "error",
                "No CitC google3 workspace found to run Otto blueprint patch.",
                commands=commands,
                detail="Pass --google3-dir /google/src/cloud/$USER/<ws>/google3.",
            ),
            manual_actions,
        )

    res = run_cli(runner, cmd, timeout_sec=DEPLOY_TIMEOUT_SEC, cwd=g3_dir)
    if not res.ok:
        detail = _summarize_blaze_error(res.stderr, res.stdout)
        return (
            SetupStepResult(
                "deploy_otto",
                "error",
                f"Otto blueprint patch failed for {agent.ldap} (exit {res.returncode}).",
                commands=commands,
                detail=detail,
            ),
            manual_actions,
        )

    if hub_cmd is not None:
        hub_res = run_cli(runner, hub_cmd, timeout_sec=DEPLOY_TIMEOUT_SEC, cwd=g3_dir)
        if not hub_res.ok:
            h_detail = _summarize_blaze_error(hub_res.stderr, hub_res.stdout)
            return (
                SetupStepResult(
                    "deploy_otto",
                    "error",
                    f"Updated {agent.ldap} but hub trust patch failed (exit {hub_res.returncode}).",
                    commands=commands,
                    detail=h_detail,
                ),
                manual_actions,
            )

    summary = (
        f"Applied Otto settings to {agent.ldap} in-place (no capsule renewal)."
        + _format_deploy_attachments(
            verb="Attached",
            attach_gerrit=attach_gerrit,
            attach_setup_script=attach_setup_script,
        )
    )
    return (
        SetupStepResult(
            "deploy_otto",
            "applied",
            summary,
            commands=commands,
            detail=gerrit_note or None,
            data={
                "attach_gerrit_sidecar": attach_gerrit,
                "attach_setup_script": attach_setup_script,
            },
        ),
        manual_actions,
    )
