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

"""Roster schema, discovery, and agent selection for `emu-dev-cli otto`."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
from typing import Any

from commands.otto.cli_tools import is_valid_email_domain
from commands.otto.roster_models import (
    AccessCheckSpec,
    AgentEntry,
    DEFAULT_MENTION_ONLY_FORCED_ARMS,
    FleetConfig,
    GcsConfig,
    OttoRoster,
    SetupConfig,
    SourceAccessConfig,
    VALID_PROVISIONING_MODES,
)
from core.errors import UsageError

ENV_OTTO_ROSTER = "EMU_OTTO_ROSTER"
DEFAULT_ROSTER_SNAPSHOT = (
    "/google/src/files/head/depot/google3/wireless/android/devtools/"
    "emulator/agent_roster.json"
)
SUPPORTED_SCHEMA_VERSIONS: frozenset[int] = frozenset({1})

__all__ = [
    "AccessCheckSpec",
    "AgentEntry",
    "DEFAULT_MENTION_ONLY_FORCED_ARMS",
    "DEFAULT_ROSTER_SNAPSHOT",
    "ENV_OTTO_ROSTER",
    "FleetConfig",
    "GcsConfig",
    "OttoRoster",
    "SetupConfig",
    "SourceAccessConfig",
    "VALID_PROVISIONING_MODES",
    "load_roster",
    "normalize_gcs_prefix",
    "resolve_roster_path",
]


def normalize_gcs_prefix(raw: str | None) -> str | None:
    """Normalizes a relative GCS folder/prefix to have a single trailing `/`."""
    if raw is None:
        return None
    cleaned = str(raw).strip().lstrip("/")
    if not cleaned:
        return None
    return cleaned if cleaned.endswith("/") else f"{cleaned}/"


def resolve_roster_path(
    explicit_path: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    default_snapshot: str = DEFAULT_ROSTER_SNAPSHOT,
) -> Path:
    """Resolves the roster JSON path from `--roster`, env var, or head snapshot."""
    env = os.environ if environ is None else environ
    if explicit_path is not None and str(explicit_path).strip():
        candidate = Path(os.path.expanduser(str(explicit_path).strip()))
        if not candidate.is_file():
            raise UsageError(
                f"Roster file specified via --roster does not exist: {candidate}",
                remediation="Pass a readable agent_roster.json file path to --roster.",
            )
        return candidate

    env_val = str(env.get(ENV_OTTO_ROSTER, "") or "").strip()
    if env_val:
        candidate = Path(os.path.expanduser(env_val))
        if not candidate.is_file():
            raise UsageError(
                f"Roster file from {ENV_OTTO_ROSTER} does not exist: {candidate}",
                remediation=(
                    f"Set {ENV_OTTO_ROSTER} to a readable agent_roster.json path "
                    "or pass --roster <path>."
                ),
            )
        return candidate

    snapshot = Path(default_snapshot)
    if snapshot.is_file():
        return snapshot

    raise UsageError(
        f"No fleet roster found (checked --roster, {ENV_OTTO_ROSTER}, "
        f"and {default_snapshot}).",
        remediation=(
            f"Pass --roster <path> or set {ENV_OTTO_ROSTER} to your team's "
            "agent_roster.json file."
        ),
    )


def _require_str(mapping: Mapping[str, Any], key: str, context: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise UsageError(
            f"Roster {context} is missing required non-empty string field "
            f"'{key}' (got {type(value).__name__}: {value!r}).",
            remediation="Fix the agent_roster.json schema and retry.",
        )
    return value.strip()


def _parse_str_list(
    mapping: Mapping[str, Any], key: str, context: str
) -> tuple[str, ...]:
    raw = mapping.get(key)
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise UsageError(
            f"Roster {context} field '{key}' must be a list of strings "
            f"(got {type(raw).__name__}: {raw!r}).",
            remediation=f"Use a JSON array of strings for '{key}' in agent_roster.json.",
        )
    items: list[str] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, str):
            raise UsageError(
                f"Roster {context} field '{key}[{idx}]' must be a string "
                f"(got {type(entry).__name__}: {entry!r}).",
                remediation=f"Ensure every element of '{key}' is a string.",
            )
        cleaned = entry.strip()
        if cleaned:
            items.append(cleaned)
    return tuple(items)


def _parse_gcs(raw: Any) -> GcsConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise UsageError(
            "Roster 'fleet.gcs' must be a JSON object when present "
            f"(got {type(raw).__name__}: {raw!r}).",
            remediation="Provide {'bucket': '...'} under fleet.gcs.",
        )
    bucket = _require_str(raw, "bucket", "fleet.gcs")
    role = str(raw.get("folder_iam_role") or "roles/storage.objectUser").strip()
    return GcsConfig(
        bucket=bucket,
        agents_prefix=normalize_gcs_prefix(raw.get("agents_prefix")) or "agents/",
        shared_prefix=(
            normalize_gcs_prefix(raw.get("shared_prefix")) or "agents/shared/"
        ),
        doctor_prefix=(
            normalize_gcs_prefix(raw.get("doctor_prefix")) or "agents/shared/doctor/"
        ),
        folder_iam_role=role or "roles/storage.objectUser",
        folder_admins_note=str(raw.get("folder_admins_note") or "").strip(),
    )


def _parse_source_access(raw: Any) -> SourceAccessConfig:
    if raw is None:
        return SourceAccessConfig()
    if not isinstance(raw, Mapping):
        raise UsageError(
            "Roster 'fleet.source_access' must be a JSON object when present "
            f"(got {type(raw).__name__}: {raw!r}).",
            remediation="Provide a JSON object under fleet.source_access or omit it.",
        )
    raw_cid = raw.get("tracker_component_id")
    component_id: int | None = None
    if raw_cid is not None:
        if isinstance(raw_cid, bool) or not isinstance(raw_cid, int) or raw_cid <= 0:
            raise UsageError(
                "Roster 'fleet.source_access.tracker_component_id' must be a "
                f"positive integer (got {type(raw_cid).__name__}: {raw_cid!r}).",
                remediation="Use a positive integer tracker component ID or omit the field.",
            )
        component_id = int(raw_cid)
    return SourceAccessConfig(
        access_id=str(raw.get("access_id") or "source").strip(),
        legacy_group=str(raw.get("legacy_group") or "").strip(),
        gerrit_host=str(raw.get("gerrit_host") or "").strip(),
        tracker_component_id=component_id,
        troubleshoot_script=str(raw.get("troubleshoot_script") or "").strip(),
        controller_required_group=str(
            raw.get("controller_required_group") or ""
        ).strip(),
        onboard_script=str(raw.get("onboard_script") or "").strip(),
        request_form_url=str(raw.get("request_form_url") or "").strip(),
    )


def _parse_setup(raw: Any) -> SetupConfig:
    if raw is None:
        return SetupConfig()
    if not isinstance(raw, Mapping):
        raise UsageError(
            "Roster 'fleet.setup' must be a JSON object when present "
            f"(got {type(raw).__name__}: {raw!r}).",
            remediation="Provide a JSON object under fleet.setup or omit it.",
        )
    raw_cells = raw.get("min_lfa_cells", 578)
    if isinstance(raw_cells, bool) or not isinstance(raw_cells, int) or raw_cells < 0:
        raise UsageError(
            "Roster 'fleet.setup.min_lfa_cells' must be a non-negative integer "
            f"(got {type(raw_cells).__name__}: {raw_cells!r}).",
            remediation="Set min_lfa_cells to a non-negative integer such as 578.",
        )
    forced_arms = (
        _parse_str_list(raw, "mention_only_forced_arms", "fleet.setup")
        if "mention_only_forced_arms" in raw
        else DEFAULT_MENTION_ONLY_FORCED_ARMS
    )
    raw_bootstrap = raw.get("capsule_bootstrap_script")
    if raw_bootstrap is not None and not isinstance(raw_bootstrap, str):
        raise UsageError(
            "Roster 'fleet.setup.capsule_bootstrap_script' must be a string "
            f"when present (got {type(raw_bootstrap).__name__}: {raw_bootstrap!r}).",
            remediation="Set capsule_bootstrap_script to a script path string or omit it.",
        )
    return SetupConfig(
        gerrit_sidecar_path=str(raw.get("gerrit_sidecar_path") or "").strip(),
        blueprint_patch_target=str(raw.get("blueprint_patch_target") or "").strip(),
        capsule_bootstrap_script=str(raw_bootstrap or "").strip(),
        skills=_parse_str_list(raw, "skills", "fleet.setup"),
        mention_only_forced_arms=forced_arms,
        marina_allowlist_group=str(raw.get("marina_allowlist_group") or "").strip(),
        marina_allowlist_url=str(raw.get("marina_allowlist_url") or "").strip(),
        marina_quota_group=str(raw.get("marina_quota_group") or "").strip(),
        marina_quota_url=str(raw.get("marina_quota_url") or "").strip(),
        lfa_acl_group=str(raw.get("lfa_acl_group") or "").strip(),
        min_lfa_cells=int(raw_cells),
        identities_doc_note=str(raw.get("identities_doc_note") or "").strip(),
    )


def _parse_access_spec(item: Any, idx: int) -> AccessCheckSpec:
    if not isinstance(item, Mapping):
        raise UsageError(
            f"Roster 'fleet.access[{idx}]' must be an object "
            f"(got {type(item).__name__}: {item!r}).",
            remediation="Each fleet.access item must specify id, label, and group.",
        )
    ctx = f"fleet.access[{idx}]"
    provisioning = str(item.get("provisioning") or "ganpati").strip().lower()
    if provisioning not in VALID_PROVISIONING_MODES:
        valid = ", ".join(sorted(VALID_PROVISIONING_MODES))
        raise UsageError(
            f"Roster '{ctx}.provisioning' has unsupported value {provisioning!r}.",
            remediation=f"Use one of: {valid}.",
        )
    return AccessCheckSpec(
        id=_require_str(item, "id", ctx),
        label=_require_str(item, "label", ctx),
        group=_require_str(item, "group", ctx),
        provisioning=provisioning,
        request_url=str(item.get("request_url") or "").strip(),
        approval_note=str(item.get("approval_note") or "").strip(),
    )


def _parse_fleet(raw: Any) -> FleetConfig:
    if not isinstance(raw, Mapping):
        raise UsageError(
            "Roster is missing required 'fleet' object "
            f"(got {type(raw).__name__}).",
            remediation="Add a 'fleet' section with 'access' entries to agent_roster.json.",
        )
    raw_access = raw.get("access")
    if not isinstance(raw_access, list) or not raw_access:
        raise UsageError(
            "Roster 'fleet.access' must be a non-empty list of access specs "
            f"(got {type(raw_access).__name__}).",
            remediation="Define at least one {id, label, group} item under fleet.access.",
        )
    specs: list[AccessCheckSpec] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_access):
        spec = _parse_access_spec(item, idx)
        if spec.id in seen_ids:
            raise UsageError(
                f"Duplicate access id '{spec.id}' in roster 'fleet.access'.",
                remediation="Ensure every fleet.access entry has a unique id.",
            )
        seen_ids.add(spec.id)
        specs.append(spec)
    raw_cap = raw.get("max_source_workers_per_hub", 5)
    if isinstance(raw_cap, bool) or not isinstance(raw_cap, int) or raw_cap < 0:
        raise UsageError(
            "Roster 'fleet.max_source_workers_per_hub' must be a non-negative "
            f"integer (got {type(raw_cap).__name__}: {raw_cap!r}).",
            remediation="Set max_source_workers_per_hub to an integer such as 5.",
        )
    raw_domain = raw.get("email_domain")
    email_domain = str(raw_domain or "").strip()
    if email_domain and not is_valid_email_domain(email_domain):
        raise UsageError(
            f"Roster 'fleet.email_domain' is invalid ({email_domain!r}); "
            "expected hostname characters matching ^[A-Za-z0-9.-]+$.",
            remediation="Set fleet.email_domain to a valid domain such as 'example.test'.",
        )
    return FleetConfig(
        name=str(raw.get("name") or "Otto fleet").strip(),
        email_domain=email_domain,
        team_agents_group=str(raw.get("team_agents_group") or "").strip(),
        controller_group=str(raw.get("controller_group") or "").strip(),
        extended_team_group=str(raw.get("extended_team_group") or "").strip(),
        max_source_workers_per_hub=int(raw_cap),
        gcs=_parse_gcs(raw.get("gcs")),
        source_access=_parse_source_access(raw.get("source_access")),
        access=tuple(specs),
        setup=_parse_setup(raw.get("setup")),
    )


def _parse_single_agent(
    item: Any, idx: int, valid_access_ids: frozenset[str]
) -> AgentEntry:
    if not isinstance(item, Mapping):
        raise UsageError(
            f"Roster 'agents[{idx}]' must be a JSON object "
            f"(got {type(item).__name__}: {item!r}).",
            remediation="Fix malformed agent entry in agent_roster.json.",
        )
    agent_id = _require_str(item, "id", f"agents[{idx}]")
    ldap = _require_str(item, "ldap", f"agents[{idx}]")
    context = f"agent '{agent_id}'"
    req_set = frozenset(_parse_str_list(item, "required_access", context))
    unknown_req = sorted(req_set - valid_access_ids)
    if unknown_req:
        raise UsageError(
            f"Agent '{agent_id}' references unknown access id(s): "
            f"{', '.join(unknown_req)}.",
            remediation="Add missing access ids to fleet.access or fix required_access.",
        )
    raw_mo = item.get("mention_only")
    if raw_mo is not None and not isinstance(raw_mo, bool):
        raise UsageError(
            f"Agent '{agent_id}' field 'mention_only' must be true, false, or "
            f"null (got {type(raw_mo).__name__}: {raw_mo!r}).",
            remediation="Set mention_only to a boolean or null.",
        )
    stewards = _parse_str_list(item, "stewards", context)
    aliases = _parse_str_list(item, "aliases", context)
    reports_to = item.get("reports_to")
    return AgentEntry(
        id=agent_id,
        name=str(item.get("name") or agent_id).strip(),
        ldap=ldap,
        role=str(item.get("role") or "worker").strip().lower(),
        hub=str(item.get("hub") or "").strip(),
        reports_to=(
            str(reports_to).strip()
            if isinstance(reports_to, str) and reports_to.strip()
            else None
        ),
        pod=str(item.get("pod") or "").strip(),
        lane=str(item.get("lane") or "").strip(),
        stewards=stewards,
        mention_only=raw_mo,
        required_access=req_set,
        gcs_folder=normalize_gcs_prefix(item.get("gcs_folder")),
        aliases=aliases,
        skills=_parse_str_list(item, "skills", context),
    )


def _parse_agents(
    raw: Any, valid_access_ids: frozenset[str]
) -> tuple[AgentEntry, ...]:
    if not isinstance(raw, list) or not raw:
        raise UsageError(
            f"Roster 'agents' must be a non-empty list (got {type(raw).__name__}).",
            remediation="Populate 'agents' in agent_roster.json.",
        )
    entries: list[AgentEntry] = []
    seen_ids: set[str] = set()
    seen_ldaps: set[str] = set()
    for idx, item in enumerate(raw):
        entry = _parse_single_agent(item, idx, valid_access_ids)
        if entry.id.lower() in seen_ids:
            raise UsageError(
                f"Duplicate agent id '{entry.id}' in roster.",
                remediation="Ensure every agent entry has a unique id.",
            )
        if entry.ldap.lower() in seen_ldaps:
            raise UsageError(
                f"Duplicate agent ldap '{entry.ldap}' in roster.",
                remediation="Ensure every agent entry has a unique ldap.",
            )
        seen_ids.add(entry.id.lower())
        seen_ldaps.add(entry.ldap.lower())
        entries.append(entry)

    all_agent_ids = {entry.id for entry in entries}
    for entry in entries:
        if entry.reports_to is not None and entry.reports_to not in all_agent_ids:
            raise UsageError(
                f"Agent '{entry.id}' has unknown reports_to '{entry.reports_to}'.",
                remediation="Set reports_to to null or another agent id in the roster.",
            )
    return tuple(entries)


def load_roster(path: Path) -> OttoRoster:
    """Loads and validates an `OttoRoster` from `path`."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(
            f"Unable to read roster file '{path}': {exc}",
            remediation="Verify file permissions and path for agent_roster.json.",
        ) from exc
    try:
        payload = json.loads(raw_text)
    except ValueError as exc:
        raise UsageError(
            f"Roster file '{path}' is not valid JSON: {exc}",
            remediation="Fix JSON syntax errors in agent_roster.json.",
        ) from exc
    if not isinstance(payload, Mapping):
        raise UsageError(
            f"Roster file '{path}' must contain a top-level JSON object.",
            remediation="Use schema_version 1 object layout for agent_roster.json.",
        )
    raw_version = payload.get("schema_version")
    if (
        isinstance(raw_version, bool)
        or not isinstance(raw_version, int)
        or raw_version not in SUPPORTED_SCHEMA_VERSIONS
    ):
        raise UsageError(
            f"Unsupported roster schema_version '{raw_version}' in '{path}'.",
            remediation=(
                f"Expected schema_version in {sorted(SUPPORTED_SCHEMA_VERSIONS)}."
            ),
        )
    fleet = _parse_fleet(payload.get("fleet"))
    valid_ids = frozenset(spec.id for spec in fleet.access)
    agents = _parse_agents(payload.get("agents"), valid_ids)
    return OttoRoster(
        schema_version=int(raw_version),
        updated=str(payload.get("updated") or "").strip(),
        fleet=fleet,
        agents=agents,
        source_path=path,
    )
