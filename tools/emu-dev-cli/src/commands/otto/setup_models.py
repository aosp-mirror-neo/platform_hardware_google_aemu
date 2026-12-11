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

"""Data models and pure URL/config builders for `emu-dev-cli otto setup`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from commands.otto.fleet_probes import ControllerComplianceStatus
from commands.otto.roster import AccessCheckSpec, AgentEntry, OttoRoster
from core.errors import CommandValidationError

DEFAULT_SETUP_STATE_RELPATH = Path(".cache") / "emu-dev-cli" / "otto_setup_state.json"


@dataclass(frozen=True)
class SetupOptions:
    """Parsed CLI options for a single `emu-dev-cli otto setup` run."""

    agent_selector: str
    dry_run: bool = False
    json_output: bool = False
    source_bug: str | None = None
    crash_bug: str | None = None
    skip_pdeio: bool = False
    skip_gcs: bool = False
    skip_deploy: bool = False
    skip_gerrit_watcher: bool = False
    skip_setup_script: bool = False
    update_hub: bool = False
    clone_memory: bool = False
    clone_memory_from: str | None = None
    google3_dir: str | None = None
    state_file: Path | None = None
    wait_for_ganpati: bool = False
    wait_for_lfa: bool = False


@dataclass(frozen=True)
class SetupCaller:
    """Resolved identity and controller posture of the invoking user."""

    principal: str
    is_agent: bool
    is_controller: bool | None = None


@dataclass(frozen=True)
class SetupStepResult:
    """Outcome of one idempotent provisioning stage."""

    step: str
    status: str  # "ok" | "applied" | "would_run" | "wait" | "manual" | "skipped" | "error"
    summary: str
    commands: tuple[str, ...] = ()
    urls: tuple[str, ...] = ()
    detail: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serializes this step outcome for JSON output."""
        out: dict[str, Any] = {
            "step": self.step,
            "status": self.status,
            "summary": self.summary,
        }
        if self.commands:
            out["commands"] = list(self.commands)
        if self.urls:
            out["urls"] = list(self.urls)
        if self.detail:
            out["detail"] = self.detail
        if self.data:
            out["data"] = self.data
        return out


@dataclass(frozen=True)
class ManualAction:
    """Human-only action or prefilled text printed by `otto setup`."""

    title: str
    summary: str
    urls: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    paste_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serializes this manual action for JSON output."""
        out: dict[str, Any] = {
            "title": self.title,
            "summary": self.summary,
        }
        if self.urls:
            out["urls"] = list(self.urls)
        if self.commands:
            out["commands"] = list(self.commands)
        if self.paste_text:
            out["paste_text"] = self.paste_text
        return out


def strip_group_name(raw: str) -> str:
    """Normalizes a Ganpati/MDB group name to bare `<group>` form."""
    cleaned = str(raw or "").strip()
    cleaned = cleaned.removeprefix("mdb/").removeprefix("mdb:").removeprefix("%")
    return cleaned.removesuffix(".prod")


def is_pdeio_access_spec(spec: AccessCheckSpec, roster: OttoRoster) -> bool:
    """Returns True when `spec` belongs to the PDEIO source/build onboarding stage."""
    return spec.provisioning == "pdeio" or spec.id == roster.fleet.source_access.access_id


def normalize_bug_id(raw: str | None, *, flag_name: str) -> str | None:
    """Validates and normalizes a numeric or `b/<id>` Buganizer ID."""
    if raw is None or not str(raw).strip():
        return None
    cleaned = str(raw).strip().removeprefix("b/").removeprefix("B/")
    if not cleaned.isdigit():
        raise CommandValidationError(
            f"Invalid {flag_name} value {raw!r}: expected numeric bug ID.",
            remediation=f"Pass a numeric Buganizer ID such as {flag_name}=123456.",
        )
    return cleaned


def build_accessnow_url(agent_ldap: str, groups: Sequence[str]) -> str:
    """Builds a prefilled AccessNow `npuser` URL with `type=include` and no expiration.

    AccessNow defaults `child_type=npuser` requests to `CANDIDATE` unless
    `&type=include` is passed without an `expiration` parameter, which fails
    Ganpati validation for shared agent accounts.
    """
    parents: list[str] = []
    for raw in groups:
        bare = strip_group_name(raw)
        if bare:
            prod = f"{bare}.prod"
            if prod not in parents:
                parents.append(prod)
    if not parents or not agent_ldap.strip():
        return ""
    bare_child = agent_ldap.strip().split("@", 1)[0].removesuffix(".prod")
    child_prod = f"{bare_child}.prod"
    encoded_parents = ",".join(quote(p, safe="") for p in parents)
    encoded_child = quote(child_prod, safe="")
    return (
        "https://accessnow2.corp.google.com/request/groups"
        f"?parents={encoded_parents}&children={encoded_child}"
        "&child_type=npuser&type=include"
    )


def build_team_principals(
    agent: AgentEntry, roster: OttoRoster
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Computes roster-driven `(mdb_groups, mdb_users)` for Otto `team` trust.

    Intentionally excludes `fleet.extended_team_group`: Otto `team` ("Managers")
    grants trusted-sender authority, delegated UI/live-session access, and
    read-only memory/task visibility, and extended org groups may include
    members who lack source-read ACLs required for source-enabled agents.
    """
    fleet = roster.fleet
    groups: list[str] = []
    for raw in (
        fleet.controller_group,
        fleet.team_agents_group,
    ):
        bare = strip_group_name(raw)
        if bare and bare not in groups:
            groups.append(bare)

    by_id = {entry.id: entry for entry in roster.agents}
    users: list[str] = []

    def _add_user(ldap: str) -> None:
        cleaned = ldap.strip()
        if cleaned and cleaned not in users:
            users.append(cleaned)

    # Walk reporting chain up so sub-hubs and workers trust parent hubs on Day 0.
    cursor = agent.reports_to
    seen_ids: set[str] = set()
    while cursor and cursor not in seen_ids and cursor in by_id:
        seen_ids.add(cursor)
        parent = by_id[cursor]
        _add_user(parent.ldap)
        cursor = parent.reports_to

    if agent.hub and agent.hub in by_id:
        _add_user(by_id[agent.hub].ldap)

    for entry in roster.agents:
        if agent.hub and entry.hub == agent.hub:
            _add_user(entry.ldap)

    _add_user(agent.ldap)
    return tuple(groups), tuple(users)


def build_legacy_authorized_group_csv(
    mdb_groups: Sequence[str], mdb_users: Sequence[str]
) -> str:
    """Formats `team` principals for stock `deploy_otto_blueprint --authorized_group`."""
    entries: list[str] = []
    for idx, grp in enumerate(mdb_groups):
        token = grp if idx == 0 else f"mdb/{grp}"
        if token not in entries:
            entries.append(token)
    for user in mdb_users:
        token = f"user/{user}"
        if token not in entries:
            entries.append(token)
    return ",".join(entries)


def build_otto_patch_command(
    blaze_cmd: str,
    roster: OttoRoster,
    agent: AgentEntry,
    *,
    has_stored_audience: bool,
    attach_gerrit_sidecar: bool,
    attach_setup_script: bool,
    dry_run: bool,
    stock_target: str,
) -> tuple[list[str], list[ManualAction]]:
    """Builds the narrow-mask Otto blueprint patch command (never force-renews)."""
    setup_cfg = roster.fleet.setup
    mdb_groups, mdb_users = build_team_principals(agent, roster)
    manual_actions: list[ManualAction] = []

    if setup_cfg.blueprint_patch_target:
        cmd = [
            blaze_cmd,
            "run",
            setup_cfg.blueprint_patch_target,
            "--",
            f"--identity={agent.ldap}",
            f"--display_name={agent.name}",
        ]
        for grp in mdb_groups:
            cmd.append(f"--add_team_group={grp}")
        for user in mdb_users:
            cmd.append(f"--add_team_user={user}")
        if not has_stored_audience:
            cmd.append("--default_audience=CONTACTS_ONLY")
        if agent.mention_only is True:
            cmd.append("--only_reply_when_mentioned=true")
            cmd.append("--filter_by_gchat_notification_settings=true")
            for arm in setup_cfg.mention_only_forced_arms:
                cmd.append(f"--add_forced_arm={arm}")
        elif agent.mention_only is False:
            cmd.append("--only_reply_when_mentioned=false")
        if attach_gerrit_sidecar and setup_cfg.gerrit_sidecar_path:
            cmd.append(f"--add_custom_sidecar={setup_cfg.gerrit_sidecar_path}")
        if attach_setup_script and setup_cfg.capsule_bootstrap_script:
            cmd.append(
                f"--capsule_bootstrap_script={setup_cfg.capsule_bootstrap_script}"
            )
        if dry_run:
            cmd.append("--dry_run")
        return cmd, manual_actions

    auth_csv = build_legacy_authorized_group_csv(mdb_groups, mdb_users)
    cmd = [
        blaze_cmd,
        "run",
        stock_target,
        "--",
        f"--identity={agent.ldap}",
        f"--display_name={agent.name}",
        f"--authorized_group={auth_csv}",
    ]
    if agent.mention_only is True:
        cmd.append("--only_reply_when_mentioned=true")
        if setup_cfg.mention_only_forced_arms:
            cmd.append(f"--forced_arms={','.join(setup_cfg.mention_only_forced_arms)}")
        manual_actions.append(
            ManualAction(
                title="Set gchat_config.filter_by_gchat_notification_settings",
                summary=(
                    "Roster has no fleet.setup.blueprint_patch_target; set "
                    "gchat_config.filter_by_gchat_notification_settings=true via "
                    "otto_blueprint.deploy(..., update_mask=['gchat_config'])."
                ),
            )
        )
    elif agent.mention_only is False:
        cmd.append("--only_reply_when_mentioned=false")
    if attach_gerrit_sidecar and setup_cfg.gerrit_sidecar_path:
        manual_actions.append(
            ManualAction(
                title="Attach Gerrit watcher sidecar",
                summary=(
                    "Roster has no fleet.setup.blueprint_patch_target; merge "
                    f"Sidecar(path={setup_cfg.gerrit_sidecar_path!r}) into stored "
                    "custom_sidecars via otto_blueprint.deploy(..., update_mask=['custom_sidecars'])."
                ),
            )
        )
    if attach_setup_script and setup_cfg.capsule_bootstrap_script:
        manual_actions.append(
            ManualAction(
                title="Attach capsule bootstrap setup_script",
                summary=(
                    "Roster has no fleet.setup.blueprint_patch_target; merge "
                    f"capsule bootstrap script {setup_cfg.capsule_bootstrap_script!r} "
                    "into stored setup_script via otto_blueprint.deploy(..., update_mask=['setup_script'])."
                ),
            )
        )
    if dry_run:
        cmd.append("--dry_run")
    return cmd, manual_actions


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


def build_source_precheck_comment(
    agent: AgentEntry,
    roster: OttoRoster,
    *,
    controllers: ControllerComplianceStatus | None,
    hub_source_workers: Sequence[str],
) -> str:
    """Builds a ready-to-paste source-access ticket pre-check comment."""
    fleet = roster.fleet
    email = agent.email(fleet.email_domain)
    stewards = ", ".join(agent.stewards) if agent.stewards else "(unset)"
    cap = fleet.max_source_workers_per_hub
    worker_count = len(hub_source_workers)
    cap_line = (
        f"{worker_count}/{cap} source-requiring workers under hub '{agent.hub}'"
        if agent.hub
        else "hub unset"
    )
    if controllers is None or controllers.status == "skipped":
        ctrl_line = "not checked"
    elif controllers.status == "ok":
        ctrl_line = (
            f"{controllers.compliant}/{controllers.count} human controllers pass "
            f"mdb/{controllers.required_group}"
        )
    else:
        missing = ", ".join(controllers.missing_controllers) or (
            controllers.error or "unknown"
        )
        ctrl_line = (
            f"{controllers.status} ({controllers.compliant}/{controllers.count} "
            f"compliant; missing/detail: {missing})"
        )

    if agent.mention_only is True:
        trigger_line = "mention-only in shared spaces (`only_reply_when_mentioned=true`, `filter_by_gchat_notification_settings=true`), explicit 1:1 DMs / assignments"
    elif agent.mention_only is False:
        trigger_line = "hub front-door router (explicit team spaces/threads, DMs, and assignments)"
    else:
        trigger_line = "sub-hub (steward-configured mention/notification settings)"

    req_list = ", ".join(sorted(agent.required_access)) or "(none)"
    return (
        f"Pre-check for `{agent.ldap}` ({email}):\n"
        f"- Roster entry: id=`{agent.id}`, role=`{agent.role}`, hub=`{agent.hub or 'none'}`, "
        f"pod=`{agent.pod or 'unset'}`, lane=`{agent.lane or 'unset'}`\n"
        f"- Stewards: {stewards}\n"
        f"- Required access: {req_list}\n"
        f"- Hub worker cap: {cap_line}\n"
        f"- Controller compliance: {ctrl_line}\n"
        f"- Trigger posture: {trigger_line}"
    )


def render_setup_markdown(
    agent: AgentEntry,
    roster: OttoRoster,
    *,
    caller: SetupCaller,
    options: SetupOptions,
    steps: Sequence[SetupStepResult],
    manual_actions: Sequence[ManualAction],
    accessnow_url: str,
    overall: str,
) -> str:
    """Renders a concise Markdown summary, step details, and manual actions."""
    mode = "DRY-RUN" if options.dry_run else "APPLY"
    lines = [
        f"## Otto Setup ({mode}) — {agent.name} (`{agent.ldap}`)",
        "",
        f"- Roster: `{roster.source_path}` | Fleet: {roster.fleet.name}",
        f"- Role: `{agent.role}` | Hub: `{agent.hub or 'none'}` | Pod: `{agent.pod or 'unset'}` | Lane: `{agent.lane or 'unset'}`",
        f"- Caller: `{caller.principal}` | Overall: **{overall.upper()}**",
        "",
        "| Step | Status | Summary |",
        "| :--- | :--- | :--- |",
    ]
    for step in steps:
        lines.append(f"| `{step.step}` | **{step.status.upper()}** | {step.summary} |")

    detail_steps = [s for s in steps if s.commands or s.urls or s.detail]
    if detail_steps:
        lines.extend(["", "### Step Details & Commands"])
        for step in detail_steps:
            lines.append(f"- **{step.step}** (`{step.status}`): {step.summary}")
            if step.detail:
                lines.append(f"  - Note: {step.detail}")
            lines.extend(f"  - URL: {url}" for url in step.urls)
            lines.extend(f"  - Cmd: `{cmd}`" for cmd in step.commands)

    if accessnow_url:
        lines.extend([
            "",
            "### Prefilled AccessNow Batch Link (`npuser`, `type=include`, no expiration)",
            accessnow_url,
        ])

    if manual_actions:
        lines.extend(["", "### Manual Actions Remaining"])
        for idx, action in enumerate(manual_actions, start=1):
            lines.append(f"{idx}. **{action.title}**: {action.summary}")
            lines.extend(f"   - URL: {url}" for url in action.urls)
            lines.extend(f"   - Cmd: `{cmd}`" for cmd in action.commands)
            if action.paste_text:
                lines.append("   ```text")
                lines.extend(f"   {ln}" for ln in action.paste_text.splitlines())
                lines.append("   ```")

    return "\n".join(lines)
