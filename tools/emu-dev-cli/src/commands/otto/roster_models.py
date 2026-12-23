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

"""Immutable data models for the `emu-dev-cli otto` fleet roster."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from core.errors import CommandValidationError


DEFAULT_MENTION_ONLY_FORCED_ARMS: tuple[str, ...] = (
    "disable_only_reply_when_mentioned:disabled",
    "proactivity:control",
    "admin_controls:enabled",
)
VALID_PROVISIONING_MODES: frozenset[str] = frozenset(
    {"ganpati", "2pc", "pdeio", "crash_bug", "manual"}
)


@dataclass(frozen=True)
class AccessCheckSpec:
    """Declarative access group check loaded from a fleet roster."""

    id: str
    label: str
    group: str
    provisioning: str = "ganpati"
    request_url: str = ""
    approval_note: str = ""


@dataclass(frozen=True)
class GcsConfig:
    """Fleet GCS bucket and folder prefix configuration."""

    bucket: str
    agents_prefix: str = "agents/"
    shared_prefix: str = "agents/shared/"
    doctor_prefix: str = "agents/shared/doctor/"
    folder_iam_role: str = "roles/storage.objectUser"
    folder_admins_note: str = ""


@dataclass(frozen=True)
class SourceAccessConfig:
    """Source-access tracking settings loaded from a fleet roster."""

    access_id: str = "source"
    legacy_group: str = ""
    gerrit_host: str = ""
    tracker_component_id: int | None = None
    troubleshoot_script: str = ""
    controller_required_group: str = ""
    onboard_script: str = ""
    request_form_url: str = ""


@dataclass(frozen=True)
class SetupConfig:
    """Optional fleet-level settings consumed by `emu-dev-cli otto setup`."""

    gerrit_sidecar_path: str = ""
    blueprint_patch_target: str = ""
    capsule_bootstrap_script: str = ""
    skills: tuple[str, ...] = ()
    mention_only_forced_arms: tuple[str, ...] = DEFAULT_MENTION_ONLY_FORCED_ARMS
    marina_allowlist_group: str = ""
    marina_allowlist_url: str = ""
    marina_quota_group: str = ""
    marina_quota_url: str = ""
    lfa_acl_group: str = ""
    min_lfa_cells: int = 578
    identities_doc_note: str = ""


@dataclass(frozen=True)
class FleetConfig:
    """Top-level fleet settings shared across all agents in a roster."""

    name: str
    email_domain: str
    team_agents_group: str
    controller_group: str
    extended_team_group: str
    max_source_workers_per_hub: int
    gcs: GcsConfig | None
    source_access: SourceAccessConfig
    access: tuple[AccessCheckSpec, ...]
    setup: SetupConfig = SetupConfig()

    def access_by_id(self) -> dict[str, AccessCheckSpec]:
        """Returns a mapping from access check ID to its spec."""
        return {spec.id: spec for spec in self.access}


@dataclass(frozen=True)
class AgentEntry:
    """One agent identity entry in a fleet roster."""

    id: str
    name: str
    ldap: str
    role: str
    hub: str
    reports_to: str | None
    pod: str
    lane: str
    stewards: tuple[str, ...]
    mention_only: bool | None
    required_access: frozenset[str]
    gcs_folder: str | None
    aliases: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()

    def email(self, email_domain: str) -> str:
        """Returns the agent's full email address using `email_domain`."""
        if not email_domain or "@" in self.ldap:
            return self.ldap
        return f"{self.ldap}@{email_domain}"

    def match_keys(self, email_domain: str) -> frozenset[str]:
        """Returns normalized lookup keys matching this agent."""
        keys = {
            self.id.lower(),
            self.name.lower(),
            self.ldap.lower(),
            self.email(email_domain).lower(),
        }
        keys.update(alias.lower() for alias in self.aliases if alias)
        return frozenset(keys)


@dataclass(frozen=True)
class OttoRoster:
    """Validated fleet roster loaded from `agent_roster.json`."""

    schema_version: int
    updated: str
    fleet: FleetConfig
    agents: tuple[AgentEntry, ...]
    source_path: Path

    def select_agents(self, selectors: Sequence[str]) -> tuple[AgentEntry, ...]:
        """Filters agents by ID, name, LDAP, email, or alias in roster order."""
        cleaned = [str(s).strip() for s in selectors if str(s).strip()]
        if not cleaned:
            return self.agents
        domain = self.fleet.email_domain
        selected_ids: set[str] = set()
        unknown: list[str] = []
        for raw in cleaned:
            needle = raw.lower()
            matched = [
                agent for agent in self.agents if needle in agent.match_keys(domain)
            ]
            if not matched:
                unknown.append(raw)
            else:
                selected_ids.update(agent.id for agent in matched)
        if unknown:
            valid = ", ".join(agent.id for agent in self.agents)
            raise CommandValidationError(
                f"Unknown agent selector(s): {', '.join(unknown)}.",
                remediation=f"Specify one or more valid roster agents ({valid}).",
            )
        return tuple(agent for agent in self.agents if agent.id in selected_ids)

    def find_agent_by_ldap(self, ldap: str) -> AgentEntry | None:
        """Returns the roster entry whose LDAP matches `ldap`, if any."""
        needle = ldap.strip().lower()
        for agent in self.agents:
            if agent.ldap.lower() == needle:
                return agent
        return None

    def hub_required_source_workers(self) -> dict[str, tuple[str, ...]]:
        """Returns per-hub tuple of worker IDs that require source access."""
        source_id = self.fleet.source_access.access_id
        hubs: dict[str, list[str]] = {}
        for agent in self.agents:
            if agent.hub:
                hubs.setdefault(agent.hub, [])
        for agent in self.agents:
            if agent.role != "worker" or not agent.hub:
                continue
            if source_id and source_id in agent.required_access:
                hubs.setdefault(agent.hub, []).append(agent.id)
        return {hub: tuple(workers) for hub, workers in hubs.items()}

    def merged_skills(self, agent: AgentEntry) -> tuple[str, ...]:
        """Merges fleet-level and per-agent skill paths in order without duplicates."""
        merged: list[str] = []
        seen: set[str] = set()
        for raw in (*self.fleet.setup.skills, *agent.skills):
            cleaned = str(raw).strip().rstrip("/")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                merged.append(cleaned)
        return tuple(merged)
