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

"""Caller validation, Ganpati user lookup, and Marina identity creation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
from pathlib import Path
import re
import shlex
import time

from commands.otto.access_probes import run_aclcheck_batch
from commands.otto.cli_tools import (
    LONG_CLI_TIMEOUT_SEC,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    detect_loas_principal,
    run_cli,
)
from commands.otto.doctor_redaction import sanitize_text_snippet
from commands.otto.roster import AgentEntry, OttoRoster
from commands.otto.setup_models import (
    ManualAction,
    SetupCaller,
    SetupOptions,
    SetupStepResult,
    strip_group_name,
)
from commands.otto.setup_state import (
    check_marina_operation,
    load_setup_state,
    save_setup_state,
)
from core.actor_principal import (
    UidProvider,
    is_role_agent_principal,
    resolve_host_principal,
)
from core.errors import CommandValidationError
from core.process import COMMAND_NOT_FOUND_EXIT_CODE, ProcessRunner

DEFAULT_GANPATI_POLL_INTERVAL_SEC = 15.0
DEFAULT_GANPATI_TIMEOUT_SEC = 1200.0

_GAIA_ID_RE = re.compile(r"^\s*Gaia ID:\s*([0-9]+)\s*$", re.MULTILINE)


def resolve_setup_caller(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    *,
    dry_run: bool,
    environ: Mapping[str, str] | None = None,
    uid_provider: UidProvider | None = None,
) -> SetupCaller:
    """Resolves caller identity and blocks non-dry-run execution by role agents."""
    loas_principal = detect_loas_principal(runner, tools)
    host_res = resolve_host_principal(env=environ, uid_provider=uid_provider)
    caller = loas_principal or host_res.principal_name or host_res.kernel_username or ""
    is_agent = (
        is_role_agent_principal(loas_principal)
        or host_res.is_role_agent
        or is_role_agent_principal(host_res.kernel_username)
    )

    if not dry_run and is_agent:
        raise CommandValidationError(
            f"Refusing to mutate Otto setup as role agent '{caller}'. "
            "Agents cannot propose Ganpati memberships or update Marina deployments.",
            remediation=(
                "Pass --dry-run to preview the setup plan, or have a human "
                "controller run `emu-dev-cli otto setup` from a workstation."
            ),
        )
    if not dry_run and not host_res.is_verified_human:
        reason = host_res.reason or host_res.classification.value
        raise CommandValidationError(
            f"Refusing to mutate Otto setup without a verified human host principal ({reason}).",
            remediation=(
                "Run `emu-dev-cli otto setup` directly as an unprivileged human user "
                "(without sudo) or pass --dry-run to preview."
            ),
        )
    if not dry_run and not caller:
        raise CommandValidationError(
            "Could not resolve calling human principal from LOAS or host UID.",
            remediation="Run gcert on a human workstation and retry.",
        )

    is_controller: bool | None = None
    ctrl_group = strip_group_name(roster.fleet.controller_group)
    if ctrl_group and caller:
        verdicts, acl_err = run_aclcheck_batch(runner, tools, ctrl_group, [caller])
        is_controller = verdicts.get(caller) == "OK"
        if not dry_run and not is_controller:
            detail = acl_err or f"verdict={verdicts.get(caller, 'Denied')}"
            raise CommandValidationError(
                f"Caller '{caller}' is not active in controller group mdb/{ctrl_group} ({detail}).",
                remediation=(
                    f"Run `emu-dev-cli otto setup` as a member of mdb/{ctrl_group} "
                    "or pass --dry-run to preview."
                ),
            )

    return SetupCaller(
        principal=caller or "unknown",
        is_agent=is_agent,
        is_controller=is_controller,
    )


def get_ganpati_gaia_id(
    runner: ProcessRunner, tools: OttoToolPaths, agent_ldap: str
) -> tuple[str | None, str | None]:
    """Queries `ganpati2 user show --id=<ldap>.prod`; returns `(gaia_id_or_none, err)`."""
    res = run_cli(
        runner,
        [tools.ganpati2, "--deadline=30", "user", "show", f"--id={agent_ldap}.prod"],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    combined = f"{res.stdout}\n{res.stderr}".strip()
    if not res.ok:
        lowered = combined.lower()
        if (
            not res.timed_out
            and res.returncode != COMMAND_NOT_FOUND_EXIT_CODE
            and "executable not found" not in lowered
            and "not found" in lowered
        ):
            return None, None
        detail = sanitize_text_snippet(res.stderr) or sanitize_text_snippet(res.stdout)
        return None, (
            f"ganpati2 user show failed for {agent_ldap}.prod "
            f"(exit {res.returncode}: {detail or 'unknown error'})"
        )
    match = _GAIA_ID_RE.search(res.stdout)
    return (match.group(1) if match else ""), None


def wait_for_ganpati_user(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    agent_ldap: str,
    *,
    timeout_sec: float = DEFAULT_GANPATI_TIMEOUT_SEC,
    poll_interval_sec: float = DEFAULT_GANPATI_POLL_INTERVAL_SEC,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str | None, str | None]:
    """Polls Ganpati until `<agent_ldap>.prod` appears or `timeout_sec` elapses."""
    deadline = time.monotonic() + timeout_sec
    while True:
        gaia_id, err = get_ganpati_gaia_id(runner, tools, agent_ldap)
        if err or gaia_id is not None:
            return gaia_id, err
        if time.monotonic() >= deadline:
            return None, (
                f"Timed out after {int(timeout_sec)}s waiting for {agent_ldap}.prod "
                "in Ganpati; re-run `emu-dev-cli otto setup` after ~15 minutes."
            )
        sleep_fn(poll_interval_sec)


def _check_create_prerequisites(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    caller: SetupCaller,
) -> tuple[list[str], list[str]]:
    """Checks optional Marina identity-creation allowlist and quota ACLs."""
    setup_cfg = roster.fleet.setup
    missing: list[str] = []
    probe_errors: list[str] = []
    checks = (
        (setup_cfg.marina_allowlist_group, setup_cfg.marina_allowlist_url),
        (setup_cfg.marina_quota_group, setup_cfg.marina_quota_url),
    )
    for raw_group, url in checks:
        group = strip_group_name(raw_group)
        if not group or not caller.principal or caller.principal == "unknown":
            continue
        verdicts, acl_err = run_aclcheck_batch(runner, tools, group, [caller.principal])
        verdict = verdicts.get(caller.principal)
        if acl_err or verdict == "Error":
            detail = sanitize_text_snippet(acl_err or "aclcheck error")
            probe_errors.append(f"mdb/{group}: {detail}")
            continue
        if verdict != "OK":
            hint = f" (request via {url})" if url else ""
            missing.append(f"caller '{caller.principal}' missing mdb/{group}{hint}")
    return missing, probe_errors


def _parse_operation_name(stdout: str) -> tuple[str | None, str | None]:
    try:
        payload = json.loads(stdout)
    except ValueError as exc:
        return None, f"unparseable JSON from marina create-identity: {exc}"
    if not isinstance(payload, Mapping):
        return None, "unexpected non-object payload from marina create-identity"
    op = str(payload.get("name") or "").strip()
    if not op:
        return None, "marina create-identity returned empty operation name"
    return op, None


def _is_already_exists_error(stderr: str, stdout: str) -> bool:
    """Returns True when `marina create-identity` reports the identity already exists."""
    combined = f"{stderr}\n{stdout}".lower()
    if "executable not found" in combined:
        return False
    return any(
        needle in combined
        for needle in ("alreadyexists", "already_exists", "already exists")
    )


def _check_tracked_create_operation(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    agent: AgentEntry,
    *,
    state_path: Path,
) -> SetupStepResult | None:
    """Checks an existing create-identity op before invoking `marina create-identity`."""
    entry = load_setup_state(state_path).get(agent.id)
    if not isinstance(entry, Mapping):
        return None
    op_name = str(entry.get("operation") or "").strip()
    tracked_identity = str(entry.get("identity") or "").strip()
    if not op_name or (tracked_identity and tracked_identity != agent.ldap):
        return None

    op_done, op_msg, op_err = check_marina_operation(
        runner,
        tools,
        state_path,
        agent.id,
        dry_run=True,
        ganpati_and_lfa_ready=False,
    )
    if op_err:
        return SetupStepResult("identity", "error", op_err, data={"operation": op_name})
    phase = "completed" if op_done else "still in progress"
    return SetupStepResult(
        "identity",
        "wait",
        (
            f"Marina create-identity operation {op_name} {phase} ({op_msg}); "
            f"waiting for {agent.ldap}.prod to propagate in Ganpati."
        ),
        detail=(
            f"Poll `{tools.marina} get-operation {op_name} --json` or re-run "
            "with --wait-for-ganpati once Ganpati propagation completes."
        ),
        data={"operation": op_name, "operation_done": op_done},
    )


def step_create_identity(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    caller: SetupCaller,
    options: SetupOptions,
    state_path: Path,
) -> tuple[SetupStepResult, str | None, list[ManualAction]]:
    """Ensures `<agent.ldap>.prod` exists in Ganpati / Marina."""
    gaia_id, err = get_ganpati_gaia_id(runner, tools, agent.ldap)
    if err:
        return SetupStepResult("identity", "error", err), None, []
    if gaia_id is not None:
        suffix = f" (Gaia ID {gaia_id})" if gaia_id else ""
        return (
            SetupStepResult(
                "identity",
                "ok",
                f"{agent.ldap}.prod already exists in Ganpati{suffix}.",
                data={"gaia_id": gaia_id or None},
            ),
            gaia_id,
            [],
        )

    tracked = _check_tracked_create_operation(
        runner, tools, agent, state_path=state_path
    )
    if tracked is not None:
        return tracked, None, []

    if not agent.ldap.startswith("groupagent-"):
        summary = (
            f"{agent.ldap} does not start with 'groupagent-'; cannot derive "
            "`marina create-identity --username-suffix`."
        )
        return (
            SetupStepResult("identity", "manual", summary),
            None,
            [ManualAction(title="Create agent identity", summary=summary)],
        )

    ctrl_group = strip_group_name(roster.fleet.controller_group)
    if not ctrl_group:
        summary = "Roster fleet.controller_group is unset; cannot create Marina identity."
        return (
            SetupStepResult("identity", "manual", summary),
            None,
            [ManualAction(title="Configure controller_group", summary=summary)],
        )

    username_suffix = agent.ldap.removeprefix("groupagent-")
    cmd = [
        tools.marina,
        "create-identity",
        f"--username-suffix={username_suffix}",
        f"--group-name=%{ctrl_group}.prod",
        "--profile=engineering",
        "--json",
    ]
    cmd_str = shlex.join(cmd)

    missing_prereqs, prereq_errors = _check_create_prerequisites(
        runner, tools, roster, caller
    )
    if prereq_errors:
        return (
            SetupStepResult(
                "identity",
                "error",
                f"Failed to check Marina identity prerequisites: {'; '.join(prereq_errors)}",
                commands=(cmd_str,),
            ),
            None,
            [],
        )
    if options.dry_run:
        detail = "; ".join(missing_prereqs) if missing_prereqs else None
        return (
            SetupStepResult(
                "identity",
                "would_run",
                f"Would create Marina identity {agent.ldap} controlled by %{ctrl_group}.prod.",
                commands=(cmd_str,),
                detail=detail,
            ),
            None,
            [],
        )

    if missing_prereqs:
        summary = "; ".join(missing_prereqs)
        urls = tuple(
            u
            for u in (
                roster.fleet.setup.marina_allowlist_url,
                roster.fleet.setup.marina_quota_url,
            )
            if u
        )
        return (
            SetupStepResult("identity", "manual", summary, urls=urls),
            None,
            [ManualAction(title="Marina identity creation prerequisites", summary=summary, urls=urls)],
        )

    res = run_cli(runner, cmd, timeout_sec=LONG_CLI_TIMEOUT_SEC)
    if not res.ok:
        detail = sanitize_text_snippet(res.stderr) or sanitize_text_snippet(res.stdout)
        if (
            not res.timed_out
            and res.returncode != COMMAND_NOT_FOUND_EXIT_CODE
            and _is_already_exists_error(res.stderr, res.stdout)
        ):
            return (
                SetupStepResult(
                    "identity",
                    "wait",
                    (
                        f"Marina reports {agent.ldap} already exists; "
                        "waiting for Ganpati propagation."
                    ),
                    commands=(cmd_str,),
                    detail=detail,
                ),
                None,
                [],
            )
        return (
            SetupStepResult(
                "identity",
                "error",
                f"marina create-identity failed for {agent.ldap} (exit {res.returncode}).",
                commands=(cmd_str,),
                detail=detail,
            ),
            None,
            [],
        )
    op_name, parse_err = _parse_operation_name(res.stdout)
    if parse_err or not op_name:
        return (
            SetupStepResult("identity", "error", parse_err or "empty operation name"),
            None,
            [],
        )
    state = load_setup_state(state_path)
    state[agent.id] = {"identity": agent.ldap, "operation": op_name}
    save_setup_state(state_path, state)
    return (
        SetupStepResult(
            "identity",
            "applied",
            f"Started Marina identity creation for {agent.ldap} (operation {op_name}).",
            commands=(cmd_str,),
            detail=f"Wait ~15 min for Ganpati propagation; poll `{tools.marina} get-operation {op_name} --json`.",
            data={"operation": op_name},
        ),
        None,
        [],
    )
