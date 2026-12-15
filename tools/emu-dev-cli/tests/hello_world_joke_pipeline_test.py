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

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_EMU_DEV_CLI_DIR = os.path.dirname(_TESTS_DIR)
_WORKFLOWS_DIR = os.path.join(_EMU_DEV_CLI_DIR, "workflows")
_SRC_DIR = os.path.join(_EMU_DEV_CLI_DIR, "src")


from commands.workflow import find_workflow_target, list_available_workflows
from testlib.workflows import WorkflowTestCase
from workflows.core.yaml_runner import load_state_yaml


class TestHelloWorldJokePipelineWorkflow(WorkflowTestCase):

    def setUp(self):
        self.setup_workflow("hello-world-joke-pipeline")

    def test_workflow_discovery(self):
        self.assert_workflow_discovery("hello-world-joke-pipeline")

    def test_full_pipeline_lifecycle_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir) / "state"
            cache_dir = Path(tmpdir) / "cache"
            env = os.environ.copy()
            env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
            env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)

            init_res = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, "init"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            m = re.search(r"--state=([a-zA-Z0-9]+)", init_res.stdout)
            self.assertIsNotNone(m)
            pipeline_id = m.group(1)

            parent_state_file = state_dir / "hello-world-joke-pipeline" / f"STATE-{pipeline_id}.yaml"
            self.assertTrue(parent_state_file.is_file())

            res0 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please write your name in the file", res0.stdout)
            self.assertIn(f'emu-dev-cli workflow hello-world-joke-pipeline --state={pipeline_id}', res0.stdout)

            p_state = load_state_yaml(parent_state_file)
            self.assertEqual(p_state["step"], 0)
            self.assertEqual(p_state["state"], "RUNNING")
            self.assertIn("_sub_workflow", p_state["metadata"])
            child1_id = p_state["metadata"]["_sub_workflow"]["state_id"]
            self.assertEqual(p_state["metadata"]["_sub_workflow"]["name"], "hello-world-example")

            child1_state_file = state_dir / "hello-world-example" / f"STATE-{child1_id}.yaml"
            c1_state = load_state_yaml(child1_state_file)
            hello_file = Path(c1_state["metadata"]["hello-file"])
            hello_file.parent.mkdir(parents=True, exist_ok=True)

            hello_file.write_text("Name: Joshua Duong\n", encoding="utf-8")

            res1 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Write your best two-sentence joke", res1.stdout)
            self.assertIn(f'emu-dev-cli workflow hello-world-joke-pipeline --state={pipeline_id}', res1.stdout)

            hello_file.write_text(
                "Name: Joshua Duong\nJoke: Why do programmers prefer dark mode? Because light attracts bugs!\n",
                encoding="utf-8",
            )

            res2 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please read the joke in", res2.stdout)
            self.assertIn("Write a review into", res2.stdout)
            self.assertIn(f'emu-dev-cli workflow hello-world-joke-pipeline --state={pipeline_id}', res2.stdout)

            p_state = load_state_yaml(parent_state_file)
            self.assertEqual(p_state["step"], 1)
            self.assertIn("hello-world-example", p_state["metadata"])
            self.assertIn("joke_file", p_state["metadata"]["hello-world-example"])
            self.assertEqual(p_state["metadata"]["hello-world-example"]["joke_file"], str(hello_file))

            self.assertIn("_sub_workflow", p_state["metadata"])
            child2_id = p_state["metadata"]["_sub_workflow"]["state_id"]
            self.assertEqual(p_state["metadata"]["_sub_workflow"]["name"], "hello-world-joke-rating")

            child2_state_file = state_dir / "hello-world-joke-rating" / f"STATE-{child2_id}.yaml"
            c2_state = load_state_yaml(child2_state_file)
            rating_file = Path(c2_state["metadata"]["rating-file"])
            rating_file.parent.mkdir(parents=True, exist_ok=True)

            valid_review = (
                "The programmer joke is clever, memorable, and well paced for engineering teams. "
                "Pros: High relatability and clean punchline execution. "
                "Cons: Very well known trope in tech culture. "
                "Overall, a great lighthearted submission.\n\n"
                "Rating: 9.5 / 10\n"
            )
            rating_file.write_text(valid_review, encoding="utf-8")

            res3 = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={pipeline_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Pipeline complete!", res3.stdout)
            self.assertIn(str(hello_file), res3.stdout)
            self.assertIn(str(rating_file), res3.stdout)

            final_p_state = load_state_yaml(parent_state_file)
            self.assertEqual(final_p_state["state"], "DONE")
            self.assertIn("hello-world-joke-rating", final_p_state["metadata"])
            self.assertIn("final_rating", final_p_state["metadata"]["hello-world-joke-rating"])
            self.assertEqual(final_p_state["metadata"]["hello-world-joke-rating"]["final_rating"], str(rating_file))
            self.assertNotIn("_sub_workflow", final_p_state["metadata"])
            self.assertEqual(len(final_p_state["metadata"]["_sub_workflow_history"]), 2)
            self.assertEqual(final_p_state["metadata"]["_sub_workflow_history"][0]["name"], "hello-world-example")
            self.assertEqual(final_p_state["metadata"]["_sub_workflow_history"][1]["name"], "hello-world-joke-rating")


if __name__ == "__main__":
    unittest.main()
