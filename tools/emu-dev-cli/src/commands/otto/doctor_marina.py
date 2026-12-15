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

"""Marina Otto deployment config and sidecar inspection for `otto doctor`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
import socket
from typing import Any

from commands.otto.cli_tools import (
    OttoToolPaths,
    SHORT_CLI_TIMEOUT_SEC,
    run_cli,
)
from commands.otto.doctor_redaction import (
    redact_marina_payload,
    sanitize_text_snippet,
)
from commands.otto.roster import AgentEntry, FleetConfig
from core.actor_principal import normalize_principal_name
from core.process import ProcessRunner


def _strip_mdb_prefix(group_name: str) -> str:
    cleaned = group_name.strip().lower()
    if cleaned.startswith(("mdb/", "mdb:")):
        return cleaned[4:]
    return cleaned


_TERMINAL_DEPLOYMENT_STATUSES: frozenset[str] = frozenset({
    "DEPLOYMENT_STATUS_DELETED", "DEPLOYMENT_STATUS_STOPPED",
    "DEPLOYMENT_STATUS_FAILED", "DELETED", "STOPPED", "FAILED",
})


def is_terminal_deployment(dep: Mapping[str, Any]) -> bool:
    """Returns True when a Marina deployment JSON object has a terminal status."""
    raw = str(dep.get("status") or dep.get("state") or "").strip().upper()
    return raw in _TERMINAL_DEPLOYMENT_STATUSES


def _is_otto_deployment(dep: Mapping[str, Any]) -> bool:
    prov = dep.get("provisioningConfig")
    if isinstance(prov, Mapping) and str(prov.get("product") or "") == "PRODUCT_OTTO":
        return True
    return str(dep.get("alias") or "").lower() == "otto"


def _find_by_field(
    items: Sequence[Mapping[str, Any]], field_names: Sequence[str], target: str
) -> Mapping[str, Any] | None:
    if not target:
        return None
    for item in items:
        if any(str(item.get(name) or "").strip() == target for name in field_names):
            return item
    return None


def _select_otto_deployment(
    deployments: Sequence[Mapping[str, Any]],
    *,
    principal: str | None,
    deployment_id_hint: str | None,
    exclude_terminal: bool = False,
) -> Mapping[str, Any] | None:
    candidates = (
        [dep for dep in deployments if not is_terminal_deployment(dep)]
        if exclude_terminal
        else list(deployments)
    )
    by_hint = _find_by_field(
        candidates, ("deploymentId", "id"), deployment_id_hint or ""
    )
    if by_hint is not None:
        return by_hint
    norm_principal = normalize_principal_name(principal)
    otto_deps = [dep for dep in candidates if _is_otto_deployment(dep)]
    if norm_principal:
        return next(
            (
                dep
                for dep in otto_deps
                if normalize_principal_name(str(dep.get("identity") or ""))
                == norm_principal
            ),
            None,
        )
    if otto_deps:
        return otto_deps[0]
    return candidates[0] if len(candidates) == 1 else None


def _select_active_instance(
    deployment: Mapping[str, Any],
    *,
    local_hostname: str,
) -> Mapping[str, Any] | None:
    raw_instances = deployment.get("instances")
    if not isinstance(raw_instances, list) or not raw_instances:
        return None
    instances = [inst for inst in raw_instances if isinstance(inst, Mapping)]
    top_instance_id = str(deployment.get("instanceId") or "").strip()
    top_instance_fqdn = str(deployment.get("instanceFqdn") or "").strip()
    for target in (top_instance_id, top_instance_fqdn, local_hostname):
        matched = _find_by_field(instances, ("instanceId", "instanceFqdn"), target)
        if matched is not None:
            return matched
    return instances[0] if len(instances) == 1 else None


def _parse_experiment_arms(raw_arms: str) -> list[str]:
    return [part.strip() for part in raw_arms.split(",") if part.strip()]


def _extract_sidecars(instance: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(instance, Mapping):
        return []
    raw_sidecars = instance.get("sidecars")
    if not isinstance(raw_sidecars, list):
        return []
    result: list[dict[str, Any]] = []
    for item in raw_sidecars:
        if not isinstance(item, Mapping):
            continue
        sidecar_id = str(item.get("sidecarId") or "").strip()
        if not sidecar_id:
            continue
        status = str(item.get("status") or "UNKNOWN").strip()
        entry: dict[str, Any] = {
            "sidecar_id": sidecar_id,
            "status": status,
            "running": status == "SIDECAR_STATUS_RUNNING",
            "is_bundled": bool(item.get("isBundled", False)),
        }
        last_err = sanitize_text_snippet(str(item.get("lastError") or ""))
        if last_err:
            entry["last_error"] = last_err
        result.append(entry)
    return result


def _evaluate_mention_policy(
    *,
    expected_mention_only: bool | None,
    only_mentioned_val: bool | None,
    filter_notif_val: bool | None,
    experiment_arms: Sequence[str],
) -> tuple[str, str]:
    issues: list[str] = []
    disable_mention_arm = any(
        arm.startswith("disable_only_reply_when_mentioned:enabled")
        for arm in experiment_arms
    )
    if expected_mention_only is True:
        if only_mentioned_val is not True:
            issues.append("onlyReplyWhenMentioned is not true")
        if filter_notif_val is not True:
            issues.append("filterByGchatNotificationSettings is not true")
        if disable_mention_arm:
            issues.append(
                "OTTO_EXPERIMENT_ARMS enables disable_only_reply_when_mentioned"
            )
    elif expected_mention_only is False and only_mentioned_val is True:
        issues.append("onlyReplyWhenMentioned is true (roster expects false)")

    if expected_mention_only is None:
        return "info", "Roster mention_only policy is unset (TBD)."
    if not issues:
        return "ok", f"Matches roster mention_only={expected_mention_only}."
    if expected_mention_only is True and (
        only_mentioned_val is not True or disable_mention_arm
    ):
        return "fail", "; ".join(issues)
    return "warn", "; ".join(issues)


def _marina_error(
    detail: str, *, status: str = "fail", deployment_id: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {"status": status, "probe_ok": False, "detail": detail}
    if deployment_id:
        out["deployment_id"] = deployment_id
    return out


def _extract_deployment_list(raw_list: Any) -> tuple[list[Mapping[str, Any]] | None, str]:
    if raw_list is None:
        return [], ""
    if isinstance(raw_list, list):
        return [d for d in raw_list if isinstance(d, Mapping)], ""
    if isinstance(raw_list, Mapping):
        raw_deps = raw_list.get("deployments")
        if raw_deps is None:
            return [], ""
        if not isinstance(raw_deps, list):
            return None, (
                "Unexpected deployments field type from marina list: "
                f"expected list, got {type(raw_deps).__name__}."
            )
        return [d for d in raw_deps if isinstance(d, Mapping)], ""
    return None, (
        "Unexpected JSON type from marina list: "
        f"expected list or object, got {type(raw_list).__name__}."
    )


def _load_own_deployment(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    principal: str | None,
    deployment_id_hint: str | None,
    exclude_terminal: bool = False,
) -> tuple[Mapping[str, Any] | None, str, dict[str, Any] | None]:
    """Lists and fetches the caller's own redacted Marina Otto deployment."""
    list_res = run_cli(
        runner, [tools.marina, "list", "--json"], timeout_sec=SHORT_CLI_TIMEOUT_SEC
    )
    if not list_res.ok:
        detail = sanitize_text_snippet(list_res.stderr) or (
            "timed out" if list_res.timed_out else f"exit {list_res.returncode}"
        )
        return None, "", _marina_error(f"marina list failed ({detail})")
    try:
        raw_list = redact_marina_payload(json.loads(list_res.stdout))
    except ValueError as exc:
        return None, "", _marina_error(f"Invalid JSON from marina list: {exc}")

    deployments, list_err = _extract_deployment_list(raw_list)
    if deployments is None:
        return None, "", _marina_error(list_err)

    selected = _select_otto_deployment(
        deployments,
        principal=principal,
        deployment_id_hint=deployment_id_hint,
        exclude_terminal=exclude_terminal,
    )
    if selected is None:
        return None, "", _marina_error(
            "No Otto Marina deployment matched this identity.", status="warn"
        )
    dep_id = str(selected.get("deploymentId") or selected.get("id") or "").strip()
    if not dep_id:
        return None, "", _marina_error("Matched Marina deployment had no deploymentId.")

    get_res = run_cli(
        runner, [tools.marina, "get", dep_id, "--json"], timeout_sec=SHORT_CLI_TIMEOUT_SEC
    )
    if not get_res.ok:
        detail = sanitize_text_snippet(get_res.stderr) or (
            "timed out" if get_res.timed_out else f"exit {get_res.returncode}"
        )
        return None, "", _marina_error(
            f"marina get {dep_id} failed ({detail})", deployment_id=dep_id
        )
    try:
        dep = redact_marina_payload(json.loads(get_res.stdout))
    except ValueError as exc:
        return None, "", _marina_error(
            f"Invalid JSON from marina get: {exc}", deployment_id=dep_id
        )
    if not isinstance(dep, Mapping):
        return None, "", _marina_error(
            "Unexpected non-object payload from marina get.", deployment_id=dep_id
        )
    if exclude_terminal and is_terminal_deployment(dep):
        return None, "", _marina_error(
            "No active Otto Marina deployment matched this identity.", status="warn"
        )
    return dep, dep_id, None


def load_agent_deployment(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    principal: str | None,
    deployment_id_hint: str | None = None,
    exclude_terminal: bool = True,
) -> tuple[Mapping[str, Any] | None, str, dict[str, Any] | None]:
    """Lists and fetches an active redacted Marina Otto deployment matching `principal`."""
    return _load_own_deployment(
        runner, tools, principal=principal,
        deployment_id_hint=deployment_id_hint, exclude_terminal=exclude_terminal,
    )


def _evaluate_user_config(
    dep: Mapping[str, Any],
    *,
    roster_agent: AgentEntry | None,
    fleet: FleetConfig,
) -> tuple[dict[str, Any], list[str], str, list[str]]:
    """Inspects `blueprintBinding.userConfig` and `OTTO_EXPERIMENT_ARMS`."""
    binding = (
        dep.get("blueprintBinding")
        if isinstance(dep.get("blueprintBinding"), Mapping)
        else {}
    )
    user_cfg = (
        binding.get("userConfig")
        if isinstance(binding.get("userConfig"), Mapping)
        else {}
    )
    team_list = user_cfg.get("team") if isinstance(user_cfg.get("team"), list) else []
    team_groups = sorted({
        str(entry.get("mdbGroup")).strip()
        for entry in team_list
        if isinstance(entry, Mapping) and str(entry.get("mdbGroup") or "").strip()
    })
    raw_auth_group = str(user_cfg.get("authorizedGroup") or "").strip()
    authorized_groups = [
        tok.strip() for tok in re.split(r"[\s,]+", raw_auth_group) if tok.strip()
    ]
    all_norm_groups = {_strip_mdb_prefix(g) for g in (*team_groups, *authorized_groups)}
    expected_team_group = fleet.team_agents_group
    includes_team_group = (
        _strip_mdb_prefix(expected_team_group) in all_norm_groups
        if expected_team_group
        else True
    )

    # Otto treats an unset onlyReplyWhenMentioned (explicit presence) as true.
    only_mentioned = user_cfg.get("onlyReplyWhenMentioned", True)
    only_mentioned_val = only_mentioned if isinstance(only_mentioned, bool) else None
    gchat_cfg = (
        user_cfg.get("gchatConfig")
        if isinstance(user_cfg.get("gchatConfig"), Mapping)
        else {}
    )
    filter_notif = gchat_cfg.get("filterByGchatNotificationSettings")
    filter_notif_val = filter_notif if isinstance(filter_notif, bool) else None

    cfg = dep.get("config") if isinstance(dep.get("config"), Mapping) else {}
    env_vars = cfg.get("envVars") if isinstance(cfg.get("envVars"), Mapping) else {}
    experiment_arms = _parse_experiment_arms(
        str(env_vars.get("OTTO_EXPERIMENT_ARMS") or "").strip()
    )

    expected_mention_only = (
        roster_agent.mention_only if roster_agent is not None else None
    )
    mention_status, mention_detail = _evaluate_mention_policy(
        expected_mention_only=expected_mention_only,
        only_mentioned_val=only_mentioned_val,
        filter_notif_val=filter_notif_val,
        experiment_arms=experiment_arms,
    )

    checks_status = "ok"
    issues: list[str] = []
    if expected_team_group and not includes_team_group:
        checks_status = "fail"
        issues.append(f"team/authorizedGroup missing {expected_team_group}")
    if mention_status == "fail":
        checks_status = "fail"
        issues.append(mention_detail)
    elif mention_status == "warn":
        if checks_status == "ok":
            checks_status = "warn"
        issues.append(mention_detail)

    user_config_out = {
        "team_groups": team_groups,
        "authorized_groups": authorized_groups,
        "expected_team_agents_group": expected_team_group or None,
        "includes_team_agents_group": includes_team_group,
        "only_reply_when_mentioned": only_mentioned_val,
        "filter_by_gchat_notification_settings": filter_notif_val,
        "expected_mention_only": expected_mention_only,
        "mention_policy_status": mention_status,
        "mention_policy_detail": mention_detail,
    }
    return user_config_out, experiment_arms, checks_status, issues


def _summarize_sidecars(
    dep: Mapping[str, Any], *, local_hostname: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extracts running/stopped sidecars and informational Gerrit watcher status."""
    host = local_hostname if local_hostname is not None else socket.gethostname()
    active_instance = _select_active_instance(dep, local_hostname=host)
    sidecars = _extract_sidecars(active_instance)
    running_sidecars = [s["sidecar_id"] for s in sidecars if s["running"]]
    stopped_sidecars = [s["sidecar_id"] for s in sidecars if not s["running"]]
    gerrit_sidecars = [s for s in sidecars if "gerrit" in s["sidecar_id"].lower()]
    gerrit_running = any(s["running"] for s in gerrit_sidecars)
    sidecars_out = {
        "matched_instance_id": (
            str(active_instance.get("instanceId") or "").strip()
            if isinstance(active_instance, Mapping)
            else None
        ),
        "running": running_sidecars,
        "stopped": stopped_sidecars,
        "all": sidecars,
    }
    gerrit_watcher = {
        "status": "ok" if gerrit_running else "info",
        "present": bool(gerrit_sidecars),
        "running": gerrit_running,
        "sidecars": [s["sidecar_id"] for s in gerrit_sidecars],
        "detail": (
            "Running Gerrit watcher sidecar detected."
            if gerrit_running
            else "No running Gerrit watcher sidecar (informational)."
        ),
    }
    return sidecars_out, gerrit_watcher


def probe_marina_config(
    runner: ProcessRunner,
    tools: OttoToolPaths,
    *,
    principal: str | None,
    deployment_id_hint: str | None,
    roster_agent: AgentEntry | None,
    fleet: FleetConfig,
    local_hostname: str | None = None,
) -> dict[str, Any]:
    """Inspects own Otto config via `marina list --json` -> `marina get <id> --json`."""
    dep, dep_id, load_err = _load_own_deployment(
        runner, tools, principal=principal, deployment_id_hint=deployment_id_hint
    )
    if load_err is not None or dep is None:
        return load_err or _marina_error("Unable to load Marina deployment.")

    user_config_out, experiment_arms, checks_status, issues = _evaluate_user_config(
        dep, roster_agent=roster_agent, fleet=fleet
    )
    sidecars_out, gerrit_watcher = _summarize_sidecars(
        dep, local_hostname=local_hostname
    )

    dep_status = str(dep.get("status") or "").strip()
    if dep_status and dep_status != "DEPLOYMENT_STATUS_RUNNING":
        if checks_status == "ok":
            checks_status = "warn"
        issues.append(f"deployment status is {dep_status}")

    return {
        "status": checks_status,
        "probe_ok": checks_status in ("ok", "warn"),
        "deployment_id": dep_id,
        "identity": str(dep.get("identity") or "").strip(),
        "display_name": str(dep.get("displayName") or "").strip(),
        "deployment_status": dep_status,
        "instance_id": str(dep.get("instanceId") or "").strip(),
        "instance_expiry_time": str(dep.get("instanceExpiryTime") or "").strip() or None,
        "detail": "; ".join(issues) if issues else "Marina Otto config healthy.",
        "user_config": user_config_out,
        "experiment_arms": experiment_arms,
        "sidecars": sidecars_out,
        "gerrit_watcher": gerrit_watcher,
    }
