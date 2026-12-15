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

"""Hermetic unit tests for `emu-dev-cli otto status` and roster loading."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any

_SRC_DIR = str(Path(__file__).resolve().parents[2] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from clients.buganizer_service import BuganizerIssue, FakeBuganizerService
from commands import otto
from commands.otto import access_parsers, access_probes, cli_tools, fleet_probes, gcs_probes, status_render
from commands.otto.cli_tools import GcsAuthSession, OttoToolPaths
from commands.otto.roster import (
    ENV_OTTO_ROSTER,
    load_roster,
    resolve_roster_path,
)
from commands.otto.status_cmd import OttoStatusCommand
from core.command import COMMAND_INSTANCE_ATTR
from core.context import ExecutionContext, FakeServiceFactory
from core.dispatcher import CliDispatcher, OutputRenderer
from core.errors import CommandValidationError, ExecutionError, UsageError
from core.process import FakeProcessCall, ProcessResult
from unittest import mock

_FAKE_TOOLS = OttoToolPaths(
    aclcheck="/fake/aclcheck",
    ganpati2="/fake/ganpati2",
    agent_identity="/fake/agent_identity",
    issues="/fake/issues",
    gcloud="/fake/gcloud",
    stubby="/fake/stubby",
    loas_check="/fake/loas_check",
    gob_curl="/fake/gob-curl",
    bash="/fake/bash",
)


def _make_synthetic_roster(
    *,
    troubleshoot_script: str = "",
    max_workers_per_hub: int = 2,
    extra_agents: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    agents: list[dict[str, Any]] = [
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
            "required_access": ["team_group", "cloud_access", "source", "build_api"],
            "gcs_folder": "agents/hub-one/",
        },
        {
            "id": "worker-ready",
            "name": "Worker Ready",
            "ldap": "groupagent-synth-hub-ready",
            "role": "worker",
            "hub": "hub-one",
            "reports_to": "hub-one",
            "pod": "Core",
            "lane": "Fixes",
            "stewards": ["lead-a"],
            "mention_only": True,
            "required_access": ["team_group", "cloud_access", "source", "build_api"],
            "gcs_folder": "agents/ready/",
            "aliases": ["ready-alias"],
        },
        {
            "id": "worker-prop",
            "name": "Worker Prop",
            "ldap": "groupagent-synth-hub-prop",
            "role": "worker",
            "hub": "hub-one",
            "reports_to": "worker-ready",
            "pod": "Core",
            "lane": "Onboarding",
            "stewards": ["lead-b"],
            "mention_only": True,
            "required_access": ["team_group", "cloud_access", "source", "build_api"],
            "gcs_folder": "agents/prop/",
        },
    ]
    if extra_agents:
        agents.extend(extra_agents)
    return {
        "schema_version": 1,
        "updated": "2026-11-24",
        "fleet": {
            "name": "Synthetic Fleet",
            "email_domain": "example.test",
            "controller_group": "synth-controllers",
            "extended_team_group": "synth-all",
            "team_agents_group": "synth-team-agents",
            "max_source_workers_per_hub": max_workers_per_hub,
            "gcs": {
                "bucket": "synth-agent-bucket",
                "agents_prefix": "agents/",
                "shared_prefix": "agents/shared/",
                "doctor_prefix": "agents/shared/doctor/",
            },
            "source_access": {
                "access_id": "source",
                "legacy_group": "synth-legacy-source",
                "gerrit_host": "synth-review",
                "tracker_component_id": 100001,
                "troubleshoot_script": troubleshoot_script,
                "controller_required_group": "synth-legacy-source",
            },
            "access": [
                {"id": "team_group", "label": "Team", "group": "synth-team-agents"},
                {"id": "cloud_access", "label": "Cloud", "group": "synth-cloud-access"},
                {"id": "source", "label": "Source", "group": "synth-source-access"},
                {"id": "build_api", "label": "Build API", "group": "synth-build-api"},
                {"id": "extra_opt", "label": "Optional", "group": "synth-optional"},
            ],
        },
        "agents": agents,
    }


class RosterTest(unittest.TestCase):
    """Tests roster resolution, schema validation, and agent selection."""

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._dir = Path(tmp.name)

    def _write_roster(self, name: str, payload: dict[str, Any]) -> Path:
        path = self._dir / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_resolve_precedence_explicit_then_env_then_snapshot(self) -> None:
        explicit = self._write_roster("explicit.json", _make_synthetic_roster())
        from_env = self._write_roster("env.json", _make_synthetic_roster())
        snapshot = self._write_roster("snap.json", _make_synthetic_roster())

        self.assertEqual(
            resolve_roster_path(
                str(explicit),
                environ={ENV_OTTO_ROSTER: str(from_env)},
                default_snapshot=str(snapshot),
            ),
            explicit,
        )
        self.assertEqual(
            resolve_roster_path(
                None,
                environ={ENV_OTTO_ROSTER: str(from_env)},
                default_snapshot=str(snapshot),
            ),
            from_env,
        )
        self.assertEqual(
            resolve_roster_path(None, environ={}, default_snapshot=str(snapshot)),
            snapshot,
        )

    def test_resolve_missing_raises_usage_error(self) -> None:
        with self.assertRaises(UsageError) as raised:
            resolve_roster_path(
                None, environ={}, default_snapshot=str(self._dir / "nope.json")
            )
        self.assertIn(ENV_OTTO_ROSTER, str(raised.exception))

    def test_load_allows_worker_in_reports_to_and_rejects_unknown(self) -> None:
        good = self._write_roster("good.json", _make_synthetic_roster())
        loaded = load_roster(good)
        self.assertEqual(len(loaded.agents), 3)
        self.assertEqual(loaded.agents[2].reports_to, "worker-ready")

        bad_payload = _make_synthetic_roster()
        bad_payload["agents"][2]["reports_to"] = "nonexistent-lead"
        bad = self._write_roster("bad.json", bad_payload)
        with self.assertRaisesRegex(UsageError, "unknown reports_to"):
            load_roster(bad)

    def test_select_agents_matches_alias_ldap_email_and_rejects_unknown(self) -> None:
        path = self._write_roster("r.json", _make_synthetic_roster())
        loaded = load_roster(path)

        selected = loaded.select_agents(
            ["READY-ALIAS", "groupagent-synth-hub@example.test"]
        )
        self.assertEqual([a.id for a in selected], ["hub-one", "worker-ready"])

        with self.assertRaises(CommandValidationError):
            loaded.select_agents(["no-such-agent"])


class AccessParsersTest(unittest.TestCase):
    """Tests pure parsers for aclcheck, troubleshoot script, and ganpati2."""

    def test_parse_aclcheck_single_and_multi(self) -> None:
        verdicts, err = access_parsers.parse_aclcheck_output("OK\n", "", 0, ["a"])
        self.assertEqual(verdicts, {"a": "OK"})
        self.assertIsNone(err)

        verdicts, err = access_parsers.parse_aclcheck_output("Denied\n", "", 1, ["a"])
        self.assertEqual(verdicts, {"a": "Denied"})
        self.assertIsNone(err)

        verdicts, err = access_parsers.parse_aclcheck_output(
            "a: OK\nb: Denied\nc: Eligible\n", "", 0, ["a", "b", "c"]
        )
        self.assertEqual(verdicts, {"a": "OK", "b": "Denied", "c": "Eligible"})
        self.assertIsNone(err)

    def test_parse_troubleshoot_output(self) -> None:
        sample = "\n".join(
            [
                "  [PASS] 'agent-a' IS a member of mdb/synth-source-access (http://mdb/synth-source-access)",
                "  [FAIL] 'agent-a' is NOT a member of mdb/synth-build-api (http://mdb/synth-build-api)",
                "  [PASS] Gerrit account 'agent-a@example.test' exists (account_id: 771234).",
                "  [PROPOSED] Proposal 99001 (ADD %synth-build-api.prod) — https://ganpati2.corp.google.com/proposal/99001",
            ]
        )
        parsed = access_parsers.parse_troubleshoot_output(sample)
        self.assertEqual(
            parsed.acl_verdicts,
            {"synth-source-access": "OK", "synth-build-api": "Denied"},
        )
        assert parsed.gerrit is not None
        self.assertTrue(parsed.gerrit.exists)
        self.assertEqual(parsed.gerrit.account_id, "771234")
        self.assertEqual(parsed.proposals["synth-build-api"].proposal_id, "99001")

    def test_parse_ganpati_membership_show_and_proposals(self) -> None:
        show_out = (
            "ID: 12345\n"
            "Created: 2026-11-24T00:05:11Z\n"
            "Parent: %synth-team-agents.prod\n"
            "Type: INCLUDE\n"
        )
        exists, created = access_parsers.parse_ganpati_membership_show(show_out)
        self.assertTrue(exists)
        self.assertEqual(created, "2026-11-24T00:05:11Z")

        prp_out = (
            "PRP 888111 : ADD MEM 888112 : INCLUDE groupagent-synth-hub-prop.{corp,prod} "
            "IN %synth-build-api.prod WITH EMAIL\n"
        )
        proposals = access_parsers.parse_ganpati_proposals(prp_out)
        self.assertEqual(proposals["synth-build-api"].proposal_id, "888111")


class OttoStatusCommandTest(unittest.TestCase):
    """End-to-end hermetic tests for `OttoStatusCommand.execute()`."""

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._dir = Path(tmp.name)
        self._home = self._dir / "home"
        self._home.mkdir()

    def _make_ctx(
        self, buganizer: FakeBuganizerService | None = None
    ) -> ExecutionContext:
        factory = FakeServiceFactory(buganizer_service=buganizer)
        return ExecutionContext.for_testing(self._dir / "ctx", factory=factory)

    def _register_common_fakes(
        self,
        ctx: ExecutionContext,
        *,
        gcs_mode: str = "root",
        loas_principal: str = "groupagent-synth-hub-ready",
        gcloud_account: str = "human@example.test",
    ) -> None:
        runner = ctx.fake_process_runner

        def _handle_aclcheck(call: FakeProcessCall) -> ProcessResult:
            group = call.args[1].removeprefix("mdb/")
            principals = list(call.args[2:])
            ok_map: dict[str, set[str]] = {
                "synth-team-agents": {
                    "groupagent-synth-hub",
                    "groupagent-synth-hub-ready",
                    "groupagent-synth-hub-prop",
                },
                "synth-cloud-access": {
                    "groupagent-synth-hub",
                    "groupagent-synth-hub-ready",
                    "groupagent-synth-hub-prop",
                },
                "synth-source-access": {"groupagent-synth-hub-ready"},
                "synth-legacy-source": {
                    "groupagent-synth-hub",  # legacy direct source only
                    "groupagent-synth-hub-ready",
                    "alice",
                    "bob",
                },
                "synth-build-api": {
                    "groupagent-synth-hub",
                    "groupagent-synth-hub-ready",
                },
                "synth-optional": {"groupagent-synth-hub"},
            }
            members = ok_map.get(group, set())
            if len(principals) == 1:
                p = principals[0]
                if p in members:
                    return ProcessResult(args=call.args, returncode=0, stdout="OK\n")
                return ProcessResult(args=call.args, returncode=1, stdout="Denied\n")
            lines = [
                f"{p}: {'OK' if p in members else 'Denied'}" for p in principals
            ]
            return ProcessResult(
                args=call.args, returncode=0, stdout="\n".join(lines) + "\n"
            )

        def _handle_ganpati2(call: FakeProcessCall) -> ProcessResult:
            joined = " ".join(call.args)
            if "proposal list" in joined and "groupagent-synth-hub-prop.prod" in joined:
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout=(
                        "PRP 55001 : ADD MEM 55002 : INCLUDE "
                        "groupagent-synth-hub-prop.{prod} IN %synth-build-api.prod\n"
                    ),
                )
            if "ancestors" in joined and "groupagent-synth-hub-prop.prod" in joined:
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout="GRP 101 : %synth-source-access.prod [TEAM] (PERMANENT)\n",
                )
            if (
                "membership show" in joined
                and "--parent=%synth-source-access.prod" in joined
                and "--child=groupagent-synth-hub-prop.prod" in joined
            ):
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout=(
                        "ID: 901\nCreated: 2026-11-24T12:00:00Z\nType: INCLUDE\n"
                    ),
                )
            return ProcessResult(args=call.args, returncode=0, stdout="")

        def _handle_agent_identity(call: FakeProcessCall) -> ProcessResult:
            agent_arg = next(a for a in call.args if a.startswith("--agent="))
            ldap = agent_arg.split("=", 1)[1]
            users = ["alice", "bob"] if ldap != "groupagent-synth-hub-prop" else ["alice", "charlie"]
            return ProcessResult(
                args=call.args,
                returncode=0,
                stdout=json.dumps({"agent": ldap, "type": "group_agent", "users": users}),
            )

        def _handle_gob_curl(call: FakeProcessCall) -> ProcessResult:
            url = call.args[-1]
            if "groupagent-synth-hub-prop" in url:
                return ProcessResult(args=call.args, returncode=0, stdout="Not found")
            acct_id = "1001" if "ready" not in url else "1002"
            return ProcessResult(
                args=call.args,
                returncode=0,
                stdout=")]}'\n" + json.dumps({"_account_id": int(acct_id)}) + "\n",
            )

        def _handle_gcloud(call: FakeProcessCall) -> ProcessResult:
            joined = " ".join(call.args)
            if "config get-value account" in joined:
                return ProcessResult(
                    args=call.args, returncode=0, stdout=f"{gcloud_account}\n"
                )
            if "managed-folders list" in joined:
                if gcs_mode == "root":
                    folders = [
                        {"name": "agents/hub-one/"},
                        {"name": "agents/ready/"},
                    ]
                    return ProcessResult(
                        args=call.args, returncode=0, stdout=json.dumps(folders)
                    )
                return ProcessResult(
                    args=call.args,
                    returncode=1,
                    stderr="ERROR: HTTPError 403: storage.managedFolders.list denied",
                )
            if "managed-folders describe" in joined and "agents/ready/" in joined:
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout=json.dumps({"name": "agents/ready/"}),
                )
            if "storage ls" in joined and "agents/shared/doctor/**" in joined:
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout="gs://synth-agent-bucket/agents/shared/doctor/hub-one.json\n",
                )
            if "storage cat" in joined and "hub-one.json" in joined:
                doc = {
                    "timestamp": "2026-11-24T17:00:00Z",
                    "probes": {"gcs": {"own_folder_ok": True}},
                }
                return ProcessResult(
                    args=call.args, returncode=0, stdout=json.dumps(doc)
                )
            return ProcessResult(args=call.args, returncode=1, stderr="unexpected gcloud call")

        runner.register_prefix(["/fake/aclcheck"], _handle_aclcheck)
        runner.register_prefix(["/fake/ganpati2"], _handle_ganpati2)
        runner.register_prefix(["/fake/agent_identity"], _handle_agent_identity)
        runner.register_prefix(["/fake/gob-curl"], _handle_gob_curl)
        runner.register_prefix(["/fake/gcloud"], _handle_gcloud)
        runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout=f"Available LOAS2 default role: mdbuser/{loas_principal}\n",
            ),
        )
        runner.register_prefix(
            ["/fake/stubby"],
            ProcessResult(
                args=("/fake/stubby",),
                returncode=0,
                stdout='oauth2_token: "synthetic-ephemeral-token-value"\n',
            ),
        )

    def test_status_three_states_tickets_controllers_root_gcs_and_stdin_closed(
        self,
    ) -> None:
        roster_path = self._dir / "roster.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster()), encoding="utf-8"
        )
        buganizer = FakeBuganizerService()
        buganizer.seed_issue(
            BuganizerIssue(
                issue_id="900101",
                title="groupagent-synth-hub-ready",
                status="FIXED",
                component_id=100001,
                assignee="reviewer@example.test",
            )
        )
        buganizer.seed_issue(
            BuganizerIssue(
                issue_id="900202",
                title="groupagent-synth-hub-prop@example.test",
                status="NEW",
                component_id=100001,
            )
        )
        ctx = self._make_ctx(buganizer=buganizer)
        self._register_common_fakes(ctx, gcs_mode="root")

        cmd = OttoStatusCommand(
            tool_resolver=lambda: _FAKE_TOOLS,
            environ={"HOME": str(self._home)},
            max_workers=1,
        )
        args = argparse.Namespace(agents=[], roster=str(roster_path))
        result = cmd.execute(args, ctx)

        self.assertTrue(result.ok)
        self.assertIsNotNone(result.markdown_table)
        by_id = {entry["id"]: entry for entry in result.data["agents"]}

        # hub-one satisfies source via legacy group and is ready.
        self.assertEqual(by_id["hub-one"]["overall_state"], "ready")
        self.assertEqual(by_id["hub-one"]["access"]["source"]["state"], "serving")
        self.assertEqual(by_id["hub-one"]["gcs"]["status"], "present")
        self.assertEqual(by_id["hub-one"]["ticket"], None)

        # worker-ready is fully serving with ticket b/900101 FIXED.
        self.assertEqual(by_id["worker-ready"]["overall_state"], "ready")
        self.assertEqual(by_id["worker-ready"]["gerrit"]["account_id"], "1002")
        self.assertEqual(by_id["worker-ready"]["ticket"]["issue_id"], "900101")

        # worker-prop has propagating source (membership show Created),
        # propagating build_api (PROPOSED 55001), missing gerrit/gcs/controller.
        prop = by_id["worker-prop"]
        self.assertEqual(prop["overall_state"], "missing")
        self.assertEqual(prop["access"]["source"]["state"], "propagating")
        self.assertEqual(
            prop["access"]["source"]["created_at"], "2026-11-24T12:00:00Z"
        )
        self.assertEqual(prop["access"]["build_api"]["state"], "propagating")
        self.assertEqual(prop["access"]["build_api"]["proposal_id"], "55001")
        self.assertEqual(prop["controllers"]["missing"], ["charlie"])
        self.assertEqual(prop["gcs"]["status"], "missing")
        self.assertEqual(prop["ticket"]["issue_id"], "900202")

        # Every external subprocess invocation must close stdin (input_text="").
        self.assertTrue(ctx.fake_process_runner.calls)
        for call in ctx.fake_process_runner.calls:
            self.assertEqual(call.input_text, "", f"stdin not closed for {call.args}")

        # Agent GCS calls used scoped token env and cleaned up the temp token file.
        gcloud_calls = [
            c for c in ctx.fake_process_runner.calls if c.args[0] == "/fake/gcloud"
        ]
        self.assertTrue(gcloud_calls)
        token_file = gcloud_calls[0].env["CLOUDSDK_AUTH_ACCESS_TOKEN_FILE"]
        self.assertEqual(
            gcloud_calls[0].env["CLOUDSDK_CORE_ACCOUNT"],
            "groupagent-synth-hub-ready@example.test",
        )
        self.assertFalse(Path(token_file).exists())

    def test_spoke_403_gcs_fallback_and_troubleshoot_script_reuse(self) -> None:
        stub_script = self._dir / "troubleshoot.sh"
        stub_script.write_text("#!/bin/sh\n", encoding="utf-8")
        roster_path = self._dir / "roster_ts.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster(troubleshoot_script=str(stub_script))),
            encoding="utf-8",
        )
        ctx = self._make_ctx()
        self._register_common_fakes(ctx, gcs_mode="spoke_403")
        ctx.fake_process_runner.register_prefix(
            ["/fake/bash", str(stub_script)],
            lambda call: ProcessResult(
                args=call.args,
                returncode=0,
                stdout=(
                    "  [PASS] 'x' IS a member of mdb/synth-source-access\n"
                    "  [PASS] 'x' IS a member of mdb/synth-build-api\n"
                    "  [PASS] 'x' IS a member of mdb/synth-cloud-access\n"
                    "  [PASS] Gerrit account 'x@example.test' exists (account_id: 4242).\n"
                ),
            ),
        )

        cmd = OttoStatusCommand(
            tool_resolver=lambda: _FAKE_TOOLS,
            environ={"HOME": str(self._home)},
            max_workers=1,
        )
        result = cmd.execute(
            argparse.Namespace(agents=[], roster=str(roster_path)), ctx
        )

        self.assertEqual(result.data["gcs_visibility"], "doctor_fallback")
        by_id = {entry["id"]: entry for entry in result.data["agents"]}
        self.assertEqual(by_id["hub-one"]["gcs"]["status"], "present")
        self.assertEqual(by_id["hub-one"]["gcs"]["source"], "doctor_report")
        self.assertEqual(by_id["worker-ready"]["gcs"]["status"], "present")
        self.assertEqual(
            by_id["worker-ready"]["gcs"]["source"], "managed_folder_describe"
        )
        self.assertEqual(by_id["worker-prop"]["gcs"]["status"], "unknown")
        self.assertEqual(by_id["worker-ready"]["gerrit"]["source"], "troubleshoot_script")
        self.assertEqual(by_id["worker-ready"]["gerrit"]["account_id"], "4242")

    def test_hub_cap_violation_and_issues_no_proxy_fallback(self) -> None:
        roster_path = self._dir / "roster_cap.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster(max_workers_per_hub=1)),
            encoding="utf-8",
        )

        class _FailingProxyBuganizer(FakeBuganizerService):
            def search_issues(self, query: str, **kwargs: Any) -> list[BuganizerIssue]:
                del query, kwargs
                raise ExecutionError("local proxy socket refused")

        ctx = self._make_ctx(buganizer=_FailingProxyBuganizer())
        self._register_common_fakes(ctx, gcs_mode="root")
        ctx.fake_process_runner.register_prefix(
            ["/fake/issues", "--enable_local_proxy=false"],
            ProcessResult(
                args=("/fake/issues",),
                returncode=0,
                stdout=(
                    "Issue ID: 900777\n"
                    "Assignee: owner@example.test\n"
                    "Status: ACCEPTED\n"
                    "Priority: P1\n"
                    "Title: groupagent-synth-hub-ready\n"
                ),
            ),
        )

        cmd = OttoStatusCommand(
            tool_resolver=lambda: _FAKE_TOOLS,
            environ={"HOME": str(self._home)},
            max_workers=1,
        )
        result = cmd.execute(
            argparse.Namespace(agents=[], roster=str(roster_path)), ctx
        )

        self.assertEqual(result.data["summary_counts"]["cap_violations"], 1)
        self.assertEqual(result.data["hub_caps"][0]["status"], "exceeded")
        by_id = {entry["id"]: entry for entry in result.data["agents"]}
        self.assertEqual(by_id["worker-ready"]["ticket"]["issue_id"], "900777")
        self.assertEqual(by_id["worker-ready"]["ticket"]["status"], "ACCEPTED")

    def test_refuses_shared_capsule_sa_when_not_agent_loas(self) -> None:
        roster_path = self._dir / "roster.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster()), encoding="utf-8"
        )
        ctx = self._make_ctx()
        self._register_common_fakes(
            ctx,
            loas_principal="human-user",
            gcloud_account="capsule-sa-ar@shared-pool.iam.gserviceaccount.com",
        )

        cmd = OttoStatusCommand(
            tool_resolver=lambda: _FAKE_TOOLS,
            environ={"HOME": str(self._home)},
            max_workers=1,
        )
        result = cmd.execute(
            argparse.Namespace(agents=["worker-ready"], roster=str(roster_path)), ctx
        )

        self.assertEqual(result.data["gcs_visibility"], "unavailable")
        self.assertIn("shared SA", result.data["warnings"][0])


class OttoParserAndHygieneTest(unittest.TestCase):
    """Verifies parser wiring and confirms zero internal identifiers in aemu."""

    def test_parser_binds_otto_group_and_status_subcommand(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        subparsers = parser.add_subparsers(dest="subcommand")
        otto.register_parser(subparsers)

        args = parser.parse_args(
            ["otto", "status", "worker-a", "--roster", "/tmp/r.json", "--json"]
        )
        self.assertEqual(args.otto_cmd, "status")
        self.assertEqual(args.agents, ["worker-a"])
        self.assertEqual(args.roster, "/tmp/r.json")
        self.assertTrue(args.json)
        self.assertIsInstance(
            getattr(args, COMMAND_INSTANCE_ATTR), OttoStatusCommand
        )

    def test_group_without_subcommand_raises_usage_error_in_json_mode(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        subparsers = parser.add_subparsers(dest="subcommand")
        otto.register_parser(subparsers)
        args = parser.parse_args(["otto"])
        ctx = ExecutionContext.for_testing("/tmp/otto-parser-test", json_mode=True)
        err_buf = io.StringIO()
        dispatcher = CliDispatcher(
            renderer=OutputRenderer(stdout=io.StringIO(), stderr=err_buf)
        )

        exit_code = dispatcher.dispatch(args, ctx=ctx)
        self.assertNotEqual(exit_code, 0)
        self.assertIn("Missing 'otto' subcommand", err_buf.getvalue())

    def test_otto_package_has_no_hardcoded_group_or_identity_literals(self) -> None:
        import re

        otto_dir = Path(__file__).resolve().parents[2] / "src" / "commands" / "otto"
        group_literal = re.compile(r"mdb/[a-z][a-z0-9-]+")
        long_numeric_id = re.compile(r"\b\d{7,}\b")
        for py_file in sorted(otto_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            self.assertIsNone(
                group_literal.search(text),
                f"Hardcoded mdb group literal found in {py_file.name}",
            )
            self.assertIsNone(
                long_numeric_id.search(text),
                f"Hardcoded long numeric ID found in {py_file.name}",
            )


class OttoStatusRegressionsAndConcurrencyTest(unittest.TestCase):
    """Regression tests for PS1 review findings, concurrency, and UTF-8 paths."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._dir = Path(self._tmp.name)
        self._home = self._dir / "home"
        self._home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_ctx(self) -> ExecutionContext:
        factory = FakeServiceFactory()
        return ExecutionContext.for_testing(
            self._dir / "ctx", factory=factory
        )

    def test_gerrit_unconfigured_serializes_unconfigured_and_renders_dash(self) -> None:
        status = access_parsers.GerritAccountStatus(exists=None, source="unconfigured")
        data = status.to_dict()
        self.assertEqual(data["state"], access_parsers.STATE_UNCONFIGURED)
        self.assertIsNone(data["exists"])
        self.assertEqual(status_render._format_gerrit_cell({"gerrit": data}), "-")

    def test_gerrit_gob_curl_html_error_page_is_error_not_missing(self) -> None:
        roster_path = self._dir / "roster_gerrit_html.json"
        roster_path.write_text(json.dumps(_make_synthetic_roster()), encoding="utf-8")
        roster = load_roster(roster_path)
        agents = {agent.id: agent for agent in roster.agents}
        ctx = self._make_ctx()

        def _gob_curl(call: FakeProcessCall) -> ProcessResult:
            url = call.args[-1]
            if "groupagent-synth-hub-prop" in url:
                body = "Account 'groupagent-synth-hub-prop@example.test' not found\n"
            elif "groupagent-synth-hub-ready" in url:
                body = (
                    "<!DOCTYPE html><html lang=en><style>body{color:red}</style>"
                    "<title>Error 400 (Bad Request)!!1</title>"
                    "<p>User has no Gerrit Account.</p>\n"
                )
            else:
                body = "<!DOCTYPE html><title>Error NOT_FOUND</title>\nerror_type: HOST_NOT_FOUND\n"
            return ProcessResult(args=call.args, returncode=0, stdout=body)

        ctx.fake_process_runner.register_prefix(["/fake/gob-curl"], _gob_curl)
        for agent_id, want_state, want_detail in (
            ("hub-one", access_parsers.STATE_ERROR, "HOST_NOT_FOUND"),
            ("worker-ready", access_parsers.STATE_ERROR, "User has no Gerrit Account"),
            ("worker-prop", access_parsers.STATE_MISSING, ""),
        ):
            status = access_probes._probe_gerrit_via_gob_curl(
                ctx.process_runner, _FAKE_TOOLS, agents[agent_id], "synth-review", "example.test"
            )
            self.assertEqual(status.to_dict()["state"], want_state, agent_id)
            self.assertIn(want_detail, status.error or "")

    def test_non_source_agent_missing_gerrit_stays_ready_and_403_guards_404(self) -> None:
        raw = _make_synthetic_roster()
        raw["agents"].append(
            {
                "id": "worker-nosrc",
                "name": "Worker NoSrc",
                "ldap": "groupagent-synth-nosrc",
                "role": "worker",
                "hub": "hub-one",
                "reports_to": "hub-one",
                "pod": "Core",
                "lane": "Ops",
                "stewards": ["lead-a"],
                "mention_only": True,
                "required_access": ["team_group", "cloud_access"],
                "gcs_folder": "agents/worker-nosrc/",
            }
        )
        roster_path = self._dir / "roster_nosrc.json"
        roster_path.write_text(json.dumps(raw), encoding="utf-8")
        roster = load_roster(roster_path)
        nosrc = next(a for a in roster.agents if a.id == "worker-nosrc")
        record = status_render.evaluate_agent_record(
            roster,
            nosrc,
            access={
                spec.id: access_parsers.AccessProbeResult(
                    access_id=spec.id,
                    label=spec.label,
                    group=spec.group,
                    required=spec.id in nosrc.required_access,
                    state=(
                        access_parsers.STATE_SERVING
                        if spec.id in nosrc.required_access
                        else access_parsers.STATE_MISSING
                    ),
                    aclcheck="OK" if spec.id in nosrc.required_access else "Denied",
                )
                for spec in roster.fleet.access
            },
            gerrit=access_parsers.GerritAccountStatus(
                exists=False, source="gob_curl"
            ),
            ticket=None,
            controllers=fleet_probes.ControllerComplianceStatus(
                status="skipped", required_group=""
            ),
            gcs=gcs_probes.GcsFolderStatus(
                folder="agents/worker-nosrc/", status="ok", source="root_list"
            ),
        )
        self.assertEqual(record["overall_state"], "ready")
        self.assertEqual(record["gerrit"]["state"], access_parsers.STATE_MISSING)
        # Verify _is_permission_denied blocks _is_not_found even when both 403 and 404 appear.
        self.assertTrue(
            gcs_probes._is_permission_denied(
                "HTTPError 403: caller does not have storage.objects.list (404)", ""
            )
        )
        self.assertFalse(
            gcs_probes._is_not_found(
                "HTTPError 403: caller does not have storage.objects.list (404)", ""
            )
        )

    def test_parse_aclcheck_multi_unexpected_line_avoids_keyerror(self) -> None:
        verdicts, err = access_parsers.parse_aclcheck_output(
            "Error: UNAVAILABLE\nagent-a : OK\n",
            "backend unavailable",
            1,
            ["agent-a", "agent-b"],
        )
        self.assertEqual(verdicts, {"agent-a": "OK", "agent-b": "Error"})
        self.assertIsNotNone(err)
        self.assertIn("backend unavailable", err or "")

        roster_path = self._dir / "roster.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster()), encoding="utf-8"
        )
        roster = load_roster(roster_path)
        ctx = self._make_ctx()
        ctx.fake_process_runner.register_prefix(
            ["/fake/aclcheck"],
            ProcessResult(
                args=("/fake/aclcheck",),
                returncode=1,
                stdout="Error: UNAVAILABLE\n",
                stderr="rpc failed",
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/gob-curl"],
            ProcessResult(args=("/fake/gob-curl",), returncode=0, stdout='{"_account_id": 1}'),
        )
        access_by_agent, _ = access_probes.probe_fleet_access(
            ctx.process_runner, _FAKE_TOOLS, roster, roster.agents, max_workers=1
        )
        team_res = access_by_agent["worker-ready"]["team_group"]
        self.assertEqual(team_res.state, access_parsers.STATE_ERROR)
        self.assertIn("rpc failed", team_res.detail or "")

    def test_ganpati_ancestors_error_skips_membership_show_fallback(self) -> None:
        roster_path = self._dir / "roster.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster()), encoding="utf-8"
        )
        roster = load_roster(roster_path)
        agent = roster.agents[1]
        ctx = self._make_ctx()
        ctx.fake_process_runner.register_prefix(
            ["/fake/ganpati2", "--deadline=30", "proposal"],
            ProcessResult(args=("/fake/ganpati2",), returncode=0, stdout=""),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/ganpati2", "--deadline=30", "ancestors"],
            ProcessResult(
                args=("/fake/ganpati2",),
                returncode=1,
                stdout="UNAUTHENTICATED: expired cert",
                stderr="",
            ),
        )
        _, _, ganpati_err = access_probes._probe_ganpati_for_agent(
            ctx.process_runner,
            _FAKE_TOOLS,
            agent,
            ["synth-source-access", "synth-build-api"],
            frozenset({"synth-source-access", "synth-build-api"}),
            {},
        )
        self.assertIn("UNAUTHENTICATED", ganpati_err or "")
        show_calls = [
            c for c in ctx.fake_process_runner.calls if "membership" in c.args
        ]
        self.assertEqual(show_calls, [])

    def test_gcs_auth_fchmod_error_closes_fd_and_human_auth_keeps_base_env(self) -> None:
        ctx = self._make_ctx()
        ctx.fake_process_runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout="Available LOAS2 default role: mdbuser/groupagent-synth-ready\n",
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/stubby"],
            ProcessResult(
                args=("/fake/stubby",),
                returncode=0,
                stdout='oauth2_token: "fake-scoped-token"\n',
            ),
        )

        # Invalid email_domain fails before stubby call.
        with GcsAuthSession(
            ctx.process_runner,
            _FAKE_TOOLS,
            scope_suffix="devstorage.read_only",
            email_domain="bad'domain",
            base_env={"HOME": str(self._home)},
        ) as bad_auth:
            self.assertFalse(bad_auth.ok)
            self.assertIn("Invalid roster email_domain", bad_auth.error or "")

        # fchmod failure closes the fd without leaking and unlinks temp file.
        captured_fds: list[int] = []

        def _failing_fchmod(fd: int, mode: int) -> None:
            del mode
            captured_fds.append(fd)
            raise OSError("fchmod blocked")

        with mock.patch("os.fchmod", side_effect=_failing_fchmod):
            path, err = cli_tools._write_scoped_token_file(
                self._home / ".config" / "gcp", "tok"
            )
        self.assertIsNone(path)
        self.assertIn("Check directory permissions", err or "")
        self.assertEqual(len(captured_fds), 1)
        with self.assertRaises(OSError):
            os.fstat(captured_fds[0])
        self.assertEqual(list((self._home / ".config" / "gcp").glob(".otto_gcs_token.*")), [])

        # Human auth propagates base_env to gcloud config and GcsAuthContext.
        human_ctx = self._make_ctx()
        human_ctx.fake_process_runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout="Available LOAS2 default role: mdbuser/alice\n",
            ),
        )
        human_ctx.fake_process_runner.register_prefix(
            ["/fake/gcloud", "config", "get-value", "account"],
            ProcessResult(
                args=("/fake/gcloud",), returncode=0, stdout="alice@example.test\n"
            ),
        )
        custom_env = {"HOME": str(self._home), "CLOUDSDK_CONFIG": "/tmp/custom-gcp"}
        with GcsAuthSession(
            human_ctx.process_runner,
            _FAKE_TOOLS,
            scope_suffix="devstorage.read_only",
            email_domain="example.test",
            base_env=custom_env,
        ) as human_auth:
            self.assertTrue(human_auth.ok)
            self.assertEqual(human_auth.env, custom_env)
        gcloud_call = next(
            c for c in human_ctx.fake_process_runner.calls if c.args[0] == "/fake/gcloud"
        )
        self.assertEqual(gcloud_call.env, custom_env)

    def test_controllers_partial_error_and_non_source_gating(self) -> None:
        raw = _make_synthetic_roster()
        raw["agents"].append(
            {
                "id": "worker-nosource",
                "name": "Worker NoSource",
                "ldap": "groupagent-synth-nosource",
                "role": "worker",
                "hub": "hub-one",
                "reports_to": "hub-one",
                "pod": "Core",
                "lane": "Ops",
                "stewards": ["lead-a"],
                "mention_only": True,
                "required_access": ["team_group", "cloud_access"],
                "gcs_folder": "agents/worker-nosource/",
            }
        )
        roster_path = self._dir / "roster_ctrl.json"
        roster_path.write_text(json.dumps(raw), encoding="utf-8")
        roster = load_roster(roster_path)

        ctx = self._make_ctx()

        def _resolve_handler(call: FakeProcessCall) -> ProcessResult:
            if "groupagent-synth-hub-ready" in " ".join(call.args):
                return ProcessResult(
                    args=call.args, returncode=0, stdout='{"users": ["alice", "bob"]}'
                )
            return ProcessResult(args=call.args, returncode=0, stdout='["bad-list"]')

        ctx.fake_process_runner.register_prefix(
            ["/fake/agent_identity"], _resolve_handler
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/aclcheck"],
            ProcessResult(
                args=("/fake/aclcheck",),
                returncode=1,
                stdout="alice : OK\n",
                stderr="bob lookup failed",
            ),
        )
        res = fleet_probes.probe_controllers(
            ctx.process_runner, _FAKE_TOOLS, roster, roster.agents, max_workers=1
        )
        self.assertEqual(res["worker-nosource"].status, "skipped")
        self.assertEqual(res["worker-ready"].status, "error")
        self.assertIn("bob lookup failed", res["worker-ready"].error or "")
        self.assertEqual(res["hub-one"].status, "error")
        self.assertIn("groupagent-synth-hub", res["hub-one"].error or "")
        self.assertIn("list", res["hub-one"].error or "")

    def test_controller_batch_error_scoped_to_agents_with_errored_controllers(self) -> None:
        roster_path = self._dir / "roster_ctrl_scope.json"
        roster_path.write_text(json.dumps(_make_synthetic_roster()), encoding="utf-8")
        roster = load_roster(roster_path)
        ctx = self._make_ctx()

        def _resolve_handler(call: FakeProcessCall) -> ProcessResult:
            users = ["bob"] if "groupagent-synth-hub-prop" in " ".join(call.args) else ["alice"]
            return ProcessResult(args=call.args, returncode=0, stdout=json.dumps({"users": users}))

        ctx.fake_process_runner.register_prefix(["/fake/agent_identity"], _resolve_handler)
        ctx.fake_process_runner.register_prefix(
            ["/fake/aclcheck"],
            ProcessResult(
                args=("/fake/aclcheck",), returncode=1, stdout="alice: OK\n", stderr="bob lookup failed"
            ),
        )
        res = fleet_probes.probe_controllers(
            ctx.process_runner, _FAKE_TOOLS, roster, roster.agents, max_workers=1
        )
        self.assertEqual(res["hub-one"].status, "ok")
        self.assertEqual(res["worker-ready"].status, "ok")
        self.assertEqual(res["worker-prop"].status, "error")
        self.assertIn("bob lookup failed", res["worker-prop"].error or "")

    def test_gcs_doctor_errors_and_self_describe_404_surface_clearly(self) -> None:
        roster_path = self._dir / "roster_gcs.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster()), encoding="utf-8"
        )
        roster = load_roster(roster_path)
        ctx = self._make_ctx()
        ctx.fake_process_runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout="Available LOAS2 default role: mdbuser/groupagent-synth-hub-ready\n",
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/stubby"],
            ProcessResult(
                args=("/fake/stubby",),
                returncode=0,
                stdout='oauth2_token: "fake-scoped-token"\n',
            ),
        )

        def _gcloud_handler(call: FakeProcessCall) -> ProcessResult:
            joined = " ".join(call.args)
            if "managed-folders list" in joined:
                return ProcessResult(
                    args=call.args, returncode=1, stderr="ERROR: 403 Permission denied"
                )
            if "managed-folders describe" in joined:
                return ProcessResult(
                    args=call.args, returncode=1, stderr="ERROR: 404 Not Found"
                )
            if "storage ls" in joined:
                return ProcessResult(
                    args=call.args,
                    returncode=0,
                    stdout=(
                        "gs://synth-agent-bucket/agents/shared/doctor/hub-one.json\n"
                        "gs://synth-agent-bucket/agents/shared/doctor/worker-prop.json\n"
                    ),
                )
            if "hub-one.json" in joined:
                return ProcessResult(args=call.args, returncode=0, stdout="{not-json")
            return ProcessResult(
                args=call.args, returncode=1, stderr="ERROR: 503 transient cat failure"
            )

        ctx.fake_process_runner.register_prefix(["/fake/gcloud"], _gcloud_handler)
        gcs_map, visibility, _ = gcs_probes.probe_gcs_folders(
            ctx.process_runner,
            _FAKE_TOOLS,
            roster,
            roster.agents,
            base_env={"HOME": str(self._home)},
        )
        self.assertEqual(visibility, "doctor_fallback")
        self.assertEqual(gcs_map["worker-ready"].status, "missing")
        self.assertEqual(gcs_map["hub-one"].status, "error")
        self.assertIn("invalid JSON", gcs_map["hub-one"].detail or "")
        self.assertEqual(gcs_map["worker-prop"].status, "error")
        self.assertIn("failed to read doctor report", gcs_map["worker-prop"].detail or "")

    def test_roster_validation_rejects_string_lists_and_bad_source_access(self) -> None:
        bad_aliases = _make_synthetic_roster()
        bad_aliases["agents"][1]["aliases"] = "not-a-list"
        p1 = self._dir / "bad_aliases.json"
        p1.write_text(json.dumps(bad_aliases), encoding="utf-8")
        with self.assertRaises(UsageError) as ctx1:
            load_roster(p1)
        self.assertIn("not-a-list", ctx1.exception.message)

        bad_stewards = _make_synthetic_roster()
        bad_stewards["agents"][1]["stewards"] = 123
        p2 = self._dir / "bad_stewards.json"
        p2.write_text(json.dumps(bad_stewards), encoding="utf-8")
        with self.assertRaises(UsageError) as ctx2:
            load_roster(p2)
        self.assertIn("int", ctx2.exception.message)

        bad_src = _make_synthetic_roster()
        bad_src["fleet"]["source_access"] = "invalid-string"
        p3 = self._dir / "bad_src.json"
        p3.write_text(json.dumps(bad_src), encoding="utf-8")
        with self.assertRaises(UsageError) as ctx3:
            load_roster(p3)
        self.assertIn("invalid-string", ctx3.exception.message)

    def test_hub_caps_subset_marks_partial_and_counts_propagating(self) -> None:
        roster_path = self._dir / "roster_caps.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster(max_workers_per_hub=2)),
            encoding="utf-8",
        )
        roster = load_roster(roster_path)
        ready_probe = access_parsers.AccessProbeResult(
            access_id="source",
            label="Source",
            group="synth-source-access",
            required=True,
            state=access_parsers.STATE_SERVING,
            aclcheck="OK",
        )
        subset_caps = status_render.build_hub_caps(
            roster,
            [roster.agents[1]],
            {"worker-ready": {"source": ready_probe}},
        )
        self.assertTrue(subset_caps[0]["partial"])
        self.assertEqual(subset_caps[0]["unchecked_workers"], ["worker-prop"])
        md = status_render.render_status_markdown(
            [], subset_caps, max_source_workers_per_hub=2, gcs_visibility="root", warnings=[]
        )
        self.assertIn("1*", md)
        self.assertIn("Partial hub selection", md)

        # Serving + propagating > cap triggers exceeded even when serving <= cap.
        raw_cap1 = _make_synthetic_roster(max_workers_per_hub=1)
        raw_cap1["agents"][2]["required_access"] = ["team_group", "cloud_access"]
        p_cap1 = self._dir / "roster_cap1.json"
        p_cap1.write_text(json.dumps(raw_cap1), encoding="utf-8")
        roster_cap1 = load_roster(p_cap1)
        prop_probe = access_parsers.AccessProbeResult(
            access_id="source",
            label="Source",
            group="synth-source-access",
            required=False,
            state=access_parsers.STATE_PROPAGATING,
            aclcheck="Denied",
        )
        caps = status_render.build_hub_caps(
            roster_cap1,
            roster_cap1.agents,
            {
                "worker-ready": {"source": ready_probe},
                "worker-prop": {"source": prop_probe},
            },
        )
        self.assertFalse(caps[0]["partial"])
        self.assertEqual(caps[0]["status"], "exceeded")

    def test_concurrent_max_workers_4_and_non_ascii_roster_path(self) -> None:
        unicode_dir = self._dir / "täst_中文_🚀"
        unicode_dir.mkdir(parents=True, exist_ok=True)
        raw = _make_synthetic_roster()
        raw["agents"][1]["name"] = "Worker Ω 中文"
        roster_path = unicode_dir / "agent_roster.json"
        roster_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        ctx = self._make_ctx()
        def _all_ok_aclcheck(call: FakeProcessCall) -> ProcessResult:
            principals = call.args[2:]
            if len(principals) == 1:
                return ProcessResult(args=call.args, returncode=0, stdout="OK\n")
            return ProcessResult(
                args=call.args,
                returncode=0,
                stdout="".join(f"{p} : OK\n" for p in principals),
            )

        ctx.fake_process_runner.register_prefix(["/fake/aclcheck"], _all_ok_aclcheck)
        ctx.fake_process_runner.register_prefix(
            ["/fake/agent_identity"],
            ProcessResult(
                args=("/fake/agent_identity",),
                returncode=0,
                stdout='{"users": ["alice"]}',
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/gob-curl"],
            ProcessResult(
                args=("/fake/gob-curl",),
                returncode=0,
                stdout=')]}\'\n{"_account_id": 777}\n',
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout="Available LOAS2 default role: mdbuser/groupagent-synth-hub-ready\n",
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/stubby"],
            ProcessResult(
                args=("/fake/stubby",),
                returncode=0,
                stdout='oauth2_token: "fake-scoped-token"\n',
            ),
        )
        ctx.fake_process_runner.register_prefix(
            ["/fake/gcloud", "storage", "managed-folders", "list"],
            ProcessResult(
                args=("/fake/gcloud",),
                returncode=0,
                stdout=json.dumps(
                    [
                        {"name": "agents/hub-one/"},
                        {"name": "agents/ready/"},
                        {"name": "agents/prop/"},
                    ]
                ),
            ),
        )

        cmd = OttoStatusCommand(
            tool_resolver=lambda: _FAKE_TOOLS,
            environ={"HOME": str(self._home)},
            max_workers=4,
        )
        result = cmd.execute(
            argparse.Namespace(agents=[], roster=str(roster_path)), ctx
        )
        self.assertEqual(result.data["summary_counts"]["ready"], 3)
        by_id = {entry["id"]: entry for entry in result.data["agents"]}
        self.assertEqual(by_id["worker-ready"]["name"], "Worker Ω 中文")

    def test_ps2_regressions_partial_aclcheck_token_leak_and_403_path_with_404(self) -> None:
        # 1. Partial aclcheck stdout with empty stderr must not blame 'a : OK' on 'b'.
        verdicts, err = access_parsers.parse_aclcheck_output(
            "agent-a : OK\n", "", 1, ["agent-a", "agent-b"]
        )
        self.assertEqual(verdicts, {"agent-a": "OK", "agent-b": "Error"})
        self.assertIn("without verdicts for agent-b", err or "")
        self.assertNotIn("agent-a : OK", err or "")

        # 2. Failed/timed-out CorpLogin.Exchange must never echo stdout token in error.
        tok_ctx = self._make_ctx()
        tok_ctx.fake_process_runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout="Available LOAS2 default role: mdbuser/groupagent-synth-ready\n",
            ),
        )
        tok_ctx.fake_process_runner.register_prefix(
            ["/fake/stubby"],
            ProcessResult(
                args=("/fake/stubby",),
                returncode=124,
                stdout='oauth2_token: "SECRET_SHOULD_NEVER_LEAK"\n',
                stderr="",
                timed_out=True,
            ),
        )
        with GcsAuthSession(
            tok_ctx.process_runner,
            _FAKE_TOOLS,
            scope_suffix="devstorage.read_only",
            email_domain="example.test",
            base_env={"HOME": str(self._home)},
        ) as auth:
            self.assertFalse(auth.ok)
            self.assertIn("timed out", auth.error or "")
            self.assertNotIn("SECRET_SHOULD_NEVER_LEAK", auth.error or "")

        # 3. HTTP 403 stderr mentioning a path containing '404' must not match 404.
        stderr_403_with_404_path = (
            "ERROR: (gcloud.storage.managed-folders.describe) HTTPError 403: "
            "caller does not have storage.managedFolders.get access; "
            "token file /tmp/otto-review-140412-ps2/.token"
        )
        self.assertTrue(gcs_probes._is_permission_denied(stderr_403_with_404_path, ""))
        self.assertFalse(gcs_probes._is_not_found(stderr_403_with_404_path, ""))

        roster_path = self._dir / "roster_403.json"
        roster_path.write_text(
            json.dumps(_make_synthetic_roster()), encoding="utf-8"
        )
        roster = load_roster(roster_path)
        gcs_ctx = self._make_ctx()
        gcs_ctx.fake_process_runner.register_prefix(
            ["/fake/loas_check"],
            ProcessResult(
                args=("/fake/loas_check",),
                returncode=0,
                stdout="Available LOAS2 default role: mdbuser/groupagent-synth-hub-ready\n",
            ),
        )
        gcs_ctx.fake_process_runner.register_prefix(
            ["/fake/stubby"],
            ProcessResult(
                args=("/fake/stubby",),
                returncode=0,
                stdout='oauth2_token: "fake-scoped-token"\n',
            ),
        )
        gcs_ctx.fake_process_runner.register_prefix(
            ["/fake/gcloud"],
            ProcessResult(
                args=("/fake/gcloud",),
                returncode=1,
                stderr=stderr_403_with_404_path,
            ),
        )
        gcs_map, visibility, warn = gcs_probes.probe_gcs_folders(
            gcs_ctx.process_runner,
            _FAKE_TOOLS,
            roster,
            roster.agents,
            base_env={"HOME": str(self._home)},
        )
        self.assertEqual(visibility, "doctor_fallback")
        self.assertIsNotNone(warn)
        self.assertEqual(gcs_map["worker-ready"].status, "error")
        self.assertEqual(gcs_map["hub-one"].status, "error")


if __name__ == "__main__":
    unittest.main()
