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

"""Unit tests for spoke_specs and deploy_spokes."""

from __future__ import annotations

from collections.abc import Sequence
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import deploy_spokes  # noqa: E402
import spoke_specs  # noqa: E402

DEFAULT_FAKE_LFA_CELLS = 600


class FakeRunner:
    """Deterministic fake subprocess runner recording all invoked commands."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.acl_results: dict[tuple[str, str], bool] = {}
        self.ganpati_gaia_ids: dict[str, str | None] = {}
        self.lfa_cells: dict[str, int] = {}
        self.source_bugs: dict[str, str] = {}
        self.marina_ops: dict[str, dict[str, object]] = {}
        self.op_counter = 0

    def __call__(
        self,
        args: Sequence[str],
        cwd: Path | None = None,
        timeout_sec: int = 300,
    ) -> deploy_spokes.CommandResult:
        del cwd, timeout_sec
        cmd = tuple(args)
        self.calls.append(cmd)
        binary = cmd[0]

        if binary == deploy_spokes.ACLCHECK_BIN:
            allowed = self.acl_results.get((cmd[1], cmd[2]), True)
            return deploy_spokes.CommandResult(cmd, 0 if allowed else 1, "", "")
        if binary == deploy_spokes.GANPATI2_BIN:
            return self._handle_ganpati(cmd)
        if binary == deploy_spokes.MARINA_BIN and cmd[1] == "create-identity":
            self.op_counter += 1
            payload = json.dumps({"name": f"operations/op-{self.op_counter}"})
            return deploy_spokes.CommandResult(cmd, 0, payload, "")
        if binary == deploy_spokes.MARINA_BIN and cmd[1] == "get-operation":
            op = self.marina_ops.get(cmd[2], {"done": True, "metadata": {}})
            return deploy_spokes.CommandResult(cmd, 0, json.dumps(op), "")
        if binary == deploy_spokes.ISSUES_BIN and cmd[1:3] == ("readonly", "search"):
            return self._handle_issues_search(cmd)
        if binary == deploy_spokes.STUBBY_BIN and "ACLChecker.CheckACL" in cmd:
            return self._handle_lfa_check(cmd)
        return deploy_spokes.CommandResult(cmd, 0, "OK\n", "")

    def _handle_ganpati(self, cmd: tuple[str, ...]) -> deploy_spokes.CommandResult:
        if cmd[1:3] == ("user", "show"):
            ident = cmd[3].removeprefix("--id=").removesuffix(".prod")
            gaia = self.ganpati_gaia_ids.get(ident)
            if gaia is None:
                return deploy_spokes.CommandResult(cmd, 1, "", "User not found")
            return deploy_spokes.CommandResult(cmd, 0, f"  Gaia ID: {gaia}\n", "")
        return deploy_spokes.CommandResult(cmd, 0, "Proposal 101500001 created\n", "")

    def _handle_issues_search(self, cmd: tuple[str, ...]) -> deploy_spokes.CommandResult:
        query = cmd[3]
        matched = next(
            ((ident, bug) for ident, bug in self.source_bugs.items() if ident in query),
            None,
        )
        if matched is None:
            empty_msg = f'No issues found matching query: {query}\r\n'
            return deploy_spokes.CommandResult(cmd, 0, empty_msg, "")
        matched_ident, matched_bug = matched
        stdout = (
            f'Showing first 1 issue(s) matching query "{query}":\r\n'
            f"Issue ID: {matched_bug}\r\n"
            f"Title: {matched_ident}@google.com\r\n"
        )
        return deploy_spokes.CommandResult(cmd, 0, stdout, "")

    def _handle_lfa_check(self, cmd: tuple[str, ...]) -> deploy_spokes.CommandResult:
        cells = next(
            (
                cell_count
                for ident, cell_count in self.lfa_cells.items()
                if f'member: "{ident}"' in cmd[-1]
            ),
            DEFAULT_FAKE_LFA_CELLS,
        )
        return deploy_spokes.CommandResult(cmd, 0, f"found_cells: {cells}\n", "")


class SpokeSpecsTest(unittest.TestCase):
    """Verifies spoke definitions, personas, mention-only rules, and ACLs."""

    def test_all_four_spokes_defined_with_expected_identities(self) -> None:
        self.assertEqual(
            spoke_specs.DEFAULT_SPOKE_ORDER,
            ("vulcan", "argus", "seldon", "orion"),
        )
        expected_lanes = {
            "vulcan": (2, "groupagent-android-emulator-vulcan"),
            "argus": (3, "groupagent-android-emulator-argus"),
            "seldon": (4, "groupagent-android-emulator-seldon"),
            "orion": (5, "groupagent-android-emulator-orion"),
        }
        for name, (lane, identity) in expected_lanes.items():
            spec = spoke_specs.SPOKE_SPECS[name]
            self.assertEqual(spec.lane_number, lane)
            self.assertEqual(spec.identity, identity)
            self.assertEqual(spec.username_suffix, f"android-emulator-{name}")
            self.assertTrue(spec.persona)
            self.assertGreaterEqual(len(spec.responsibilities), 2)

    def test_authorized_group_enables_bidirectional_goldie_and_spoke_trust(self) -> None:
        spoke_csv = spoke_specs.build_authorized_group_csv(include_hub_user=True)
        self.assertEqual(
            spoke_csv.split(","),
            [
                "android-devtools-emulator",
                "mdb/android-devtools-emulator-agents",
                "user/groupagent-android-emulator",
                "user/groupagent-android-emulator-astraea",
                "user/groupagent-android-emulator-vulcan",
                "user/groupagent-android-emulator-argus",
                "user/groupagent-android-emulator-seldon",
                "user/groupagent-android-emulator-orion",
            ],
        )

        hub_csv = spoke_specs.build_authorized_group_csv(include_hub_user=False)
        self.assertEqual(
            hub_csv.split(","),
            [
                "android-devtools-emulator",
                "mdb/android-devtools-emulator-agents",
                "user/groupagent-android-emulator-astraea",
                "user/groupagent-android-emulator-vulcan",
                "user/groupagent-android-emulator-argus",
                "user/groupagent-android-emulator-seldon",
                "user/groupagent-android-emulator-orion",
            ],
        )

    def test_system_instructions_enforce_explicit_mentions_and_hub_handoff(self) -> None:
        for name in spoke_specs.DEFAULT_SPOKE_ORDER:
            spec = spoke_specs.SPOKE_SPECS[name]
            instructions = spoke_specs.build_system_instructions(spec)
            self.assertTrue(instructions.startswith("---\ntrigger: always_on\n---"))
            self.assertIn(f"@{spec.display_name}", instructions)
            self.assertIn(f"<users/{spec.email}>", instructions)
            self.assertIn("ONLY respond when explicitly `@mentioned`", instructions)
            self.assertIn(spoke_specs.HUB_EMAIL, instructions)
            self.assertIn("send-direct-message", instructions)
            self.assertIn("--notify=OWNER", instructions)
            self.assertIn(spec.persona, instructions)
            self.assertNotIn("(studio-main) and studio-main", instructions)
        vulcan_instructions = spoke_specs.build_system_instructions(
            spoke_specs.SPOKE_SPECS["vulcan"]
        )
        self.assertIn("platform/hardware/generic/goldfish (studio-main)", vulcan_instructions)
        self.assertIn("platform/hardware/google/gfxstream (studio-main)", vulcan_instructions)


class DefaultRunnerTest(unittest.TestCase):
    """Verifies the real subprocess runner never blocks on an inherited terminal."""

    def test_default_runner_detaches_stdin(self) -> None:
        completed = subprocess.CompletedProcess(args=["ganpati2"], returncode=0)
        completed.stdout = "ok"
        completed.stderr = ""
        with mock.patch.object(
            deploy_spokes.subprocess, "run", return_value=completed
        ) as fake_run:
            deploy_spokes._default_runner(["ganpati2", "user", "show", "--id=测试_🚀_é.prod"])
        self.assertIs(fake_run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_default_runner_child_sees_eof_on_stdin(self) -> None:
        child = "import sys; print(repr(sys.stdin.read()) + ' 测试_🚀_é')"
        res = deploy_spokes._default_runner([sys.executable, "-c", child], None, 30)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "'' 测试_🚀_é")


class DeploySpokesTest(unittest.TestCase):
    """Verifies CLI parsing, idempotency, permissioning, Unicode paths, and deploy."""

    def test_parse_agent_selection_and_invalid_names(self) -> None:
        all_specs = deploy_spokes.parse_agent_selection("all")
        self.assertEqual([s.short_name for s in all_specs], ["vulcan", "argus", "seldon", "orion"])

        subset = deploy_spokes.parse_agent_selection("seldon, vulcan, seldon")
        self.assertEqual([s.short_name for s in subset], ["seldon", "vulcan"])

        with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "Unknown spoke"):
            deploy_spokes.parse_agent_selection("vulcan,unknown_bot")

    def test_parse_bug_map_normalizes_b_prefix(self) -> None:
        parsed = deploy_spokes.parse_bug_map(["vulcan=b/587000001,argus=587000002"])
        self.assertEqual(parsed, {"vulcan": "587000001", "argus": "587000002"})
        with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "Invalid --source-bug"):
            deploy_spokes.parse_bug_map(["vulcan=not_a_number"])

    def test_unicode_paths_for_state_and_google3_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unicode_root = Path(tmp) / "café_ümlaut_日本語"
            state_path = unicode_root / "state.json"
            deploy_spokes.save_state(state_path, {"vulcan": {"operation": "operations/1"}})
            loaded = deploy_spokes.load_state(state_path)
            self.assertEqual(loaded["vulcan"]["operation"], "operations/1")

            g3 = unicode_root / "google3"
            (g3 / "devtools" / "jetski" / "marina" / "otto").mkdir(parents=True)
            (g3 / "devtools" / "jetski" / "marina" / "otto" / "BUILD").write_text(
                "# stub\n", encoding="utf-8"
            )
            self.assertEqual(
                deploy_spokes.discover_google3_dir(str(unicode_root), "jansene"),
                g3.resolve(),
            )

    def test_create_identities_skips_existing_and_persists_new_operations(self) -> None:
        runner = FakeRunner()
        runner.ganpati_gaia_ids["groupagent-android-emulator-vulcan"] = "999000111"

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            prov = deploy_spokes.SpokeProvisioner(
                user="jansene", state_path=state_path, runner=runner
            )
            specs = deploy_spokes.parse_agent_selection("vulcan,argus")
            prov.create_identities(specs)

            state = deploy_spokes.load_state(state_path)
            self.assertNotIn("vulcan", state)
            self.assertEqual(state["argus"]["operation"], "operations/op-1")

            create_cmds = [
                c for c in runner.calls
                if c[0] == deploy_spokes.MARINA_BIN and c[1] == "create-identity"
            ]
            self.assertEqual(len(create_cmds), 1)
            self.assertIn("--username-suffix=android-emulator-argus", create_cmds[0])
            self.assertIn("--group-name=%android-devtools-emulator.prod", create_cmds[0])

    def test_caller_missing_allowlist_raises_actionable_error(self) -> None:
        runner = FakeRunner()
        runner.acl_results[(deploy_spokes.ALLOWLIST_ACL, "jansene")] = False
        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=runner)

        with self.assertRaisesRegex(
            deploy_spokes.SpokeProvisioningError,
            "go/marina-access-team-identities",
        ):
            prov.verify_caller_prerequisites()

    def test_request_permissions_proposes_groups_and_runs_pdeio_when_bug_known(self) -> None:
        runner = FakeRunner()
        for name in ("vulcan", "argus"):
            ident = f"groupagent-android-emulator-{name}"
            runner.ganpati_gaia_ids[ident] = "123456"
            runner.acl_results[(spoke_specs.TEAM_AGENTS_MDB_GROUP, ident)] = False
            runner.acl_results[(spoke_specs.EMUTF_READERS_MDB_GROUP, ident)] = False
            runner.acl_results[(spoke_specs.CRASH_DREMEL_MDB_GROUP, ident)] = False
            runner.acl_results[(spoke_specs.CRASH_API_MDB_GROUP, ident)] = False
        runner.source_bugs["groupagent-android-emulator-argus"] = "587111222"

        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=runner)
        specs = deploy_spokes.parse_agent_selection("vulcan,argus")
        prov.request_permissions(
            specs,
            source_bugs={"vulcan": "587111000"},
            crash_bug="b/587999999",
        )

        pdeio_calls = [c for c in runner.calls if c[0] == deploy_spokes.PDEIO_ONBOARD_SCRIPT]
        self.assertEqual(len(pdeio_calls), 2)
        self.assertEqual(
            pdeio_calls[0][-2:],
            ("groupagent-android-emulator-vulcan", "587111000"),
        )
        self.assertEqual(
            pdeio_calls[1][-2:],
            ("groupagent-android-emulator-argus", "587111222"),
        )

        ganpati_adds = [
            c for c in runner.calls
            if c[0] == deploy_spokes.GANPATI2_BIN and c[1:3] == ("membership", "add")
        ]
        parents = [next(x for x in c if x.startswith("--parent=")) for c in ganpati_adds]
        self.assertIn("--parent=%android-devtools-emulator-agents.prod", parents)
        self.assertIn("--parent=%crash-dremel-readonly.prod", parents)
        self.assertIn("--parent=%crash-api-users.prod", parents)

    def test_skip_pdeio_requests_ganpati_grants_without_onboarding_script(self) -> None:
        runner = FakeRunner()
        for name in ("vulcan", "argus"):
            ident = f"groupagent-android-emulator-{name}"
            runner.ganpati_gaia_ids[ident] = "123456"
            runner.acl_results[(spoke_specs.TEAM_AGENTS_MDB_GROUP, ident)] = False
            runner.acl_results[(spoke_specs.CLOUD_ACCESS_MDB_GROUP, ident)] = False
        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=runner, skip_pdeio=True)
        prov.request_permissions(
            deploy_spokes.parse_agent_selection("vulcan,argus"),
            source_bugs={"vulcan": "587111000", "argus": "587111222"},
        )

        self.assertFalse(any(c[0] == deploy_spokes.PDEIO_ONBOARD_SCRIPT for c in runner.calls))
        team_adds = [
            c for c in runner.calls
            if c[0] == deploy_spokes.GANPATI2_BIN
            and "--parent=%android-devtools-emulator-agents.prod" in c
        ]
        self.assertEqual(len(team_adds), 2)
        cloud_adds = [
            c for c in runner.calls
            if c[0] == deploy_spokes.GANPATI2_BIN
            and "--parent=%team-agents-cloud-access.prod" in c
        ]
        self.assertEqual(len(cloud_adds), 2)
        self.assertIn("--reason=b/587111000", cloud_adds[0])
        self.assertIn("--reason=b/587111222", cloud_adds[1])

    def test_deploy_spokes_enforces_lfa_gate_and_updates_goldie_hub(self) -> None:
        runner = FakeRunner()
        for spec in spoke_specs.SPOKE_SPECS.values():
            runner.ganpati_gaia_ids[spec.identity] = "777888999"
            runner.lfa_cells[spec.identity] = 612

        with tempfile.TemporaryDirectory() as tmp:
            g3 = Path(tmp) / "google3"
            (g3 / "devtools" / "jetski" / "marina" / "otto").mkdir(parents=True)
            (g3 / "devtools" / "jetski" / "marina" / "otto" / "BUILD").write_text(
                "# stub\n", encoding="utf-8"
            )
            prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=runner)
            prov.deploy_spokes(
                deploy_spokes.parse_agent_selection("all"),
                google3_dir=g3,
                update_hub=True,
            )

        blaze_calls = [
            c for c in runner.calls if c[0] == deploy_spokes.BLAZE_FOR_AGENTS_BIN
        ]
        self.assertEqual(len(blaze_calls), 5)
        for spoke_call in blaze_calls[:4]:
            self.assertIn("--only_reply_when_mentioned=true", spoke_call)
            self.assertIn(
                "--forced_arms=disable_only_reply_when_mentioned:disabled,"
                "proactivity:control,admin_controls:enabled",
                spoke_call,
            )

        hub_call = blaze_calls[4]
        self.assertIn("--identity=groupagent-android-emulator", hub_call)
        self.assertFalse(any(arg.startswith("--display_name=") for arg in hub_call))
        self.assertFalse(any(arg.startswith("--system_instructions=") for arg in hub_call))

    def test_deploy_blocks_until_marina_operation_done(self) -> None:
        runner = FakeRunner()
        ident = "groupagent-android-emulator-vulcan"
        runner.ganpati_gaia_ids[ident] = "777888999"
        runner.lfa_cells[ident] = 612
        runner.marina_ops["operations/op-vulcan"] = {
            "done": False,
            "metadata": {"statusMessage": "waiting for corp ACL snapshot (2CAS) 测试_🚀_é"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            deploy_spokes.save_state(state_path, {"vulcan": {"operation": "operations/op-vulcan"}})
            prov = deploy_spokes.SpokeProvisioner(
                user="jansene", state_path=state_path, runner=runner
            )
            with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "2CAS"):
                prov.deploy_spokes(
                    deploy_spokes.parse_agent_selection("vulcan"),
                    google3_dir=Path("/tmp"),
                    update_hub=False,
                )
            self.assertFalse(
                any(c[0] == deploy_spokes.BLAZE_FOR_AGENTS_BIN for c in runner.calls)
            )

            runner.marina_ops["operations/op-vulcan"] = {"done": True, "metadata": {}}
            prov.deploy_spokes(
                deploy_spokes.parse_agent_selection("vulcan"),
                google3_dir=Path("/tmp"),
                update_hub=False,
            )
            self.assertTrue(
                any(c[0] == deploy_spokes.BLAZE_FOR_AGENTS_BIN for c in runner.calls)
            )

    def test_deploy_blocks_when_lfa_cells_below_threshold(self) -> None:
        runner = FakeRunner()
        runner.ganpati_gaia_ids["groupagent-android-emulator-vulcan"] = "777888999"
        runner.lfa_cells["groupagent-android-emulator-vulcan"] = 120

        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=runner)
        with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "120/578"):
            prov.deploy_spokes(
                deploy_spokes.parse_agent_selection("vulcan"),
                google3_dir=Path("/tmp"),
                wait_for_lfa=False,
            )

    def test_find_source_access_bug_ignores_echoed_component_id_and_prefix_collision(
        self,
    ) -> None:
        empty_runner = FakeRunner()
        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=empty_runner)
        self.assertIsNone(
            prov.find_source_access_bug("groupagent-android-emulator-vulcan")
        )

        def collision_runner(
            args: Sequence[str],
            cwd: Path | None = None,
            timeout_sec: int = 300,
        ) -> deploy_spokes.CommandResult:
            del cwd, timeout_sec
            stdout = (
                'Showing first 2 issue(s) matching query "componentid:2183727 '
                'groupagent-android-emulator-vulcan":\r\n'
                "Issue ID: 587000999\r\n"
                "Title: groupagent-android-emulator-vulcan-sandbox@google.com\r\n"
                "\r\n---\r\n\r\n"
                "Issue ID: 587000123\r\n"
                "Title: groupagent-android-emulator-vulcan@google.com\r\n"
            )
            return deploy_spokes.CommandResult(tuple(args), 0, stdout, "")

        collision_prov = deploy_spokes.SpokeProvisioner(
            user="jansene", runner=collision_runner
        )
        self.assertEqual(
            collision_prov.find_source_access_bug("groupagent-android-emulator-vulcan"),
            "587000123",
        )

    def test_clone_goldie_memory_uses_aip_clone_group_schema(self) -> None:
        runner = FakeRunner()
        runner.ganpati_gaia_ids["groupagent-android-emulator-seldon"] = "624078886586"
        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=runner)
        prov.clone_goldie_memory(deploy_spokes.parse_agent_selection("seldon"))

        stubby_calls = [c for c in runner.calls if c[0] == deploy_spokes.STUBBY_BIN]
        self.assertEqual(len(stubby_calls), 1)
        self.assertIn("learning.gemini.memory.GroupService.CloneGroup", stubby_calls[0])
        self.assertIn(
            'parent: "users/624078886586" '
            'source: "users/1017018116481/groups/default" '
            'group_id: "default"',
            stubby_calls[0][-1],
        )

    def test_deploy_wait_for_lfa_polls_until_marina_operation_done(self) -> None:
        polls = 0
        base = FakeRunner()
        ident = "groupagent-android-emulator-vulcan"
        base.ganpati_gaia_ids[ident] = "777888999"
        base.lfa_cells[ident] = 612

        def polling_runner(
            args: Sequence[str],
            cwd: Path | None = None,
            timeout_sec: int = 300,
        ) -> deploy_spokes.CommandResult:
            nonlocal polls
            if args[0] == deploy_spokes.MARINA_BIN and args[1] == "get-operation":
                polls += 1
                op = {"done": polls >= 2, "metadata": {"statusMessage": "waiting for 2CAS"}}
                return deploy_spokes.CommandResult(tuple(args), 0, json.dumps(op), "")
            return base(args, cwd, timeout_sec)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            deploy_spokes.save_state(state_path, {"vulcan": {"operation": "operations/op-1"}})
            prov = deploy_spokes.SpokeProvisioner(
                user="jansene",
                state_path=state_path,
                runner=polling_runner,
                sleep_fn=lambda _: None,
            )
            prov.deploy_spokes(
                deploy_spokes.parse_agent_selection("vulcan"),
                google3_dir=Path("/tmp"),
                wait_for_lfa=True,
                update_hub=False,
            )
        self.assertEqual(polls, 2)

    def test_completed_marina_operation_is_forgotten_and_failures_fail_fast(self) -> None:
        base = FakeRunner()
        ident = "groupagent-android-emulator-vulcan"
        base.ganpati_gaia_ids[ident] = "777888999"
        base.lfa_cells[ident] = 612
        get_operation_calls = 0
        expired = False

        def runner(
            args: Sequence[str],
            cwd: Path | None = None,
            timeout_sec: int = 300,
        ) -> deploy_spokes.CommandResult:
            nonlocal get_operation_calls
            if args[0] == deploy_spokes.MARINA_BIN and args[1] == "get-operation":
                get_operation_calls += 1
                if get_operation_calls > 3:
                    raise AssertionError("kept polling a failing `marina get-operation`")
                if expired:
                    return deploy_spokes.CommandResult(
                        tuple(args), 1, "", "NOT_FOUND: operation expired"
                    )
                return deploy_spokes.CommandResult(tuple(args), 0, '{"done": true}', "")
            return base(args, cwd, timeout_sec)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            deploy_spokes.save_state(state_path, {"vulcan": {"operation": "operations/op-1"}})
            prov = deploy_spokes.SpokeProvisioner(
                user="jansene",
                state_path=state_path,
                runner=runner,
                sleep_fn=lambda _: None,
            )
            specs = deploy_spokes.parse_agent_selection("vulcan")
            prov.deploy_spokes(specs, google3_dir=Path("/tmp"), update_hub=False)
            self.assertNotIn("vulcan", deploy_spokes.load_state(state_path))

            # Marina later deletes the operation; a re-deploy must not depend on it.
            expired = True
            prov.deploy_spokes(specs, google3_dir=Path("/tmp"), update_hub=False)
            self.assertEqual(get_operation_calls, 1)

            # A tracked operation that can no longer be read fails fast with a hint.
            deploy_spokes.save_state(state_path, {"vulcan": {"operation": "operations/op-1"}})
            with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "remove its entry"):
                prov.deploy_spokes(
                    specs, google3_dir=Path("/tmp"), wait_for_lfa=True, update_hub=False
                )
            self.assertEqual(get_operation_calls, 2)

    def test_check_lfa_ready_and_cli_lookups_raise_on_auth_failures(self) -> None:
        def failing_runner(
            args: Sequence[str],
            cwd: Path | None = None,
            timeout_sec: int = 300,
        ) -> deploy_spokes.CommandResult:
            del cwd, timeout_sec
            return deploy_spokes.CommandResult(
                tuple(args), 1, "", "UNAUTHENTICATED: gcert expired"
            )

        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=failing_runner)
        with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "UNAUTHENTICATED"):
            prov.check_lfa_ready("groupagent-android-emulator-vulcan")
        with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "UNAUTHENTICATED"):
            prov.find_source_access_bug("groupagent-android-emulator-vulcan")
        with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "UNAUTHENTICATED"):
            prov.get_ganpati_gaia_id("groupagent-android-emulator-vulcan")

    def test_null_and_non_dict_json_payloads_handled_safely(self) -> None:
        def null_runner(
            args: Sequence[str],
            cwd: Path | None = None,
            timeout_sec: int = 300,
        ) -> deploy_spokes.CommandResult:
            del cwd, timeout_sec
            return deploy_spokes.CommandResult(tuple(args), 0, "null\n", "")

        prov = deploy_spokes.SpokeProvisioner(user="jansene", runner=null_runner)
        self.assertEqual(prov._fetch_otto_deployments(), {})
        with self.assertRaises(deploy_spokes.SpokeProvisioningError):
            prov._extract_operation_name("groupagent-android-emulator-vulcan", "null\n")

        mixed_list = json.dumps([
            None,
            {"identity": "groupagent-android-emulator-argus", "blueprintBinding": None},
            {
                "identity": "groupagent-android-emulator-vulcan",
                "status": "RUNNING",
                "blueprintBinding": {"blueprintId": "otto"},
            },
        ])
        mixed_prov = deploy_spokes.SpokeProvisioner(
            user="jansene",
            runner=lambda a, c=None, t=300: deploy_spokes.CommandResult(
                tuple(a), 0, mixed_list, ""
            ),
        )
        self.assertEqual(
            mixed_prov._fetch_otto_deployments(),
            {"groupagent-android-emulator-vulcan": "RUNNING"},
        )

        err_prov = deploy_spokes.SpokeProvisioner(
            user="jansene",
            runner=lambda a, c=None, t=300: deploy_spokes.CommandResult(
                tuple(a), 1, "LOAS expired", ""
            ),
        )
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            self.assertEqual(err_prov._fetch_otto_deployments(), {})
        self.assertIn("WARNING: `marina list --json` failed", stderr_buf.getvalue())
        self.assertIn("LOAS expired", stderr_buf.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            bad_state = Path(tmp) / "bad_state.json"
            bad_state.write_text("[1, 2]\n", encoding="utf-8")
            with self.assertRaisesRegex(deploy_spokes.SpokeProvisioningError, "JSON object"):
                deploy_spokes.load_state(bad_state)

            sp = Path(tmp) / "state.json"
            deploy_spokes.save_state(sp, {"vulcan": {"operation": "operations/op-1"}})
            op_prov = deploy_spokes.SpokeProvisioner(
                user="jansene",
                state_path=sp,
                runner=lambda a, c=None, t=300: deploy_spokes.CommandResult(
                    tuple(a), 0, '{"done": false, "metadata": null}', ""
                ),
            )
            self.assertEqual(op_prov.marina_operation_status("vulcan"), (False, ""))

            sp.write_text('{"vulcan": "not-a-dict"}\n', encoding="utf-8")
            status_runner = FakeRunner()
            status_prov = deploy_spokes.SpokeProvisioner(
                user="jansene", state_path=sp, runner=status_runner
            )
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                status_prov.print_status(deploy_spokes.parse_agent_selection("vulcan"))
            self.assertIn("op=-", stdout_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
