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

"""Local operation state, LFA readiness polling, and memory cloning for `otto setup`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
import time
from typing import Any

from commands.otto.cli_tools import (
    MEDIUM_CLI_TIMEOUT_SEC,
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    run_cli,
)
from commands.otto.doctor_redaction import sanitize_text_snippet
from commands.otto.roster import AgentEntry, OttoRoster
from commands.otto.setup_models import (
    DEFAULT_SETUP_STATE_RELPATH,
    SetupOptions,
    SetupStepResult,
    strip_group_name,
)
from core.errors import UsageError
from core.process import COMMAND_NOT_FOUND_EXIT_CODE, ProcessRunner

STATE_FILE_MODE = 0o600
# Marina statuses of an in-progress transition, during which it rejects updates.
TRANSITIONING_DEPLOYMENT_STATUSES: frozenset[str] = frozenset(
    {
        "DEPLOYMENT_STATUS_PROVISIONING",
        "DEPLOYMENT_STATUS_UPDATING",
        "DEPLOYMENT_STATUS_RENEWING",
        "DEPLOYMENT_STATUS_DELETING",
    }
)
DEFAULT_LFA_POLL_INTERVAL_SEC = 60.0
DEFAULT_LFA_TIMEOUT_SEC = 32400.0

_FOUND_CELLS_RE = re.compile(r"found_cells:\s*([0-9]+)")


def resolve_state_path(
    explicit: Path | None, *, environ: Mapping[str, str] | None = None
) -> Path:
    """Resolves the local JSON path storing in-flight Marina operation IDs."""
    if explicit is not None:
        return explicit.expanduser()
    env = os.environ if environ is None else environ
    home = Path(env.get("HOME") or str(Path.home()))
    return home / DEFAULT_SETUP_STATE_RELPATH


def load_setup_state(path: Path) -> dict[str, dict[str, str]]:
    """Loads tracked Marina create-identity operations if `path` exists."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(
            f"Failed to read Otto setup state file '{path}': {exc}",
            remediation="Fix or delete the state file, or pass --state-file <path>.",
        ) from exc
    if not isinstance(payload, dict):
        raise UsageError(
            f"Otto setup state file '{path}' must contain a JSON object.",
            remediation="Delete the corrupt state file or pass --state-file <path>.",
        )
    out: dict[str, dict[str, str]] = {}
    for key, val in payload.items():
        if isinstance(key, str) and isinstance(val, Mapping):
            out[key] = {str(k): str(v) for k, v in val.items()}
    return out


def save_setup_state(path: Path, state: Mapping[str, Mapping[str, str]]) -> None:
    """Atomically writes setup state with owner-only (`0600`) permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(raw_tmp)
    try:
        if os.name != "nt":
            os.fchmod(fd, STATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = -1
            handle.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(tmp_path, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


def forget_setup_operation(path: Path, agent_id: str) -> None:
    """Drops a completed Marina operation entry from `path` if present."""
    state = load_setup_state(path)
    if state.pop(agent_id, None) is not None:
        save_setup_state(path, state)


def deployment_transition_wait(
    dep: Mapping[str, Any], agent_ldap: str, commands: tuple[str, ...]
) -> SetupStepResult | None:
    """Returns a `wait` result while Marina is still transitioning the deployment."""
    status = str(dep.get("status") or "")
    if status not in TRANSITIONING_DEPLOYMENT_STATUSES:
        return None
    return SetupStepResult(
        "deploy_otto",
        "wait",
        f"Otto deployment for {agent_ldap} is in transition ({status}); re-run once Marina finishes it.",
        commands=commands,
    )


def check_lfa_ready(
    runner: ProcessRunner, tools: OttoToolPaths, roster: OttoRoster, agent_ldap: str
) -> tuple[bool, int, str | None]:
    """Checks LFA capsule ACL cell propagation when configured in `fleet.setup`."""
    lfa_group = strip_group_name(roster.fleet.setup.lfa_acl_group)
    min_cells = roster.fleet.setup.min_lfa_cells
    if not lfa_group:
        return True, 0, None
    req = f'acl: "mdb/{lfa_group}" member: "{agent_ldap}"'
    res = run_cli(
        runner,
        [tools.stubby, "call", "blade:prodtools-acl-checker-prod", "ACLChecker.CheckACL", req],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    if not res.ok:
        detail = sanitize_text_snippet(res.stderr) or sanitize_text_snippet(res.stdout)
        return False, 0, f"ACLChecker.CheckACL failed (exit {res.returncode}: {detail})"
    match = _FOUND_CELLS_RE.search(res.stdout)
    cells = int(match.group(1)) if match else 0
    ready = "has_propagated_addition: true" in res.stdout or cells >= min_cells
    return ready, cells, None


def wait_for_lfa(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent_ldap: str,
    *,
    timeout_sec: float = DEFAULT_LFA_TIMEOUT_SEC,
    poll_interval_sec: float = DEFAULT_LFA_POLL_INTERVAL_SEC,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, int, str | None]:
    """Polls LFA cell propagation until ready or `timeout_sec` elapses."""
    deadline = time.monotonic() + timeout_sec
    while True:
        ready, cells, err = check_lfa_ready(runner, tools, roster, agent_ldap)
        if err or ready:
            return ready, cells, err
        if time.monotonic() >= deadline:
            min_cells = roster.fleet.setup.min_lfa_cells
            return (
                False,
                cells,
                f"Timed out after {int(timeout_sec)}s waiting for LFA ({cells}/{min_cells} cells).",
            )
        sleep_fn(poll_interval_sec)


def _is_expired_operation_error(stderr: str, stdout: str) -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    if "executable not found" in combined:
        return False
    return any(
        needle in combined
        for needle in ("not_found", "not found", "invalid_argument", "invalid argument")
    )


def check_marina_operation(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    state_path: Path,
    agent_id: str,
    *,
    dry_run: bool,
    ganpati_and_lfa_ready: bool = False,
) -> tuple[bool, str, str | None]:
    """Checks a tracked Marina create-identity operation in `state_path`."""
    entry = load_setup_state(state_path).get(agent_id)
    op_name = entry.get("operation") if isinstance(entry, Mapping) else None
    if not op_name:
        return True, "no tracked create-identity operation", None
    res = run_cli(
        runner,
        [tools.marina, "get-operation", op_name, "--json"],
        timeout_sec=SHORT_CLI_TIMEOUT_SEC,
    )
    remediation = (
        f"Remove stale entry for '{agent_id}' from '{state_path}' "
        "or pass --state-file if this operation expired or was replaced."
    )
    if not res.ok:
        is_expired = (
            not res.timed_out
            and res.returncode != COMMAND_NOT_FOUND_EXIT_CODE
            and _is_expired_operation_error(res.stderr, res.stdout)
        )
        if ganpati_and_lfa_ready and is_expired:
            if not dry_run:
                forget_setup_operation(state_path, agent_id)
            return True, f"tracked operation {op_name} expired; Ganpati and LFA ready", None
        detail = sanitize_text_snippet(res.stderr) or sanitize_text_snippet(res.stdout)
        return False, "", f"marina get-operation {op_name} failed ({detail}). {remediation}"
    try:
        payload = json.loads(res.stdout)
    except ValueError as exc:
        return False, "", f"invalid JSON from marina get-operation {op_name}: {exc}. {remediation}"
    if not isinstance(payload, Mapping):
        return (
            False,
            "",
            f"unexpected marina get-operation payload type: {type(payload).__name__}. {remediation}",
        )
    if payload.get("error"):
        err_text = sanitize_text_snippet(str(payload["error"]))
        return (
            False,
            "",
            f"Marina create-identity operation failed: {err_text}. {remediation}",
        )
    done = bool(payload.get("done"))
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
    msg = str(meta.get("statusMessage") or ("done" if done else "in progress"))
    if done and not dry_run:
        forget_setup_operation(state_path, agent_id)
    return done, msg, None


def _resolve_memory_source(
    agent: AgentEntry, roster: OttoRoster, explicit_source: str | None
) -> AgentEntry | None:
    if explicit_source:
        return roster.select_agents([explicit_source])[0]
    by_id = {entry.id: entry for entry in roster.agents}
    if agent.reports_to and agent.reports_to in by_id:
        return by_id[agent.reports_to]
    if agent.hub and agent.hub in by_id and by_id[agent.hub].id != agent.id:
        return by_id[agent.hub]
    return None


def step_clone_memory(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    target_gaia_id: str | None,
    lookup_gaia_id: Callable[[str], tuple[str | None, str | None]],
    options: SetupOptions,
) -> SetupStepResult:
    """Optionally clones the parent hub's `default` memory group via Stubby."""
    if not options.clone_memory and not options.clone_memory_from:
        return SetupStepResult(
            "clone_memory",
            "skipped",
            "Memory clone not requested (pass --clone-memory to clone hub memory).",
        )

    source_agent = _resolve_memory_source(agent, roster, options.clone_memory_from)
    if source_agent is None:
        return SetupStepResult(
            "clone_memory",
            "error",
            f"Cannot determine memory source for '{agent.id}'; pass --clone-memory-from <agent>.",
        )

    source_gaia, src_err = lookup_gaia_id(source_agent.ldap)
    if src_err:
        return SetupStepResult("clone_memory", "error", src_err)
    if not source_gaia:
        if not options.dry_run:
            return SetupStepResult(
                "clone_memory",
                "error",
                f"Numeric Prod Gaia ID for memory source '{source_agent.ldap}' not found in Ganpati.",
            )
        source_gaia = "<SOURCE_GAIA_ID>"

    dst_gaia = target_gaia_id or ("<TARGET_GAIA_ID>" if options.dry_run else "")
    if not dst_gaia:
        return SetupStepResult(
            "clone_memory",
            "wait",
            f"Waiting for '{agent.ldap}.prod' Prod Gaia ID before cloning memory.",
        )

    proto_req = (
        f'parent: "users/{dst_gaia}" '
        f'source: "users/{source_gaia}/groups/default" '
        'group_id: "default"'
    )
    cmd = [
        tools.stubby,
        "call",
        "blade:smith-memory-service-prod",
        "learning.gemini.memory.GroupService.CloneGroup",
        proto_req,
    ]
    cmd_str = shlex.join(cmd)
    if options.dry_run:
        return SetupStepResult(
            "clone_memory",
            "would_run",
            f"Would clone default memory from {source_agent.id} ({source_agent.ldap}) to {agent.id}.",
            commands=(cmd_str,),
        )

    res = run_cli(runner, cmd, timeout_sec=MEDIUM_CLI_TIMEOUT_SEC)
    combined = f"{res.stdout}\n{res.stderr}".strip()
    if not res.ok:
        if "ALREADY_EXISTS" in combined:
            return SetupStepResult(
                "clone_memory",
                "ok",
                f"{agent.ldap} already has a `default` memory group; skipped clone.",
            )
        return SetupStepResult(
            "clone_memory",
            "error",
            f"GroupService.CloneGroup failed for {agent.ldap} (exit {res.returncode}).",
            commands=(cmd_str,),
            detail=sanitize_text_snippet(combined),
        )
    return SetupStepResult(
        "clone_memory",
        "applied",
        f"Cloned default memory from {source_agent.id} into {agent.id} (users/{dst_gaia}/groups/default).",
        commands=(cmd_str,),
    )
