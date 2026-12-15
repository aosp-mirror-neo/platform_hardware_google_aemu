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
from workflows.core.yaml_runner import load_state_yaml, load_yaml


class TestHelloWorldJokeRatingWorkflow(WorkflowTestCase):

    def setUp(self):
        self.setup_workflow("hello-world-joke-rating")
        self.verifier_py = os.path.join(
            _WORKFLOWS_DIR, "hello_world_joke_rating", "verify_joke_rating.py"
        )
        self.assertTrue(os.path.isfile(self.verifier_py))

    def test_workflow_discovery(self):
        self.assert_workflow_discovery("hello-world-joke-rating")

    def test_verifier_direct_validations(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rf = Path(tmpdir) / "rating.md"

            res = subprocess.run([sys.executable, self.verifier_py, str(rf)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn("does not exist", res.stderr)

            rf.write_text("", encoding="utf-8")
            res = subprocess.run([sys.executable, self.verifier_py, str(rf)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn("is empty", res.stderr)

            rf.write_text("This joke is quite funny with good timing and punchline delivery.", encoding="utf-8")
            res = subprocess.run([sys.executable, self.verifier_py, str(rf)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn("missing a valid rating line", res.stderr)

            rf.write_text("Good joke with great delivery and witty punchline.\nRating: 15.0 / 10", encoding="utf-8")
            res = subprocess.run([sys.executable, self.verifier_py, str(rf)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn("out of range", res.stderr)

            rf.write_text("Short review.\nRating: 8.5 / 10", encoding="utf-8")
            res = subprocess.run([sys.executable, self.verifier_py, str(rf)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn("too brief", res.stderr)

            valid_review = (
                "The setup of the joke is very strong and original. On the positive side, the timing "
                "creates great suspense. However, on the negative side, the punchline is slightly predictable. "
                "Overall, a solid and amusing submission.\n\n"
                "Rating: 8.5 / 10\n"
            )
            rf.write_text(valid_review, encoding="utf-8")
            res = subprocess.run([sys.executable, self.verifier_py, str(rf)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0)
            self.assertIn("Rating verified successfully: 8.5 / 10", res.stdout)

    def test_full_workflow_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            joke_file = Path(tmpdir) / "sample_joke.txt"
            joke_file.write_text("Why do programmers prefer dark mode? Because light attracts bugs!\n", encoding="utf-8")

            state_dir = Path(tmpdir) / "state"
            cache_dir = Path(tmpdir) / "cache"
            env = os.environ.copy()
            env["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = str(state_dir)
            env["EMU_DEV_CLI_WORKFLOW_CACHE_DIR"] = str(cache_dir)

            init_res = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, "init", str(joke_file)],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            m = re.search(r"--state=([a-zA-Z0-9]+)", init_res.stdout)
            self.assertIsNotNone(m)
            state_id = m.group(1)

            state_file = state_dir / "hello-world-joke-rating" / f"STATE-{state_id}.yaml"
            self.assertTrue(state_file.is_file())
            s0 = load_state_yaml(state_file)
            self.assertEqual(s0["state"], "INIT")
            self.assertIn("joke-file", s0["metadata"])
            self.assertIn("rating-file", s0["metadata"])
            rating_file = Path(s0["metadata"]["rating-file"])

            step0_res = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={state_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Please read the joke in", step0_res.stdout)
            self.assertIn(str(joke_file), step0_res.stdout)

            fail_res = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={state_id}"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(fail_res.returncode, 1)
            self.assertIn("Rating validation failed", fail_res.stderr)

            valid_review = (
                "The programmer joke presents a clever and humorous play on words. "
                "Pros: Highly relatable for software engineers and well structured. "
                "Cons: Slightly well-worn trope in developer circles. "
                "Overall, an entertaining and crisp joke.\n\n"
                "Rating: 9.0 / 10\n"
            )
            rating_file.parent.mkdir(parents=True, exist_ok=True)
            rating_file.write_text(valid_review, encoding="utf-8")

            pass_res = subprocess.run(
                [sys.executable, self.yaml_runner_py, self.workflow_yaml, f"--state={state_id}"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("Joke rating verified and saved", pass_res.stdout)
            s_final = load_state_yaml(state_file)
            self.assertEqual(s_final["state"], "DONE")


if __name__ == "__main__":
    unittest.main()
