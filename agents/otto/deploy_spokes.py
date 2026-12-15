#!/usr/bin/env python3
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

"""Provisions, permissions, and deploys the Android Emulator Otto spoke agents.

Implements the steps from "Build-A-Agent Workshop: Deploying Otto Group Agents"
(doc ID: 1Dw8EXn6BhbS2TEWYdF5aCyGu8fxgF0m9VPp5lun4uXQ) for the four spoke lanes:
  - vulcan (Lane 2: Core C++ Implementation & Bug Fixes)
  - argus  (Lane 3: CI/Presubmit, Crashpad & QA Telemetry)
  - seldon (Lane 4: Performance, Memory & Code Health / KISS / Dashboards)
  - orion  (Lane 5: Developer Tooling, ADH UI & Documentation)

Also updates Goldie (`groupagent-android-emulator`) so `agent_inbox` trusts
messages from all four spokes and `%android-devtools-emulator-agents.prod`,
enabling immediate bidirectional Hub <-> Spoke communication.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# Allow direct invocation (`python3 agents/otto/deploy_spokes.py ...`) without Bazel.
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import spoke_specs  # noqa: E402

MARINA_BIN = "/google/bin/releases/jetski-devs/marina/marina"
GANPATI2_BIN = "/usr/bin/ganpati2"
ACLCHECK_BIN = "/google/bin/releases/ganpati-acls/tools/aclcheck"
ISSUES_BIN = "/google/bin/releases/issues-cli/issues"
STUBBY_BIN = "/usr/bin/stubby"
BLAZE_FOR_AGENTS_BIN = "/google/bin/releases/arca9-local-blaze-cli/blaze-for-agents"
PDEIO_ONBOARD_SCRIPT = (
    "/google/src/files/head/depot/google3/wireless/android/pdeio/"
    "appliedai/agentidentities/onboard_group_agent_identity.sh"
)

DEPLOY_BLUEPRINT_TARGET = "//devtools/jetski/marina/otto:deploy_otto_blueprint"
OTTO_BUILD_RELPATH = Path("devtools/jetski/marina/otto/BUILD")
ALLOWLIST_ACL = "mdb/marina-agent-identity-allowlist"
QUOTA_ACL = "mdb/jetski-provisioning-agent-identity-quota-users"
LFA_CAPSULES_ACL = "mdb/ca-acl-lfa_capsules_roles"
SOURCE_ACCESS_ACL = "mdb/android-source-access-agent-identities"
SOURCE_ACCESS_COMPONENT_ID = "2183727"

MIN_LFA_CELLS = 578
SHORT_TIMEOUT_SEC = 60
MUTATION_TIMEOUT_SEC = 120
DEFAULT_COMMAND_TIMEOUT_SEC = 300
HUB_DEPLOY_TIMEOUT_SEC = 900
SPOKE_DEPLOY_TIMEOUT_SEC = 1200
DEFAULT_POLL_INTERVAL_SEC = 60
DEFAULT_GANPATI_POLL_INTERVAL_SEC = 15
DEFAULT_GANPATI_TIMEOUT_SEC = 1200
DEFAULT_LFA_TIMEOUT_SEC = 32400
STATE_FILE_MODE = 0o600
MAX_ERR_SNIPPET_CHARS = 200

DEFAULT_STATE_PATH = (
    Path.home() / ".cache" / "aemu-otto-spokes" / "provisioning_state.json"
)

_GAIA_ID_PATTERN = re.compile(r"^\s*Gaia ID:\s*([0-9]+)\s*$", re.MULTILINE)
_PROPOSAL_ID_PATTERN = re.compile(r"Proposal\s+([0-9]+)")
_ISSUE_ENTRY_PATTERN = re.compile(
    r"^Issue ID:\s*([0-9]+)\s*\r?\nTitle:\s*(.+?)\s*$",
    re.MULTILINE,
)
_FOUND_CELLS_PATTERN = re.compile(r"found_cells:\s*([0-9]+)")


class SpokeProvisioningError(RuntimeError):
    """Raised with actionable remediation details when a provisioning step fails."""


@dataclass(frozen=True)
class CommandResult:
    """Captured result of an external CLI execution."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], Path | None, int], CommandResult]


def _default_runner(
    args: Sequence[str],
    cwd: Path | None = None,
    timeout_sec: int = DEFAULT_COMMAND_TIMEOUT_SEC,
) -> CommandResult:
    """Runs an external command without a shell and captures stdout/stderr.

    stdin is detached (DEVNULL) because CLIs such as `ganpati2` block forever
    waiting on an inherited interactive terminal.
    """
    try:
        completed = subprocess.run(
            list(args),
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SpokeProvisioningError(
            f"Required binary '{args[0]}' was not found on this machine ({exc}). "
            "Run this script on a gLinux workstation or Cloudtop with prodaccess/gcert."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise SpokeProvisioningError(
            f"Command timed out after {timeout_sec}s: {' '.join(args)}. "
            "Verify `gcertstatus` passes and retry."
        ) from exc
    return CommandResult(
        args=tuple(args),
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def parse_agent_selection(raw: str) -> list[spoke_specs.SpokeSpec]:
    """Resolves a comma-separated spoke list ('all' or names) to SpokeSpecs."""
    tokens = [part.strip().lower() for part in raw.split(",") if part.strip()]
    if not tokens or tokens == ["all"]:
        return [spoke_specs.SPOKE_SPECS[n] for n in spoke_specs.DEFAULT_SPOKE_ORDER]

    unknown = [t for t in tokens if t not in spoke_specs.SPOKE_SPECS]
    if unknown:
        valid = ", ".join(spoke_specs.DEFAULT_SPOKE_ORDER)
        raise SpokeProvisioningError(
            f"Unknown spoke agent name(s): {', '.join(unknown)}. "
            f"Expected 'all' or a comma-separated subset of: {valid}."
        )
    return [spoke_specs.SPOKE_SPECS[name] for name in dict.fromkeys(tokens)]


def _parse_single_bug_item(item: str) -> tuple[str, str]:
    """Parses one `<spoke>=<bug_id>` token and validates both sides."""
    name, sep, raw_bug = item.partition("=")
    key = name.strip().lower()
    bug = raw_bug.strip().removeprefix("b/").removeprefix("B/")
    if not sep or key not in spoke_specs.SPOKE_SPECS or not bug.isdigit():
        valid = ", ".join(spoke_specs.DEFAULT_SPOKE_ORDER)
        raise SpokeProvisioningError(
            f"Invalid --source-bug mapping '{item}'. Expected "
            f"'<spoke>=<numeric_bug_id>' where <spoke> is one of ({valid}), "
            "for example `--source-bug vulcan=587000001`."
        )
    return key, bug


def parse_bug_map(entries: Sequence[str]) -> dict[str, str]:
    """Parses `<agent>=<bug_id>` pairs (e.g. `vulcan=b/123456`) into numeric IDs."""
    joined = ",".join(entries)
    tokens = [item.strip() for item in joined.split(",") if item.strip()]
    return dict(_parse_single_bug_item(token) for token in tokens)


def load_state(path: Path) -> dict[str, dict[str, str]]:
    """Loads persisted Marina operation IDs and metadata if present."""
    if not path.is_file():
        return {}
    try:
        loaded_state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SpokeProvisioningError(
            f"Failed to read provisioning state file '{path}': {exc}. "
            "Fix or remove the file, or pass `--state-file <other_path>`."
        ) from exc
    if not isinstance(loaded_state, dict):
        raise SpokeProvisioningError(
            f"Provisioning state file '{path}' must contain a JSON object, "
            f"got {type(loaded_state).__name__}. Fix or remove the file, or pass `--state-file`."
        )
    return loaded_state


def save_state(path: Path, state: dict[str, dict[str, str]]) -> None:
    """Writes Marina operation IDs atomically with user-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp_path, STATE_FILE_MODE)
    tmp_path.replace(path)


def _validate_explicit_google3_dir(explicit_dir: str) -> Path:
    candidate = Path(explicit_dir).expanduser().resolve()
    if candidate.name != "google3" and (candidate / "google3").is_dir():
        candidate = candidate / "google3"
    if not (candidate / OTTO_BUILD_RELPATH).is_file():
        raise SpokeProvisioningError(
            f"--google3-dir '{explicit_dir}' does not contain '{OTTO_BUILD_RELPATH}'. "
            "Create or sync a CitC workspace (`g4 citc <ws_name>`) and pass "
            "`--google3-dir /google/src/cloud/$USER/<ws>/google3`."
        )
    return candidate


def discover_google3_dir(explicit_dir: str | None, user: str) -> Path:
    """Resolves a CitC `/google/src/cloud/<user>/<ws>/google3` directory for Blaze."""
    if explicit_dir:
        return _validate_explicit_google3_dir(explicit_dir)

    user_cloud_root = Path("/google/src/cloud") / user
    candidates = sorted(user_cloud_root.iterdir()) if user_cloud_root.is_dir() else []
    for child in candidates:
        g3 = child / "google3"
        if (g3 / OTTO_BUILD_RELPATH).is_file():
            return g3

    raise SpokeProvisioningError(
        f"No CitC workspace found under '/google/src/cloud/{user}' to run "
        f"`{DEPLOY_BLUEPRINT_TARGET}`. Create one with `g4 citc otto-spokes` "
        f"and pass `--google3-dir /google/src/cloud/{user}/otto-spokes/google3`."
    )


def build_accessnow_batch_url(
    specs: Sequence[spoke_specs.SpokeSpec],
    parent_groups: Sequence[str],
) -> str:
    """Builds a batch AccessNow URL with `type=include` (required for npuser roles)."""
    parents = ",".join(g.removeprefix("%") for g in parent_groups)
    children = ",".join(spec.prod_principal for spec in specs)
    return (
        "https://accessnow2.corp.google.com/request/groups"
        f"?parents={parents}&children={children}"
        "&child_type=npuser&type=include&utm_source=aemu_otto_spokes"
    )


def build_deploy_blueprint_cmd(
    *,
    identity: str,
    authorized_group: str,
    display_name: str | None = None,
    only_reply_when_mentioned: bool | None = None,
    forced_arms: Sequence[str] = (),
    skills: Sequence[str] = (),
    system_instructions: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Constructs the `blaze-for-agents run deploy_otto_blueprint` invocation."""
    cmd = [
        BLAZE_FOR_AGENTS_BIN,
        "run",
        DEPLOY_BLUEPRINT_TARGET,
        "--",
        f"--identity={identity}",
        f"--authorized_group={authorized_group}",
    ]
    if display_name is not None:
        cmd.append(f"--display_name={display_name}")
    if only_reply_when_mentioned is not None:
        cmd.append(
            f"--only_reply_when_mentioned={'true' if only_reply_when_mentioned else 'false'}"
        )
    if forced_arms:
        cmd.append(f"--forced_arms={','.join(forced_arms)}")
    if skills:
        cmd.append(f"--skills={','.join(skills)}")
    if system_instructions is not None:
        cmd.append(f"--system_instructions={system_instructions}")
    if dry_run:
        cmd.append("--dry_run")
    return cmd


class SpokeProvisioner:
    """Orchestrates identity creation, ACL requests, memory seeding, and Otto deploy."""

    def __init__(
        self,
        *,
        user: str,
        dry_run: bool = False,
        state_path: Path = DEFAULT_STATE_PATH,
        runner: CommandRunner = _default_runner,
        sleep_fn: Callable[[float], None] = time.sleep,
        skip_pdeio: bool = False,
    ) -> None:
        self.user = user
        self.dry_run = dry_run
        self.skip_pdeio = skip_pdeio
        self.state_path = state_path
        self._run = runner
        self._sleep = sleep_fn

    def check_acl(self, acl_name: str, member: str) -> bool:
        """Returns True if `aclcheck <acl_name> <member>` exits 0."""
        res = self._run([ACLCHECK_BIN, acl_name, member], None, SHORT_TIMEOUT_SEC)
        return res.returncode == 0

    def verify_caller_prerequisites(self) -> None:
        """Verifies Marina identity creation, quota, and controller group ACLs."""
        checks = (
            (
                ALLOWLIST_ACL,
                "Submit http://go/marina-access-team-identities (System: Jetski Marina, "
                "Role: Create Team Agent Identities).",
            ),
            (
                QUOTA_ACL,
                "Submit http://go/marina-access-agent-quota to enable Marina agent quota.",
            ),
            (
                f"mdb/{spoke_specs.CONTROLLER_MDB_GROUP}",
                f"Caller '{self.user}' must belong to {spoke_specs.CONTROLLER_GANPATI_GROUP} "
                "to administer Android Emulator team Ottos.",
            ),
        )
        for acl_name, remediation in checks:
            if not self.check_acl(acl_name, self.user):
                raise SpokeProvisioningError(
                    f"Pre-flight ACL check failed: '{self.user}' is not in '{acl_name}'. "
                    f"{remediation}"
                )

    def get_ganpati_gaia_id(self, identity: str) -> str | None:
        """Looks up the Prod Gaia ID of `<identity>.prod` in Ganpati.

        Returns:
            The numeric Gaia ID, "" if the user exists but `ganpati2` printed no
            Gaia ID, or None if the user does not exist.

        Raises:
            SpokeProvisioningError: If `ganpati2 user show` fails for any reason
                other than a missing user (e.g. expired credentials).
        """
        res = self._run(
            [GANPATI2_BIN, "user", "show", f"--id={identity}.prod"],
            None,
            SHORT_TIMEOUT_SEC,
        )
        if res.returncode != 0:
            detail = f"{res.stdout}\n{res.stderr}".strip()
            if "not found" in detail.lower():
                return None
            raise SpokeProvisioningError(
                f"Ganpati lookup failed for '{identity}.prod' (exit {res.returncode}): "
                f"{detail}. Verify `gcertstatus` passes and retry."
            )
        match = _GAIA_ID_PATTERN.search(res.stdout)
        return match.group(1) if match else ""

    def create_identities(self, specs: Sequence[spoke_specs.SpokeSpec]) -> None:
        """Step 1: Creates `groupagent-android-emulator-<name>` identities in Marina."""
        self.verify_caller_prerequisites()
        state = load_state(self.state_path)
        for spec in specs:
            self._create_single_identity(spec, state)

    def _create_single_identity(
        self,
        spec: spoke_specs.SpokeSpec,
        state: dict[str, dict[str, str]],
    ) -> None:
        gaia_id = self.get_ganpati_gaia_id(spec.identity)
        if gaia_id is not None:
            suffix = f" (Gaia ID: {gaia_id})" if gaia_id else ""
            print(f"[OK] {spec.identity} already exists in Ganpati{suffix}; skipping create.")
            return

        cmd = [
            MARINA_BIN,
            "create-identity",
            f"--username-suffix={spec.username_suffix}",
            f"--group-name={spoke_specs.CONTROLLER_GANPATI_GROUP}",
            "--profile=engineering",
            "--json",
        ]
        if self.dry_run:
            print(f"[DRY-RUN] Would create {spec.identity}: {' '.join(cmd)}")
            return

        res = self._run(cmd, None, MUTATION_TIMEOUT_SEC)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise SpokeProvisioningError(
                f"Marina create-identity failed for '{spec.identity}' "
                f"(exit {res.returncode}): {detail}. Check `marina list-identities` "
                f"and verify quota in '{QUOTA_ACL}'."
            )
        op_name = self._extract_operation_name(spec.identity, res.stdout)
        state[spec.short_name] = {"identity": spec.identity, "operation": op_name}
        save_state(self.state_path, state)
        print(
            f"[CREATED] Started provisioning {spec.identity}: operation={op_name}\n"
            f"          Poll status with: {MARINA_BIN} get-operation {op_name} --json"
        )

    def _extract_operation_name(self, identity: str, stdout: str) -> str:
        snippet = stdout[:MAX_ERR_SNIPPET_CHARS]
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise SpokeProvisioningError(
                f"Failed to parse JSON output from `marina create-identity` for "
                f"'{identity}': {exc}. Raw output: {snippet!r}"
            ) from exc
        op_name = str(payload.get("name", "")).strip() if isinstance(payload, dict) else ""
        if not op_name:
            raise SpokeProvisioningError(
                f"`marina create-identity` for '{identity}' returned empty operation "
                f"name in payload: {snippet!r}"
            )
        return op_name

    def wait_for_ganpati_user(
        self,
        identity: str,
        timeout_sec: int = DEFAULT_GANPATI_TIMEOUT_SEC,
    ) -> str:
        """Polls Ganpati until `<identity>.prod` is visible (typically 1-15 minutes)."""
        deadline = time.monotonic() + timeout_sec
        while True:
            gaia_id = self.get_ganpati_gaia_id(identity)
            if gaia_id is not None:
                return gaia_id
            if time.monotonic() >= deadline:
                raise SpokeProvisioningError(
                    f"Timed out after {timeout_sec}s waiting for '{identity}.prod' "
                    "to appear in Ganpati. Wait ~15 minutes after `create-identities` "
                    f"and verify with `{GANPATI2_BIN} user show --id={identity}.prod`."
                )
            print(f"[WAIT] Waiting for {identity}.prod to appear in Ganpati...")
            self._sleep(DEFAULT_GANPATI_POLL_INTERVAL_SEC)

    def _ensure_ganpati_exists(self, identity: str, *, wait_for_ganpati: bool) -> None:
        if self.dry_run:
            return
        if wait_for_ganpati:
            self.wait_for_ganpati_user(identity)
            return
        if self.get_ganpati_gaia_id(identity) is None:
            raise SpokeProvisioningError(
                f"Identity '{identity}.prod' is not yet visible in Ganpati. "
                "Run `create-identities` first and wait ~15 minutes, or pass "
                "`--wait-for-ganpati` to poll automatically."
            )

    def _ensure_ganpati_membership(
        self,
        *,
        identity: str,
        mdb_group: str,
        ganpati_group: str,
        reason: str,
    ) -> None:
        if self.check_acl(mdb_group, identity):
            print(f"[OK] {identity} is already active in {mdb_group}.")
            return

        cmd = [
            GANPATI2_BIN,
            "membership",
            "add",
            f"--parent={ganpati_group}",
            f"--child={identity}.prod",
            f"--reason={reason}",
        ]
        if self.dry_run:
            print(f"[DRY-RUN] Would propose {identity} -> {ganpati_group}: {' '.join(cmd)}")
            return

        res = self._run(cmd, None, MUTATION_TIMEOUT_SEC)
        self._handle_membership_result(identity, ganpati_group, res)

    def _handle_membership_result(
        self,
        identity: str,
        ganpati_group: str,
        res: CommandResult,
    ) -> None:
        combined = f"{res.stdout}\n{res.stderr}".strip()
        lowered = combined.lower()
        if res.returncode != 0:
            if "already exists" in lowered or "already a member" in lowered:
                print(
                    f"[OK] Membership or pending proposal already exists for "
                    f"{identity} -> {ganpati_group}."
                )
                return
            parent_param = ganpati_group.removeprefix("%")
            raise SpokeProvisioningError(
                f"Ganpati membership add failed for '{identity}.prod' -> '{ganpati_group}' "
                f"(exit {res.returncode}): {combined}. You can also submit via AccessNow: "
                f"https://accessnow2.corp.google.com/request/groups?parents={parent_param}"
                f"&children={identity}.prod&child_type=npuser&type=include"
            )
        match = _PROPOSAL_ID_PATTERN.search(combined)
        proposal_note = (
            f" (https://ganpati2.corp.google.com/proposal/{match.group(1)})"
            if match
            else ""
        )
        print(f"[PROPOSED] {identity}.prod -> {ganpati_group}{proposal_note}")

    def find_source_access_bug(self, identity: str) -> str | None:
        """Finds an existing Component 2183727 onboarding ticket for `identity`.

        Returns:
            The bug ID whose title names `identity`, or None if there is none.

        Raises:
            SpokeProvisioningError: If `issues readonly search` fails.
        """
        query = f"componentid:{SOURCE_ACCESS_COMPONENT_ID} {identity}"
        result = self._run(
            [
                ISSUES_BIN,
                "readonly",
                "search",
                query,
                "--fields=issue_id,title",
                "--limit=10",
            ],
            None,
            SHORT_TIMEOUT_SEC,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise SpokeProvisioningError(
                f"Buganizer search for Component {SOURCE_ACCESS_COMPONENT_ID} ticket "
                f"('{identity}') failed (exit {result.returncode}): {detail}. "
                "Verify `gcertstatus` passes or pass `--source-bug <spoke>=<BUG_ID>`."
            )
        if not result.stdout.strip():
            return None
        token_re = re.compile(
            rf"(?<![a-z0-9-]){re.escape(identity)}(?![a-z0-9-])",
            re.IGNORECASE,
        )
        for bug_id, title in _ISSUE_ENTRY_PATTERN.findall(result.stdout):
            if token_re.search(title):
                return bug_id
        return None

    def request_permissions(
        self,
        specs: Sequence[spoke_specs.SpokeSpec],
        *,
        source_bugs: dict[str, str],
        crash_bug: str | None = None,
        include_borg_access: bool = False,
        wait_for_ganpati: bool = False,
    ) -> None:
        """Step 2: Requests team, Android source/build/Gerrit, cloud, and lane ACLs."""
        missing_forms = [
            spec
            for spec in specs
            if not self._request_permissions_for_spoke(
                spec,
                source_bugs=source_bugs,
                crash_bug=crash_bug,
                include_borg_access=include_borg_access,
                wait_for_ganpati=wait_for_ganpati,
            )
        ]
        if missing_forms:
            self._print_missing_source_form_instructions(missing_forms)
        batch_url = build_accessnow_batch_url(
            specs, [spoke_specs.TEAM_AGENTS_GANPATI_GROUP]
        )
        print(f"\n[INFO] Batch AccessNow fallback link (2PC group): {batch_url}")

    def _request_permissions_for_spoke(
        self,
        spec: spoke_specs.SpokeSpec,
        *,
        source_bugs: dict[str, str],
        crash_bug: str | None,
        include_borg_access: bool,
        wait_for_ganpati: bool,
    ) -> bool:
        self._ensure_ganpati_exists(spec.identity, wait_for_ganpati=wait_for_ganpati)
        self._ensure_ganpati_membership(
            identity=spec.identity,
            mdb_group=spoke_specs.TEAM_AGENTS_MDB_GROUP,
            ganpati_group=spoke_specs.TEAM_AGENTS_GANPATI_GROUP,
            reason=f"Android Emulator Otto spoke ({spec.display_name}, Lane {spec.lane_number})",
        )
        self._request_lane_grants(spec, crash_bug=crash_bug, include_borg=include_borg_access)

        bug_id = source_bugs.get(spec.short_name) or self.find_source_access_bug(spec.identity)
        if not bug_id:
            return False
        if self.skip_pdeio:
            self._ensure_ganpati_membership(
                identity=spec.identity,
                mdb_group=spoke_specs.CLOUD_ACCESS_MDB_GROUP,
                ganpati_group=spoke_specs.CLOUD_ACCESS_GANPATI_GROUP,
                reason=f"b/{bug_id}",
            )
            print(
                f"[SKIP] PDEIO onboarding for {spec.identity} (b/{bug_id}); "
                "PDEIO processes the Component 2183727 ticket."
            )
            return True
        self._run_pdeio_onboarding(spec, bug_id)
        return True

    def _print_missing_source_form_instructions(
        self,
        missing_specs: Sequence[spoke_specs.SpokeSpec],
    ) -> None:
        names = ", ".join(s.email for s in missing_specs)
        print(
            "\n[ACTION NEEDED — Android Source, Build & Gerrit Form]\n"
            f"  No Component {SOURCE_ACCESS_COMPONENT_ID} ticket found yet for: {names}\n"
            "  1. Submit http://go/android-source-agent-access once per identity above\n"
            "     (PDEIO requires the official form and rejects manual Buganizer creation).\n"
            "  2. Re-run `request-permissions` (it auto-detects the created bug IDs, or pass\n"
            "     `--source-bug vulcan=<BUG_ID>`), which registers the googleplex-android\n"
            "     Gerrit account and proposes source, build-api, and cloud-access ACLs."
        )

    def _request_lane_grants(
        self,
        spec: spoke_specs.SpokeSpec,
        *,
        crash_bug: str | None,
        include_borg: bool,
    ) -> None:
        clean_crash = (
            crash_bug.strip().removeprefix("b/").removeprefix("B/")
            if crash_bug
            else None
        )
        for grant in spec.extra_grants:
            if grant.requires_crash_bug and not clean_crash:
                print(
                    f"[SKIP] {spec.identity} -> {grant.ganpati_group}: pass "
                    "`--crash-bug <BUG_ID>` (from http://go/crash-access for "
                    "AndroidEmulator 119488533) to request Crashpad ACLs."
                )
                continue
            reason = (
                f"b/{clean_crash} {grant.reason}"
                if grant.requires_crash_bug and clean_crash
                else grant.reason
            )
            self._ensure_ganpati_membership(
                identity=spec.identity,
                mdb_group=grant.mdb_group,
                ganpati_group=grant.ganpati_group,
                reason=reason,
            )

        if include_borg:
            self._ensure_ganpati_membership(
                identity=spec.identity,
                mdb_group=spoke_specs.BORG_PROTOTYPE_MDB_GROUP,
                ganpati_group=spoke_specs.BORG_PROTOTYPE_GANPATI_GROUP,
                reason=f"Borg/XManager log access for Android Emulator spoke ({spec.display_name})",
            )

    def _run_pdeio_onboarding(self, spec: spoke_specs.SpokeSpec, bug_id: str) -> None:
        cmd = [
            PDEIO_ONBOARD_SCRIPT,
            "--need-source",
            "--need-build-api",
            "--no-acloud",
        ]
        if self.dry_run:
            cmd.append("--dry-run")
        cmd.extend([spec.identity, bug_id])
        print(
            f"[ONBOARD] Running PDEIO Gerrit/Source/Build/Cloud onboarding for "
            f"{spec.identity} (b/{bug_id})..."
        )
        res = self._run(cmd, None, DEFAULT_COMMAND_TIMEOUT_SEC)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise SpokeProvisioningError(
                f"PDEIO onboarding failed for '{spec.identity}' with bug b/{bug_id} "
                f"(exit {res.returncode}): {detail}. Check `gcertstatus` and verify "
                f"'{self.user}' passes `aclcheck mdb/{spec.identity}-controllers-acl`."
            )
        if res.stdout.strip():
            print(res.stdout.strip())

    def clone_goldie_memory(self, specs: Sequence[spoke_specs.SpokeSpec]) -> None:
        """Step 3 (Optional): Clones Goldie's `default` memory group into spokes."""
        for spec in specs:
            self._clone_memory_for_spoke(spec)

    def _clone_memory_for_spoke(self, spec: spoke_specs.SpokeSpec) -> None:
        gaia_id = self.get_ganpati_gaia_id(spec.identity)
        if not gaia_id:
            if not self.dry_run:
                raise SpokeProvisioningError(
                    f"Cannot clone memory into '{spec.identity}': numeric Prod Gaia ID "
                    f"not found via `{GANPATI2_BIN} user show --id={spec.identity}.prod`."
                )
            gaia_id = "<AGENT_GAIA_ID>"

        proto_req = (
            f'parent: "users/{gaia_id}" '
            f'source: "users/{spoke_specs.HUB_PROD_GAIA_ID}/groups/default" '
            'group_id: "default"'
        )
        cmd = [
            STUBBY_BIN,
            "call",
            "blade:smith-memory-service-prod",
            "learning.gemini.memory.GroupService.CloneGroup",
            proto_req,
        ]
        if self.dry_run:
            print(f"[DRY-RUN] Would clone Goldie memory into {spec.identity}: {' '.join(cmd)}")
            return

        res = self._run(cmd, None, MUTATION_TIMEOUT_SEC)
        combined = f"{res.stdout}\n{res.stderr}".strip()
        if res.returncode != 0:
            if "ALREADY_EXISTS" in combined:
                print(f"[OK] {spec.identity} already has a `default` memory group; skipping clone.")
                return
            raise SpokeProvisioningError(
                f"GroupService.CloneGroup failed for '{spec.identity}' (Gaia ID {gaia_id}, "
                f"exit {res.returncode}): {combined}. Ensure '{self.user}' has Authorized "
                "controller access on both Goldie and the target spoke."
            )
        print(
            f"[CLONED] Cloned Goldie memory into {spec.identity} (users/{gaia_id}/groups/default). "
            "Remember Step 5 cleanup on first boot: update SELF.md/GOALS.md and remove "
            ".proactivity_bootstrapped, intakes/, and tasks/."
        )

    def check_lfa_ready(self, identity: str) -> tuple[bool, int]:
        """Checks whether LFA capsule ACL propagation has reached >= 578 cells.

        Returns:
            (propagated, found_cells) parsed from the `ACLChecker.CheckACL` reply.

        Raises:
            SpokeProvisioningError: If the `stubby` call fails.
        """
        req = f'acl: "{LFA_CAPSULES_ACL}" member: "{identity}"'
        res = self._run(
            [STUBBY_BIN, "call", "blade:prodtools-acl-checker-prod", "ACLChecker.CheckACL", req],
            None,
            SHORT_TIMEOUT_SEC,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise SpokeProvisioningError(
                f"ACLChecker.CheckACL failed for '{identity}' "
                f"(exit {res.returncode}): {detail}. Verify `gcertstatus` passes and retry."
            )
        cells_match = _FOUND_CELLS_PATTERN.search(res.stdout)
        cells = int(cells_match.group(1)) if cells_match else 0
        propagated = "has_propagated_addition: true" in res.stdout or cells >= MIN_LFA_CELLS
        return propagated, cells

    def wait_for_lfa(self, identity: str, timeout_sec: int = DEFAULT_LFA_TIMEOUT_SEC) -> None:
        """Polls LFA cell replication until `identity` can spawn a Marina capsule."""
        deadline = time.monotonic() + timeout_sec
        while True:
            ready, cells = self.check_lfa_ready(identity)
            if ready:
                print(f"[OK] {identity} LFA propagation ready (found_cells={cells}).")
                return
            if time.monotonic() >= deadline:
                raise SpokeProvisioningError(
                    f"Timed out after {timeout_sec}s waiting for LFA propagation on "
                    f"'{identity}' (found_cells={cells}, need >= {MIN_LFA_CELLS}). "
                    "New groupagent-* identities typically take 4-8 hours to propagate; "
                    "re-run `deploy` once `status` reports LFA ready."
                )
            print(f"[WAIT] {identity} LFA propagating (found_cells={cells}/{MIN_LFA_CELLS})...")
            self._sleep(DEFAULT_POLL_INTERVAL_SEC)

    def marina_operation_status(self, short_name: str) -> tuple[bool, str]:
        """Returns (done, status message) for the spoke's tracked create-identity op.

        LFA cell propagation alone is not sufficient: Marina also waits for the
        corp ACL snapshot (2CAS) before the identity can run a capsule. Marina
        deletes operation rows 14 days after their last update, so an operation
        is dropped from the state file as soon as it is seen done.

        Raises:
            SpokeProvisioningError: If `marina get-operation` fails or prints an
                unreadable payload.
        """
        entry = load_state(self.state_path).get(short_name)
        op_name = entry.get("operation") if isinstance(entry, dict) else None
        if not op_name:
            return True, "no tracked Marina operation"
        res = self._run([MARINA_BIN, "get-operation", op_name, "--json"], None, SHORT_TIMEOUT_SEC)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise SpokeProvisioningError(
                f"`marina get-operation {op_name}` failed (exit {res.returncode}): {detail}. "
                f"Marina keeps operations for 14 days; if '{short_name}' was created "
                f"earlier, remove its entry from '{self.state_path}' and retry."
            )
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            raise SpokeProvisioningError(
                f"Unparseable `marina get-operation {op_name}` output: {exc}."
            ) from exc
        if not isinstance(payload, dict):
            raise SpokeProvisioningError(
                f"Unexpected `marina get-operation {op_name}` payload type: "
                f"{type(payload).__name__}."
            )
        metadata = payload.get("metadata")
        message = str(metadata.get("statusMessage", "")) if isinstance(metadata, dict) else ""
        if payload.get("error"):
            return False, f"operation failed: {payload['error']}"
        done = bool(payload.get("done"))
        if done and not self.dry_run:
            self._forget_operation(short_name)
        return done, message

    def _forget_operation(self, short_name: str) -> None:
        """Drops a completed create-identity operation from the state file."""
        state = load_state(self.state_path)
        if state.pop(short_name, None) is not None:
            save_state(self.state_path, state)

    def wait_for_marina_operation(
        self,
        spec: spoke_specs.SpokeSpec,
        timeout_sec: int = DEFAULT_LFA_TIMEOUT_SEC,
    ) -> None:
        """Polls the tracked Marina create-identity operation until done.

        Raises:
            SpokeProvisioningError: If the operation failed or cannot be read, or
                is not done within `timeout_sec`.
        """
        deadline = time.monotonic() + timeout_sec
        while True:
            done, message = self.marina_operation_status(spec.short_name)
            if done:
                return
            if message.startswith("operation failed:"):
                raise SpokeProvisioningError(
                    f"Cannot deploy '{spec.identity}': Marina identity provisioning failed ({message})."
                )
            if time.monotonic() >= deadline:
                raise SpokeProvisioningError(
                    f"Timed out after {timeout_sec}s waiting for Marina identity provisioning of "
                    f"'{spec.identity}' ({message}). Re-run `deploy` once `status` shows marina=DONE."
                )
            print(f"[WAIT] {spec.identity} Marina provisioning ({message})...")
            self._sleep(DEFAULT_POLL_INTERVAL_SEC)

    def _verify_spoke_deploy_readiness(
        self,
        spec: spoke_specs.SpokeSpec,
        *,
        wait_for_lfa: bool,
    ) -> None:
        identity = spec.identity
        if self.dry_run:
            return
        if self.get_ganpati_gaia_id(identity) is None:
            raise SpokeProvisioningError(
                f"Cannot deploy '{identity}': user does not exist in Ganpati. "
                "Run `create-identities` first."
            )
        if wait_for_lfa:
            self.wait_for_lfa(identity)
            self.wait_for_marina_operation(spec)
            return
        ready, cells = self.check_lfa_ready(identity)
        if not ready:
            raise SpokeProvisioningError(
                f"Cannot deploy '{identity}' yet: LFA capsule propagation "
                f"is at {cells}/{MIN_LFA_CELLS} cells (takes ~4-8h after creation). "
                "Re-run `deploy` later or pass `--wait-for-lfa`."
            )
        done, message = self.marina_operation_status(spec.short_name)
        if not done:
            raise SpokeProvisioningError(
                f"Cannot deploy '{identity}' yet: Marina identity provisioning is not "
                f"done ({message}). Re-run `deploy` once `status` shows marina=DONE."
            )

    def deploy_spokes(
        self,
        specs: Sequence[spoke_specs.SpokeSpec],
        *,
        google3_dir: Path,
        wait_for_lfa: bool = False,
        update_hub: bool = True,
    ) -> None:
        """Step 4: Deploys spoke Ottos and updates Goldie's authorized_group."""
        if not self.check_acl(f"mdb/{spoke_specs.CONTROLLER_MDB_GROUP}", self.user):
            raise SpokeProvisioningError(
                f"Caller '{self.user}' is not in 'mdb/{spoke_specs.CONTROLLER_MDB_GROUP}'. "
                "OttoValidator requires the deployer to belong to the authorized group."
            )

        spoke_auth = spoke_specs.build_authorized_group_csv(include_hub_user=True)
        for spec in specs:
            self._deploy_single_spoke(
                spec,
                spoke_auth=spoke_auth,
                google3_dir=google3_dir,
                wait_for_lfa=wait_for_lfa,
            )

        if update_hub:
            self.configure_hub_trust(google3_dir=google3_dir)

    def _deploy_single_spoke(
        self,
        spec: spoke_specs.SpokeSpec,
        *,
        spoke_auth: str,
        google3_dir: Path,
        wait_for_lfa: bool,
    ) -> None:
        self._verify_spoke_deploy_readiness(spec, wait_for_lfa=wait_for_lfa)
        cmd = build_deploy_blueprint_cmd(
            identity=spec.identity,
            display_name=spec.display_name,
            authorized_group=spoke_auth,
            only_reply_when_mentioned=True,
            forced_arms=spoke_specs.SPOKE_FORCED_ARMS,
            skills=spec.skills,
            system_instructions=spoke_specs.build_system_instructions(spec),
            dry_run=self.dry_run,
        )
        print(f"[DEPLOY] Deploying {spec.display_name} ({spec.identity})...")
        res = self._run(cmd, google3_dir, SPOKE_DEPLOY_TIMEOUT_SEC)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise SpokeProvisioningError(
                f"deploy_otto_blueprint failed for '{spec.identity}' "
                f"(exit {res.returncode}): {detail}. Ensure `{google3_dir}` is "
                "synced to HEAD (`g4 sync` / `hg sync`) and retry."
            )
        print(
            f"[OK] {spec.display_name} ({spec.identity}) -> "
            f"https://otto.corp.google.com/{spec.identity}"
        )

    def configure_hub_trust(self, *, google3_dir: Path) -> None:
        """Patches Goldie's `authorized_group` in-place so spokes can message Goldie."""
        hub_auth = spoke_specs.build_authorized_group_csv(include_hub_user=False)
        cmd = build_deploy_blueprint_cmd(
            identity=spoke_specs.HUB_IDENTITY,
            authorized_group=hub_auth,
            dry_run=self.dry_run,
        )
        print(
            f"[HUB] Updating Goldie ({spoke_specs.HUB_IDENTITY}) authorized_group "
            "for bidirectional spoke communication (preserving all other stored settings)..."
        )
        res = self._run(cmd, google3_dir, HUB_DEPLOY_TIMEOUT_SEC)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise SpokeProvisioningError(
                f"Failed to update Goldie ({spoke_specs.HUB_IDENTITY}) authorized_group "
                f"(exit {res.returncode}): {detail}."
            )
        print(f"[OK] Goldie ({spoke_specs.HUB_IDENTITY}) now trusts all spoke identities.")

    def print_status(self, specs: Sequence[spoke_specs.SpokeSpec]) -> None:
        """Prints live Ganpati, LFA, ACL, and Marina deployment status per spoke."""
        deployments_by_id = self._fetch_otto_deployments()
        state = load_state(self.state_path)
        for spec in specs:
            exists = self.get_ganpati_gaia_id(spec.identity) is not None
            lfa_ready, cells = self.check_lfa_ready(spec.identity) if exists else (False, 0)
            team_ok = exists and self.check_acl(spoke_specs.TEAM_AGENTS_MDB_GROUP, spec.identity)
            cloud_ok = exists and self.check_acl(spoke_specs.CLOUD_ACCESS_MDB_GROUP, spec.identity)
            src_ok = exists and self.check_acl(SOURCE_ACCESS_ACL, spec.identity)
            dep = deployments_by_id.get(spec.identity, "NOT_DEPLOYED")
            entry = state.get(spec.short_name)
            op = entry.get("operation", "-") if isinstance(entry, dict) else "-"
            op_done, op_msg = self.marina_operation_status(spec.short_name)
            marina = "DONE" if op_done else f"WAITING ({op_msg})"
            print(
                f"- {spec.display_name:6s} ({spec.identity}): "
                f"ganpati={'OK' if exists else 'MISSING'} | "
                f"lfa={'READY' if lfa_ready else f'{cells}/{MIN_LFA_CELLS}'} | "
                f"team_acl={'OK' if team_ok else 'PENDING'} | "
                f"source_acl={'OK' if src_ok else 'PENDING'} | "
                f"cloud_acl={'OK' if cloud_ok else 'PENDING'} | "
                f"otto={dep} | marina={marina} | op={op}"
            )

    def _fetch_otto_deployments(self) -> dict[str, str]:
        res = self._run([MARINA_BIN, "list", "--json"], None, SHORT_TIMEOUT_SEC)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            sys.stderr.write(
                f"WARNING: `marina list --json` failed (exit {res.returncode}): {detail}\n"
            )
            return {}
        if not res.stdout.strip():
            return {}
        try:
            items = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            sys.stderr.write(
                f"WARNING: failed to parse `marina list --json` output ({exc}); "
                "deployment status will show NOT_DEPLOYED.\n"
            )
            return {}
        if not isinstance(items, list):
            return {}
        return {
            str(item.get("identity", "")): str(item.get("status", "UNKNOWN"))
            for item in items
            if isinstance(item, dict) and _is_otto_deployment(item)
        }


def _is_otto_deployment(item: dict[str, object]) -> bool:
    """Returns True if a `marina list --json` record represents an Otto deployment."""
    if item.get("alias") == "otto":
        return True
    binding = item.get("blueprintBinding")
    return isinstance(binding, dict) and binding.get("blueprintId") == "otto"


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--agents", default="all", help="Spoke names or 'all'.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without mutating.")
    parser.add_argument("--source-bug", action="append", default=[], help="`<spoke>=<bug_id>`.")
    parser.add_argument("--crash-bug", default=None, help="Optional go/crash-access bug ID.")
    parser.add_argument("--include-borg-access", action="store_true", help="Request Borg ACL.")
    parser.add_argument(
        "--skip-pdeio",
        action="store_true",
        help="Skip PDEIO's onboarding script (requires PDEIO admin roles).",
    )
    parser.add_argument("--clone-goldie-memory", action="store_true", help="Clone Goldie memory.")
    parser.add_argument("--wait-for-ganpati", action="store_true", help="Poll Ganpati (~15m).")
    parser.add_argument("--wait-for-lfa", action="store_true", help="Poll LFA (~4-8h).")
    parser.add_argument("--skip-hub-update", action="store_true", help="Skip Goldie ACL update.")
    parser.add_argument("--google3-dir", default=None, help="Path to CitC google3 directory.")
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH, help="State path.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Provision, permission, and deploy Android Emulator Otto spokes."
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="status",
        choices=(
            "status",
            "create-identities",
            "request-permissions",
            "clone-memory",
            "deploy",
            "configure-hub",
            "all",
        ),
        help="Workflow stage to execute (default: status).",
    )
    _add_common_flags(parser)
    return parser


def _dispatch_command(
    args: argparse.Namespace,
    provisioner: SpokeProvisioner,
    specs: Sequence[spoke_specs.SpokeSpec],
    source_bugs: dict[str, str],
    user: str,
) -> None:
    if args.command == "status":
        provisioner.print_status(specs)
        return
    if args.command == "create-identities":
        provisioner.create_identities(specs)
        return
    if args.command == "request-permissions":
        provisioner.request_permissions(
            specs,
            source_bugs=source_bugs,
            crash_bug=args.crash_bug,
            include_borg_access=args.include_borg_access,
            wait_for_ganpati=args.wait_for_ganpati,
        )
        return
    if args.command == "clone-memory":
        provisioner.clone_goldie_memory(specs)
        return

    g3_dir = discover_google3_dir(args.google3_dir, user)
    if args.command == "configure-hub":
        provisioner.configure_hub_trust(google3_dir=g3_dir)
        return
    if args.command == "deploy":
        provisioner.deploy_spokes(
            specs,
            google3_dir=g3_dir,
            wait_for_lfa=args.wait_for_lfa,
            update_hub=not args.skip_hub_update,
        )
        return
    if args.command == "all":
        provisioner.create_identities(specs)
        provisioner.request_permissions(
            specs,
            source_bugs=source_bugs,
            crash_bug=args.crash_bug,
            include_borg_access=args.include_borg_access,
            wait_for_ganpati=True,
        )
        if args.clone_goldie_memory:
            provisioner.clone_goldie_memory(specs)
        provisioner.deploy_spokes(
            specs,
            google3_dir=g3_dir,
            wait_for_lfa=True,
            update_hub=not args.skip_hub_update,
        )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    args = _build_parser().parse_args(argv)
    user = os.environ.get("USER") or getpass.getuser()
    try:
        specs = parse_agent_selection(args.agents)
        source_bugs = parse_bug_map(args.source_bug)
        provisioner = SpokeProvisioner(
            user=user,
            dry_run=args.dry_run,
            state_path=args.state_file,
            skip_pdeio=args.skip_pdeio,
        )
        _dispatch_command(args, provisioner, specs, source_bugs, user)
    except SpokeProvisioningError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
