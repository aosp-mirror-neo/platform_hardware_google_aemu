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

"""Unit tests for the Workflow Web UI Visualizer."""

import http.client
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import yaml

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EMU_DEV_CLI_DIR = os.path.dirname(_TESTS_DIR)
if os.path.basename(_TESTS_DIR) == "tests" and os.path.basename(_EMU_DEV_CLI_DIR) == "workflows":
    _EMU_DEV_CLI_DIR = os.path.dirname(_EMU_DEV_CLI_DIR)
_SRC_DIR = os.path.join(_EMU_DEV_CLI_DIR, "src")
_WORKFLOWS_DIR = os.path.join(_EMU_DEV_CLI_DIR, "workflows")


from workflows.ui.server import (
    clear_sessions,
    delete_session,
    extract_artifacts_from_metadata,
    find_available_port,
    get_session_detail,
    get_ui_html_path,
    scan_all_sessions,
    start_server,
    stop_session,
    WorkflowUIHandler,
)
from commands.workflow import register_parser, run_workflow_command
from lib.web_security import MAX_JSON_BODY_BYTES


class _FakeJetskiProc:
    """`subprocess.Popen` stand-in for a jetski_cli process that exits at once."""

    pid = 999999
    returncode = 0

    def __init__(self):
        self.stdout = iter([])

    def poll(self):
        return 0

    def wait(self):
        return 0


def _write_state_file(state_dir: Path, workflow_name: str, state_id: str, **fields) -> Path:
    """Writes `<state_dir>/<workflow_name>/STATE-<state_id>.yaml` and returns its path."""
    wf_dir = state_dir / workflow_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    state_file = wf_dir / f"STATE-{state_id}.yaml"
    data = {"state": "RUNNING", "step": 1, "retries": 0, "stuck_reason": "", "metadata": {}, **fields}
    with open(state_file, "w", encoding="utf-8") as f:
        yaml.dump(data, f)
    return state_file


class WorkflowUITest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = str(Path(tempfile.mkdtemp(prefix="workflow_ui_test_")).resolve())
        self.state_dir = Path(self.temp_dir) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_mock_session(
        self,
        workflow_name: str,
        state_id: str,
        state: str = "RUNNING",
        step: int = 1,
        retries: int = 0,
        stuck_reason: str = "",
        metadata: dict = None,
    ):
        return _write_state_file(
            self.state_dir,
            workflow_name,
            state_id,
            state=state,
            step=step,
            retries=retries,
            stuck_reason=stuck_reason,
            metadata=metadata or {},
        )

    def test_scan_all_sessions_empty(self):
        sessions = scan_all_sessions(state_base_dir=self.state_dir)
        self.assertEqual(sessions, [])

    def test_scan_all_sessions_discovery_and_sorting(self):
        s1_file = self._create_mock_session(
            workflow_name="wf-one",
            state_id="sess1",
            state="DONE",
            step=3,
            metadata={"bug-number": "123456"},
        )
        os.utime(s1_file, (1000.0, 1000.0))
        s2_file = self._create_mock_session(
            workflow_name="wf-two",
            state_id="sess2",
            state="STUCK",
            step=1,
            retries=3,
            stuck_reason="Verifier compile failed",
            metadata={
                "joke-file": "/tmp/joke.txt",
                "_sub_workflow": {"name": "sub-wf", "state_id": "child1"},
            },
        )
        os.utime(s2_file, (2000.0, 2000.0))

        sessions = scan_all_sessions(state_base_dir=self.state_dir)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["state_id"], "sess2")
        self.assertEqual(sessions[0]["workflow_name"], "wf-two")
        self.assertEqual(sessions[0]["state"], "STUCK")
        self.assertEqual(sessions[0]["stuck_reason"], "Verifier compile failed")
        self.assertTrue(sessions[0]["has_sub_workflow"])
        self.assertEqual(sessions[0]["sub_workflow_name"], "sub-wf")
        self.assertEqual(sessions[0]["key_args"].get("joke-file"), "/tmp/joke.txt")

        self.assertEqual(sessions[1]["state_id"], "sess1")
        self.assertEqual(sessions[1]["workflow_name"], "wf-one")
        self.assertEqual(sessions[1]["state"], "DONE")
        self.assertEqual(sessions[1]["key_args"].get("bug-number"), "123456")

    def test_scan_all_sessions_sub_workflow_filtering(self):
        self._create_mock_session(
            workflow_name="parent-pipe",
            state_id="parent1",
            state="DONE",
            metadata={
                "_call_stack": ["parent-pipe"],
                "_sub_workflow_history": [
                    {"name": "child-wf", "state_id": "child1", "parent_step": 0}
                ],
            },
        )
        self._create_mock_session(
            workflow_name="child-wf",
            state_id="child1",
            state="DONE",
            metadata={
                "_call_stack": ["parent-pipe", "child-wf"],
            },
        )

        top_level = scan_all_sessions(state_base_dir=self.state_dir, include_sub_workflows=False)
        self.assertEqual(len(top_level), 1)
        self.assertEqual(top_level[0]["state_id"], "parent1")
        self.assertEqual(top_level[0]["workflow_name"], "parent-pipe")

        all_sessions = scan_all_sessions(state_base_dir=self.state_dir, include_sub_workflows=True)
        self.assertEqual(len(all_sessions), 2)

    def test_get_session_detail(self):
        artifact_path = Path(self.temp_dir) / "sample_output.txt"
        artifact_path.write_text("Test content", encoding="utf-8")

        self._create_mock_session(
            workflow_name="hello-world-example",
            state_id="detail_sess",
            state="RUNNING",
            step=0,
            metadata={"hello-file": str(artifact_path)},
        )

        detail = get_session_detail(
            "hello-world-example",
            "detail_sess",
            state_base_dir=self.state_dir,
        )
        self.assertIsNotNone(detail)
        self.assertEqual(detail["workflow_name"], "hello-world-example")
        self.assertEqual(detail["state"], "RUNNING")
        self.assertEqual(detail["step"], 0)
        self.assertTrue(len(detail["steps"]) > 0)
        self.assertEqual(detail["steps"][0]["status"], "running")
        self.assertIn("emu-dev-cli workflow hello-world-example --state=detail_sess", detail["continuation_cmd"])

        artifacts = detail["artifacts"]
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0]["filename"], "sample_output.txt")
        self.assertEqual(artifacts[0]["path"], str(artifact_path.resolve()))

    def test_get_session_detail_stopped(self):
        self._create_mock_session(
            workflow_name="hello-world-example",
            state_id="stopped_sess",
            state="STOPPED",
            step=1,
            stuck_reason="Workflow stopped by user via Web UI",
        )
        detail = get_session_detail(
            "hello-world-example",
            "stopped_sess",
            state_base_dir=self.state_dir,
        )
        self.assertIsNotNone(detail)
        self.assertEqual(detail["state"], "STOPPED")
        self.assertEqual(detail["stuck_reason"], "Workflow stopped by user via Web UI")
        self.assertEqual(detail["steps"][0]["status"], "completed")
        self.assertEqual(detail["steps"][1]["status"], "stopped")

    def test_extract_artifacts_recursive(self):
        file1 = Path(self.temp_dir) / "output1.txt"
        file1.write_text("Hello", encoding="utf-8")
        file2 = Path(self.temp_dir) / "output2.md"
        file2.write_text("Rating", encoding="utf-8")

        metadata = {
            "top_file": str(file1),
            "sub_wf_name": {
                "nested_file": str(file2),
                "ignore_dir": "/some/nonexistent/path.txt",
            },
            "_sub_workflow": {
                "name": "ignored_internal",
                "state_id": "ignored",
            },
        }

        artifacts = extract_artifacts_from_metadata(metadata)
        self.assertEqual(len(artifacts), 2)
        paths = {a["filename"]: a for a in artifacts}
        self.assertIn("output1.txt", paths)
        self.assertEqual(paths["output1.txt"]["key"], "top_file")
        self.assertIsNone(paths["output1.txt"]["source_workflow"])

        self.assertIn("output2.md", paths)
        self.assertEqual(paths["output2.md"]["key"], "sub_wf_name.nested_file")
        self.assertEqual(paths["output2.md"]["source_workflow"], "sub_wf_name")

    def test_sub_workflow_parent_link_and_child_artifacts(self):
        child_file = Path(self.temp_dir) / "child_joke.txt"
        child_file.write_text("Funny joke", encoding="utf-8")

        self._create_mock_session(
            workflow_name="test-pipeline",
            state_id="parent_sess_100",
            state="DONE",
            step=2,
            metadata={
                "_call_stack": ["test-pipeline"],
                "_sub_workflow_history": [
                    {"name": "child-step-wf", "state_id": "child_sess_200", "parent_step": 0, "status": "DONE"}
                ],
                "child-step-wf": {
                    "joke_file": str(child_file),
                },
            },
        )

        self._create_mock_session(
            workflow_name="child-step-wf",
            state_id="child_sess_200",
            state="DONE",
            step=1,
            metadata={
                "_call_stack": ["test-pipeline", "child-step-wf"],
                "joke_file": str(child_file),
            },
        )

        child_detail = get_session_detail("child-step-wf", "child_sess_200", state_base_dir=self.state_dir)
        self.assertIsNotNone(child_detail)
        self.assertIsNotNone(child_detail.get("parent"))
        self.assertEqual(child_detail["parent"]["workflow_name"], "test-pipeline")
        self.assertEqual(child_detail["parent"]["state_id"], "parent_sess_100")
        self.assertEqual(len(child_detail["artifacts"]), 1)
        self.assertEqual(child_detail["artifacts"][0]["filename"], "child_joke.txt")

        parent_detail = get_session_detail("test-pipeline", "parent_sess_100", state_base_dir=self.state_dir)
        self.assertIsNotNone(parent_detail)
        self.assertIsNone(parent_detail.get("parent"))
        self.assertEqual(len(parent_detail["artifacts"]), 1)
        self.assertEqual(parent_detail["artifacts"][0]["filename"], "child_joke.txt")
        self.assertEqual(parent_detail["artifacts"][0]["source_workflow"], "child-step-wf")

    def test_stop_session(self):
        f = self._create_mock_session(
            workflow_name="test-wf",
            state_id="s123",
            state="RUNNING",
        )
        self.assertTrue(f.is_file())
        res = stop_session("test-wf", "s123", state_base_dir=self.state_dir)
        self.assertTrue(res)

        detail = get_session_detail("test-wf", "s123", state_base_dir=self.state_dir)
        self.assertEqual(detail["state"], "STOPPED")
        self.assertIn("stopped by user", detail["stuck_reason"])

    def test_delete_session(self):
        f = self._create_mock_session(
            workflow_name="test-wf",
            state_id="del123",
            state="DONE",
        )
        self.assertTrue(f.is_file())
        res = delete_session("test-wf", "del123", state_base_dir=self.state_dir)
        self.assertTrue(res)
        self.assertFalse(f.is_file())

        res2 = delete_session("test-wf", "del123", state_base_dir=self.state_dir)
        self.assertFalse(res2)

    def test_clear_sessions_filters(self):
        self._create_mock_session("wf", "done1", state="DONE")
        self._create_mock_session("wf", "done2", state="DONE")
        self._create_mock_session("wf", "run1", state="RUNNING")
        self._create_mock_session("wf", "stop1", state="STOPPED")

        res_done = clear_sessions("done", state_base_dir=self.state_dir)
        self.assertEqual(res_done["deleted"], 2)

        res_stop = clear_sessions("stop_all_active", state_base_dir=self.state_dir)
        self.assertEqual(res_stop["updated"], 1)

        res_obs = clear_sessions("obsolete", state_base_dir=self.state_dir)
        self.assertEqual(res_obs["deleted"], 2)

        sessions = scan_all_sessions(state_base_dir=self.state_dir)
        self.assertEqual(len(sessions), 0)

    def test_find_available_port(self):
        port = find_available_port("127.0.0.1", start_port=18080)
        self.assertGreaterEqual(port, 18080)

    def test_index_html_exists_and_servable(self):
        html_path = get_ui_html_path()
        self.assertTrue(html_path.is_file(), f"index.html not found at {html_path}")
        content = html_path.read_text(encoding="utf-8")
        self.assertIn("emu-dev-cli Workflow Visualizer", content)
        self.assertIn("Pipeline Stepper", content)
        self.assertIn("Manage Sessions", content)

    def test_http_server_endpoints(self):
        self._create_mock_session(
            workflow_name="hello-world-example",
            state_id="http_sess",
            state="RUNNING",
            step=1,
            metadata={"test_key": "test_val"},
        )

        import workflows.ui.server as server_module
        old_base_dir = getattr(server_module, "get_state_base_dir", None)
        server_module.get_state_base_dir = lambda: self.state_dir

        port = find_available_port("127.0.0.1", start_port=19090)
        httpd, actual_port = start_server(
            host="127.0.0.1",
            port=port,
            open_browser=False,
            block=False,
        )
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()

        base_url = f"http://127.0.0.1:{actual_port}"
        auth = {"X-Sidecar-Token": httpd.ui_token}
        json_auth = {"Content-Type": "application/json", **auth}

        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base_url}/api/sessions", headers=auth)) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("sessions", data)
                self.assertEqual(data["count"], 1)

            req = urllib.request.Request(
                f"{base_url}/api/session/stop",
                data=json.dumps({"workflow": "hello-world-example", "id": "http_sess"}).encode("utf-8"),
                headers=json_auth,
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                stop_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(stop_res["status"], "success")

            detail_url = f"{base_url}/api/session?workflow=hello-world-example&id=http_sess"
            with urllib.request.urlopen(urllib.request.Request(detail_url, headers=auth)) as resp:
                self.assertEqual(resp.status, 200)
                detail = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(detail["state"], "STOPPED")

            req_del = urllib.request.Request(
                f"{base_url}/api/session/delete",
                data=json.dumps({"workflow": "hello-world-example", "id": "http_sess"}).encode("utf-8"),
                headers=json_auth,
                method="POST",
            )
            with urllib.request.urlopen(req_del) as resp:
                self.assertEqual(resp.status, 200)
                del_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(del_res["status"], "success")

            self._create_mock_session("hello-world-example", "bulk_done", state="DONE")
            req_clear = urllib.request.Request(
                f"{base_url}/api/sessions/clear",
                data=json.dumps({"filter": "done"}).encode("utf-8"),
                headers=json_auth,
                method="POST",
            )
            with urllib.request.urlopen(req_clear) as resp:
                self.assertEqual(resp.status, 200)
                clear_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(clear_res["deleted"], 1)

        finally:
            httpd.shutdown()
            httpd.server_close()
            if old_base_dir:
                server_module.get_state_base_dir = old_base_dir

    def test_workflow_ui_cli_argparser(self):
        import argparse
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        register_parser(subparsers)

        args = parser.parse_args(["workflow", "ui", "--port", "9090", "--host", "0.0.0.0", "--no-browser"])
        self.assertEqual(args.workflow_cmd, "ui")
        self.assertEqual(args.port, 9090)
        self.assertEqual(args.host, "0.0.0.0")
        self.assertTrue(args.no_browser)

    def test_create_composed_session_and_approve(self):
        from workflows.ui.server import create_composed_session
        from workflows.core.yaml_runner import execute_workflow_step, approve_workflow_session

        old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
        os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(self.state_dir)
        try:
            res = create_composed_session(
                steps_payload=[
                    {
                        "type": "workflow",
                        "workflow_name": "reproduce-bug",
                        "title": "Reproduce Bug",
                        "custom_instructions": "Run emulator with -gpu host and trigger snapshot save.",
                    },
                    {
                        "type": "human_verify",
                        "workflow_name": "human-verify",
                        "title": "Verify Reproduction",
                        "custom_instructions": "Check crash log before fixing.",
                    },
                    {
                        "type": "workflow",
                        "workflow_name": "fix-bug",
                        "title": "Fix Bug",
                        "custom_instructions": "Add null check in Snapshot.cpp.",
                    },
                ],
                shared_args={"bug-number": "471234567", "repo": "hardware/google/aemu"},
                title="Fix Snapshot Crash",
                launch_jetski=False,
                state_base_dir=self.state_dir,
            )
            self.assertEqual(res["workflow_name"], "custom-workflow")
            state_id = res["state_id"]
            self.assertTrue(state_id)

            detail = get_session_detail("custom-workflow", state_id, state_base_dir=self.state_dir)
            self.assertIsNotNone(detail)
            self.assertEqual(detail["custom_title"], "Fix Snapshot Crash")
            self.assertEqual(detail["state"], "RUNNING")
            self.assertEqual(detail["step"], 0)
            self.assertEqual(
                detail["steps"][0]["custom_instructions"],
                "Run emulator with -gpu host and trigger snapshot save.",
            )

            spec_path = detail["metadata"]["_workflow_spec_path"]
            old_stdout = sys.stdout
            sys.stdout = io.StringIO()
            try:
                execute_workflow_step(spec_path, state_id)
            finally:
                sys.stdout = old_stdout

            detail_waiting = get_session_detail("custom-workflow", state_id, state_base_dir=self.state_dir)
            self.assertEqual(detail_waiting["state"], "WAITING_HUMAN")
            self.assertEqual(detail_waiting["step"], 1)
            self.assertEqual(detail_waiting["steps"][1]["status"], "waiting_human")

            old_stdout = sys.stdout
            sys.stdout = io.StringIO()
            try:
                ok, msg = approve_workflow_session(
                    state_id=state_id,
                    workflow_name="custom-workflow",
                    feedback="Confirmed crash reproduction!",
                    state_base_dir=self.state_dir,
                    advance=True,
                )
            finally:
                sys.stdout = old_stdout
            self.assertTrue(ok)

            detail_after = get_session_detail("custom-workflow", state_id, state_base_dir=self.state_dir)
            self.assertEqual(detail_after["state"], "RUNNING")
            self.assertEqual(detail_after["step"], 2)
        finally:
            if old_env is not None:
                os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
            else:
                os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)

    def test_get_known_source_directories(self):
        from workflows.ui.server import get_known_source_directories

        cfg_path = Path(self.temp_dir) / "emu-dev-cli.json"
        fake_dev = Path(self.temp_dir) / "emu-main-dev"
        fake_next = Path(self.temp_dir) / "emu-main-next"
        fake_dev.mkdir(parents=True, exist_ok=True)
        fake_next.mkdir(parents=True, exist_ok=True)

        cfg_path.write_text(
            json.dumps({
                "source_directories": {
                    "emu-main-dev": str(fake_dev),
                    "emu-main-next": str(fake_next),
                    "trunk-release": "",
                }
            }),
            encoding="utf-8",
        )

        old_cfg = os.environ.get("EMU_DEV_CLI_CONFIG_PATH")
        os.environ["EMU_DEV_CLI_CONFIG_PATH"] = str(cfg_path)
        try:
            dirs = get_known_source_directories()
            self.assertEqual(len(dirs), 2)
            by_branch = {d["branch"]: d for d in dirs}
            self.assertIn("emu-main-dev", by_branch)
            self.assertIn("emu-main-next", by_branch)
            self.assertNotIn("trunk-release", by_branch)
            self.assertEqual(by_branch["emu-main-dev"]["path"], str(fake_dev.resolve()))
            self.assertTrue(by_branch["emu-main-dev"]["exists"])
        finally:
            if old_cfg is not None:
                os.environ["EMU_DEV_CLI_CONFIG_PATH"] = old_cfg
            else:
                os.environ.pop("EMU_DEV_CLI_CONFIG_PATH", None)

    def test_get_conversation_transcript_and_api(self):
        from workflows.ui.server import get_conversation_transcript, get_session_transcript
        import workflows.ui.server as server_module

        fake_brain = Path(self.temp_dir) / "brain"
        conv_id = "613b389e-dc47-49b5-906b-b2a766e5f38f"
        logs_dir = fake_brain / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        transcript_file = logs_dir / "transcript.jsonl"

        steps_lines = [
            json.dumps({
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-09-25T06:44:12Z",
                "content": "You are executing workflow session abc12345.",
            }),
            json.dumps({
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-09-25T06:44:16Z",
                "thinking": "Let's run the reproduction test first.",
                "content": "I will run the reproduction command now.",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "name": "run_command",
                        "args": {"CommandLine": "pytest tests/repro_test.py", "toolSummary": "Run repro test"},
                    }
                ],
            }),
            json.dumps({
                "step_index": 2,
                "source": "SYSTEM",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-09-25T06:44:20Z",
                "content": "1 failed in 0.12s",
            }),
        ]
        transcript_file.write_text("\n".join(steps_lines) + "\n", encoding="utf-8")

        self._create_mock_session(
            workflow_name="custom-workflow",
            state_id="conv_sess",
            state="RUNNING",
            step=0,
            metadata={"conversation_id": conv_id, "_agent_status": "RUNNING"},
        )

        old_brain = os.environ.get("JETSKI_BRAIN_DIR")
        old_base_dir = getattr(server_module, "get_state_base_dir", None)
        os.environ["JETSKI_BRAIN_DIR"] = str(fake_brain)
        server_module.get_state_base_dir = lambda: self.state_dir

        try:
            direct = get_conversation_transcript(conversation_id=conv_id)
            self.assertEqual(direct["total_steps"], 3)
            self.assertEqual(len(direct["steps"]), 3)
            self.assertEqual(direct["steps"][0]["type"], "USER_INPUT")
            self.assertEqual(direct["steps"][1]["type"], "PLANNER_RESPONSE")
            self.assertEqual(direct["steps"][1]["thinking"], "Let's run the reproduction test first.")
            self.assertEqual(direct["steps"][1]["tool_calls"][0]["name"], "run_command")

            by_sess = get_session_transcript(
                workflow_name="custom-workflow",
                state_id="conv_sess",
                state_base_dir=self.state_dir,
            )
            self.assertEqual(by_sess["conversation_id"], conv_id)
            self.assertEqual(by_sess["agent_status"], "INTERRUPTED")
            self.assertIn("interrupted mid-turn", by_sess["agent_status_reason"])
            self.assertEqual(by_sess["total_steps"], 3)

            server_module._STARTING_AGENTS.add("conv_sess")
            try:
                by_sess_running = get_session_transcript(
                    workflow_name="custom-workflow",
                    state_id="conv_sess",
                    state_base_dir=self.state_dir,
                )
                self.assertEqual(by_sess_running["agent_status"], "RUNNING")
            finally:
                server_module._STARTING_AGENTS.discard("conv_sess")
        finally:
            if old_brain is not None:
                os.environ["JETSKI_BRAIN_DIR"] = old_brain
            else:
                os.environ.pop("JETSKI_BRAIN_DIR", None)
            if old_base_dir:
                server_module.get_state_base_dir = old_base_dir

    def test_poke_session_attaches_existing_conversation(self):
        import workflows.ui.server as server_module
        from workflows.ui.server import launch_jetski_for_session

        conv_id = "613b389e-dc47-49b5-906b-b2a766e5f38f"
        self._create_mock_session(
            workflow_name="custom-workflow",
            state_id="poke_sess",
            state="RUNNING",
            step=0,
            metadata={
                "conversation_id": conv_id,
                "_agent_status": "INTERRUPTED",
                "_last_step_prompt": "Run reproduce test.",
            },
        )

        captured_cmds = []
        spawned_event = threading.Event()

        old_resolve = server_module.resolve_jetski_cli
        old_popen = server_module.subprocess.Popen
        server_module.resolve_jetski_cli = lambda: "/fake/jetski_cli"

        def fake_popen(cmd, **kwargs):
            captured_cmds.append(cmd)
            spawned_event.set()
            return _FakeJetskiProc()

        server_module.subprocess.Popen = fake_popen
        try:
            ok, msg, returned_cid = launch_jetski_for_session(
                workflow_name="custom-workflow",
                state_id="poke_sess",
                resume=True,
                poke=True,
                custom_prompt="Please continue running the test.",
                state_base_dir=self.state_dir,
            )
            self.assertTrue(ok)
            self.assertEqual(returned_cid, conv_id)
            self.assertIn("Poked", msg)
            self.assertTrue(spawned_event.wait(timeout=2.0))
            self.assertEqual(len(captured_cmds), 1)
            cmd = captured_cmds[0]
            self.assertIn("--conversation", cmd)
            self.assertIn(conv_id, cmd)
            prompt_idx = cmd.index("--prompt") + 1
            self.assertIn("Please continue running the test.", cmd[prompt_idx])
        finally:
            server_module.resolve_jetski_cli = old_resolve
            server_module.subprocess.Popen = old_popen

    def test_scan_all_conversations_and_poke_conversation(self):
        import sqlite3
        import workflows.ui.server as server_module
        from workflows.ui.server import poke_conversation, scan_all_conversations

        fake_jetski_root = Path(self.temp_dir) / "jetski_home"
        fake_brain = fake_jetski_root / "brain"
        fake_brain.mkdir(parents=True, exist_ok=True)

        db_path = fake_jetski_root / "conversation_summaries.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                step_count INTEGER,
                last_modified_time TEXT,
                workspace_uris TEXT,
                status TEXT,
                not_fully_idle INTEGER,
                parent_conversation_id TEXT,
                nesting_depth INTEGER,
                killed INTEGER
            )
            """
        )
        cid_running = "11111111-1111-1111-1111-111111111111"
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cid_running,
                "Investigate WebRTC audio glitch",
                "Running unit tests...",
                12,
                "2026-09-25T16:50:00Z",
                json.dumps(["file:///tmp/emu-main-next"]),
                "CASCADE_RUN_STATUS_RUNNING",
                1,
                "",
                0,
                0,
            ),
        )
        cid_waiting = "22222222-2222-2222-2222-222222222222"
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cid_waiting,
                "Fix macOS codesign Entitlements",
                "Should I update the plist file now?",
                8,
                "2026-09-25T16:48:00Z",
                json.dumps(["file:///tmp/emu-main-dev"]),
                "CASCADE_RUN_STATUS_IDLE",
                0,
                "",
                0,
                0,
            ),
        )
        cid_interrupted = "33333333-3333-3333-3333-333333333333"
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cid_interrupted,
                "Reproduce snapshot load crash",
                "Tool output finished",
                5,
                "2026-09-25T16:45:00Z",
                json.dumps(["file:///tmp/emu-main-next"]),
                "CASCADE_RUN_STATUS_IDLE",
                0,
                "",
                0,
                0,
            ),
        )
        conn.commit()
        conn.close()

        w_logs = fake_brain / cid_waiting / ".system_generated" / "logs"
        w_logs.mkdir(parents=True, exist_ok=True)
        (w_logs / "transcript.jsonl").write_text(
            json.dumps({
                "step_index": 7,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "Should I update the plist file now?",
                "tool_calls": [],
            })
            + "\n",
            encoding="utf-8",
        )

        i_logs = fake_brain / cid_interrupted / ".system_generated" / "logs"
        i_logs.mkdir(parents=True, exist_ok=True)
        (i_logs / "transcript.jsonl").write_text(
            json.dumps({
                "step_index": 4,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Command completed with exit code 0",
            })
            + "\n",
            encoding="utf-8",
        )

        old_brain = os.environ.get("JETSKI_BRAIN_DIR")
        os.environ["JETSKI_BRAIN_DIR"] = str(fake_brain)
        try:
            convs = scan_all_conversations(state_base_dir=self.state_dir)
            by_id = {c["conversation_id"]: c for c in convs}
            self.assertIn(cid_running, by_id)
            self.assertIn(cid_waiting, by_id)
            self.assertIn(cid_interrupted, by_id)

            self.assertEqual(by_id[cid_running]["status"], "RUNNING")
            self.assertEqual(by_id[cid_waiting]["status"], "WAITING_INPUT")
            self.assertEqual(by_id[cid_interrupted]["status"], "INTERRUPTED")

            captured_cmds = []
            poke_event = threading.Event()

            old_resolve = server_module.resolve_jetski_cli
            old_popen = server_module.subprocess.Popen
            server_module.resolve_jetski_cli = lambda: "/fake/jetski_cli"
            server_module.subprocess.Popen = lambda cmd, **kw: (
                captured_cmds.append(cmd),
                poke_event.set(),
                _FakeJetskiProc(),
            )[2]
            try:
                ok, msg = poke_conversation(
                    conversation_id=cid_waiting,
                    prompt="Yes, please update the plist file.",
                    state_base_dir=self.state_dir,
                )
                self.assertTrue(ok)
                self.assertTrue(poke_event.wait(timeout=2.0))
                self.assertEqual(len(captured_cmds), 1)
                self.assertIn(cid_waiting, captured_cmds[0])
                self.assertIn("Yes, please update the plist file.", captured_cmds[0])
            finally:
                server_module.resolve_jetski_cli = old_resolve
                server_module.subprocess.Popen = old_popen
        finally:
            if old_brain is not None:
                os.environ["JETSKI_BRAIN_DIR"] = old_brain
            else:
                os.environ.pop("JETSKI_BRAIN_DIR", None)


class WorkflowUISecurityTest(unittest.TestCase):
    """HTTP-level checks for the token, CORS, request body and path rules of `workflow ui`."""

    TOKEN = "workflow-ui-test-token"

    def setUp(self):
        import workflows.ui.server as server_module

        self.server_module = server_module
        self.temp_dir = Path(tempfile.mkdtemp(prefix="workflow_ui_security_")).resolve()
        self.state_dir = self.temp_dir / "state"
        self.cache_dir = self.temp_dir / "cache"
        self.workspace = self.temp_dir / "workspace"
        self.formal_dir = self.temp_dir / "formal"
        self.harness_dir = self.temp_dir / "harness"
        self.outside = self.temp_dir / "outside"
        for directory in (
            self.state_dir,
            self.cache_dir,
            self.workspace,
            self.formal_dir,
            self.harness_dir,
            self.outside,
        ):
            directory.mkdir()
        self.secret = self.outside / "secret.txt"
        self.secret.write_text("top secret", encoding="utf-8")

        for name, value in (
            ("get_state_base_dir", lambda: self.state_dir),
            ("get_workflow_cache_root", lambda: self.cache_dir),
            ("get_workspace_roots", lambda: [self.workspace]),
        ):
            patcher = mock.patch.object(server_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env_patcher = mock.patch.dict(
            os.environ,
            {
                "JETSKI_BRAIN_DIR": str(self.temp_dir / "brain"),
                "EMU_DEV_CLI_FORMAL_DIR": str(self.formal_dir),
                "EMU_DEV_CLI_HARNESS_DIR": str(self.harness_dir),
            },
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

        with mock.patch("sys.stdout", new_callable=io.StringIO):
            self.httpd, port = server_module.start_server(
                host="127.0.0.1",
                port=server_module.find_available_port("127.0.0.1", start_port=19190),
                open_browser=False,
                block=False,
                ui_token=self.TOKEN,
            )
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def request(self, path, method="GET", body=None, headers=None, token=TOKEN):
        """Sends a request and returns (status, response headers, parsed JSON or raw text)."""
        all_headers = {"X-Sidecar-Token": token} if token is not None else {}
        all_headers.update(headers or {})
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode("utf-8")
        if data is not None:
            all_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base_url + path, data=data, headers=all_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status, resp_headers, raw = resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as err:
            status, resp_headers, raw = err.code, err.headers, err.read()
        text = raw.decode("utf-8")
        try:
            return status, resp_headers, json.loads(text)
        except ValueError:
            return status, resp_headers, text

    def make_done_session(self, state_id="done1"):
        return _write_state_file(self.state_dir, "wf", state_id, state="DONE")

    def test_api_requires_token_but_page_shell_does_not(self):
        for token in (None, "", "wrong-token"):
            with self.subTest(token=token):
                status, _, data = self.request("/api/sessions", token=token)
                self.assertEqual(status, 401)
                self.assertIn("?token=", data["error"])
        self.assertEqual(self.request("/api/sessions")[0], 200)
        self.assertEqual(self.request(f"/api/sessions?token={self.TOKEN}", token=None)[0], 200)
        status, headers, _ = self.request("/", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")

    def test_server_without_token_fails_closed(self):
        server = self.server_module.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), self.server_module.WorkflowUIHandler
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/sessions",
                headers={"X-Sidecar-Token": ""},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
        finally:
            server.shutdown()
            server.server_close()

    def test_unauthenticated_post_has_no_side_effects(self):
        state_file = self.make_done_session()
        status, _, _ = self.request("/api/sessions/clear", "POST", {"filter": "done"}, token="wrong")
        self.assertEqual(status, 401)
        self.assertTrue(state_file.is_file())

    def test_post_requires_json_content_type(self):
        state_file = self.make_done_session()
        for content_type in ("text/plain", "application/x-www-form-urlencoded"):
            with self.subTest(content_type=content_type):
                status, _, data = self.request(
                    "/api/sessions/clear", "POST", b'{"filter": "done"}', {"Content-Type": content_type}
                )
                self.assertEqual(status, 415)
                self.assertIn("application/json", data["error"])
        self.assertTrue(state_file.is_file())

    def test_malformed_json_is_rejected_instead_of_using_defaults(self):
        state_file = self.make_done_session()
        for body in (b"", b"not json", b"[]"):
            with self.subTest(body=body):
                status, _, _ = self.request("/api/sessions/clear", "POST", body)
                self.assertEqual(status, 400)
        self.assertTrue(state_file.is_file())

    def test_oversized_body_is_rejected(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.putrequest("POST", "/api/sessions/clear")
            conn.putheader("X-Sidecar-Token", self.TOKEN)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(MAX_JSON_BODY_BYTES + 1))
            conn.endheaders(b"{}")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 413)
        finally:
            conn.close()

    def test_cors_is_never_wildcard(self):
        status, headers, _ = self.request("/api/sessions", "OPTIONS", headers={"Origin": "https://evil.example.com"})
        self.assertEqual(status, 403)
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))

        local = "http://localhost:3000"
        status, headers, _ = self.request("/api/sessions", "OPTIONS", headers={"Origin": local}, token=None)
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), local)
        self.assertEqual(headers.get("Vary"), "Origin")
        self.assertIn("X-Sidecar-Token", headers.get("Access-Control-Allow-Headers"))

        for origin, expected in ((None, None), ("https://evil.example.com", None), (local, local)):
            with self.subTest(origin=origin):
                extra = {"Origin": origin} if origin else {}
                _, headers, _ = self.request("/api/sessions", headers=extra)
                self.assertEqual(headers.get("Access-Control-Allow-Origin"), expected)
                self.assertNotEqual(headers.get("Access-Control-Allow-Origin"), "*")

    def artifact(self, raw_path):
        return self.request("/api/artifact?path=" + urllib.parse.quote(str(raw_path), safe=""))

    def test_artifact_reads_files_under_allowed_roots(self):
        report = self.cache_dir / "wf" / "测试_🚀_é.md"
        report.parent.mkdir()
        report.write_text("# 报告 ✅", encoding="utf-8")
        status, _, data = self.artifact(report)
        self.assertEqual(status, 200)
        self.assertEqual(data["content"], "# 报告 ✅")
        self.assertEqual(data["filename"], "测试_🚀_é.md")

        for root in (self.state_dir, self.workspace):
            artifact = root / "notes.txt"
            artifact.write_text(f"from {root.name}", encoding="utf-8")
            with self.subTest(root=root.name):
                self.assertEqual(self.artifact(artifact)[2]["content"], f"from {root.name}")

        self.assertEqual(self.artifact(self.state_dir / "missing.txt")[0], 404)

    def test_artifact_blocks_path_traversal(self):
        for raw_path in (
            "/etc/passwd",
            self.secret,
            f"{self.state_dir}/../outside/secret.txt",
            f"{self.workspace}/../../{self.temp_dir.name}/outside/secret.txt",
            "~/.ssh/id_rsa",
        ):
            with self.subTest(raw_path=str(raw_path)):
                status, _, data = self.artifact(raw_path)
                self.assertEqual(status, 403)
                self.assertNotIn("content", data)

    def test_artifact_blocks_symlink_escape(self):
        link = self.workspace / "escape.txt"
        try:
            link.symlink_to(self.secret)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks are not available: {exc}")
        status, _, data = self.artifact(link)
        self.assertEqual(status, 403)
        self.assertNotIn("top secret", json.dumps(data))

    def test_artifact_preview_is_capped(self):
        big = self.state_dir / "big.log"
        big.write_bytes(b"a" * (self.server_module.MAX_ARTIFACT_PREVIEW_BYTES + 100))
        status, _, data = self.artifact(big)
        self.assertEqual(status, 200)
        self.assertEqual(len(data["content"]), self.server_module.MAX_ARTIFACT_PREVIEW_BYTES)
        self.assertEqual(data["size"], self.server_module.MAX_ARTIFACT_PREVIEW_BYTES + 100)

    def test_artifact_preview_does_not_split_utf8(self):
        big = self.state_dir / "big_测试.log"
        big.write_bytes(("测" * (self.server_module.MAX_ARTIFACT_PREVIEW_BYTES // 3 + 1)).encode("utf-8"))
        status, _, data = self.artifact(big)
        self.assertEqual(status, 200)
        self.assertNotIn("\ufffd", data["content"])
        self.assertEqual(set(data["content"]), {"测"})

    def test_artifact_rejection_names_the_allowed_roots(self):
        status, _, data = self.artifact(self.secret)
        self.assertEqual(status, 403)
        for root in (self.state_dir, self.cache_dir, self.formal_dir, self.harness_dir, self.workspace):
            self.assertIn(str(root), data["error"])
        self.assertIn("source-directory set", data["error"])

    def test_artifact_sandboxed_previews_and_truncation_default_mode(self):
        svg_file = self.formal_dir / "run1" / "state_graph.svg"
        svg_file.parent.mkdir(parents=True)
        svg_file.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"><text>∀x → y</text></svg>',
            encoding="utf-8",
        )
        status, headers, data = self.artifact(svg_file)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertFalse(data["truncated"])
        self.assertEqual(data["preview_kind"], "svg")
        self.assertTrue(data["renderable"])
        self.assertEqual(data["default_mode"], "rendered")
        self.assertIn("data:image/svg+xml;base64,", data["sandboxed_srcdoc"])

        # Oversized SVG falls back to default_mode == "raw" with truncation notice card.
        big_svg = self.formal_dir / "run1" / "huge.svg"
        big_svg.write_text(
            "<svg>" + ("a" * (self.server_module.MAX_ARTIFACT_PREVIEW_BYTES + 64)) + "</svg>",
            encoding="utf-8",
        )
        st_big, _, d_big = self.artifact(big_svg)
        self.assertEqual(st_big, 200)
        self.assertTrue(d_big["truncated"])
        self.assertEqual(d_big["default_mode"], "raw")
        self.assertIn("SVG preview truncated", d_big["sandboxed_srcdoc"])

        # Markdown with sibling SVG image inlines confined asset as data: URI.
        md_file = self.formal_dir / "run1" / "report.md"
        md_file.write_text("# Proof\n\n![g](./state_graph.svg)\n", encoding="utf-8")
        st_md, hdr_md, d_md = self.artifact(md_file)
        self.assertEqual(st_md, 200)
        self.assertEqual(hdr_md.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(d_md["preview_kind"], "markdown")
        self.assertEqual(d_md["default_mode"], "rendered")
        self.assertEqual(d_md["inlined_assets"]["count"], 1)
        self.assertIn("data:image/svg+xml;base64,", d_md["sandboxed_srcdoc"])

        # HTML under harness cache strips <script> and <meta http-equiv="refresh">.
        html_file = self.harness_dir / "review-swarm" / "cl1" / "chart.html"
        html_file.parent.mkdir(parents=True)
        html_file.write_text(
            '<html><head><meta http-equiv="refresh" content="0;url=https://evil.example">'
            "</head><body><script>alert(1)</script><p>Safe</p></body></html>",
            encoding="utf-8",
        )
        st_h, _, d_h = self.artifact(html_file)
        self.assertEqual(st_h, 200)
        self.assertEqual(d_h["preview_kind"], "html")
        self.assertEqual(d_h["default_mode"], "rendered")
        self.assertNotIn("<script>", d_h["sandboxed_srcdoc"].lower())
        self.assertNotIn("evil.example", d_h["sandboxed_srcdoc"])
        self.assertIn("Safe", d_h["sandboxed_srcdoc"])

        # Symlink escape from formal root is blocked with 403.
        escape_link = self.formal_dir / "bad_link.svg"
        try:
            escape_link.symlink_to(self.secret)
        except (OSError, NotImplementedError):
            pass
        else:
            st_esc, _, _ = self.artifact(escape_link)
            self.assertEqual(st_esc, 403)

    def test_understand_prove_endpoint_auth_and_repo_containment(self):
        self.assertEqual(self.request("/api/understand-prove", token="bad")[0], 401)
        status, headers, empty_data = self.request("/api/understand-prove")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(empty_data["status"], "empty")

        receipt_dir = self.harness_dir / "review-swarm" / "sha_abc"
        receipt_dir.mkdir(parents=True)
        (receipt_dir / "formal_proof_receipt.json").write_text(
            json.dumps({"verified_mode": "state_transition_proof", "engine": "tlc"}),
            encoding="utf-8",
        )
        receipt_dir_2 = self.harness_dir / "review-swarm" / "sha_other"
        receipt_dir_2.mkdir(parents=True)
        (receipt_dir_2 / "formal_proof_receipt.json").write_text(
            json.dumps({"verified_mode": "equivalence_proof", "engine": "z3"}),
            encoding="utf-8",
        )
        st_ok, _, populated = self.request("/api/understand-prove?digests=1")
        self.assertEqual(st_ok, 200)
        self.assertEqual(populated["status"], "stale")
        self.assertEqual(populated["summary"]["receipt_count"], 2)
        self.assertEqual(populated["summary"]["matching_head_count"], 0)

        # Filters by ?target= query param.
        st_filt, _, filtered = self.request("/api/understand-prove?target=sha_abc")
        self.assertEqual(st_filt, 200)
        self.assertEqual(filtered["summary"]["receipt_count"], 1)
        self.assertEqual(filtered["receipts"][0]["target_id"], "sha_abc")

        # Accepts valid ?repo= inside allowed workspace roots.
        st_ws, _, ws_data = self.request(
            "/api/understand-prove?repo=" + urllib.parse.quote(str(self.workspace), safe="")
        )
        self.assertEqual(st_ws, 200)
        self.assertIn("git_context", ws_data)

        # Rejects ?repo= pointing outside allowed workspace roots.
        st_bad_repo, _, err_data = self.request(
            "/api/understand-prove?repo=" + urllib.parse.quote(str(self.outside), safe="")
        )
        self.assertEqual(st_bad_repo, 403)
        self.assertIn("outside allowed workspaces", err_data["error"])

    def test_understand_prove_endpoint_rejects_repo_symlink_escape(self):
        escape_repo = self.workspace / "escape_repo_link"
        try:
            escape_repo.symlink_to(self.outside)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unsupported: {exc}")
        st_esc, _, err_data = self.request(
            "/api/understand-prove?repo=" + urllib.parse.quote(str(escape_repo), safe="")
        )
        self.assertEqual(st_esc, 403)
        self.assertIn("outside allowed workspaces", err_data["error"])

    def test_index_html_artifact_modal_uses_sandboxed_iframe_and_toggle(self):
        html = self.server_module.get_ui_html_path().read_text(encoding="utf-8")
        self.assertIn('id="modalPreviewFrame" sandbox=""', html)
        self.assertIn('id="btnModalRendered"', html)
        self.assertIn('id="btnModalRaw"', html)
        self.assertIn('id="modalTruncBanner"', html)
        self.assertIn("data.renderable", html)
        self.assertIn("navigator.clipboard.writeText(currentModalRawContent)", html)
        self.assertNotIn("URL.createObjectURL", html)

    def test_session_create_confines_repo_to_workspace(self):
        steps = [{"type": "custom_step", "custom_instructions": "Say hello 测试_🚀_é"}]
        for repo in (str(self.outside), "/", f"{self.workspace}/../outside"):
            with self.subTest(repo=repo):
                status, _, data = self.request("/api/session/create", "POST", {"steps": steps, "args": {"repo": repo}})
                self.assertEqual(status, 400)
                self.assertIn("outside the workspace roots", data["error"])
        self.assertEqual(list(self.state_dir.glob("*/STATE-*.yaml")), [])

        status, _, data = self.request("/api/session/create", "POST", {"steps": steps, "args": {"repo": str(self.workspace)}})
        self.assertEqual(status, 200, data)
        self.assertFalse(data["agent_launched"])

    def poke(self, **body):
        body.setdefault("conversation_id", "11111111-2222-3333-4444-555555555555")
        return self.request("/api/conversation/poke", "POST", body)

    def test_conversation_poke_validates_cwd_prompt_and_id(self):
        popen = mock.Mock()
        with (
            mock.patch.object(self.server_module, "resolve_jetski_cli", return_value="/fake/jetski_cli"),
            mock.patch.object(self.server_module.subprocess, "Popen", popen),
        ):
            for body in (
                {"cwd": str(self.outside)},
                {"cwd": str(self.workspace / "missing")},
                {"cwd": f"{self.workspace}/../outside"},
                {"cwd": "/"},
                {"prompt": 42},
                {"prompt": "nul\x00byte"},
                {"prompt": "测" * (self.server_module.MAX_AGENT_PROMPT_BYTES // 3 + 1)},
                {"conversation_id": "../../etc"},
                {"conversation_id": "-h"},
                {"conversation_id": "C:evil"},
            ):
                with self.subTest(body={k: str(v)[:40] for k, v in body.items()}):
                    status, _, data = self.poke(**body)
                    self.assertEqual(status, 400)
                    self.assertIn("error", data)
        popen.assert_not_called()

    def test_conversation_poke_runs_in_workspace(self):
        spawned = threading.Event()
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured.update(cmd=cmd, **kwargs)
            spawned.set()
            return _FakeJetskiProc()

        project = self.workspace / "项目_🚀"
        project.mkdir()
        with (
            mock.patch.object(self.server_module, "resolve_jetski_cli", return_value="/fake/jetski_cli"),
            mock.patch.object(self.server_module.subprocess, "Popen", side_effect=fake_popen),
        ):
            status, _, data = self.poke(cwd=str(project), prompt="继续 ✅")
            self.assertEqual(status, 200, data)
            self.assertTrue(spawned.wait(timeout=5))
        self.assertEqual(captured["cwd"], str(project))
        self.assertIn("继续 ✅", captured["cmd"])


class WorkflowUIPathRulesTest(unittest.TestCase):
    """Unit tests for workspace roots and prompt validation."""

    def test_workspace_roots_exclude_home_and_its_ancestors(self):
        import workflows.ui.server as server_module

        temp_dir = Path(tempfile.mkdtemp(prefix="workflow_ui_roots_")).resolve()
        self.addCleanup(shutil.rmtree, temp_dir, ignore_errors=True)
        home = temp_dir / "home"
        checkout = home / "work" / "emu-main-dev"
        checkout.mkdir(parents=True)
        source_dirs = [
            {"path": str(checkout), "exists": True},
            {"path": str(temp_dir), "exists": True},
            {"path": str(home / "gone"), "exists": False},
        ]
        with (
            mock.patch.object(Path, "home", return_value=home),
            mock.patch.object(server_module.os, "getcwd", return_value=str(home)),
            mock.patch.object(server_module, "get_known_source_directories", return_value=source_dirs),
        ):
            self.assertEqual(server_module.get_workspace_roots(), [checkout])

    def test_validate_agent_prompt(self):
        from workflows.ui.server import MAX_AGENT_PROMPT_BYTES, validate_agent_prompt

        self.assertIsNone(validate_agent_prompt(None))
        self.assertIsNone(validate_agent_prompt("Please continue 测试_🚀_é"))
        self.assertIsNone(validate_agent_prompt("a" * MAX_AGENT_PROMPT_BYTES))
        self.assertIn("string", validate_agent_prompt(["list"]))
        self.assertIn("NUL", validate_agent_prompt("a\x00b"))
        self.assertIn("surrogate", validate_agent_prompt("bad \ud800"))
        self.assertIn(str(MAX_AGENT_PROMPT_BYTES), validate_agent_prompt("a" * (MAX_AGENT_PROMPT_BYTES + 1)))


if __name__ == "__main__":
    unittest.main()


