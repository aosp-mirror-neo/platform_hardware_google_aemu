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

"""Hermetic unit tests for `emu-dev-cli otto setup`."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

_SRC_DIR = str(Path(__file__).resolve().parents[2] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from clients.buganizer_service import BuganizerIssue, FakeBuganizerService
from commands.otto import parser as otto_parser
from commands.otto.access_parsers import (
    AccessProbeResult,
    GerritAccountStatus,
    STATE_ERROR,
    STATE_MISSING,
    STATE_PROPAGATING,
    STATE_SERVING,
)
from commands.otto.cli_tools import OttoToolPaths
from commands.otto.doctor_redaction import find_secret_leaks
from commands.otto.gcs_probes import is_not_found, is_permission_denied
from commands.otto.roster import load_roster
from commands.otto.setup_cmd import OttoSetupCommand
from commands.otto.setup_deploy import (
    OTTO_BUILD_RELPATH,
    STOCK_DEPLOY_BLUEPRINT_TARGET,
    _build_patch_command,
    step_deploy_otto_settings,
)
from commands.otto.setup_gcs import step_setup_gcs_folder
from commands.otto.setup_groups import AccessSnapshot, step_propose_groups
from commands.otto.setup_identity import get_ganpati_gaia_id
from commands.otto.setup_models import (
    SetupCaller,
    SetupOptions,
    build_accessnow_url,
    build_team_principals,
    normalize_bug_id,
)
from commands.otto.setup_source import step_source_onboarding
from commands.otto.setup_state import (
    check_marina_operation,
    load_setup_state,
    save_setup_state,
)
from core.context import ExecutionContext, FakeServiceFactory
from core.dispatcher import CliDispatcher, OutputRenderer
from core.errors import CommandValidationError, UsageError
from core.process import (
    COMMAND_NOT_FOUND_EXIT_CODE,
    FakeProcessCall,
    ProcessResult,
)

_FAKE_TOOLS = OttoToolPaths(
    aclcheck="/fake/aclcheck",
    ganpati2="/fake/ganpati2",
    agent_identity="/fake/agent_identity",
    issues="/fake/issues",
    gcloud="/fake/gcloud",
    stubby="/fake/stubby",
    loas_check="/fake/loas_check",
    gcertstatus="/fake/gcertstatus",
    marina="/fake/marina",
    gob_curl="/fake/gob-curl",
    bash="/fake/bash",
    blaze="/fake/blaze",
)


def _human_uid() -> tuple[int, str]:
    return (10001, "human-dev")


def _agent_uid() -> tuple[int, str]:
    return (20001, "groupagent-synth-worker")


def _make_setup_roster(
    *,
    include_setup: bool = True,
    blueprint_patch_target: str = "//synth/team:otto_blueprint_patch",
    gerrit_sidecar_path: str = "/google/src/files/head/depot/google3/synth/sidecars/gerrit",
    onboard_script: str = "/fake/onboard_group_agent_identity.sh",
    max_workers_per_hub: int = 2,
) -> dict[str, Any]:
    fleet: dict[str, Any] = {
        "name": "Synthetic Fleet",
        "email_domain": "example.test",
        "controller_group": "synth-controllers",
        "extended_team_group": "synth-all",
        "team_agents_group": "synth-agents",
        "max_source_workers_per_hub": max_workers_per_hub,
        "gcs": {
            "bucket": "synth-bucket",
            "agents_prefix": "agents/",
            "shared_prefix": "agents/shared/",
            "doctor_prefix": "agents/shared/doctor/",
            "folder_iam_role": "roles/storage.objectUser",
            "folder_admins_note": "Ask a bucket admin to create the folder.",
        },
        "source_access": {
            "access_id": "source",
            "legacy_group": "synth-git-legacy",
            "gerrit_host": "synth-gerrit",
            "tracker_component_id": 999001,
            "troubleshoot_script": "",
            "controller_required_group": "synth-git-legacy",
            "onboard_script": onboard_script,
            "request_form_url": "https://forms.example.test/source-access",
        },
        "access": [
            {
                "id": "team_group",
                "label": "Team agents group",
                "group": "synth-agents",
                "provisioning": "2pc",
                "approval_note": "Needs 2PC approval by a second admin.",
            },
            {
                "id": "cloud_access",
                "label": "Cloud access",
                "group": "synth-cloud-access",
                "provisioning": "ganpati",
            },
            {
                "id": "source",
                "label": "Source access",
                "group": "synth-source-access",
                "provisioning": "pdeio",
            },
            {
                "id": "build_api",
                "label": "Build API",
                "group": "synth-build-api",
                "provisioning": "pdeio",
            },
            {
                "id": "crash_api",
                "label": "Crash API",
                "group": "synth-crash-api",
                "provisioning": "crash_bug",
                "request_url": "https://forms.example.test/crash-access",
                "approval_note": "File crash request and pass --crash-bug.",
            },
            {
                "id": "build_cache",
                "label": "Build cache",
                "group": "synth-build-cache",
                "provisioning": "manual",
                "approval_note": "Separate build-cache approval needed.",
            },
        ],
    }
    if include_setup:
        fleet["setup"] = {
            "gerrit_sidecar_path": gerrit_sidecar_path,
            "blueprint_patch_target": blueprint_patch_target,
            "mention_only_forced_arms": [
                "disable_only_reply_when_mentioned:disabled",
                "proactivity:control",
                "admin_controls:enabled",
            ],
            "marina_allowlist_group": "synth-marina-allowlist",
            "marina_allowlist_url": "https://forms.example.test/marina-allowlist",
            "marina_quota_group": "synth-marina-quota",
            "marina_quota_url": "https://forms.example.test/marina-quota",
            "lfa_acl_group": "synth-lfa-capsules",
            "min_lfa_cells": 578,
            "identities_doc_note": "Add a row to the fleet identities doc.",
        }

    return {
        "schema_version": 1,
        "updated": "2026-12-01",
        "fleet": fleet,
        "agents": [
            {
                "id": "hub-one",
                "name": "Hub One",
                "ldap": "groupagent-synth-hub",
                "role": "hub",
                "hub": "hub-one",
                "reports_to": None,
                "pod": "Core",
                "lane": "Hub",
                "stewards": ["lead-a"],
                "mention_only": False,
                "required_access": ["team_group", "cloud_access", "source"],
                "gcs_folder": "agents/hub-one/",
            },
            {
                "id": "sub-hub",
                "name": "Sub Hub",
                "ldap": "groupagent-synth-subhub",
                "role": "hub",
                "hub": "sub-hub",
                "reports_to": "hub-one",
                "pod": "Sub",
                "lane": "Sub Hub",
                "stewards": ["lead-b"],
                "mention_only": None,
                "required_access": ["team_group", "cloud_access", "source"],
                "gcs_folder": "agents/sub-hub/",
            },
            {
                "id": "worker-a",
                "name": "Worker A",
                "ldap": "groupagent-synth-worker",
                "role": "worker",
                "hub": "hub-one",
                "reports_to": "hub-one",
                "pod": "Core",
                "lane": "Implementation",
                "stewards": ["lead-a"],
                "mention_only": True,
                "required_access": [
                    "team_group",
                    "cloud_access",
                    "source",
                    "build_api",
                    "crash_api",
                    "build_cache",
                ],
                "gcs_folder": "agents/worker-a/",
                "aliases": ["workera"],
            },
            {
                "id": "custom-id",
                "name": "Custom Non-Groupagent",
                "ldap": "svc-custom-bot",
                "role": "worker",
                "hub": "hub-one",
                "reports_to": "hub-one",
                "pod": "Core",
                "lane": "Bot",
                "stewards": ["lead-a"],
                "mention_only": True,
                "required_access": ["team_group"],
                "gcs_folder": "agents/custom/",
            },
        ],
    }


def _write_roster(tmpdir: str, data: dict[str, Any]) -> Path:
    path = Path(tmpdir) / "agent_roster.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _make_fake_google3(tmpdir: str, user: str = "human-dev") -> tuple[Path, Path]:
    cloud_root = Path(tmpdir) / "cloud"
    g3 = cloud_root / user / "ws1" / "google3"
    build_file = g3 / OTTO_BUILD_RELPATH
    build_file.parent.mkdir(parents=True, exist_ok=True)
    build_file.write_text("# synthetic BUILD\n", encoding="utf-8")
    return cloud_root, g3


def _build_ctx(
    *, buganizer: FakeBuganizerService | None = None
) -> tuple[ExecutionContext, FakeServiceFactory]:
    factory = FakeServiceFactory(buganizer_service=buganizer)
    return ExecutionContext.for_testing(factory=factory), factory


def _parse_setup_args(cmd: OttoSetupCommand, argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="emu-dev-cli otto setup")
    cmd.configure_parser(ap)
    return ap.parse_args(argv)


def _register_human_caller_without_identity(runner: Any) -> None:
    """Registers a human controller and a Ganpati lookup that finds no identity."""
    runner.register_prefix(
        ["/fake/loas_check"],
        ProcessResult(
            args=("/fake/loas_check",),
            stdout="Available LOAS2 default role: mdbuser/human-dev\n",
        ),
    )
    runner.register_prefix(
        ["/fake/aclcheck"],
        ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
    )
    runner.register_prefix(
        ["/fake/ganpati2", "--deadline=30", "user", "show"],
        ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="Not found\n"),
    )
    runner.register_prefix(
        ["/fake/marina", "list", "--json"],
        ProcessResult(args=("/fake/marina",), stdout="[]\n"),
    )


class OttoSetupModelsAndRosterTest(unittest.TestCase):
    """Tests roster schema extensions, AccessNow links, and pure builders."""

    def test_roster_backward_compatible_without_setup_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data = _make_setup_roster(include_setup=False)
            for item in data["fleet"]["access"]:
                item.pop("provisioning", None)
                item.pop("request_url", None)
                item.pop("approval_note", None)
            data["fleet"]["gcs"].pop("folder_iam_role", None)
            data["fleet"]["source_access"].pop("onboard_script", None)
            roster = load_roster(_write_roster(tmpdir, data))
            self.assertEqual(roster.fleet.gcs.folder_iam_role, "roles/storage.objectUser")
            self.assertEqual(roster.fleet.setup.gerrit_sidecar_path, "")
            self.assertEqual(roster.fleet.setup.min_lfa_cells, 578)
            self.assertEqual(roster.fleet.access_by_id()["team_group"].provisioning, "ganpati")

    def test_roster_rejects_invalid_provisioning_and_min_lfa_cells(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_prov = _make_setup_roster()
            bad_prov["fleet"]["access"][0]["provisioning"] = "unknown_mode"
            with self.assertRaises(UsageError):
                load_roster(_write_roster(tmpdir, bad_prov))

            bad_lfa = _make_setup_roster()
            bad_lfa["fleet"]["setup"]["min_lfa_cells"] = -1
            with self.assertRaises(UsageError):
                load_roster(_write_roster(tmpdir, bad_lfa))

    def test_roster_parses_optional_fleet_and_agent_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data = _make_setup_roster()
            data["fleet"]["setup"]["skills"] = [
                " google3/synth/team/skills/shared_writing/ ",
                "google3/synth/team/skills/common_ops",
            ]
            data["agents"][2]["skills"] = [
                "google3/synth/team/skills/common_ops/",
                "/google/src/files/head/depot/google3/synth/team/skills/worker_extra/",
            ]
            roster = load_roster(_write_roster(tmpdir, data))
            self.assertEqual(
                roster.fleet.setup.skills,
                (
                    "google3/synth/team/skills/shared_writing/",
                    "google3/synth/team/skills/common_ops",
                ),
            )
            worker = roster.select_agents(["worker-a"])[0]
            hub = roster.select_agents(["hub-one"])[0]
            self.assertEqual(
                worker.skills,
                (
                    "google3/synth/team/skills/common_ops/",
                    "/google/src/files/head/depot/google3/synth/team/skills/worker_extra/",
                ),
            )
            self.assertEqual(hub.skills, ())
            self.assertEqual(
                roster.merged_skills(worker),
                (
                    "google3/synth/team/skills/shared_writing",
                    "google3/synth/team/skills/common_ops",
                    "/google/src/files/head/depot/google3/synth/team/skills/worker_extra",
                ),
            )
            self.assertEqual(
                roster.merged_skills(hub),
                (
                    "google3/synth/team/skills/shared_writing",
                    "google3/synth/team/skills/common_ops",
                ),
            )

    def test_roster_rejects_non_list_or_non_string_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_fleet_skills = _make_setup_roster()
            bad_fleet_skills["fleet"]["setup"]["skills"] = "google3/synth/skills/foo"
            with self.assertRaises(UsageError):
                load_roster(_write_roster(tmpdir, bad_fleet_skills))

            bad_agent_skills = _make_setup_roster()
            bad_agent_skills["agents"][0]["skills"] = [123]
            with self.assertRaises(UsageError):
                load_roster(_write_roster(tmpdir, bad_agent_skills))

    def test_accessnow_url_passes_npuser_include_and_no_expiration(self) -> None:
        url = build_accessnow_url(
            "groupagent-synth-worker@example.test",
            ["%synth-agents.prod", "mdb/synth-cloud-access", "synth-agents"],
        )
        self.assertIn("child_type=npuser", url)
        self.assertIn("type=include", url)
        self.assertNotIn("expiration", url)
        self.assertIn("parents=synth-agents.prod,synth-cloud-access.prod", url)
        self.assertIn("children=groupagent-synth-worker.prod", url)
        self.assertEqual(build_accessnow_url("groupagent-synth-worker", []), "")

    def test_build_team_principals_walks_reporting_chain_and_hub_peers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            sub_hub = roster.select_agents(["sub-hub"])[0]
            groups, users = build_team_principals(sub_hub, roster)
            self.assertEqual(groups, ("synth-controllers", "synth-agents"))
            self.assertNotIn("synth-all", groups)
            self.assertIn("groupagent-synth-hub", users)
            self.assertIn("groupagent-synth-subhub", users)
            self.assertNotIn("groupagent-synth-worker", users)

    def test_normalize_bug_id(self) -> None:
        self.assertEqual(normalize_bug_id("b/12345", flag_name="--source-bug"), "12345")
        self.assertEqual(normalize_bug_id("B/999", flag_name="--crash-bug"), "999")
        self.assertIsNone(normalize_bug_id(None, flag_name="--source-bug"))
        with self.assertRaises(CommandValidationError):
            normalize_bug_id("not-a-bug", flag_name="--source-bug")


class OttoSetupSafetyAndDryRunTest(unittest.TestCase):
    """Tests human-only mutation guard and side-effect-free dry-run previews."""

    def test_agent_caller_blocked_on_live_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/groupagent-synth-worker\n",
                ),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_agent_uid,
            )
            args = _parse_setup_args(cmd, ["worker-a", "--roster", str(roster_path)])
            with self.assertRaises(CommandValidationError) as cm:
                cmd.execute(args, ctx)
            self.assertIn("Refusing to mutate", cm.exception.message)
            self.assertTrue(cm.exception.remediation)
            self.assertEqual(cm.exception.exit_code, 4)
            for call in factory.process_runner.calls:
                self.assertNotIn("create-identity", call.args)
                self.assertNotIn("membership", call.args)
                self.assertNotIn("/fake/blaze", call.args)

    def test_agent_caller_allowed_in_dry_run_with_zero_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/groupagent-synth-worker\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), returncode=1, stdout="Denied\n"),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="User not found\n"),
            )
            runner.register_prefix(
                ["/fake/stubby", "--proto2", "call", "blade:sso"],
                ProcessResult(
                    args=("/fake/stubby",),
                    stdout='oauth2_token: "tok_synthetic_dry_run"\n',
                ),
            )
            runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(args=("/fake/gcloud",), returncode=1, stderr="HTTPError 404: not found\n"),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )

            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_agent_uid,
            )
            args = _parse_setup_args(
                cmd, ["worker-a", "--roster", str(roster_path), "--dry-run", "--json"]
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            self.assertEqual(res.data["overall_status"], "dry_run")
            self.assertIn("child_type=npuser&type=include", res.data["accessnow_url"])
            self.assertNotIn("expiration", res.data["accessnow_url"])

            steps_by_name = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps_by_name["identity"]["status"], "would_run")
            self.assertEqual(steps_by_name["groups"]["status"], "would_run")
            self.assertEqual(steps_by_name["source_onboarding"]["status"], "manual")
            self.assertEqual(steps_by_name["gcs_folder"]["status"], "would_run")
            self.assertEqual(steps_by_name["deploy_otto"]["status"], "would_run")
            deploy_cmd = steps_by_name["deploy_otto"]["commands"][0]
            self.assertIn("--only_reply_when_mentioned=true", deploy_cmd)
            self.assertIn("--filter_by_gchat_notification_settings=true", deploy_cmd)
            self.assertNotIn("force_renew_capsule", deploy_cmd)
            self.assertNotIn("--add_custom_sidecar", deploy_cmd)

            # Verify zero mutating subprocesses ran and stdin was always closed.
            for call in runner.calls:
                self.assertEqual(call.input_text, "")
                self.assertNotIn("create-identity", call.args)
                self.assertNotIn("add", call.args)
                self.assertNotIn("create", call.args)
                self.assertNotIn("add-iam-policy-binding", call.args)
                self.assertNotIn("/fake/blaze", call.args)

    def test_non_controller_human_blocked_on_live_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/outsider\n",
                ),
            )
            factory.process_runner.register_prefix(
                ["/fake/aclcheck", "mdb/synth-controllers", "outsider"],
                ProcessResult(
                    args=("/fake/aclcheck",), returncode=1, stdout="outsider: Denied\n"
                ),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(cmd, ["worker-a", "--roster", str(roster_path)])
            with self.assertRaises(CommandValidationError) as cm:
                cmd.execute(args, ctx)
            self.assertIn("not active in controller group", cm.exception.message)
            self.assertTrue(cm.exception.remediation)


class OttoSetupLiveFlowTest(unittest.TestCase):
    """Tests idempotent live human provisioning stages end-to-end."""

    def test_live_create_identity_saves_state_and_waits_for_ganpati(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            state_file = Path(tmpdir) / "state.json"
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner

            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="Not found\n"),
            )
            runner.register_prefix(
                ["/fake/marina", "create-identity"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({"name": "operations/create-123"}),
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )

            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--state-file",
                    str(state_file),
                    "--json",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            self.assertEqual(res.data["overall_status"], "in_progress")
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "applied")
            self.assertEqual(steps["groups"]["status"], "wait")
            self.assertEqual(steps["gcs_folder"]["status"], "wait")
            self.assertEqual(len(steps["gcs_folder"]["commands"]), 2)
            self.assertIn("managed-folders create", steps["gcs_folder"]["commands"][0])
            self.assertIn("add-iam-policy-binding", steps["gcs_folder"]["commands"][1])
            self.assertEqual(steps["deploy_otto"]["status"], "wait")
            self.assertEqual(
                [c for c in runner.calls if c.args and c.args[0] == "/fake/gcloud"], []
            )
            saved = load_setup_state(state_file)
            self.assertEqual(saved["worker-a"]["operation"], "operations/create-123")

            create_calls = [c for c in runner.calls if "create-identity" in c.args]
            self.assertEqual(len(create_calls), 1)
            self.assertIn("--username-suffix=synth-worker", create_calls[0].args)
            self.assertIn("--group-name=%synth-controllers.prod", create_calls[0].args)

    def test_live_full_apply_with_groups_pdeio_gcs_memory_deploy_and_gerrit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            cloud_root, g3_dir = _make_fake_google3(tmpdir)
            state_file = Path(tmpdir) / "state.json"
            save_setup_state(
                state_file,
                {"worker-a": {"identity": "groupagent-synth-worker", "operation": "operations/op-done"}},
            )
            buganizer = FakeBuganizerService()
            buganizer.seed_issue(
                BuganizerIssue(
                    issue_id="777111",
                    title="Android source access for groupagent-synth-worker",
                    status="ASSIGNED",
                    component_id=999001,
                    assignee="reviewer-a",
                )
            )
            ctx, factory = _build_ctx(buganizer=buganizer)
            runner = factory.process_runner

            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )

            def _acl_handler(call: FakeProcessCall) -> ProcessResult:
                group = call.args[1]
                member = call.args[2]
                if member == "human-dev":
                    return ProcessResult(args=call.args, stdout=f"{member}: OK\n")
                if group == "mdb/synth-agents":
                    return ProcessResult(args=call.args, returncode=1, stdout=f"{member}: Denied\n")
                if group == "mdb/synth-cloud-access":
                    return ProcessResult(args=call.args, stdout=f"{member}: OK\n")
                if group == "mdb/synth-crash-api":
                    return ProcessResult(args=call.args, returncode=1, stdout=f"{member}: Denied\n")
                if group == "mdb/synth-build-cache":
                    return ProcessResult(args=call.args, returncode=1, stdout=f"{member}: Denied\n")
                if group in ("mdb/synth-source-access", "mdb/synth-build-api"):
                    return ProcessResult(args=call.args, returncode=1, stdout=f"{member}: Denied\n")
                return ProcessResult(args=call.args, stdout=f"{member}: OK\n")

            runner.register_prefix(["/fake/aclcheck"], _acl_handler)

            def _ganpati_handler(call: FakeProcessCall) -> ProcessResult:
                if "user" in call.args and "show" in call.args:
                    if "--id=groupagent-synth-hub.prod" in call.args:
                        return ProcessResult(args=call.args, stdout="Gaia ID: 100001\n")
                    return ProcessResult(args=call.args, stdout="Gaia ID: 200002\n")
                if "proposal" in call.args:
                    return ProcessResult(args=call.args, stdout="")
                if "ancestors" in call.args:
                    return ProcessResult(args=call.args, stdout="")
                if "membership" in call.args and "show" in call.args:
                    return ProcessResult(args=call.args, returncode=1, stderr="Not found\n")
                if "membership" in call.args and "add" in call.args:
                    return ProcessResult(args=call.args, stdout="Created Proposal 555001\n")
                return ProcessResult(args=call.args, stdout="")

            runner.register_prefix(["/fake/ganpati2"], _ganpati_handler)
            runner.register_prefix(
                ["/fake/gob-curl"],
                ProcessResult(args=("/fake/gob-curl",), stdout=')]}\'\n{"_account_id": 4242}\n'),
            )
            runner.register_prefix(
                ["/fake/agent_identity"],
                ProcessResult(
                    args=("/fake/agent_identity",),
                    stdout=json.dumps({"users": ["human-dev"]}),
                ),
            )
            runner.register_prefix(
                ["/fake/bash", "/fake/onboard_group_agent_identity.sh"],
                ProcessResult(args=("/fake/bash",), stdout="Onboarded ok\n"),
            )
            runner.register_prefix(
                ["/fake/gcloud", "config", "get-value", "account"],
                ProcessResult(args=("/fake/gcloud",), stdout="human-dev@example.test\n"),
            )
            runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(args=("/fake/gcloud",), stdout='{"name":"agents/worker-a/"}\n'),
            )
            runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "get-iam-policy"],
                ProcessResult(
                    args=("/fake/gcloud",),
                    stdout=json.dumps({
                        "bindings": [{
                            "role": "roles/storage.objectUser",
                            "members": ["user:groupagent-synth-worker@example.test"],
                        }]
                    }),
                ),
            )
            runner.register_prefix(
                ["/fake/stubby", "call", "blade:smith-memory-service-prod"],
                ProcessResult(args=("/fake/stubby",), stdout="cloned\n"),
            )
            runner.register_prefix(
                ["/fake/stubby", "call", "blade:prodtools-acl-checker-prod"],
                ProcessResult(
                    args=("/fake/stubby",),
                    stdout="has_propagated_addition: true\nfound_cells: 612\n",
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps([{
                        "deploymentId": "dep-worker-1",
                        "alias": "otto",
                        "identity": "groupagent-synth-worker",
                    }]),
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "get", "dep-worker-1", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({
                        "deploymentId": "dep-worker-1",
                        "identity": "groupagent-synth-worker",
                        "blueprintBinding": {
                            "userConfig": {
                                "audience": "CONTACTS_ONLY",
                                "customSidecars": [{"path": "/google/src/files/head/depot/google3/synth/existing"}],
                            }
                        },
                    }),
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "get-operation", "operations/op-done", "--json"],
                ProcessResult(args=("/fake/marina",), stdout=json.dumps({"done": True})),
            )
            runner.register_prefix(
                ["/fake/blaze"],
                ProcessResult(args=("/fake/blaze",), stdout="Updated ok\n"),
            )

            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
                cloud_root=cloud_root,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "workera",
                    "--roster",
                    str(roster_path),
                    "--crash-bug",
                    "b/888222",
                    "--clone-memory",
                    "--update-hub",
                    "--state-file",
                    str(state_file),
                    "--json",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "ok")
            self.assertEqual(steps["groups"]["status"], "applied")
            self.assertEqual(steps["source_onboarding"]["status"], "applied")
            self.assertEqual(steps["gcs_folder"]["status"], "ok")
            self.assertEqual(steps["clone_memory"]["status"], "applied")
            self.assertEqual(steps["deploy_otto"]["status"], "applied")
            self.assertTrue(steps["deploy_otto"]["data"]["attach_gerrit_sidecar"])

            # Completed Marina create-identity operation was cleaned from state file.
            self.assertEqual(load_setup_state(state_file), {})

            # Verify PDEIO script ran with --need-source --need-build-api --no-acloud --no-cloud-access.
            onboard_calls = [
                c for c in runner.calls if "/fake/onboard_group_agent_identity.sh" in c.args
            ]
            self.assertEqual(len(onboard_calls), 1)
            self.assertIn("--need-source", onboard_calls[0].args)
            self.assertIn("--need-build-api", onboard_calls[0].args)
            self.assertIn("--no-acloud", onboard_calls[0].args)
            self.assertIn("--no-cloud-access", onboard_calls[0].args)
            self.assertIn("777111", onboard_calls[0].args)

            # Verify CloneGroup used dynamically fetched Gaia IDs (zero hardcoded Gaia IDs).
            clone_calls = [c for c in runner.calls if "blade:smith-memory-service-prod" in c.args]
            self.assertEqual(len(clone_calls), 1)
            self.assertIn('parent: "users/200002"', clone_calls[0].args[-1])
            self.assertIn('source: "users/100001/groups/default"', clone_calls[0].args[-1])

            # Verify blueprint patch invocations (worker + hub update), no force_renew_capsule,
            # existing audience preserved, mention-only flags + gerrit sidecar passed.
            blaze_calls = [c for c in runner.calls if c.args[0] == "/fake/blaze"]
            self.assertEqual(len(blaze_calls), 2)
            self.assertEqual(Path(str(blaze_calls[0].cwd)), g3_dir)
            worker_args = blaze_calls[0].args
            self.assertIn("--identity=groupagent-synth-worker", worker_args)
            self.assertIn("--only_reply_when_mentioned=true", worker_args)
            self.assertIn("--filter_by_gchat_notification_settings=true", worker_args)
            self.assertIn(
                "--add_custom_sidecar=/google/src/files/head/depot/google3/synth/sidecars/gerrit",
                worker_args,
            )
            self.assertIn("--add_team_group=synth-controllers", worker_args)
            self.assertIn("--add_team_group=synth-agents", worker_args)
            self.assertNotIn("--add_team_group=synth-all", worker_args)
            self.assertNotIn("--default_audience=CONTACTS_ONLY", worker_args)
            self.assertFalse(any("force_renew" in a for a in worker_args))

            hub_args = blaze_calls[1].args
            self.assertIn("--identity=groupagent-synth-hub", hub_args)
            self.assertIn("--add_team_user=groupagent-synth-worker", hub_args)


class OttoSetupDeployEdgeCasesTest(unittest.TestCase):
    """Tests sub-hub mention_only=None preservation, Gerrit gating, and fallbacks."""

    def test_sub_hub_leaves_mention_policy_and_gchat_config_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            sub_hub = roster.select_agents(["sub-hub"])[0]
            ctx, factory = _build_ctx()
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )
            step, manuals = step_deploy_otto_settings(
                runner,
                _FAKE_TOOLS,
                roster,
                sub_hub,
                caller=SetupCaller(principal="human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=True, account_id="99", source="gob_curl"),
                identity_exists=True,
                options=SetupOptions(agent_selector="sub-hub", dry_run=True),
                state_path=Path(tmpdir) / "state.json",
            )
            self.assertEqual(step.status, "would_run")
            self.assertEqual(manuals, [])
            cmd_text = step.commands[0]
            self.assertNotIn("only_reply_when_mentioned", cmd_text)
            self.assertNotIn("filter_by_gchat_notification_settings", cmd_text)
            self.assertNotIn("add_forced_arm", cmd_text)
            self.assertIn("--default_audience=CONTACTS_ONLY", cmd_text)
            self.assertIn("--add_custom_sidecar=", cmd_text)

    def test_skips_gerrit_sidecar_when_already_attached(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            worker = roster.select_agents(["worker-a"])[0]
            ctx, factory = _build_ctx()
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps([{"deploymentId": "dep-1", "alias": "otto", "identity": worker.ldap}]),
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "get", "dep-1", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({
                        "deploymentId": "dep-1",
                        "identity": worker.ldap,
                        "blueprintBinding": {
                            "userConfig": {
                                "customSidecars": [
                                    {"path": "/google/src/files/head/depot/google3/synth/sidecars/gerrit"}
                                ]
                            }
                        },
                    }),
                ),
            )
            step, _ = step_deploy_otto_settings(
                runner,
                _FAKE_TOOLS,
                roster,
                worker,
                caller=SetupCaller(principal="human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=True, source="gob_curl"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                state_path=Path(tmpdir) / "state.json",
            )
            self.assertFalse(step.data["attach_gerrit_sidecar"])
            self.assertNotIn("--add_custom_sidecar", step.commands[0])
            self.assertIn("already present", step.detail or "")

    def test_stock_blueprint_fallback_emits_manual_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(
                _write_roster(tmpdir, _make_setup_roster(blueprint_patch_target=""))
            )
            worker = roster.select_agents(["worker-a"])[0]
            ctx, factory = _build_ctx()
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )
            step, manuals = step_deploy_otto_settings(
                runner,
                _FAKE_TOOLS,
                roster,
                worker,
                caller=SetupCaller(principal="human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=True, source="gob_curl"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=True, update_hub=True),
                state_path=Path(tmpdir) / "state.json",
            )
            self.assertIn(STOCK_DEPLOY_BLUEPRINT_TARGET, step.commands[0])
            self.assertNotIn("synth-all", step.commands[0])
            titles = [m.title for m in manuals]
            self.assertTrue(any("gchat_config" in t for t in titles))
            self.assertTrue(any("Gerrit watcher" in t for t in titles))
            self.assertTrue(any("parent hub" in t for t in titles))
            self.assertFalse(any("Otto skills" in t for t in titles))

    def test_build_patch_command_emits_deduped_add_skill_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data = _make_setup_roster()
            data["fleet"]["setup"]["skills"] = [
                "google3/synth/team/skills/shared_writing/",
                "google3/synth/team/skills/common_ops",
            ]
            data["agents"][2]["skills"] = [
                "google3/synth/team/skills/common_ops/",
                "/google/src/files/head/depot/google3/synth/team/skills/worker_only",
            ]
            roster = load_roster(_write_roster(tmpdir, data))
            worker = roster.select_agents(["worker-a"])[0]
            cmd, manuals = _build_patch_command(
                _FAKE_TOOLS,
                roster,
                worker,
                dep=None,
                attach_gerrit_sidecar=False,
                attach_setup_script=False,
                dry_run=True,
            )
            self.assertEqual(manuals, [])
            skill_flags = [arg for arg in cmd if arg.startswith("--add_skill=")]
            self.assertEqual(
                skill_flags,
                [
                    "--add_skill=google3/synth/team/skills/shared_writing",
                    "--add_skill=google3/synth/team/skills/common_ops",
                    "--add_skill=/google/src/files/head/depot/google3/synth/team/skills/worker_only",
                ],
            )

    def test_stock_blueprint_fallback_emits_manual_action_for_configured_skills(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data = _make_setup_roster(blueprint_patch_target="")
            data["fleet"]["setup"]["skills"] = ["google3/synth/team/skills/shared_writing"]
            data["agents"][2]["skills"] = ["google3/synth/team/skills/worker_only"]
            roster = load_roster(_write_roster(tmpdir, data))
            worker = roster.select_agents(["worker-a"])[0]
            cmd, manuals = _build_patch_command(
                _FAKE_TOOLS,
                roster,
                worker,
                dep=None,
                attach_gerrit_sidecar=False,
                attach_setup_script=False,
                dry_run=True,
            )
            self.assertIn(STOCK_DEPLOY_BLUEPRINT_TARGET, cmd)
            self.assertFalse(any(arg.startswith("--add_skill=") for arg in cmd))
            skill_actions = [m for m in manuals if m.title == "Attach Otto skills"]
            self.assertEqual(len(skill_actions), 1)
            self.assertIn("google3/synth/team/skills/shared_writing", skill_actions[0].summary)
            self.assertIn("google3/synth/team/skills/worker_only", skill_actions[0].summary)
            self.assertIn("update_mask=['skills']", skill_actions[0].summary)

    def test_gcs_403_returns_manual_action_with_copy_paste_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                lambda call: ProcessResult(
                    args=call.args, stdout=f"{call.args[2]}: OK\n"
                ),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(args=("/fake/ganpati2",), stdout="Gaia ID: 123\n"),
            )
            runner.register_prefix(
                ["/fake/gob-curl"],
                ProcessResult(args=("/fake/gob-curl",), stdout=')]}\'\n{"_account_id": 9}\n'),
            )
            runner.register_prefix(
                ["/fake/agent_identity"],
                ProcessResult(
                    args=("/fake/agent_identity",),
                    stdout=json.dumps({"users": ["human-dev"]}),
                ),
            )
            runner.register_prefix(
                ["/fake/gcloud", "config", "get-value", "account"],
                ProcessResult(args=("/fake/gcloud",), stdout="human-dev@example.test\n"),
            )
            runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(
                    args=("/fake/gcloud",),
                    returncode=1,
                    stderr="HTTPError 403: PERMISSION_DENIED\n",
                ),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd, ["worker-a", "--roster", str(roster_path), "--skip-deploy", "--json"]
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["gcs_folder"]["status"], "manual")
            self.assertTrue(
                any("managed-folders create" in c for c in steps["gcs_folder"]["commands"])
            )
            self.assertTrue(
                any("add-iam-policy-binding" in c for c in steps["gcs_folder"]["commands"])
            )

    def test_dispatcher_routes_otto_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            for argv in (
                ["--json", "otto", "setup", "worker-a", "--roster", str(roster_path), "--dry-run"],
                ["otto", "setup", "worker-a", "--roster", str(roster_path), "--dry-run", "--json"],
            ):
                root = argparse.ArgumentParser(prog="emu-dev-cli")
                root.add_argument("--json", action="store_true", default=False)
                sub = root.add_subparsers(dest="command")
                otto_parser.register_parser(sub)
                parsed = root.parse_args(argv)
                self.assertEqual(parsed.command, "otto")
                self.assertEqual(parsed.otto_cmd, "setup")
                self.assertTrue(parsed.json, f"args.json clobbered for argv={argv}")

                ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
                runner = factory.process_runner
                runner.register_prefix(
                    ["/fake/loas_check"],
                    ProcessResult(
                        args=("/fake/loas_check",),
                        stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                    ),
                )
                runner.register_prefix(
                    ["/fake/aclcheck"],
                    ProcessResult(args=("/fake/aclcheck",), returncode=1, stdout="Denied\n"),
                )
                runner.register_prefix(
                    ["/fake/ganpati2", "--deadline=30", "user", "show"],
                    ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="User not found\n"),
                )
                runner.register_prefix(
                    ["/fake/stubby", "--proto2", "call", "blade:sso"],
                    ProcessResult(
                        args=("/fake/stubby",),
                        stdout='oauth2_token: "tok_synthetic_disp"\n',
                    ),
                )
                runner.register_prefix(
                    ["/fake/gcloud", "storage", "managed-folders", "describe"],
                    ProcessResult(args=("/fake/gcloud",), returncode=1, stderr="HTTPError 404: not found\n"),
                )
                runner.register_prefix(
                    ["/fake/marina", "list", "--json"],
                    ProcessResult(args=("/fake/marina",), stdout="null\n"),
                )
                parsed._command_instance = OttoSetupCommand(
                    tool_paths=_FAKE_TOOLS,
                    environ={"HOME": tmpdir},
                    uid_provider=_human_uid,
                )
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                dispatcher = CliDispatcher(
                    renderer=OutputRenderer(stdout=out_buf, stderr=err_buf)
                )
                rc = dispatcher.dispatch(parsed, ctx=ctx, cli_args=argv)
                self.assertEqual(rc, 0, err_buf.getvalue())
                emitted = json.loads(out_buf.getvalue())
                self.assertEqual(emitted["overall_status"], "dry_run")
                self.assertEqual(emitted["agent"]["id"], "worker-a")

    def test_no_internal_identifiers_in_setup_sources(self) -> None:
        import re

        otto_dir = Path(_SRC_DIR) / "commands" / "otto"
        forbidden_patterns = (
            re.compile(r"groupagent-[a-z0-9]+-[a-z0-9]+"),
            re.compile(r"\bgo/[a-z0-9-]+"),
            re.compile(r"mdb/[a-z0-9_-]{4,}"),
            re.compile(r"\b[0-9]{7,}\b"),
        )
        for path in sorted(otto_dir.glob("setup_*.py")):
            text = path.read_text(encoding="utf-8")
            for pattern in forbidden_patterns:
                match = pattern.search(text)
                self.assertIsNone(
                    match,
                    f"Hardcoded internal-looking token {match.group(0) if match else ''} in {path.name}",
                )

    def test_wait_for_ganpati_and_wait_for_lfa_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            cloud_root, _ = _make_fake_google3(tmpdir)
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            sleeps: list[float] = []

            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                lambda call: ProcessResult(
                    args=call.args, stdout=f"{call.args[2]}: OK\n"
                ),
            )
            ganpati_calls = {"n": 0}

            def _ganpati_wait_handler(call: FakeProcessCall) -> ProcessResult:
                if "user" in call.args and "show" in call.args:
                    ganpati_calls["n"] += 1
                    if ganpati_calls["n"] <= 2:
                        return ProcessResult(args=call.args, returncode=1, stderr="Not found\n")
                    return ProcessResult(args=call.args, stdout="Gaia ID: 404040\n")
                return ProcessResult(args=call.args, stdout="")

            runner.register_prefix(["/fake/ganpati2"], _ganpati_wait_handler)
            runner.register_prefix(
                ["/fake/marina", "create-identity"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({"name": "operations/op-wait"}),
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )
            runner.register_prefix(
                ["/fake/marina", "get-operation", "operations/op-wait", "--json"],
                ProcessResult(args=("/fake/marina",), stdout=json.dumps({"done": True})),
            )
            lfa_calls = {"n": 0}

            def _lfa_handler(call: FakeProcessCall) -> ProcessResult:
                lfa_calls["n"] += 1
                if lfa_calls["n"] == 1:
                    return ProcessResult(
                        args=call.args, stdout="has_propagated_addition: false\nfound_cells: 120\n"
                    )
                return ProcessResult(
                    args=call.args, stdout="has_propagated_addition: true\nfound_cells: 600\n"
                )

            runner.register_prefix(
                ["/fake/stubby", "call", "blade:prodtools-acl-checker-prod"],
                _lfa_handler,
            )
            runner.register_prefix(
                ["/fake/gob-curl"],
                ProcessResult(args=("/fake/gob-curl",), stdout="Not found\n"),
            )
            runner.register_prefix(
                ["/fake/agent_identity"],
                ProcessResult(
                    args=("/fake/agent_identity",),
                    stdout=json.dumps({"users": ["human-dev"]}),
                ),
            )
            runner.register_prefix(
                ["/fake/blaze"],
                ProcessResult(args=("/fake/blaze",), stdout="Deployed\n"),
            )

            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
                cloud_root=cloud_root,
                sleep_fn=sleeps.append,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--skip-gcs",
                    "--wait-for-ganpati",
                    "--wait-for-lfa",
                    "--json",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "applied")
            self.assertEqual(steps["deploy_otto"]["status"], "applied")
            self.assertGreaterEqual(len(sleeps), 2)

    def test_clone_memory_already_exists_and_custom_identity_manual(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="Not found\n"),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                ["custom-id", "--roster", str(roster_path), "--skip-gcs", "--skip-deploy", "--json"],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "manual")
            self.assertIn("does not start with 'groupagent-'", steps["identity"]["summary"])

    def test_propagating_2pc_and_missing_crash_bug_emit_manual_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_data = _make_setup_roster(max_workers_per_hub=1)
            roster_data["agents"].append({
                "id": "worker-b",
                "name": "Worker B",
                "ldap": "groupagent-synth-worker-b",
                "role": "worker",
                "hub": "hub-one",
                "reports_to": "hub-one",
                "pod": "Core",
                "lane": "Extra",
                "stewards": ["lead-a"],
                "mention_only": True,
                "required_access": ["team_group", "source"],
                "gcs_folder": "agents/worker-b/",
            })
            roster_path = _write_roster(tmpdir, roster_data)
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )

            def _acl_handler(call: FakeProcessCall) -> ProcessResult:
                if call.args[2] == "human-dev":
                    return ProcessResult(args=call.args, stdout="human-dev: OK\n")
                return ProcessResult(args=call.args, returncode=1, stdout=f"{call.args[2]}: Denied\n")

            runner.register_prefix(["/fake/aclcheck"], _acl_handler)

            def _ganpati_handler(call: FakeProcessCall) -> ProcessResult:
                if "user" in call.args and "show" in call.args:
                    return ProcessResult(args=call.args, stdout="Gaia ID: 500001\n")
                if "proposal" in call.args:
                    return ProcessResult(
                        args=call.args,
                        stdout=(
                            "ID: 901234\n"
                            "State: PROPOSED\n"
                            "Details: Add groupagent-synth-worker.prod to %synth-agents.prod\n"
                        ),
                    )
                if "ancestors" in call.args:
                    return ProcessResult(args=call.args, stdout="")
                if "membership" in call.args and "show" in call.args:
                    return ProcessResult(args=call.args, returncode=1, stderr="Not found\n")
                if "membership" in call.args and "add" in call.args:
                    return ProcessResult(args=call.args, stdout="Created Proposal 901235\n")
                return ProcessResult(args=call.args, stdout="")

            runner.register_prefix(["/fake/ganpati2"], _ganpati_handler)
            runner.register_prefix(
                ["/fake/gob-curl"],
                ProcessResult(args=("/fake/gob-curl",), stdout="Not found\n"),
            )
            runner.register_prefix(
                ["/fake/agent_identity"],
                ProcessResult(
                    args=("/fake/agent_identity",),
                    stdout=json.dumps({"users": ["bad-controller"]}),
                ),
            )
            runner.register_prefix(
                ["/fake/stubby", "call", "blade:smith-memory-service-prod"],
                ProcessResult(
                    args=("/fake/stubby",),
                    returncode=1,
                    stderr="ALREADY_EXISTS: default memory group exists\n",
                ),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--skip-gcs",
                    "--skip-deploy",
                    "--clone-memory",
                    "--json",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["clone_memory"]["status"], "ok")
            self.assertEqual(steps["source_onboarding"]["status"], "manual")
            self.assertIn("exceeds cap", steps["source_onboarding"]["summary"])
            self.assertIn("bad-controller", steps["source_onboarding"]["summary"])
            titles = [m["title"] for m in res.data["manual_actions"]]
            self.assertTrue(any("2PC" in t for t in titles))
            self.assertTrue(any("Crash access" in t for t in titles))
            self.assertTrue(any("Build cache" in t for t in titles))
            self.assertTrue(any("source-access form" in t for t in titles))
            self.assertTrue(any("identities documentation" in t for t in titles))


class OttoSetupReviewRegressionsTest(unittest.TestCase):
    """Regression tests covering edge cases, safety, redaction, and Unicode paths."""

    def test_upfront_validation_rejects_bad_state_before_marina_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            bad_state = Path(tmpdir) / "corrupt.json"
            bad_state.write_text("{not valid json", encoding="utf-8")
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            factory.process_runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--state-file",
                    str(bad_state),
                ],
            )
            with self.assertRaises(UsageError) as cm:
                cmd.execute(args, ctx)
            self.assertIn("Failed to read Otto setup state", cm.exception.message)
            for call in factory.process_runner.calls:
                self.assertNotIn("create-identity", call.args)

            # Also validate --clone-memory-from and --google3-dir upfront.
            args_bad_mem = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--clone-memory-from",
                    "nonexistent-agent",
                    "--dry-run",
                ],
            )
            with self.assertRaises(CommandValidationError):
                cmd.execute(args_bad_mem, ctx)

            args_bad_g3 = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--google3-dir",
                    tmpdir,
                    "--dry-run",
                ],
            )
            with self.assertRaises(UsageError):
                cmd.execute(args_bad_g3, ctx)

    def test_wait_for_ganpati_skips_polling_on_manual_and_error_stops_fabrication(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            sleeps: list[float] = []
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(
                    args=("/fake/ganpati2",), returncode=1, stderr="User not found\n"
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
                sleep_fn=sleeps.append,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "custom-id",
                    "--roster",
                    str(roster_path),
                    "--wait-for-ganpati",
                    "--skip-gcs",
                    "--skip-deploy",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok)
            self.assertEqual(sleeps, [])
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "manual")
            self.assertNotIn("ganpati_wait", steps)

            # Identity probe RPC error -> downstream Ganpati-dependent steps skipped.
            ctx2, factory2 = _build_ctx(buganizer=FakeBuganizerService())
            factory2.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            factory2.process_runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            factory2.process_runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(
                    args=("/fake/ganpati2",),
                    returncode=1,
                    stderr="DEADLINE_EXCEEDED: Authorization: Bearer " + "ya" + "29.synthetic_secret_tok\n",
                ),
            )
            # Identity probe RPC error (even live without --skip-gcs) -> all 5 downstream steps
            # skipped in canonical order without invoking gcloud.
            args_err = _parse_setup_args(
                cmd,
                ["worker-a", "--roster", str(roster_path)],
            )
            res_err = cmd.execute(args_err, ctx2)
            self.assertFalse(res_err.ok)
            self.assertEqual(
                [s["step"] for s in res_err.data["steps"]],
                [
                    "identity",
                    "groups",
                    "source_onboarding",
                    "gcs_folder",
                    "clone_memory",
                    "deploy_otto",
                ],
            )
            err_steps = {s["step"]: s for s in res_err.data["steps"]}
            self.assertEqual(err_steps["identity"]["status"], "error")
            for skipped_name in (
                "groups",
                "source_onboarding",
                "gcs_folder",
                "clone_memory",
                "deploy_otto",
            ):
                self.assertEqual(err_steps[skipped_name]["status"], "skipped")
            self.assertEqual(
                [
                    c
                    for c in factory2.process_runner.calls
                    if c.args and c.args[0] == "/fake/gcloud"
                ],
                [],
            )
            self.assertEqual(find_secret_leaks(json.dumps(res_err.data)), [])

    def test_sudo_uid_blocks_role_agent_and_fails_closed_for_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(args=("/fake/loas_check",), returncode=1, stdout=""),
            )
            # SUDO_UID + role-agent kernel username -> still blocked as role agent.
            cmd_agent = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir, "SUDO_UID": "1000"},
                uid_provider=_agent_uid,
            )
            args = _parse_setup_args(cmd_agent, ["worker-a", "--roster", str(roster_path)])
            with self.assertRaises(CommandValidationError) as cm_agent:
                cmd_agent.execute(args, ctx)
            self.assertIn("Refusing to mutate Otto setup as role agent", cm_agent.exception.message)

            # SUDO_UID + human username -> fails closed on unverified host principal.
            cmd_sudo = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir, "SUDO_UID": "1000"},
                uid_provider=_human_uid,
            )
            with self.assertRaises(CommandValidationError) as cm_sudo:
                cmd_sudo.execute(args, ctx)
            self.assertIn("verified human host principal", cm_sudo.exception.message)

    def test_identity_prereq_aclcheck_error_returns_error_not_manual(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck", "mdb/synth-controllers"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            runner.register_prefix(
                ["/fake/aclcheck", "mdb/synth-marina-allowlist"],
                ProcessResult(
                    args=("/fake/aclcheck",),
                    returncode=1,
                    stderr="RPC timeout connecting to aclserver\n",
                ),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(
                    args=("/fake/ganpati2",), returncode=1, stderr="User not found\n"
                ),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                ["worker-a", "--roster", str(roster_path), "--skip-gcs", "--skip-deploy"],
            )
            res = cmd.execute(args, ctx)
            self.assertFalse(res.ok)
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "error")
            self.assertIn("prerequisites", steps["identity"]["summary"])

    def test_deploy_filters_terminal_deployments_surfaces_errors_and_allow_unauthorized(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            agent = roster.select_agents(["worker-a"])[0]
            state_path = Path(tmpdir) / "state.json"

            # 1. STOPPED deployment ignored -> audience & gerrit sidecar included!
            ctx, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps([
                        {
                            "deploymentId": "dep-stopped",
                            "identity": "groupagent-synth-worker",
                            "alias": "otto",
                            "status": "DEPLOYMENT_STATUS_STOPPED",
                        }
                    ]),
                ),
            )
            step, _ = step_deploy_otto_settings(
                factory.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=True, account_id="12", source="gerrit"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                state_path=state_path,
            )
            self.assertEqual(step.status, "would_run")
            self.assertIn("--default_audience=CONTACTS_ONLY", step.commands[0])
            self.assertIn(
                "--add_custom_sidecar=/google/src/files/head/depot/google3/synth/sidecars/gerrit",
                step.commands[0],
            )

            # 2. Active deployment with trailing '/' sidecar & allowUnauthorized -> both omitted.
            ctx2, factory2 = _build_ctx()
            factory2.process_runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps([
                        {
                            "deploymentId": "dep-run",
                            "identity": "groupagent-synth-worker",
                            "alias": "otto",
                            "status": "DEPLOYMENT_STATUS_RUNNING",
                        }
                    ]),
                ),
            )
            factory2.process_runner.register_prefix(
                ["/fake/marina", "get", "dep-run", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({
                        "deploymentId": "dep-run",
                        "status": "DEPLOYMENT_STATUS_RUNNING",
                        "blueprintBinding": {
                            "userConfig": {
                                "allowUnauthorized": True,
                                "customSidecars": [
                                    {"path": "/google/src/files/head/depot/google3/synth/sidecars/gerrit/"}
                                ],
                            }
                        },
                    }),
                ),
            )
            step2, _ = step_deploy_otto_settings(
                factory2.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=True, account_id="12", source="gerrit"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                state_path=state_path,
            )
            self.assertEqual(step2.status, "would_run")
            self.assertNotIn("--default_audience=CONTACTS_ONLY", step2.commands[0])
            self.assertNotIn("--add_custom_sidecar", step2.commands[0])

            # 3. marina list RPC failure surfaced as error (not silently ignored).
            ctx3, factory3 = _build_ctx()
            factory3.process_runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=1,
                    stderr="RPC UNAVAILABLE Authorization: Bearer " + "ya" + "29.synthetic_marina_secret\n",
                ),
            )
            step3, _ = step_deploy_otto_settings(
                factory3.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=True, account_id="12", source="gerrit"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                state_path=state_path,
            )
            self.assertEqual(step3.status, "error")
            self.assertEqual(find_secret_leaks(step3.detail or ""), [])

            # 4. blaze run failure extracts ERROR: line instead of leading Loading: line.
            cloud_root, _ = _make_fake_google3(tmpdir)
            ctx4, factory4 = _build_ctx()
            factory4.process_runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="null\n"),
            )
            factory4.process_runner.register_prefix(
                ["/fake/stubby", "call", "blade:prodtools-acl-checker-prod"],
                ProcessResult(args=("/fake/stubby",), stdout="has_propagated_addition: true\n"),
            )
            factory4.process_runner.register_prefix(
                ["/fake/blaze"],
                ProcessResult(
                    args=("/fake/blaze",),
                    returncode=1,
                    stderr="Loading: 0 packages loaded\nERROR: invalid flag Authorization: Bearer " + "ya" + "29.synthetic_blaze_tok\n",
                ),
            )
            step4, _ = step_deploy_otto_settings(
                factory4.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=False, source="gerrit"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=False),
                state_path=state_path,
                cloud_root=cloud_root,
            )
            self.assertEqual(step4.status, "error")
            self.assertIn("ERROR: invalid flag", step4.detail or "")
            self.assertEqual(find_secret_leaks(step4.detail or ""), [])

    def test_gcs_not_found_word_boundary_iam_errors_conditions_and_403_commands(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            agent = roster.select_agents(["worker-a"])[0]

            # 1. HTTP 500 with request_id=140499 is NOT treated as 404.
            ctx, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/stubby", "--proto2", "call", "blade:sso"],
                ProcessResult(args=("/fake/stubby",), stdout='oauth2_token: "tok_g"\n'),
            )
            factory.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(
                    args=("/fake/gcloud",),
                    returncode=1,
                    stderr="HTTPError 500: backend error request_id=140499\n",
                ),
            )
            step, _ = step_setup_gcs_folder(
                factory.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                base_env={"HOME": tmpdir},
            )
            self.assertEqual(step.status, "error")

            # 2. Non-403 get-iam-policy failure in dry-run returns error (not would_run).
            ctx2, factory2 = _build_ctx()
            factory2.process_runner.register_prefix(
                ["/fake/stubby", "--proto2", "call", "blade:sso"],
                ProcessResult(args=("/fake/stubby",), stdout='oauth2_token: "tok_g"\n'),
            )
            factory2.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(args=("/fake/gcloud",), stdout="{}\n"),
            )
            factory2.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "get-iam-policy"],
                ProcessResult(
                    args=("/fake/gcloud",), returncode=1, stderr="HTTPError 503: timeout\n"
                ),
            )
            step2, _ = step_setup_gcs_folder(
                factory2.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                base_env={"HOME": tmpdir},
            )
            self.assertEqual(step2.status, "error")

            # 3. Conditional IAM binding is NOT treated as unconditional grant; 403 bind emits only IAM cmd.
            ctx3, factory3 = _build_ctx()
            factory3.process_runner.register_prefix(
                ["/fake/stubby", "--proto2", "call", "blade:sso"],
                ProcessResult(args=("/fake/stubby",), stdout='oauth2_token: "tok_g"\n'),
            )
            factory3.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(args=("/fake/gcloud",), stdout="{}\n"),
            )
            factory3.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "get-iam-policy"],
                ProcessResult(
                    args=("/fake/gcloud",),
                    stdout=json.dumps({
                        "bindings": [{
                            "role": "roles/storage.objectUser",
                            "members": ["user:groupagent-synth-worker@example.test"],
                            "condition": {"title": "temp", "expression": "false"},
                        }]
                    }),
                ),
            )
            factory3.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "add-iam-policy-binding"],
                ProcessResult(
                    args=("/fake/gcloud",), returncode=1, stderr="HTTPError 403: denied\n"
                ),
            )
            step3, actions3 = step_setup_gcs_folder(
                factory3.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                options=SetupOptions(agent_selector="worker-a", dry_run=False),
                base_env={"HOME": tmpdir},
            )
            self.assertEqual(step3.status, "manual")
            self.assertEqual(len(step3.commands), 1)
            self.assertIn("add-iam-policy-binding", step3.commands[0])
            self.assertNotIn("create", step3.commands[0])
            self.assertEqual(len(actions3[0].commands), 1)

    def test_groups_legacy_roster_no_source_overlap_and_accessnow_excludes_applied(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            raw = _make_setup_roster()
            # Simulate legacy roster without explicit `provisioning` on `source`.
            for spec in raw["fleet"]["access"]:
                if spec["id"] == "source":
                    spec.pop("provisioning", None)
            roster = load_roster(_write_roster(tmpdir, raw))
            agent = roster.select_agents(["worker-a"])[0]
            snapshot = AccessSnapshot(
                access_by_id={
                    "team_group": AccessProbeResult(
                        "team_group", "Team agents", "synth-agents", True, STATE_MISSING, "Denied"
                    ),
                    "cloud_access": AccessProbeResult(
                        "cloud_access", "Cloud access", "synth-cloud", True, STATE_MISSING, "Denied"
                    ),
                    "source": AccessProbeResult(
                        "source", "Source", "synth-source", True, STATE_MISSING, "Denied"
                    ),
                },
                gerrit=GerritAccountStatus(exists=False, source="gerrit"),
                ticket=None,
                ticket_error=None,
                controllers=None,
                hub_source_workers=("worker-a",),
            )
            ctx, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/ganpati2", "--deadline=60", "membership", "add"],
                ProcessResult(
                    args=("/fake/ganpati2",), stdout="Proposal 111222 created.\n"
                ),
            )
            step, manuals, batch_url = step_propose_groups(
                factory.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                snapshot=snapshot,
                options=SetupOptions(agent_selector="worker-a", dry_run=False),
                identity_exists=True,
            )
            self.assertEqual(step.status, "applied")
            self.assertNotIn("source", step.data["groups"])
            # Applied groups must NOT be duplicated in the AccessNow batch URL,
            # while manual groups remain included.
            self.assertNotIn("synth-agents.prod", batch_url)
            self.assertNotIn("synth-cloud.prod", batch_url)
            self.assertIn("synth-crash-api.prod", batch_url)
            self.assertIn("synth-build-cache.prod", batch_url)
            self.assertTrue(any("Approve 2PC proposal" in m.title for m in manuals))

            # In dry-run, 2pc manual action STILL gets Approve 2PC proposal title.
            _, dry_manuals, dry_url = step_propose_groups(
                factory.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                snapshot=snapshot,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                identity_exists=True,
            )
            self.assertTrue(any("Approve 2PC proposal" in m.title for m in dry_manuals))
            self.assertIn("synth-agents.prod", dry_url)

    def test_source_onboarding_propagating_wait_probe_errors_and_empty_gerrit_host(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            raw = _make_setup_roster()
            roster = load_roster(_write_roster(tmpdir, raw))
            agent = roster.select_agents(["worker-a"])[0]
            ctx, factory = _build_ctx()

            # 1. Gerrit ready + PDEIO groups propagating -> wait with proposal URLs (no rerun!).
            snap_prop = AccessSnapshot(
                access_by_id={
                    "source": AccessProbeResult(
                        "source",
                        "Source",
                        "synth-source",
                        True,
                        STATE_PROPAGATING,
                        "Denied",
                        proposal_url="https://ganpati2.corp.google.com/proposal/77",
                    ),
                    "build_api": AccessProbeResult(
                        "build_api", "Build API", "synth-build", True, STATE_SERVING, "OK"
                    ),
                },
                gerrit=GerritAccountStatus(exists=True, account_id="10", source="gerrit"),
                ticket=None,
                ticket_error=None,
                controllers=None,
                hub_source_workers=("worker-a",),
            )
            step_prop, _ = step_source_onboarding(
                factory.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                snapshot=snap_prop,
                options=SetupOptions(agent_selector="worker-a", source_bug="555"),
                identity_exists=True,
            )
            self.assertEqual(step_prop.status, "wait")
            self.assertIn("https://ganpati2.corp.google.com/proposal/77", step_prop.urls)
            self.assertEqual(factory.process_runner.calls, [])

            # 2. Probe error -> error (not silent fallback).
            snap_err = AccessSnapshot(
                access_by_id={
                    "source": AccessProbeResult(
                        "source", "Source", "synth-source", True, STATE_ERROR, "Error", detail="timeout"
                    ),
                    "build_api": AccessProbeResult(
                        "build_api", "Build API", "synth-build", True, STATE_SERVING, "OK"
                    ),
                },
                gerrit=GerritAccountStatus(exists=None, source="gerrit", error="503"),
                ticket=None,
                ticket_error=None,
                controllers=None,
                hub_source_workers=("worker-a",),
            )
            step_err, _ = step_source_onboarding(
                factory.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                snapshot=snap_err,
                options=SetupOptions(agent_selector="worker-a"),
                identity_exists=True,
            )
            self.assertEqual(step_err.status, "error")

            # 3. Empty gerrit_host + all serving -> ok.
            raw["fleet"]["source_access"]["gerrit_host"] = ""
            roster_no_gerrit = load_roster(_write_roster(tmpdir, raw))
            agent_ng = roster_no_gerrit.select_agents(["worker-a"])[0]
            snap_ok = AccessSnapshot(
                access_by_id={
                    "source": AccessProbeResult(
                        "source", "Source", "synth-source", True, STATE_SERVING, "OK"
                    ),
                    "build_api": AccessProbeResult(
                        "build_api", "Build API", "synth-build", True, STATE_SERVING, "OK"
                    ),
                },
                gerrit=GerritAccountStatus(exists=None, source="unconfigured"),
                ticket=None,
                ticket_error=None,
                controllers=None,
                hub_source_workers=("worker-a",),
            )
            step_ok, _ = step_source_onboarding(
                factory.process_runner,
                _FAKE_TOOLS,
                roster_no_gerrit,
                agent_ng,
                snapshot=snap_ok,
                options=SetupOptions(agent_selector="worker-a"),
                identity_exists=True,
            )
            self.assertEqual(step_ok.status, "ok")

    def test_state_file_tmp_suffix_atomic_and_expired_marina_op_auto_cleared(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "otto_state.tmp"
            save_setup_state(
                state_path,
                {"worker-a": {"identity": "groupagent-synth-worker-a", "operation": "ops/old-14d"}},
            )
            raw_bytes = state_path.read_bytes()
            self.assertNotIn(b"\r\n", raw_bytes)
            self.assertEqual(load_setup_state(state_path)["worker-a"]["operation"], "ops/old-14d")

            # Expired NOT_FOUND op with Ganpati + LFA ready -> cleared and unblocked.
            ctx, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/marina", "get-operation", "ops/old-14d"],
                ProcessResult(
                    args=("/fake/marina",), returncode=1, stderr="NOT_FOUND: operation expired\n"
                ),
            )
            done, _, err = check_marina_operation(
                factory.process_runner,
                _FAKE_TOOLS,
                state_path,
                "worker-a",
                dry_run=False,
                ganpati_and_lfa_ready=True,
            )
            self.assertTrue(done)
            self.assertIsNone(err)
            self.assertNotIn("worker-a", load_setup_state(state_path))

            # Non-NOT_FOUND error includes state_path remediation.
            save_setup_state(
                state_path,
                {"worker-a": {"identity": "groupagent-synth-worker-a", "operation": "ops/err-1"}},
            )
            ctx2, factory2 = _build_ctx()
            factory2.process_runner.register_prefix(
                ["/fake/marina", "get-operation", "ops/err-1"],
                ProcessResult(
                    args=("/fake/marina",), returncode=1, stderr="UNAVAILABLE: rpc error\n"
                ),
            )
            done2, _, err2 = check_marina_operation(
                factory2.process_runner,
                _FAKE_TOOLS,
                state_path,
                "worker-a",
                dry_run=False,
                ganpati_and_lfa_ready=True,
            )
            self.assertFalse(done2)
            self.assertIn(str(state_path), err2 or "")
            self.assertIn("--state-file", err2 or "")

    def test_unicode_utf8_paths_and_display_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            uni_dir = Path(tmpdir) / "café_日本語"
            uni_dir.mkdir(parents=True, exist_ok=True)
            raw = _make_setup_roster()
            for entry in raw["agents"]:
                if entry["id"] == "worker-a":
                    entry["name"] = "Wörker — Émulateur"
            roster_path = _write_roster(str(uni_dir), raw)
            state_path = uni_dir / "état_setup.json"
            g3_dir = uni_dir / "ws_日本語" / "google3"
            (g3_dir / OTTO_BUILD_RELPATH).parent.mkdir(parents=True, exist_ok=True)
            (g3_dir / OTTO_BUILD_RELPATH).write_text("# test\n", encoding="utf-8")

            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="User not found\n"),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": str(uni_dir)},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--state-file",
                    str(state_path),
                    "--google3-dir",
                    str(g3_dir),
                    "--skip-gcs",
                    "--dry-run",
                    "--json",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            self.assertEqual(res.data["agent"]["name"], "Wörker — Émulateur")
            self.assertIn("Wörker — Émulateur", res.data["markdown_table"])

    def test_gcs_identity_wait_live_create_and_malformed_iam_policy_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            agent = roster.select_agents(["worker-a"])[0]

            # 1. Live mode with identity_exists=False waits without calling gcloud.
            _, factory_wait = _build_ctx()
            step_wait, manuals_wait = step_setup_gcs_folder(
                factory_wait.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                options=SetupOptions(agent_selector="worker-a", dry_run=False),
                identity_exists=False,
                base_env={"HOME": tmpdir},
            )
            self.assertEqual(step_wait.status, "wait")
            self.assertEqual(manuals_wait, [])
            self.assertEqual(len(step_wait.commands), 2)
            self.assertIn("managed-folders create", step_wait.commands[0])
            self.assertIn("add-iam-policy-binding", step_wait.commands[1])
            self.assertEqual(factory_wait.process_runner.calls, [])

            # 2. Dry-run with identity_exists=False still previews via read-only describe.
            _, factory_dry = _build_ctx()
            factory_dry.process_runner.register_prefix(
                ["/fake/stubby", "--proto2", "call", "blade:sso"],
                ProcessResult(args=("/fake/stubby",), stdout='oauth2_token: "tok_g"\n'),
            )
            factory_dry.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(
                    args=("/fake/gcloud",), returncode=1, stderr="404 Not Found\n"
                ),
            )
            step_dry, _ = step_setup_gcs_folder(
                factory_dry.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                identity_exists=False,
                base_env={"HOME": tmpdir},
            )
            self.assertEqual(step_dry.status, "would_run")

            # 3. Live mode with identity_exists=True creates missing folder and binds IAM.
            _, factory_live = _build_ctx()
            factory_live.process_runner.register_prefix(
                ["/fake/gcloud", "config", "get-value", "account"],
                ProcessResult(args=("/fake/gcloud",), stdout="human-dev@example.test\n"),
            )
            factory_live.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(
                    args=("/fake/gcloud",), returncode=1, stderr="404 Not Found\n"
                ),
            )
            factory_live.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "create"],
                ProcessResult(args=("/fake/gcloud",), stdout="Created\n"),
            )
            factory_live.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "add-iam-policy-binding"],
                ProcessResult(args=("/fake/gcloud",), stdout="Updated\n"),
            )
            step_live, _ = step_setup_gcs_folder(
                factory_live.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                options=SetupOptions(agent_selector="worker-a", dry_run=False),
                identity_exists=True,
                base_env={"HOME": tmpdir},
            )
            self.assertEqual(step_live.status, "applied")
            self.assertEqual(len(step_live.commands), 2)

            # 4. Malformed get-iam-policy JSON returns error even in dry-run.
            for bad_stdout in ("{not valid json", "[]", '{"bindings": "not-a-list"}'):
                _, factory_bad = _build_ctx()
                factory_bad.process_runner.register_prefix(
                    ["/fake/stubby", "--proto2", "call", "blade:sso"],
                    ProcessResult(
                        args=("/fake/stubby",), stdout='oauth2_token: "tok_g"\n'
                    ),
                )
                factory_bad.process_runner.register_prefix(
                    ["/fake/gcloud", "storage", "managed-folders", "describe"],
                    ProcessResult(args=("/fake/gcloud",), stdout="{}\n"),
                )
                factory_bad.process_runner.register_prefix(
                    ["/fake/gcloud", "storage", "managed-folders", "get-iam-policy"],
                    ProcessResult(args=("/fake/gcloud",), stdout=bad_stdout),
                )
                step_bad, _ = step_setup_gcs_folder(
                    factory_bad.process_runner,
                    _FAKE_TOOLS,
                    roster,
                    agent,
                    options=SetupOptions(agent_selector="worker-a", dry_run=True),
                    identity_exists=True,
                    base_env={"HOME": tmpdir},
                )
                self.assertEqual(step_bad.status, "error", bad_stdout)
                self.assertIn("Failed to parse IAM policy", step_bad.summary)

    def test_deploy_active_bypasses_tracked_op_and_legacy_allow_unauthorized(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            agent = roster.select_agents(["worker-a"])[0]
            cloud_root, _ = _make_fake_google3(tmpdir)
            state_path = Path(tmpdir) / "state.json"
            save_setup_state(
                state_path,
                {
                    "worker-a": {
                        "identity": "groupagent-synth-worker",
                        "operation": "operations/stale-wedged-op",
                    }
                },
            )

            # 1. Active deployment bypasses marina get-operation and clears state_path.
            _, factory = _build_ctx()
            factory.process_runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps([
                        {
                            "deploymentId": "dep-live",
                            "identity": "groupagent-synth-worker",
                            "alias": "otto",
                            "status": "DEPLOYMENT_STATUS_RUNNING",
                        }
                    ]),
                ),
            )
            factory.process_runner.register_prefix(
                ["/fake/marina", "get", "dep-live", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({
                        "deploymentId": "dep-live",
                        "status": "DEPLOYMENT_STATUS_RUNNING",
                        "blueprintBinding": {
                            "params": {"allow_unauthorized": "true"},
                        },
                    }),
                ),
            )
            factory.process_runner.register_prefix(
                ["/fake/marina", "get-operation"],
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=1,
                    stderr="UNAVAILABLE: must not be queried when active deployment exists\n",
                ),
            )
            factory.process_runner.register_prefix(
                ["/fake/stubby", "call", "blade:prodtools-acl-checker-prod"],
                ProcessResult(
                    args=("/fake/stubby",), stdout="has_propagated_addition: true\n"
                ),
            )
            factory.process_runner.register_prefix(
                ["/fake/blaze"],
                ProcessResult(args=("/fake/blaze",), stdout="Updated\n"),
            )
            step, _ = step_deploy_otto_settings(
                factory.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=False, source="gerrit"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=False),
                state_path=state_path,
                cloud_root=cloud_root,
            )
            self.assertEqual(step.status, "applied")
            self.assertEqual(load_setup_state(state_path), {})
            self.assertEqual(
                [c for c in factory.process_runner.calls if "get-operation" in c.args],
                [],
            )
            # Legacy binding.params.allow_unauthorized="true" preserves stored audience.
            blaze_calls = [
                c for c in factory.process_runner.calls if c.args[0] == "/fake/blaze"
            ]
            self.assertEqual(len(blaze_calls), 1)
            self.assertNotIn("--default_audience=CONTACTS_ONLY", blaze_calls[0].args)

            # 2. Legacy binding.params.allow_unauthorized="false" still applies default audience.
            _, factory2 = _build_ctx()
            factory2.process_runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps([
                        {
                            "deploymentId": "dep-false",
                            "identity": "groupagent-synth-worker",
                            "alias": "otto",
                            "status": "DEPLOYMENT_STATUS_RUNNING",
                        }
                    ]),
                ),
            )
            factory2.process_runner.register_prefix(
                ["/fake/marina", "get", "dep-false", "--json"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({
                        "deploymentId": "dep-false",
                        "status": "DEPLOYMENT_STATUS_RUNNING",
                        "blueprintBinding": {
                            "params": {"allow_unauthorized": "false"},
                        },
                    }),
                ),
            )
            step2, _ = step_deploy_otto_settings(
                factory2.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                gerrit_status=GerritAccountStatus(exists=False, source="gerrit"),
                identity_exists=True,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                state_path=state_path,
            )
            self.assertEqual(step2.status, "would_run")
            self.assertIn("--default_audience=CONTACTS_ONLY", step2.commands[0])

    def test_missing_executable_exit_127_and_state_cleanup_on_non_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            agent = roster.select_agents(["worker-a"])[0]

            # 1. Missing ganpati2 binary (rc=127 / Executable not found) returns error, not (None, None).
            _, factory_id = _build_ctx()
            factory_id.process_runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(
                    args=("/fake/ganpati2",),
                    returncode=COMMAND_NOT_FOUND_EXIT_CODE,
                    stderr="Executable not found: /fake/ganpati2 (No such file or directory)\n",
                ),
            )
            gaia_id, err = get_ganpati_gaia_id(
                factory_id.process_runner, _FAKE_TOOLS, agent.ldap
            )
            self.assertIsNone(gaia_id)
            self.assertIsNotNone(err)
            self.assertIn("exit 127", err or "")

            # Timed-out ganpati2 with "not found" in stderr also returns error.
            _, factory_id_to = _build_ctx()
            factory_id_to.process_runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(
                    args=("/fake/ganpati2",),
                    returncode=124,
                    stderr="partial output: not found\n",
                    timed_out=True,
                ),
            )
            gaia_to, err_to = get_ganpati_gaia_id(
                factory_id_to.process_runner, _FAKE_TOOLS, agent.ldap
            )
            self.assertIsNone(gaia_to)
            self.assertIsNotNone(err_to)

            # 2. Missing gcloud binary (rc=127 / Executable not found) returns error in dry-run GCS.
            self.assertFalse(is_not_found("Executable not found: /fake/gcloud", ""))
            self.assertFalse(
                is_permission_denied("Permission denied executing /fake/gcloud", "")
            )
            _, factory_gcs = _build_ctx()
            factory_gcs.process_runner.register_prefix(
                ["/fake/stubby", "--proto2", "call", "blade:sso"],
                ProcessResult(args=("/fake/stubby",), stdout='oauth2_token: "tok_g"\n'),
            )
            factory_gcs.process_runner.register_prefix(
                ["/fake/gcloud", "storage", "managed-folders", "describe"],
                ProcessResult(
                    args=("/fake/gcloud",),
                    returncode=COMMAND_NOT_FOUND_EXIT_CODE,
                    stderr="Executable not found: /fake/gcloud (No such file or directory)\n",
                ),
            )
            step_gcs, _ = step_setup_gcs_folder(
                factory_gcs.process_runner,
                _FAKE_TOOLS,
                roster,
                agent,
                options=SetupOptions(agent_selector="worker-a", dry_run=True),
                base_env={"HOME": tmpdir},
            )
            self.assertEqual(step_gcs.status, "error")

            # 3. Missing marina binary (rc=127 with either SubprocessRunner or shell stderr,
            # or timed_out=True) returns error and does NOT delete tracked op.
            state_path = Path(tmpdir) / "marina_state.json"
            save_setup_state(
                state_path,
                {
                    "worker-a": {
                        "identity": "groupagent-synth-worker",
                        "operation": "operations/keep-me",
                    }
                },
            )
            for fail_res in (
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=COMMAND_NOT_FOUND_EXIT_CODE,
                    stderr="Executable not found: /fake/marina (No such file or directory)\n",
                ),
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=COMMAND_NOT_FOUND_EXIT_CODE,
                    stderr="marina: not found\n",
                ),
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=1,
                    stderr="Executable not found: /fake/marina\n",
                ),
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=124,
                    stderr="NOT_FOUND\n",
                    timed_out=True,
                ),
            ):
                _, factory_op = _build_ctx()
                factory_op.process_runner.register_prefix(
                    ["/fake/marina", "get-operation", "operations/keep-me"],
                    fail_res,
                )
                done, _, op_err = check_marina_operation(
                    factory_op.process_runner,
                    _FAKE_TOOLS,
                    state_path,
                    "worker-a",
                    dry_run=False,
                    ganpati_and_lfa_ready=True,
                )
                self.assertFalse(done)
                self.assertIsNotNone(op_err)
                self.assertEqual(
                    load_setup_state(state_path)["worker-a"]["operation"],
                    "operations/keep-me",
                )

            # 4. Non-OSError serialization failure in save_setup_state cleans up temp file.
            tmp_state_dir = Path(tmpdir) / "clean_state"
            bad_state_path = tmp_state_dir / "state.json"
            with self.assertRaises(TypeError):
                save_setup_state(bad_state_path, {"worker-a": {"bad": object()}})  # type: ignore[dict-item]
            self.assertEqual(list(tmp_state_dir.iterdir()), [])

    def test_rerun_with_pending_create_operation_waits_without_recreating(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            state_file = Path(tmpdir) / "state.json"
            save_setup_state(
                state_file,
                {
                    "worker-a": {
                        "identity": "groupagent-synth-worker",
                        "operation": "operations/create-123",
                    }
                },
            )
            for op_payload, expected_phase, expected_done in (
                (
                    {"name": "operations/create-123", "metadata": {"statusMessage": "in progress"}},
                    "still in progress",
                    False,
                ),
                (
                    {"name": "operations/create-123", "done": True, "metadata": {"statusMessage": "done"}},
                    "completed",
                    True,
                ),
            ):
                ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
                runner = factory.process_runner
                runner.register_prefix(
                    ["/fake/loas_check"],
                    ProcessResult(
                        args=("/fake/loas_check",),
                        stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                    ),
                )
                runner.register_prefix(
                    ["/fake/aclcheck"],
                    ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
                )
                runner.register_prefix(
                    ["/fake/ganpati2", "--deadline=30", "user", "show"],
                    ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="Not found\n"),
                )
                runner.register_prefix(
                    ["/fake/marina", "get-operation", "operations/create-123"],
                    ProcessResult(args=("/fake/marina",), stdout=json.dumps(op_payload)),
                )
                runner.register_prefix(
                    ["/fake/marina", "create-identity"],
                    ProcessResult(
                        args=("/fake/marina",),
                        returncode=1,
                        stderr=(
                            "CreateAgentIdentity RPC failed: code = AlreadyExists "
                            "desc = groupagent-synth-worker already exists\n"
                        ),
                    ),
                )
                runner.register_prefix(
                    ["/fake/marina", "list", "--json"],
                    ProcessResult(args=("/fake/marina",), stdout="[]\n"),
                )
                cmd = OttoSetupCommand(
                    tool_paths=_FAKE_TOOLS,
                    environ={"HOME": tmpdir},
                    uid_provider=_human_uid,
                )
                args = _parse_setup_args(
                    cmd,
                    [
                        "worker-a",
                        "--roster",
                        str(roster_path),
                        "--state-file",
                        str(state_file),
                        "--json",
                    ],
                )
                res = cmd.execute(args, ctx)
                self.assertTrue(res.ok, res.summary)
                self.assertEqual(res.data["overall_status"], "in_progress")
                create_calls = [c for c in runner.calls if "create-identity" in c.args]
                self.assertEqual(create_calls, [])
                steps = {s["step"]: s for s in res.data["steps"]}
                self.assertEqual(steps["identity"]["status"], "wait")
                self.assertIn(expected_phase, steps["identity"]["summary"])
                self.assertEqual(
                    steps["identity"]["data"],
                    {"operation": "operations/create-123", "operation_done": expected_done},
                )
                self.assertEqual(steps["groups"]["status"], "wait")
                self.assertEqual(steps["gcs_folder"]["status"], "wait")
                self.assertEqual(steps["deploy_otto"]["status"], "wait")
                self.assertEqual(
                    load_setup_state(state_file)["worker-a"]["operation"],
                    "operations/create-123",
                )

            # Tracked operation failure returns identity error without calling create-identity.
            ctx_err, factory_err = _build_ctx(buganizer=FakeBuganizerService())
            runner_err = factory_err.process_runner
            runner_err.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner_err.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            runner_err.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="Not found\n"),
            )
            runner_err.register_prefix(
                ["/fake/marina", "get-operation", "operations/create-123"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({"name": "operations/create-123", "error": {"message": "quota exceeded"}}),
                ),
            )
            cmd_err = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args_err = _parse_setup_args(
                cmd_err,
                ["worker-a", "--roster", str(roster_path), "--state-file", str(state_file), "--json"],
            )
            res_err = cmd_err.execute(args_err, ctx_err)
            self.assertFalse(res_err.ok)
            self.assertEqual([c for c in runner_err.calls if "create-identity" in c.args], [])
            err_steps = {s["step"]: s for s in res_err.data["steps"]}
            self.assertEqual(err_steps["identity"]["status"], "error")
            self.assertIn(str(state_file), err_steps["identity"]["summary"])

    def test_rerun_with_tracked_op_and_wait_for_ganpati_polls_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            state_file = Path(tmpdir) / "state.json"
            save_setup_state(
                state_file,
                {
                    "worker-a": {
                        "identity": "groupagent-synth-worker",
                        "operation": "operations/create-456",
                    }
                },
            )
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            sleeps: list[float] = []
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                lambda call: ProcessResult(args=call.args, stdout=f"{call.args[2]}: OK\n"),
            )
            ganpati_calls = {"n": 0}

            def _ganpati_handler(call: FakeProcessCall) -> ProcessResult:
                if "user" in call.args and "show" in call.args:
                    ganpati_calls["n"] += 1
                    if ganpati_calls["n"] <= 2:
                        return ProcessResult(args=call.args, returncode=1, stderr="Not found\n")
                    return ProcessResult(args=call.args, stdout="Gaia ID: 707070\n")
                return ProcessResult(args=call.args, stdout="")

            runner.register_prefix(["/fake/ganpati2"], _ganpati_handler)
            runner.register_prefix(
                ["/fake/marina", "get-operation", "operations/create-456"],
                ProcessResult(
                    args=("/fake/marina",),
                    stdout=json.dumps({"name": "operations/create-456", "metadata": {"statusMessage": "running"}}),
                ),
            )
            runner.register_prefix(
                ["/fake/gob-curl"],
                ProcessResult(args=("/fake/gob-curl",), stdout=')]}\'\n{"_account_id": 77}\n'),
            )
            runner.register_prefix(
                ["/fake/agent_identity"],
                ProcessResult(
                    args=("/fake/agent_identity",),
                    stdout=json.dumps({"users": ["human-dev"]}),
                ),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
                sleep_fn=sleeps.append,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--state-file",
                    str(state_file),
                    "--wait-for-ganpati",
                    "--skip-pdeio",
                    "--skip-gcs",
                    "--skip-deploy",
                    "--json",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            self.assertEqual(res.data["overall_status"], "ready")
            self.assertEqual([c for c in runner.calls if "create-identity" in c.args], [])
            self.assertGreaterEqual(len(sleeps), 1)
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "ok")
            self.assertEqual(steps["identity"]["data"]["gaia_id"], "707070")
            self.assertEqual(steps["identity"]["data"]["operation"], "operations/create-456")
            # The "poll the operation" hint of the waiting step no longer applies.
            self.assertNotIn("detail", steps["identity"])
            self.assertEqual(steps["groups"]["status"], "ok")

    def test_create_identity_already_exists_without_state_waits_and_guards_rc127_timeout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            state_file = Path(tmpdir) / "empty_state.json"

            # 1. No state file + AlreadyExists -> wait (downstream steps wait, not skipped).
            ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
            runner = factory.process_runner
            runner.register_prefix(
                ["/fake/loas_check"],
                ProcessResult(
                    args=("/fake/loas_check",),
                    stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                ),
            )
            runner.register_prefix(
                ["/fake/aclcheck"],
                ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
            )
            runner.register_prefix(
                ["/fake/ganpati2", "--deadline=30", "user", "show"],
                ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="Not found\n"),
            )
            runner.register_prefix(
                ["/fake/marina", "create-identity"],
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=1,
                    stderr=(
                        "CreateAgentIdentity RPC failed: code = AlreadyExists "
                        "desc = groupagent-synth-worker already exists\n"
                    ),
                ),
            )
            runner.register_prefix(
                ["/fake/marina", "list", "--json"],
                ProcessResult(args=("/fake/marina",), stdout="[]\n"),
            )
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                [
                    "worker-a",
                    "--roster",
                    str(roster_path),
                    "--state-file",
                    str(state_file),
                    "--json",
                ],
            )
            res = cmd.execute(args, ctx)
            self.assertTrue(res.ok, res.summary)
            self.assertEqual(res.data["overall_status"], "in_progress")
            steps = {s["step"]: s for s in res.data["steps"]}
            self.assertEqual(steps["identity"]["status"], "wait")
            self.assertIn("create-identity", steps["identity"]["commands"][0])
            self.assertIn("AlreadyExists", steps["identity"]["detail"])
            self.assertEqual(steps["groups"]["status"], "wait")
            self.assertEqual(steps["gcs_folder"]["status"], "wait")
            self.assertEqual(steps["deploy_otto"]["status"], "wait")

            # 2. rc=127, Executable not found, or timed_out with "already exists" still returns error.
            for bad_res in (
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=COMMAND_NOT_FOUND_EXIT_CODE,
                    stderr="marina: already exists\n",
                ),
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=1,
                    stderr="Executable not found: /fake/marina (already exists)\n",
                ),
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=124,
                    stderr="already exists\n",
                    timed_out=True,
                ),
            ):
                ctx_b, factory_b = _build_ctx(buganizer=FakeBuganizerService())
                runner_b = factory_b.process_runner
                runner_b.register_prefix(
                    ["/fake/loas_check"],
                    ProcessResult(
                        args=("/fake/loas_check",),
                        stdout="Available LOAS2 default role: mdbuser/human-dev\n",
                    ),
                )
                runner_b.register_prefix(
                    ["/fake/aclcheck"],
                    ProcessResult(args=("/fake/aclcheck",), stdout="human-dev: OK\n"),
                )
                runner_b.register_prefix(
                    ["/fake/ganpati2", "--deadline=30", "user", "show"],
                    ProcessResult(args=("/fake/ganpati2",), returncode=1, stderr="Not found\n"),
                )
                runner_b.register_prefix(
                    ["/fake/marina", "create-identity"],
                    bad_res,
                )
                res_b = cmd.execute(args, ctx_b)
                self.assertFalse(res_b.ok)
                steps_b = {s["step"]: s for s in res_b.data["steps"]}
                self.assertEqual(steps_b["identity"]["status"], "error")

    def test_tracked_entry_guards_and_already_exists_status_spellings(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster_path = _write_roster(tmpdir, _make_setup_roster())
            state_file = Path(tmpdir) / "state.json"
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            args = _parse_setup_args(
                cmd,
                ["worker-a", "--roster", str(roster_path), "--state-file", str(state_file), "--json"],
            )

            def _run(
                create_result: ProcessResult, op_result: ProcessResult | None = None
            ) -> tuple[Any, dict[str, Any], list[str]]:
                ctx, factory = _build_ctx(buganizer=FakeBuganizerService())
                runner = factory.process_runner
                _register_human_caller_without_identity(runner)
                runner.register_prefix(["/fake/marina", "create-identity"], create_result)
                if op_result is not None:
                    runner.register_prefix(["/fake/marina", "get-operation"], op_result)
                res = cmd.execute(args, ctx)
                steps = {s["step"]: s for s in res.data["steps"]}
                marina_calls = [
                    c.args[1] for c in runner.calls if c.args and c.args[0] == "/fake/marina"
                ]
                return res, steps, marina_calls

            created = ProcessResult(
                args=("/fake/marina",), stdout=json.dumps({"name": "operations/new-2"})
            )
            pending = ProcessResult(
                args=("/fake/marina",),
                stdout=json.dumps(
                    {"name": "operations/old-1", "metadata": {"statusMessage": "running"}}
                ),
            )

            # 1. An entry tracked for another LDAP (the roster row was renamed), or one
            # without an operation, is not this identity's creation: setup creates the
            # identity and replaces the entry instead of waiting on the old operation.
            for stale_entry in (
                {"identity": "groupagent-synth-renamed", "operation": "operations/old-1"},
                {"identity": "groupagent-synth-worker"},
            ):
                save_setup_state(state_file, {"worker-a": stale_entry})
                res, steps, marina_calls = _run(created, pending)
                self.assertTrue(res.ok, res.summary)
                self.assertEqual(steps["identity"]["status"], "applied", stale_entry)
                self.assertEqual(marina_calls.count("create-identity"), 1)
                self.assertNotIn("get-operation", marina_calls)
                self.assertEqual(
                    load_setup_state(state_file)["worker-a"],
                    {"identity": "groupagent-synth-worker", "operation": "operations/new-2"},
                )

            # 2. A tracked operation that Marina no longer knows (expired) is an error
            # naming the state file: nothing is created and the entry is kept.
            tracked = {"identity": "groupagent-synth-worker", "operation": "operations/old-1"}
            save_setup_state(state_file, {"worker-a": tracked})
            expired = ProcessResult(
                args=("/fake/marina",), returncode=1, stderr="NOT_FOUND: operation expired\n"
            )
            res, steps, marina_calls = _run(created, expired)
            self.assertFalse(res.ok)
            self.assertEqual(steps["identity"]["status"], "error")
            self.assertIn(str(state_file), steps["identity"]["summary"])
            self.assertNotIn("create-identity", marina_calls)
            self.assertEqual(load_setup_state(state_file)["worker-a"], tracked)
            self.assertEqual(steps["deploy_otto"]["status"], "skipped")

            # 3. Without a tracked operation, each spelling of the AlreadyExists status
            # waits for Ganpati; any other create-identity failure stays an error.
            state_file.unlink()
            for stderr_text in (
                "CreateAgentIdentity RPC failed: rpc error: code = AlreadyExists desc = taken\n",
                "CreateAgentIdentity RPC failed: generic::already_exists: taken\n",
                "CreateAgentIdentity RPC failed: the agent identity already exists\n",
            ):
                res, steps, _ = _run(
                    ProcessResult(args=("/fake/marina",), returncode=1, stderr=stderr_text)
                )
                self.assertTrue(res.ok, stderr_text)
                self.assertEqual(steps["identity"]["status"], "wait", stderr_text)
                self.assertEqual(steps["deploy_otto"]["status"], "wait", stderr_text)
            res, steps, _ = _run(
                ProcessResult(
                    args=("/fake/marina",),
                    returncode=1,
                    stderr="CreateAgentIdentity RPC failed: rpc error: code = PermissionDenied desc = no\n",
                )
            )
            self.assertFalse(res.ok)
            self.assertEqual(steps["identity"]["status"], "error")
            self.assertEqual(steps["deploy_otto"]["status"], "skipped")

    def test_deploy_waits_while_deployment_is_in_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            roster = load_roster(_write_roster(tmpdir, _make_setup_roster()))
            agent = roster.select_agents(["worker-a"])[0]
            cloud_root, _ = _make_fake_google3(tmpdir)
            state_path = Path(tmpdir) / "state.json"

            def _deploy(status: str, *, dry_run: bool = False) -> tuple[Any, int]:
                _, factory = _build_ctx()
                runner = factory.process_runner
                runner.register_prefix(
                    ["/fake/marina", "list", "--json"],
                    ProcessResult(
                        args=("/fake/marina",),
                        stdout=json.dumps([
                            {
                                "deploymentId": "dep-1",
                                "identity": agent.ldap,
                                "alias": "otto",
                                "status": status,
                            }
                        ]),
                    ),
                )
                runner.register_prefix(
                    ["/fake/marina", "get", "dep-1", "--json"],
                    ProcessResult(
                        args=("/fake/marina",),
                        stdout=json.dumps({"deploymentId": "dep-1", "status": status}),
                    ),
                )
                runner.register_prefix(
                    ["/fake/stubby", "call", "blade:prodtools-acl-checker-prod"],
                    ProcessResult(
                        args=("/fake/stubby",), stdout="has_propagated_addition: true\n"
                    ),
                )
                runner.register_prefix(
                    ["/fake/blaze"], ProcessResult(args=("/fake/blaze",), stdout="Updated\n")
                )
                step, _ = step_deploy_otto_settings(
                    runner,
                    _FAKE_TOOLS,
                    roster,
                    agent,
                    caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                    gerrit_status=GerritAccountStatus(exists=False, source="gerrit"),
                    identity_exists=True,
                    options=SetupOptions(agent_selector="worker-a", dry_run=dry_run),
                    state_path=state_path,
                    cloud_root=cloud_root,
                )
                blaze_calls = sum(
                    1 for c in runner.calls if c.args and c.args[0] == "/fake/blaze"
                )
                return step, blaze_calls

            # Marina rejects updates while a deployment is being provisioned, updated,
            # renewed or deleted, so a re-run in that window waits instead of patching.
            for busy in (
                "DEPLOYMENT_STATUS_PROVISIONING",
                "DEPLOYMENT_STATUS_UPDATING",
                "DEPLOYMENT_STATUS_RENEWING",
                "DEPLOYMENT_STATUS_DELETING",
            ):
                save_setup_state(
                    state_path,
                    {"worker-a": {"identity": agent.ldap, "operation": "operations/created"}},
                )
                step, blaze_calls = _deploy(busy)
                self.assertEqual(step.status, "wait", busy)
                self.assertIn(busy, step.summary)
                self.assertEqual(blaze_calls, 0, busy)
                self.assertIn("/fake/blaze run", step.commands[0])
                # An active deployment proves the identity exists, so the tracked
                # create-identity operation is dropped as before.
                self.assertEqual(load_setup_state(state_path), {})

            # Every other non-terminal status is still patched, and a dry run previews
            # the patch whatever the status.
            for patchable in (
                "DEPLOYMENT_STATUS_RUNNING",
                "DEPLOYMENT_STATUS_RUNNING_DEGRADED",
                "DEPLOYMENT_STATUS_ERROR",
            ):
                step, blaze_calls = _deploy(patchable)
                self.assertEqual(step.status, "applied", patchable)
                self.assertEqual(blaze_calls, 1, patchable)
            step, blaze_calls = _deploy("DEPLOYMENT_STATUS_PROVISIONING", dry_run=True)
            self.assertEqual(step.status, "would_run")
            self.assertEqual(blaze_calls, 0)

    def test_capsule_bootstrap_script_roster_parsing_and_deploy_wiring(self) -> None:
        bootstrap_path = "/google/src/files/head/depot/google3/synth/capsule_bootstrap.sh"
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Roster parses optional capsule_bootstrap_script and rejects non-strings.
            data_without = _make_setup_roster()
            roster_without = load_roster(_write_roster(tmpdir, data_without))
            self.assertEqual(roster_without.fleet.setup.capsule_bootstrap_script, "")

            data_with = _make_setup_roster()
            data_with["fleet"]["setup"]["capsule_bootstrap_script"] = f"  {bootstrap_path}  "
            roster_with = load_roster(_write_roster(tmpdir, data_with))
            self.assertEqual(roster_with.fleet.setup.capsule_bootstrap_script, bootstrap_path)

            bad_bs = _make_setup_roster()
            bad_bs["fleet"]["setup"]["capsule_bootstrap_script"] = ["not-a-string"]
            with self.assertRaises(UsageError):
                load_roster(_write_roster(tmpdir, bad_bs))

            # 2. Dry-run and apply pass --capsule_bootstrap_script when configured.
            agent = roster_with.select_agents(["worker-a"])[0]
            cloud_root, _ = _make_fake_google3(tmpdir)
            state_path = Path(tmpdir) / "state.json"

            def _run_deploy(
                roster_obj: Any,
                *,
                dry_run: bool = True,
                skip_setup_script: bool = False,
                gerrit_exists: bool = False,
            ) -> tuple[Any, list[Any]]:
                _, factory = _build_ctx()
                runner = factory.process_runner
                runner.register_prefix(
                    ["/fake/marina", "list", "--json"],
                    ProcessResult(args=("/fake/marina",), stdout="[]\n"),
                )
                runner.register_prefix(
                    ["/fake/stubby", "call", "blade:prodtools-acl-checker-prod"],
                    ProcessResult(
                        args=("/fake/stubby",), stdout="has_propagated_addition: true\n"
                    ),
                )
                runner.register_prefix(
                    ["/fake/blaze"],
                    ProcessResult(args=("/fake/blaze",), stdout="Updated\n"),
                )
                return step_deploy_otto_settings(
                    runner,
                    _FAKE_TOOLS,
                    roster_obj,
                    agent,
                    caller=SetupCaller("human-dev", is_agent=False, is_controller=True),
                    gerrit_status=GerritAccountStatus(exists=gerrit_exists, source="gerrit"),
                    identity_exists=True,
                    options=SetupOptions(
                        agent_selector="worker-a",
                        dry_run=dry_run,
                        skip_setup_script=skip_setup_script,
                    ),
                    state_path=state_path,
                    cloud_root=cloud_root,
                )

            step_dry, manual_dry = _run_deploy(roster_with, dry_run=True)
            self.assertEqual(step_dry.status, "would_run")
            self.assertEqual(manual_dry, [])
            self.assertTrue(step_dry.data["attach_setup_script"])
            self.assertIn(f"--capsule_bootstrap_script={bootstrap_path}", step_dry.commands[0])
            self.assertIn("Includes capsule bootstrap setup_script.", step_dry.summary)

            step_both, _ = _run_deploy(roster_with, dry_run=True, gerrit_exists=True)
            self.assertTrue(step_both.data["attach_gerrit_sidecar"])
            self.assertTrue(step_both.data["attach_setup_script"])
            self.assertIn(
                "Includes Gerrit watcher sidecar and capsule bootstrap setup_script.",
                step_both.summary,
            )

            step_apply, _ = _run_deploy(roster_with, dry_run=False)
            self.assertEqual(step_apply.status, "applied")
            self.assertTrue(step_apply.data["attach_setup_script"])
            self.assertIn(f"--capsule_bootstrap_script={bootstrap_path}", step_apply.commands[0])
            self.assertIn("Attached capsule bootstrap setup_script.", step_apply.summary)

            # 3. Backward-compatible when absent from roster.
            step_absent, _ = _run_deploy(roster_without, dry_run=True)
            self.assertFalse(step_absent.data["attach_setup_script"])
            self.assertNotIn("--capsule_bootstrap_script", step_absent.commands[0])
            self.assertNotIn("capsule bootstrap", step_absent.summary)

            # 4. --skip-setup-script suppresses flag even when configured in roster.
            step_skipped, _ = _run_deploy(
                roster_with, dry_run=True, skip_setup_script=True
            )
            self.assertFalse(step_skipped.data["attach_setup_script"])
            self.assertNotIn("--capsule_bootstrap_script", step_skipped.commands[0])

            # 5. CLI parser wires --skip-setup-script into OttoSetupCommand.
            cmd = OttoSetupCommand(
                tool_paths=_FAKE_TOOLS,
                environ={"HOME": tmpdir},
                uid_provider=_human_uid,
            )
            parsed_default = _parse_setup_args(cmd, ["worker-a"])
            self.assertFalse(parsed_default.skip_setup_script)
            parsed_skip = _parse_setup_args(cmd, ["worker-a", "--skip-setup-script"])
            self.assertTrue(parsed_skip.skip_setup_script)

            # 6. Stock deploy_otto_blueprint fallback emits ManualAction unless skipped.
            data_stock = _make_setup_roster(blueprint_patch_target="")
            data_stock["fleet"]["setup"]["capsule_bootstrap_script"] = bootstrap_path
            roster_stock = load_roster(_write_roster(tmpdir, data_stock))
            step_stock, manual_stock = _run_deploy(roster_stock, dry_run=True)
            self.assertIn(STOCK_DEPLOY_BLUEPRINT_TARGET, step_stock.commands[0])
            self.assertFalse(step_stock.data["attach_setup_script"])
            self.assertNotIn("capsule bootstrap", step_stock.summary)
            self.assertTrue(
                any(m.title == "Attach capsule bootstrap setup_script" for m in manual_stock),
                manual_stock,
            )
            _, manual_stock_skip = _run_deploy(
                roster_stock, dry_run=True, skip_setup_script=True
            )
            self.assertFalse(
                any(m.title == "Attach capsule bootstrap setup_script" for m in manual_stock_skip)
            )


if __name__ == "__main__":
    unittest.main()
