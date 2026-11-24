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

import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EMU_DEV_CLI_DIR = os.path.dirname(_TESTS_DIR)
_WORKFLOWS_DIR = os.path.join(_EMU_DEV_CLI_DIR, "workflows")
_SRC_DIR = os.path.join(_EMU_DEV_CLI_DIR, "src")



from commands.workflow import find_workflow_target, list_available_workflows
from core.process import FakeProcessRunner
from workflows.core.yaml_runner import (
    load_state_yaml,
    load_yaml,
)
from workflows.test_driven_bug_fixer.detect_env import detect_environment
from workflows.test_driven_bug_fixer.verify_compile import (
    _build_shell_cmd,
    main as verify_compile_main,
    verify_compile,
)


class TestTestDrivenBugFixerWorkflow(unittest.TestCase):

    def setUp(self):
        target = find_workflow_target("test-driven-bug-fixer")
        self.assertIsNotNone(target, "test-driven-bug-fixer workflow target not found")
        self.target_type, self.workflow_yaml = target
        self.assertEqual(self.target_type, "yaml")
        self.assertTrue(os.path.isfile(self.workflow_yaml))

        self.workflow_dir = os.path.dirname(self.workflow_yaml)
        self.detect_env_py = os.path.join(self.workflow_dir, "detect_env.py")
        self.verify_compile_py = os.path.join(self.workflow_dir, "verify_compile.py")
        self.yaml_runner_py = os.path.join(_WORKFLOWS_DIR, "core", "yaml_runner.py")

        self.assertTrue(os.path.isfile(self.detect_env_py))
        self.assertTrue(os.path.isfile(self.verify_compile_py))
        self.assertTrue(os.path.isfile(self.yaml_runner_py))

    def test_workflow_discovery(self):
        workflows = list_available_workflows()
        self.assertIn("test-driven-bug-fixer", workflows)
        wf = workflows["test-driven-bug-fixer"]
        self.assertEqual(wf["name"], "test-driven-bug-fixer")
        self.assertEqual(wf["target_type"], "yaml")

    def test_detect_environment_emu_main_dev(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dev_root = Path(tmpdir).resolve()
            cmake_script = dev_root / "external" / "qemu" / "android" / "build" / "python" / "cmake.py"
            cmake_script.parent.mkdir(parents=True, exist_ok=True)
            cmake_script.write_text("#!/usr/bin/env python3\n")

            env = detect_environment(dev_root)
            self.assertEqual(env["env-type"], "emu-main-dev")
            self.assertEqual(env["repo-root"], str(dev_root))
            self.assertEqual(env["repo-dir"], str(dev_root / "external" / "qemu"))
            self.assertEqual(env["compile-cmd"], "cd external/qemu && python3 android/build/python/cmake.py --task Compile")

            sub_dir = dev_root / "external" / "qemu" / "android" / "android-ui"
            sub_dir.mkdir(parents=True, exist_ok=True)
            env_sub = detect_environment(sub_dir)
            self.assertEqual(env_sub["env-type"], "emu-main-dev")
            self.assertEqual(env_sub["repo-root"], str(dev_root))

    def test_detect_environment_emu_main_next(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            next_root = Path(tmpdir).resolve()
            (next_root / "MODULE.bazel").write_text("")
            (next_root / "hardware" / "generic" / "goldfish").mkdir(parents=True, exist_ok=True)

            env = detect_environment(next_root)
            self.assertEqual(env["env-type"], "emu-main-next")
            self.assertEqual(env["repo-root"], str(next_root))
            self.assertEqual(env["repo-dir"], str(next_root))
            self.assertEqual(env["compile-cmd"], "bazel build @goldfish//emulator/launcher:launch_emulator")

    def test_detect_environment_from_emu_dev_cli_json(self):
        import json
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_file = Path(tmpdir) / "emu-dev-cli.json"
            fake_dev = (Path(tmpdir) / "fake-dev").resolve()
            fake_next = (Path(tmpdir) / "fake-next").resolve()
            fake_dev.mkdir()
            fake_next.mkdir()

            cfg_file.write_text(json.dumps({
                "source_directories": {
                    "emu-main-dev": str(fake_dev),
                    "emu-main-next": str(fake_next)
                }
            }))

            orig_cfg = os.environ.get("EMU_DEV_CLI_CONFIG_PATH")
            try:
                os.environ["EMU_DEV_CLI_CONFIG_PATH"] = str(cfg_file)
                dev_env = detect_environment(fake_dev)
                self.assertEqual(dev_env["env-type"], "emu-main-dev")
                self.assertEqual(dev_env["repo-root"], str(fake_dev))
                self.assertEqual(dev_env["repo-dir"], str(fake_dev / "external" / "qemu"))
                self.assertEqual(dev_env["compile-cmd"], "cd external/qemu && python3 android/build/python/cmake.py --task Compile")

                next_env = detect_environment(fake_next)
                self.assertEqual(next_env["env-type"], "emu-main-next")
                self.assertEqual(next_env["repo-root"], str(fake_next))
                self.assertEqual(next_env["repo-dir"], str(fake_next))
                self.assertEqual(next_env["compile-cmd"], "bazel build @goldfish//emulator/launcher:launch_emulator")
            finally:
                if orig_cfg is not None:
                    os.environ["EMU_DEV_CLI_CONFIG_PATH"] = orig_cfg
                else:
                    os.environ.pop("EMU_DEV_CLI_CONFIG_PATH", None)

    def test_detect_env_cli(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dev_root = Path(tmpdir).resolve()
            cmake_script = dev_root / "external" / "qemu" / "android" / "build" / "python" / "cmake.py"
            cmake_script.parent.mkdir(parents=True, exist_ok=True)
            cmake_script.write_text("#!/usr/bin/env python3\n")

            res = subprocess.run(
                [sys.executable, self.detect_env_py, "--target", "repo-root", "--cwd", str(dev_root)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res.stdout.strip(), str(dev_root))

            res = subprocess.run(
                [sys.executable, self.detect_env_py, "--target", "compile-cmd", "--cwd", str(dev_root)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res.stdout.strip(), "cd external/qemu && python3 android/build/python/cmake.py --task Compile")

            res = subprocess.run(
                [
                    sys.executable,
                    self.detect_env_py,
                    "--target",
                    "compile-cmd",
                    "--cwd",
                    str(dev_root),
                    "--compile-cmd-override",
                    "echo custom_compile",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(res.stdout.strip(), "echo custom_compile")

    def test_verify_compile_success_and_failure(self):
        rc_ok = verify_compile("python3 -c 'print(\"ok\")'")
        self.assertEqual(rc_ok, 0)

        rc_fail = verify_compile("python3 -c 'import sys; sys.exit(42)'")
        self.assertNotEqual(rc_fail, 0)

        rc_empty = verify_compile("")
        self.assertEqual(rc_empty, 1)

        rc_nodir = verify_compile("true", cwd="/non_existent_path_xyz123")
        self.assertEqual(rc_nodir, 1)

    def test_verify_compile_with_fake_process_runner_and_branches(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runner = FakeProcessRunner()
            runner.queue_response(returncode=0, stdout="built ok\n")
            stdout_buf = io.StringIO()
            with mock.patch("sys.stdout", stdout_buf):
                rc = verify_compile(
                    "bazel build //demo:target",
                    cwd=tmpdir,
                    timeout=120,
                    phase="test",
                    runner=runner,
                )
            self.assertEqual(rc, 0)
            self.assertIn(
                "Compilation [test] succeeded.",
                stdout_buf.getvalue(),
            )
            self.assertEqual(len(runner.calls), 1)
            self.assertEqual(runner.calls[0].cwd, str(Path(tmpdir).resolve()))
            self.assertEqual(runner.calls[0].timeout_sec, 120.0)
            self.assertFalse(runner.calls[0].check)
            self.assertTrue(runner.calls[0].kill_process_group)

            # Timeout returns exit code 1 with redacted diagnostic & next step.
            runner.queue_response(
                returncode=124,
                timed_out=True,
                stderr="error: --token=topsecret123 stalled\n",
            )
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_to = verify_compile(
                    "sleep 10 --api-key=secret_xyz",
                    cwd=tmpdir,
                    timeout=5,
                    phase="fix",
                    runner=runner,
                )
            self.assertEqual(rc_to, 1)
            msg = err_buf.getvalue()
            self.assertIn("Compilation [fix] timed out after 5 seconds", msg)
            self.assertIn(str(Path(tmpdir).resolve()), msg)
            self.assertIn("Next step:", msg)
            self.assertNotIn("secret_xyz", msg)
            self.assertNotIn("topsecret123", msg)
            self.assertIn("<REDACTED>", msg)

            # Non-zero exit falls back stderr -> stdout -> generic message.
            runner.queue_response(returncode=7, stderr="err_你好_🚀\n")
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_err = verify_compile("bad", cwd=tmpdir, runner=runner)
            self.assertEqual(rc_err, 7)
            self.assertIn("err_你好_🚀", err_buf.getvalue())

            runner.queue_response(returncode=8, stdout="stdout_only_err\n")
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_out = verify_compile("bad", cwd=tmpdir, runner=runner)
            self.assertEqual(rc_out, 8)
            self.assertIn("stdout_only_err", err_buf.getvalue())

            runner.queue_response(returncode=9)
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_empty_out = verify_compile("bad", cwd=tmpdir, runner=runner)
            self.assertEqual(rc_empty_out, 9)
            self.assertIn("Exited with code 9", err_buf.getvalue())

            # Runner exception is caught and returns 1.
            boom_runner = mock.Mock()
            boom_runner.run.side_effect = RuntimeError("runner boom")
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_exc = verify_compile("x",
                                        cwd=tmpdir,
                                        phase="test",
                                        runner=boom_runner)
            self.assertEqual(rc_exc, 1)
            self.assertIn("failed to execute: runner boom", err_buf.getvalue())

            # Direct main(argv) execution routes to verify_compile cleanly.
            self.assertEqual(
                verify_compile_main(["--cmd", "true", "--cwd", tmpdir]), 0)

    def test_verify_compile_windows_shell_cmd_selection(self):
        orig_exists = os.path.exists

        def _fake_exists(path: object) -> bool:
            if str(path) == "/bin/bash":
                return False
            return orig_exists(path)

        with (
                mock.patch("os.name", "nt"),
                mock.patch("os.path.exists", side_effect=_fake_exists),
        ):
            self.assertEqual(
                _build_shell_cmd("python3 script.py --flag"),
                [sys.executable, "script.py", "--flag"],
            )
            self.assertEqual(
                _build_shell_cmd("bazel build //demo:target"),
                ["bazel", "build", "//demo:target"],
            )
            self.assertEqual(
                _build_shell_cmd("echo a && echo b"),
                ["cmd.exe", "/d", "/s", "/c", "echo a && echo b"],
            )

    def test_workflow_init(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            cache_dir = Path(tmpdir) / "cache"
            env = os.environ.copy()
            env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
            env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)

            init_res = subprocess.run(
                [
                    sys.executable,
                    self.yaml_runner_py,
                    self.workflow_yaml,
                    "init",
                    "553514805",
                ],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            m = re.search(r"--state=([a-zA-Z0-9]+)", init_res.stdout)
            self.assertIsNotNone(m, "State ID not found in init output")
            state_id = m.group(1)

            state_file = state_dir / "test-driven-bug-fixer" / f"STATE-{state_id}.yaml"
            self.assertTrue(state_file.is_file())
            state_data = load_state_yaml(state_file)
            self.assertEqual(state_data["step"], 0)
            self.assertEqual(state_data["state"], "INIT")
            self.assertEqual(state_data["metadata"]["bug-number"], "553514805")
            self.assertIn("compile-cmd", state_data["metadata"])
            self.assertIn("repo-root", state_data["metadata"])
            self.assertIn("repo-dir", state_data["metadata"])

    def test_full_pipeline_lifecycle_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            cache_dir = Path(tmpdir) / "cache"
            repo_root = Path(tmpdir) / "repo"
            repo_root.mkdir()

            subprocess.run(["git", "init"], cwd=str(repo_root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_root), check=True, capture_output=True)
            (repo_root / "initial.txt").write_text("initial\n")
            subprocess.run(["git", "add", "initial.txt"], cwd=str(repo_root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=str(repo_root), check=True, capture_output=True)

            env = os.environ.copy()
            env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
            env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)

            init_res = subprocess.run(
                [
                    sys.executable,
                    self.yaml_runner_py,
                    self.workflow_yaml,
                    "init",
                    "553514805",
                    "--repo",
                    str(repo_root),
                    "--compile-cmd-override",
                    "true",
                ],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            m = re.search(r"--state=([a-zA-Z0-9]+)", init_res.stdout)
            self.assertIsNotNone(m)
            pipeline_id = m.group(1)

            parent_state_file = state_dir / "test-driven-bug-fixer" / f"STATE-{pipeline_id}.yaml"
            self.assertTrue(parent_state_file.is_file())

            res0 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please collect the bug information for bug b/553514805", res0.stdout)
            self.assertIn(f"emu-dev-cli workflow test-driven-bug-fixer --state={pipeline_id}", res0.stdout)

            bug_md = cache_dir / "bug-to-markdown" / "b553514805.md"
            bug_md.parent.mkdir(parents=True, exist_ok=True)
            bug_md.write_text(
                "# Bug 553514805\n\n"
                "- Bug number: 553514805\n"
                "- Status: Assigned\n"
                "- Assignee: test_dev\n"
                "- Problem: Remote emulator version not displayed\n"
                "- Proposed Fix: Update VersionExtractor to check env var\n",
                encoding="utf-8",
            )

            res1 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please create a unit or integration test", res1.stdout)
            self.assertIn(f"emu-dev-cli workflow test-driven-bug-fixer --state={pipeline_id}", res1.stdout)

            p_state = load_state_yaml(parent_state_file)
            self.assertEqual(p_state["step"], 1)

            res2 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please write the proposed commit message", res2.stdout)
            self.assertIn(f"emu-dev-cli workflow test-driven-bug-fixer --state={pipeline_id}", res2.stdout)

            p_state = load_state_yaml(parent_state_file)
            self.assertEqual(p_state["step"], 2)
            self.assertIn("_sub_workflow", p_state["metadata"])
            child_commit1_id = p_state["metadata"]["_sub_workflow"]["state_id"]

            (repo_root / "test_fix.py").write_text("def test_failing(): pass\n")
            subprocess.run(["git", "add", "test_fix.py"], cwd=str(repo_root), check=True)

            proposed_file1 = cache_dir / "create-commit" / f"proposed_commit_msg_{child_commit1_id}.txt"
            proposed_file1.parent.mkdir(parents=True, exist_ok=True)
            proposed_file1.write_text(
                "test: Add failing test for bug 553514805\n\n"
                "Exposes the issue where remote version is missing.\n\n"
                "Bug: 553514805\n"
                "Test: python3 test_fix.py\n",
                encoding="utf-8",
            )

            res2_commit_prompt = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please create a commit for the changes in your working tree", res2_commit_prompt.stdout)

            subprocess.run(
                ["git", "commit", "-F", str(proposed_file1)],
                cwd=str(repo_root),
                check=True,
                capture_output=True,
            )

            res3 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("The test commit has been created", res3.stdout)
            self.assertIn("implement the fix for the bug", res3.stdout)
            self.assertIn(f"emu-dev-cli workflow test-driven-bug-fixer --state={pipeline_id}", res3.stdout)

            p_state = load_state_yaml(parent_state_file)
            self.assertEqual(p_state["step"], 3)

            res4 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please write the proposed commit message", res4.stdout)
            self.assertIn(f"emu-dev-cli workflow test-driven-bug-fixer --state={pipeline_id}", res4.stdout)

            p_state = load_state_yaml(parent_state_file)
            self.assertEqual(p_state["step"], 4)
            self.assertIn("_sub_workflow", p_state["metadata"])
            child_commit2_id = p_state["metadata"]["_sub_workflow"]["state_id"]

            (repo_root / "src_fix.py").write_text("def solve(): return True\n")
            subprocess.run(["git", "add", "src_fix.py"], cwd=str(repo_root), check=True)

            proposed_file2 = cache_dir / "create-commit" / f"proposed_commit_msg_{child_commit2_id}.txt"
            proposed_file2.parent.mkdir(parents=True, exist_ok=True)
            proposed_file2.write_text(
                "fix: Resolve remote emulator version reporting\n\n"
                "Checks env var before falling back to local extractor.\n\n"
                "Bug: 553514805\n"
                "Test: python3 test_fix.py\n",
                encoding="utf-8",
            )

            res4_commit_prompt = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please create a commit for the changes in your working tree", res4_commit_prompt.stdout)

            subprocess.run(
                ["git", "commit", "-F", str(proposed_file2)],
                cwd=str(repo_root),
                check=True,
                capture_output=True,
            )

            res5 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Test-driven bug fixer workflow completed successfully for bug b/553514805!", res5.stdout)
            self.assertIn("Test commit: Created and verified", res5.stdout)
            self.assertIn("Fix commit: Created and verified", res5.stdout)

            final_p_state = load_state_yaml(parent_state_file)
            self.assertEqual(final_p_state["state"], "DONE")
            self.assertNotIn("_sub_workflow", final_p_state["metadata"])
            self.assertEqual(len(final_p_state["metadata"]["_sub_workflow_history"]), 3)
            self.assertEqual(final_p_state["metadata"]["_sub_workflow_history"][0]["name"], "bug-to-markdown")
            self.assertEqual(final_p_state["metadata"]["_sub_workflow_history"][1]["name"], "create-commit")
            self.assertEqual(final_p_state["metadata"]["_sub_workflow_history"][2]["name"], "create-commit")


if __name__ == "__main__":
    unittest.main()
