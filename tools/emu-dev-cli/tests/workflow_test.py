"""Unit tests for emu-dev-cli workflow command dispatcher."""

import io
import os
import sys
import tempfile
import unittest

SRC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"
)
ROOT_DIR = os.path.dirname(SRC_DIR)

from commands.workflow import (
    find_workflow_main,
    list_available_workflows,
    run_workflow_command,
)


class WorkflowCommandTest(unittest.TestCase):

    def test_exact_workflow_name_matching(self):
        self.assertIsNotNone(find_workflow_main("hello-world-example"))
        self.assertIsNone(find_workflow_main("hello_world_example"))
        self.assertIsNone(find_workflow_main("hello-world"))
        self.assertIsNone(find_workflow_main("hello"))

    def test_list_available_workflows(self):
        workflows = list_available_workflows()
        self.assertIn("hello-world-example", workflows)
        wf = workflows["hello-world-example"]
        self.assertEqual(wf["name"], "hello-world-example")
        self.assertTrue(os.path.isfile(wf["target_path"]))
        self.assertTrue(wf["target_path"].endswith(("workflow.yaml", "workflow.yml")))

    def test_find_workflow_main(self):
        main_py = find_workflow_main("hello-world-example")
        self.assertIsNotNone(main_py)
        self.assertTrue(os.path.isfile(main_py))

    def test_find_nonexistent_workflow(self):
        self.assertIsNone(find_workflow_main("nonexistent_workflow_xyz"))

    def test_workflow_list_cli(self):
        class Args:
            workflow_cmd = "list"
            workflow_args = []
            json = False

        old_stdout = sys.stdout
        sys.stdout = io.StringIO()
        try:
            run_workflow_command(Args())
            output = sys.stdout.getvalue()
            self.assertIn("Available workflows", output)
            self.assertIn("hello-world-example", output)
            self.assertNotIn("hello_world_example", output)
        finally:
            sys.stdout = old_stdout


    def test_build_cmd_args_prevents_command_injection(self):
        from workflows.core.yaml_runner import build_cmd_args
        malicious_context = {
            "hello-file": "/tmp/victim; rm -rf /",
            "state_id": "1234`id`",
            "safe_dir": "/tmp/normal_dir",
        }
        args = build_cmd_args("grep -qi '^Name:' {hello-file}", malicious_context)
        self.assertEqual(args, ["grep", "-qi", "^Name:", "/tmp/victim; rm -rf /"])

        args2 = build_cmd_args("echo {state_id}", malicious_context)
        self.assertEqual(args2, ["echo", "1234`id`"])

    def test_build_cmd_args_prevents_multi_pass_injection(self):
        from workflows.core.yaml_runner import build_cmd_args
        malicious_context = {
            "a": " {b} ",
            "b": "$(id)",
        }
        args = build_cmd_args("echo {a}", malicious_context)
        self.assertEqual(args, ["echo", " {b} "])

    def test_build_cmd_args_list_specification(self):
        from workflows.core.yaml_runner import build_cmd_args
        ctx = {"file": "/tmp/test file.txt"}
        args = build_cmd_args(["cat", "{file}"], ctx)
        self.assertEqual(args, ["cat", "/tmp/test file.txt"])

    def test_build_cmd_args_substitutes_python_executable(self):
        import sys
        from workflows.core.yaml_runner import build_cmd_args
        ctx = {"script": "myscript.py"}
        args_py3 = build_cmd_args("python3 {script} --arg", ctx)
        self.assertEqual(args_py3, [sys.executable, "myscript.py", "--arg"])

        args_py = build_cmd_args(["python", "{script}"], ctx)
        self.assertEqual(args_py, [sys.executable, "myscript.py"])


    def test_workflow_init_with_args(self):
        import tempfile
        import re
        from workflows.core.yaml_runner import run_yaml_workflow, load_state_yaml

        workflow_yaml_content = """name: test-args-wf
description: Test workflow with arguments
args:
  - name: bug-number
    help: Buganizer bug number
    required: true
init:
  echo_bug:
    cmd: echo processed-{bug-number}
steps:
  - step: 0
    prompt: Working on bug {bug-number}
"""
        with tempfile.TemporaryDirectory() as td:
            wf_path = os.path.join(td, "workflow.yaml")
            with open(wf_path, "w") as f:
                f.write(workflow_yaml_content)

            state_dir = os.path.join(td, "state")
            old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
            os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = state_dir
            try:
                old_stderr = sys.stderr
                sys.stderr = io.StringIO()
                try:
                    with self.assertRaises(SystemExit) as cm:
                        run_yaml_workflow(wf_path, ["init"])
                    self.assertNotEqual(cm.exception.code, 0)
                finally:
                    sys.stderr = old_stderr

                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    ret = run_yaml_workflow(wf_path, ["init", "b/553514805"])
                    self.assertEqual(ret, 0)
                    out = sys.stdout.getvalue()
                    match = re.search(r"--state=([a-zA-Z0-9]+)", out)
                    self.assertIsNotNone(match)
                    state_id = match.group(1)
                finally:
                    sys.stdout = old_stdout

                state_file = os.path.join(state_dir, "test-args-wf", f"STATE-{state_id}.yaml")
                self.assertTrue(os.path.isfile(state_file))
                st = load_state_yaml(state_file)
                self.assertEqual(st["metadata"]["bug-number"], "553514805")
                self.assertNotIn("bug", st["metadata"])
                self.assertNotIn("bug_number", st["metadata"])
                self.assertEqual(st["metadata"]["echo_bug"], "processed-553514805")
                self.assertIn("cache-dir", st["metadata"])
                self.assertTrue(os.path.isdir(st["metadata"]["cache-dir"]))
            finally:
                if old_env is not None:
                    os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
                else:
                    os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)


    def test_workflow_init_creates_generic_cache_dir(self):
        import tempfile
        import re
        from workflows.core.yaml_runner import run_yaml_workflow, load_state_yaml

        workflow_yaml = """name: test-generic-cache
description: Test generic cache directory creation
steps:
  - step: 0
    prompt: Use cache at {cache-dir}
"""
        with tempfile.TemporaryDirectory() as td:
            wf_path = os.path.join(td, "workflow.yaml")
            with open(wf_path, "w") as f:
                f.write(workflow_yaml)

            state_dir = os.path.join(td, "state")
            old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
            os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = state_dir
            try:
                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    ret = run_yaml_workflow(wf_path, ["init"])
                    self.assertEqual(ret, 0)
                    out = sys.stdout.getvalue()
                    match = re.search(r"--state=([a-zA-Z0-9]+)", out)
                    self.assertIsNotNone(match)
                    state_id = match.group(1)
                finally:
                    sys.stdout = old_stdout

                state_file = os.path.join(state_dir, "test-generic-cache", f"STATE-{state_id}.yaml")
                self.assertTrue(os.path.isfile(state_file))
                st = load_state_yaml(state_file)
                self.assertIn("cache-dir", st["metadata"])
                cache_dir_path = st["metadata"]["cache-dir"]
                self.assertTrue(os.path.isdir(cache_dir_path))
            finally:
                if old_env is not None:
                    os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
                else:
                    os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)


    def test_sub_workflow_output_mapping_and_history(self):
        import tempfile
        from workflows.core.yaml_runner import (
            init_workflow_session,
            execute_workflow_step,
            load_state_yaml,
        )

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
            os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = state_dir
            try:
                child_yaml = os.path.join(td, "child_wf.yaml")
                with open(child_yaml, "w") as f:
                    f.write("""name: test-child
init:
  child_out:
    cmd: "echo generated_child_value"
steps:
  - step: 0
    prompt: Child step 0 prompt
    verifier_cmd: null
""")
                child_yaml_posix = child_yaml.replace("\\", "/")
                parent_yaml = os.path.join(td, "parent_wf.yaml")
                with open(parent_yaml, "w") as f:
                    f.write(f"""name: test-parent
steps:
  - step: 0
    title: Delegate to child
    workflow:
      name: "{child_yaml_posix}"
      outputs:
        child_out: mapped_parent_var
  - step: 1
    title: Completion
    prompt: Parent step 1 with {{mapped_parent_var}}
    verifier_cmd: null
""")
                p_id = init_workflow_session(parent_yaml, [])
                rc = execute_workflow_step(parent_yaml, p_id)
                self.assertEqual(rc, 0)

                p_state_file = os.path.join(state_dir, "test-parent", f"STATE-{p_id}.yaml")
                p_state = load_state_yaml(p_state_file)
                self.assertEqual(p_state["state"], "DONE")
                self.assertIn("test-child", p_state["metadata"])
                self.assertIn("mapped_parent_var", p_state["metadata"]["test-child"])
                self.assertEqual(p_state["metadata"]["test-child"]["mapped_parent_var"], "generated_child_value")
                self.assertNotIn("_sub_workflow", p_state["metadata"])
                self.assertEqual(len(p_state["metadata"]["_sub_workflow_history"]), 1)
                self.assertEqual(p_state["metadata"]["_sub_workflow_history"][0]["status"], "DONE")
            finally:
                if old_env is not None:
                    os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
                else:
                    os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)

    def test_missing_sub_workflow_output_key_raises_error(self):
        import tempfile
        from workflows.core.yaml_runner import (
            init_workflow_session,
            execute_workflow_step,
            WorkflowOutputError,
        )

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
            os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = state_dir
            try:
                child_yaml = os.path.join(td, "child_wf.yaml")
                with open(child_yaml, "w") as f:
                    f.write("""name: test-child-missing
steps:
  - step: 0
    prompt: Done
    verifier_cmd: null
""")
                child_yaml_posix = child_yaml.replace("\\", "/")
                parent_yaml = os.path.join(td, "parent_wf.yaml")
                with open(parent_yaml, "w") as f:
                    f.write(f"""name: test-parent-missing
steps:
  - step: 0
    workflow:
      name: "{child_yaml_posix}"
      outputs:
        non_existent_key: mapped_key
""")
                p_id = init_workflow_session(parent_yaml, [])
                with self.assertRaises(WorkflowOutputError) as cm:
                    execute_workflow_step(parent_yaml, p_id)
                self.assertIn("non_existent_key", str(cm.exception))
            finally:
                if old_env is not None:
                    os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
                else:
                    os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)

    def test_static_cycle_detection(self):
        import tempfile
        from workflows.core.yaml_runner import (
            init_workflow_session,
            WorkflowRecursionError,
        )

        with tempfile.TemporaryDirectory() as td:
            wf1 = os.path.join(td, "cycle1.yaml")
            wf2 = os.path.join(td, "cycle2.yaml")
            wf1_posix = wf1.replace("\\", "/")
            wf2_posix = wf2.replace("\\", "/")

            with open(wf1, "w") as f:
                f.write(f"""name: cycle1
steps:
  - step: 0
    workflow: "{wf2_posix}"
""")
            with open(wf2, "w") as f:
                f.write(f"""name: cycle2
steps:
  - step: 0
    workflow: "{wf1_posix}"
""")
            with self.assertRaises(WorkflowRecursionError) as cm:
                init_workflow_session(wf1, [])
            self.assertIn("Circular workflow dependency detected", str(cm.exception))

    def test_modular_bug_fixing_workflows_discovered(self):
        workflows = list_available_workflows()
        for expected in (
            "reproduce-bug",
            "fix-bug",
            "repo-upload",
            "human-verify",
            "custom-workflow",
        ):
            self.assertIn(expected, workflows, f"Expected workflow {expected} to be registered")

    def test_custom_instructions_in_step_and_sub_workflow(self):
        import tempfile
        from workflows.core.yaml_runner import (
            init_workflow_session,
            execute_workflow_step,
            load_state_yaml,
        )

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
            os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = state_dir
            try:
                child_yaml = os.path.join(td, "child_custom.yaml")
                with open(child_yaml, "w") as f:
                    f.write("""name: child-custom
steps:
  - step: 0
    prompt: Base child prompt.
    verifier_cmd: "python3 -c \\"import sys; sys.exit(0)\\""
  - step: 1
    prompt: Child done.
    verifier_cmd: null
""")
                child_yaml_posix = child_yaml.replace("\\", "/")
                parent_yaml = os.path.join(td, "parent_custom.yaml")
                with open(parent_yaml, "w") as f:
                    f.write(f"""name: parent-custom
steps:
  - step: 0
    title: Run child with custom instructions
    custom_instructions: "Check Vulkan swapchain null pointer in display.cpp"
    workflow:
      name: "{child_yaml_posix}"
  - step: 1
    prompt: Parent finished.
    verifier_cmd: null
""")
                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    p_id = init_workflow_session(parent_yaml, [])
                    execute_workflow_step(parent_yaml, p_id)
                    step0_out = sys.stdout.getvalue()
                    self.assertIn("Check Vulkan swapchain null pointer in display.cpp", step0_out)
                    self.assertIn("Additional Instructions:", step0_out)
                finally:
                    sys.stdout = old_stdout
            finally:
                if old_env is not None:
                    os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
                else:
                    os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)

    def test_human_verify_barrier_and_approval(self):
        import tempfile
        from workflows.core.yaml_runner import (
            init_workflow_session,
            execute_workflow_step,
            approve_workflow_session,
            load_state_yaml,
        )

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
            os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = state_dir
            try:
                wf_yaml = os.path.join(td, "gated_wf.yaml")
                with open(wf_yaml, "w") as f:
                    f.write("""name: gated-wf
steps:
  - step: 0
    title: Human Verification Barrier
    human_verify: true
    custom_instructions: "Confirm reproduction before continuing."
    prompt: "Waiting for human approval."
  - step: 1
    title: Final Step
    prompt: "Proceeding after approval."
    verifier_cmd: null
""")
                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    s_id = init_workflow_session(wf_yaml, [])
                    execute_workflow_step(wf_yaml, s_id)
                finally:
                    sys.stdout = old_stdout

                state_file = os.path.join(state_dir, "gated-wf", f"STATE-{s_id}.yaml")
                st = load_state_yaml(state_file)
                self.assertEqual(st["state"], "WAITING_HUMAN")
                self.assertEqual(st["step"], 0)

                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    rc = execute_workflow_step(wf_yaml, s_id)
                finally:
                    sys.stdout = old_stdout
                self.assertEqual(rc, 0)
                st = load_state_yaml(state_file)
                self.assertEqual(st["state"], "WAITING_HUMAN")
                self.assertEqual(st["step"], 0)
                self.assertEqual(st["retries"], 0)

                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    ok, msg = approve_workflow_session(
                        state_id=s_id,
                        workflow_name="gated-wf",
                        feedback="Looks good, proceed with fix!",
                        state_base_dir=None,
                        advance=False,
                    )
                    rc2 = execute_workflow_step(wf_yaml, s_id)
                    approve_out = sys.stdout.getvalue()
                finally:
                    sys.stdout = old_stdout

                self.assertTrue(ok)
                self.assertEqual(rc2, 0)
                self.assertIn("Looks good, proceed with fix!", approve_out)
                st = load_state_yaml(state_file)
                self.assertEqual(st["state"], "DONE")
                self.assertEqual(st["step"], 1)
            finally:
                if old_env is not None:
                    os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
                else:
                    os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)

    def test_loop_to_step_and_conversation_binding_and_resume(self):
        import tempfile
        from workflows.core.yaml_runner import (
            init_workflow_session,
            execute_workflow_step,
            resume_workflow_session,
            load_state_yaml,
        )

        with tempfile.TemporaryDirectory() as td:
            state_dir = os.path.join(td, "state")
            flag_file = os.path.join(td, "round_flag.txt")
            with open(flag_file, "w") as f:
                f.write("round1")

            flag_file_posix = flag_file.replace("\\", "/")
            old_env = os.environ.get("EMU_DEV_CLI_WORKFLOW_STATE_DIR")
            old_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = state_dir
            os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "conv-test-1234"
            try:
                wf_yaml = os.path.join(td, "loop_wf.yaml")
                with open(wf_yaml, "w") as f:
                    f.write(f"""name: loop-wf
steps:
  - step: 0
    title: Address Feedback
    prompt: "Address comments (iteration {{iteration}})."
    verifier_cmd: "python3 -c \\"import sys; sys.exit(0)\\""
  - step: 1
    title: Upload and Check New Comments
    prompt: "Upload patchset and check for new comments."
    loop_to_step: 0
    loop_exit_code: 2
    max_iterations: 3
    loop_prompt: "New review comments arrived ({{verifier_output}})! Looping back to Step 0."
    verifier_cmd: "python3 -c \\"import pathlib, sys; p = pathlib.Path('{flag_file_posix}'); val = p.read_text().strip(); p.write_text('round2'); sys.exit(2 if val == 'round1' else 0)\\""
  - step: 2
    title: Done
    prompt: "All review rounds complete!"
    verifier_cmd: null
""")
                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    s_id = init_workflow_session(wf_yaml, [])
                    state_file = os.path.join(state_dir, "loop-wf", f"STATE-{s_id}.yaml")
                    st = load_state_yaml(state_file)
                    self.assertEqual(st["metadata"].get("conversation_id"), "conv-test-1234")

                    execute_workflow_step(wf_yaml, s_id)
                    execute_workflow_step(wf_yaml, s_id)
                    st = load_state_yaml(state_file)
                    self.assertEqual(st["step"], 1)

                    rc_loop = execute_workflow_step(wf_yaml, s_id)
                    loop_out = sys.stdout.getvalue()
                finally:
                    sys.stdout = old_stdout

                self.assertEqual(rc_loop, 0)
                self.assertIn("New review comments arrived", loop_out)
                st = load_state_yaml(state_file)
                self.assertEqual(st["state"], "RUNNING")
                self.assertEqual(st["step"], 0)
                self.assertEqual(st["iteration"], 1)
                self.assertEqual(st["retries"], 0)

                old_stdout = sys.stdout
                sys.stdout = io.StringIO()
                try:
                    execute_workflow_step(wf_yaml, s_id)
                    execute_workflow_step(wf_yaml, s_id)
                finally:
                    sys.stdout = old_stdout

                st = load_state_yaml(state_file)
                self.assertEqual(st["state"], "DONE")
                self.assertEqual(st["step"], 2)

                ok, msg, info = resume_workflow_session(
                    state_id=s_id,
                    workflow_name="loop-wf",
                    target_step=0,
                    wake_conversation=False,
                )
                self.assertTrue(ok)
                self.assertEqual(info["conversation_id"], "conv-test-1234")
                st = load_state_yaml(state_file)
                self.assertEqual(st["state"], "RUNNING")
                self.assertEqual(st["step"], 0)
                self.assertEqual(st["iteration"], 2)
            finally:
                if old_env is not None:
                    os.environ["EMU_DEV_CLI_WORKFLOW_STATE_DIR"] = old_env
                else:
                    os.environ.pop("EMU_DEV_CLI_WORKFLOW_STATE_DIR", None)
                if old_conv is not None:
                    os.environ["ANTIGRAVITY_CONVERSATION_ID"] = old_conv
                else:
                    os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)

    def test_run_workflow_main_script_propagates_subprocess_env(self):
        import tempfile
        from commands.workflow import run_workflow_main

        with tempfile.TemporaryDirectory() as td:
            script_path = os.path.join(td, "script_wf.py")
            with open(script_path, "w") as f:
                f.write(
                    "import os, sys\n"
                    "sys.exit(0 if os.environ.get('PYTHONPATH') else 1)\n"
                )
            rc = run_workflow_main(script_path, ["--help"])
            self.assertEqual(rc, 0)

    def test_scan_workflow_directories_handles_invalid_yaml_metadata(self):
        from commands.workflow.discovery import scan_workflow_directories

        default_desc = "Automated development workflow"
        with tempfile.TemporaryDirectory() as td:
            null_desc_dir = os.path.join(td, "null_desc_wf")
            os.makedirs(null_desc_dir)
            null_yaml = os.path.join(null_desc_dir, "workflow.yaml")
            with open(null_yaml, "w", encoding="utf-8") as fh:
                fh.write("name: custom-null-desc-wf\ndescription: null\n")

            list_root_dir = os.path.join(td, "list_root_wf")
            os.makedirs(list_root_dir)
            list_yaml = os.path.join(list_root_dir, "workflow.yaml")
            with open(list_yaml, "w", encoding="utf-8") as fh:
                fh.write("- not-a-mapping\n")

            bad_name_dir = os.path.join(td, "non_str_name_wf")
            os.makedirs(bad_name_dir)
            bad_name_yaml = os.path.join(bad_name_dir, "workflow.yaml")
            with open(bad_name_yaml, "w", encoding="utf-8") as fh:
                fh.write("name: 123\ndescription: Valid **desc**\n")

            blank_dir = os.path.join(td, "blank_meta_wf")
            os.makedirs(blank_dir)
            blank_yaml = os.path.join(blank_dir, "workflow.yaml")
            with open(blank_yaml, "w", encoding="utf-8") as fh:
                fh.write('name: "   "\ndescription: "  **  "\n')

            script_dir = os.path.join(td, "script_punct_wf")
            os.makedirs(script_dir)
            with open(os.path.join(script_dir, "main.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")
            with open(os.path.join(script_dir, "README.md"), "w", encoding="utf-8") as fh:
                fh.write("# Title\n\n***\nActual **summary** line\n")

            empty_readme_dir = os.path.join(td, "script_empty_readme_wf")
            os.makedirs(empty_readme_dir)
            with open(os.path.join(empty_readme_dir, "main.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")
            with open(
                os.path.join(empty_readme_dir, "README.md"), "w", encoding="utf-8"
            ) as fh:
                fh.write("# Title\n___\n")

            catalog = scan_workflow_directories([td])
            self.assertIn("custom-null-desc-wf", catalog)
            self.assertNotIn("null-desc-wf", catalog)
            self.assertEqual(catalog["custom-null-desc-wf"]["description"], default_desc)
            self.assertIn("list-root-wf", catalog)
            self.assertEqual(catalog["list-root-wf"]["description"], default_desc)
            self.assertIn("non-str-name-wf", catalog)
            self.assertEqual(catalog["non-str-name-wf"]["description"], "Valid desc")
            self.assertIn("blank-meta-wf", catalog)
            self.assertEqual(catalog["blank-meta-wf"]["description"], default_desc)
            self.assertEqual(
                catalog["script-punct-wf"]["description"], "Actual summary line"
            )
            self.assertEqual(
                catalog["script-empty-readme-wf"]["description"], default_desc
            )

    def test_scan_workflow_directories_logs_bad_yaml_and_handles_invalid_utf8_and_unicode(self):
        """Verifies malformed/non-mapping YAML warnings, bad UTF-8 READMEs, and Unicode paths."""
        from commands.workflow.discovery import _DEFAULT_WORKFLOW_DESC, scan_workflow_directories

        with tempfile.TemporaryDirectory() as td:
            syntax_dir = os.path.join(td, "bad_syntax_wf")
            os.makedirs(syntax_dir)
            with open(os.path.join(syntax_dir, "workflow.yaml"), "w", encoding="utf-8") as fh:
                fh.write("name: [unterminated\n")

            list_dir = os.path.join(td, "list_warn_wf")
            os.makedirs(list_dir)
            with open(os.path.join(list_dir, "workflow.yaml"), "w", encoding="utf-8") as fh:
                fh.write("- item1\n")

            bad_desc_dir = os.path.join(td, "bad_desc_wf")
            os.makedirs(bad_desc_dir)
            with open(os.path.join(bad_desc_dir, "workflow.yaml"), "w", encoding="utf-8") as fh:
                fh.write("name: 99\ndescription: 123\n")

            bad_utf8_dir = os.path.join(td, "bad_utf8_readme_wf")
            os.makedirs(bad_utf8_dir)
            with open(os.path.join(bad_utf8_dir, "main.py"), "w", encoding="utf-8") as fh:
                fh.write("pass\n")
            with open(os.path.join(bad_utf8_dir, "README.md"), "wb") as fh:
                fh.write(b"# Header\n\xff\xfe invalid utf8\n")

            uni_dir = os.path.join(td, "wf_测试_🚀")
            os.makedirs(uni_dir)
            with open(os.path.join(uni_dir, "workflow.yaml"), "w", encoding="utf-8") as fh:
                fh.write("name: flujo-café-🚀\ndescription: Resumen **中文**\n")

            with self.assertLogs("commands.workflow.discovery", level="WARNING") as logs:
                catalog = scan_workflow_directories([td])

            joined_logs = "\n".join(logs.output)
            self.assertIn("bad_syntax_wf", joined_logs)
            self.assertIn("list_warn_wf", joined_logs)
            self.assertIn("got list", joined_logs)
            self.assertIn("field 'description' must be a string", joined_logs)
            self.assertIn("field 'name' must be a string", joined_logs)

            self.assertEqual(catalog["bad-syntax-wf"]["description"], _DEFAULT_WORKFLOW_DESC)
            self.assertEqual(catalog["list-warn-wf"]["description"], _DEFAULT_WORKFLOW_DESC)
            self.assertEqual(catalog["bad-desc-wf"]["description"], _DEFAULT_WORKFLOW_DESC)
            self.assertEqual(catalog["bad-utf8-readme-wf"]["description"], _DEFAULT_WORKFLOW_DESC)
            self.assertEqual(catalog["flujo-café-🚀"]["description"], "Resumen 中文")

    def test_list_available_workflows_includes_address_review_local(self):
        from commands.workflow import list_available_workflows

        available = list_available_workflows()
        self.assertIn("address-review", available)
        self.assertIn("address-review-local", available)


class FormalWorkflowSpecsTest(unittest.TestCase):
    """Validates declarative formal workflow YAMLs and test-driven-bug-fixer schema."""

    _BUILTIN_PLACEHOLDERS = frozenset({
        "workflow_name",
        "workflow_dir",
        "state_id",
        "cache-dir",
        "cache_dir",
        "output-dir",
        "output_dir",
        "step",
        "iteration",
        "retries",
        "max_retries",
        "verifier_error",
        "verifier_output",
        "continuation_cmd",
    })

    @staticmethod
    def _collect_strings(obj):
        if isinstance(obj, str):
            yield obj
        elif isinstance(obj, list):
            for item in obj:
                yield from FormalWorkflowSpecsTest._collect_strings(item)
        elif isinstance(obj, dict):
            for v in obj.values():
                yield from FormalWorkflowSpecsTest._collect_strings(v)

    def _assert_all_placeholders_valid(self, spec_path: str) -> dict:
        import re
        import yaml

        with open(spec_path, "r", encoding="utf-8") as fh:
            spec = yaml.safe_load(fh)
        self.assertIsInstance(spec, dict)
        allowed = set(self._BUILTIN_PLACEHOLDERS)
        for arg in spec.get("args") or []:
            if isinstance(arg, dict) and arg.get("name"):
                allowed.add(arg["name"])
        for key in (spec.get("init") or {}):
            if not str(key).startswith("_"):
                allowed.add(str(key))
        for step in spec.get("steps") or []:
            sub = step.get("workflow")
            if isinstance(sub, dict):
                sub_name = sub.get("name", "")
                for parent_k in (sub.get("outputs") or {}).values():
                    allowed.add(str(parent_k))
                    if sub_name:
                        allowed.add(f"{sub_name}.{parent_k}")

        pat = re.compile(r"\{([a-zA-Z0-9_.-]+)\}")
        unknown = []
        for s in self._collect_strings(spec):
            for m in pat.finditer(s):
                tok = m.group(1)
                if tok not in allowed:
                    unknown.append(tok)
        self.assertEqual(
            unknown,
            [],
            f"Unsupported placeholder(s) in {spec_path}: {unknown}",
        )
        return spec

    def test_formal_workflows_discovered_hermetically(self):
        from unittest import mock
        from workflows.core.yaml_runner import WorkflowRegistry

        self.addCleanup(WorkflowRegistry.clear)
        WorkflowRegistry.clear()
        with mock.patch("commands.workflow.get_source_directory", return_value=None):
            workflows = list_available_workflows()

        for expected in ("statechart-audit", "lean-invariant-check"):
            self.assertIn(expected, workflows)
            wf = workflows[expected]
            self.assertEqual(wf["name"], expected)
            self.assertEqual(wf["target_type"], "yaml")
            self.assertTrue(os.path.isfile(wf["target_path"]))

    def test_statechart_audit_and_lean_invariant_yaml_contracts(self):
        sc_path = os.path.join(
            ROOT_DIR, "workflows", "statechart_audit", "workflow.yaml"
        )
        lean_path = os.path.join(
            ROOT_DIR, "workflows", "lean_invariant_check", "workflow.yaml"
        )
        self.assertTrue(os.path.isfile(sc_path))
        self.assertTrue(os.path.isfile(lean_path))

        sc_spec = self._assert_all_placeholders_valid(sc_path)
        lean_spec = self._assert_all_placeholders_valid(lean_path)

        self.assertEqual(sc_spec["name"], "statechart-audit")
        self.assertEqual(lean_spec["name"], "lean-invariant-check")
        self.assertGreaterEqual(len(sc_spec["steps"]), 3)
        self.assertGreaterEqual(len(lean_spec["steps"]), 3)
        self.assertIsNone(sc_spec["steps"][-1].get("verifier_cmd"))
        self.assertIsNone(lean_spec["steps"][-1].get("verifier_cmd"))

        for label, spec in (
            ("statechart-audit", sc_spec),
            ("lean-invariant-check", lean_spec),
        ):
            self.assertIsInstance(spec["init"]["formal-dir"], dict, label)
            formal_cmd = spec["init"]["formal-dir"]["cmd"]
            self.assertIn("formal_workflow_helper.py", formal_cmd)
            self.assertIn("--mode=formal-dir", formal_cmd)
            self.assertIn("--slug={slug}", formal_cmd)
            self.assertIn("--state-id={state_id}", formal_cmd)
            for idx in (0, 1):
                self.assertNotIn("max_retries", spec["steps"][idx], label)
            step2_cmd = " ".join(spec["steps"][2]["verifier_cmd"])
            self.assertIn("formal_workflow_helper.py", step2_cmd)
            self.assertIn("--mode=verify-report", step2_cmd)
            self.assertEqual(spec["steps"][2].get("max_retries"), 3)

        for label, spec in (
            ("statechart-audit", sc_spec),
            ("lean-invariant-check", lean_spec),
        ):
            for step in spec["steps"]:
                vcmd = step.get("verifier_cmd")
                if vcmd is None:
                    continue
                flat = " ".join(vcmd) if isinstance(vcmd, list) else str(vcmd)
                self.assertNotIn(
                    "formal ", flat, msg=f"{label} step verifier uses missing CLI"
                )

        for path in (sc_path, lean_path):
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read()
            for forbidden in ("google3/", "//depot/", "/google/src/", "UseZGC"):
                self.assertNotIn(forbidden, raw, msg=f"Forbidden token in {path}")
            self.assertNotIn("\t", raw, msg=f"Tab indentation in {path}")

        with open(sc_path, "r", encoding="utf-8") as fh:
            sc_raw = fh.read()
        self.assertIn("TypeOK", sc_raw)
        self.assertIn("UNCHANGED", sc_raw)
        self.assertIn("UseParallelGC", sc_raw)
        self.assertIn(".tla", sc_raw)

        lean_args = {a["name"]: a for a in lean_spec.get("args", [])}
        self.assertIn("witness", lean_args)
        with open(lean_path, "r", encoding="utf-8") as fh:
            lean_raw = fh.read()
        self.assertIn("--witness", lean_raw)
        self.assertIn("k >= 1", lean_raw)
        self.assertIn("sorry", lean_raw)
        self.assertIn("axiom", lean_raw)
        self.assertIn("autoImplicit false", lean_raw)

    def test_formal_workflows_step_execution_and_report_gate(self):
        from pathlib import Path
        import tempfile
        from unittest import mock
        from workflows.core.yaml_runner import (
            execute_workflow_step,
            init_workflow_session,
            load_state_yaml,
        )

        for wf_dir, wf_name, extra_args in (
            ("statechart_audit", "statechart-audit", ["--slug", "lease_测试"]),
            (
                "lean_invariant_check",
                "lean-invariant-check",
                [
                    "--slug",
                    "codec_é",
                    "--theorem",
                    "roundtrip_ok",
                    "--witness",
                    "roundtrip_witness",
                ],
            ),
        ):
            with self.subTest(workflow=wf_name), tempfile.TemporaryDirectory() as td:
                spec_path = os.path.join(ROOT_DIR, "workflows", wf_dir, "workflow.yaml")
                state_dir = os.path.join(td, "state")
                cache_dir = os.path.join(td, "cache")
                with mock.patch.dict(
                    os.environ,
                    {
                        "EMU_DEV_CLI_WORKFLOW_STATE_DIR": state_dir,
                        "EMU_DEV_CLI_WORKFLOW_CACHE_DIR": cache_dir,
                    },
                ):
                    sid = init_workflow_session(spec_path, extra_args)
                    sf = os.path.join(state_dir, wf_name, f"STATE-{sid}.yaml")
                    st = load_state_yaml(sf)
                    formal_dir = st["metadata"]["formal-dir"]
                    self.assertFalse(formal_dir.startswith("~"))
                    expected_formal_root = (
                        Path.home().resolve()
                        / ".cache"
                        / "emu-dev-cli"
                        / "formal"
                        / wf_name
                    )
                    self.assertEqual(Path(formal_dir).parent, expected_formal_root)

                    report_file = st["metadata"]["report-file"]
                    Path(report_file).resolve().relative_to(Path(cache_dir).resolve())

                    out_buf = io.StringIO()
                    err_buf = io.StringIO()
                    self.assertEqual(
                        execute_workflow_step(
                            spec_path, sid, output_stream=out_buf, error_stream=err_buf
                        ),
                        0,
                    )
                    self.assertEqual(
                        execute_workflow_step(
                            spec_path, sid, output_stream=out_buf, error_stream=err_buf
                        ),
                        0,
                    )
                    self.assertEqual(
                        execute_workflow_step(
                            spec_path, sid, output_stream=out_buf, error_stream=err_buf
                        ),
                        0,
                    )
                    self.assertEqual(load_state_yaml(sf)["step"], 2)

                    self.assertEqual(
                        execute_workflow_step(
                            spec_path, sid, output_stream=out_buf, error_stream=err_buf
                        ),
                        1,
                    )
                    real_target = os.path.join(td, "outside.md")
                    with open(real_target, "w", encoding="utf-8") as fh:
                        fh.write("# Outside\n")
                    os.symlink(real_target, report_file)
                    err_sym = io.StringIO()
                    self.assertEqual(
                        execute_workflow_step(
                            spec_path, sid, output_stream=out_buf, error_stream=err_sym
                        ),
                        1,
                    )
                    self.assertIn("symlink", err_sym.getvalue().lower())
                    os.unlink(report_file)

                    with open(report_file, "w", encoding="utf-8") as fh:
                        fh.write("# Formal Audit Report 🚀\n")
                    self.assertEqual(
                        execute_workflow_step(
                            spec_path, sid, output_stream=out_buf, error_stream=err_buf
                        ),
                        0,
                    )
                    self.assertEqual(load_state_yaml(sf)["state"], "DONE")

    def test_formal_workflows_reject_unsafe_slugs(self):
        import tempfile
        from unittest import mock
        from workflows.core.yaml_runner import init_workflow_session

        bad_slugs = (
            "",
            "   ",
            "../../escape",
            "..\\escape",
            "a/b",
            "-leading",
            "bad'quote",
            'bad"quote',
            "bad\nslug",
            "x" * 65,
        )
        for wf_dir in ("statechart_audit", "lean_invariant_check"):
            spec_path = os.path.join(ROOT_DIR, "workflows", wf_dir, "workflow.yaml")
            with tempfile.TemporaryDirectory() as td:
                with mock.patch.dict(
                    os.environ,
                    {
                        "EMU_DEV_CLI_WORKFLOW_STATE_DIR": os.path.join(td, "state"),
                        "EMU_DEV_CLI_WORKFLOW_CACHE_DIR": os.path.join(td, "cache"),
                    },
                ):
                    for bad_slug in bad_slugs:
                        with self.subTest(wf=wf_dir, slug=repr(bad_slug)):
                            with self.assertRaises(RuntimeError):
                                init_workflow_session(
                                    spec_path, [f"--slug={bad_slug}"]
                                )

    def test_formal_report_helper_boundary_gates(self):
        import errno
        from pathlib import Path
        import tempfile
        from unittest import mock
        from workflows.common import formal_workflow_helper as fwh

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertIn("missing", (fwh.verify_report_file(base / "none.md") or "").lower())
            self.assertIn("placeholder", (fwh.verify_report_file("{report-file}") or "").lower())

            empty = base / "empty.md"
            empty.write_bytes(b"")
            self.assertIn("empty", (fwh.verify_report_file(empty) or "").lower())

            ws = base / "ws.md"
            ws.write_text("  \n\t\r\n  ", encoding="utf-8")
            self.assertIn("whitespace", (fwh.verify_report_file(ws) or "").lower())

            bom_ws = base / "bom_ws.md"
            bom_ws.write_bytes(b"\xef\xbb\xbf   \n")
            self.assertIn("whitespace", (fwh.verify_report_file(bom_ws) or "").lower())

            binary = base / "bin.md"
            binary.write_bytes(b"# title\x00data")
            self.assertIn("nul", (fwh.verify_report_file(binary) or "").lower())

            bad_utf8 = base / "bad.md"
            bad_utf8.write_bytes(b"\xff\xfe# report")
            bad_utf8_err = fwh.verify_report_file(bad_utf8) or ""
            self.assertIn("utf-8", bad_utf8_err.lower())
            self.assertIn("position 0", bad_utf8_err)
            self.assertIn("invalid start byte", bad_utf8_err)

            truncated = base / "trunc.md"
            truncated.write_bytes(b"# ok \xc3")
            trunc_err = fwh.verify_report_file(truncated) or ""
            self.assertIn("utf-8", trunc_err.lower())
            self.assertIn("unexpected end of data", trunc_err)

            dangling = base / "dangling.md"
            os.symlink(base / "does_not_exist.md", dangling)
            self.assertIn("symlink", (fwh.verify_report_file(dangling) or "").lower())

            subdir = base / "subdir.md"
            subdir.mkdir()
            self.assertIn("non-regular", (fwh.verify_report_file(subdir) or "").lower())

            if os.name == "posix" and hasattr(os, "mkfifo"):
                fifo = base / "fifo.md"
                os.mkfifo(fifo)
                self.assertIn("non-regular", (fwh.verify_report_file(fifo) or "").lower())

            split_ok = base / "split.md"
            split_ok.write_bytes(b"a" * 3 + "🚀".encode("utf-8") + b"\n")
            self.assertIsNone(fwh.verify_report_file(split_ok, max_scan_bytes=5))

            ws_emoji = base / "ws_emoji.md"
            ws_emoji.write_bytes(b" " * 3 + "🚀".encode("utf-8"))
            self.assertIsNone(fwh.verify_report_file(ws_emoji, max_scan_bytes=5))

            four_byte_lead = base / "lead_4b.md"
            four_byte_lead.write_bytes(b"aaaa" + "🚀".encode("utf-8"))
            self.assertIsNone(
                fwh.verify_report_file(four_byte_lead, max_scan_bytes=5)
            )

            bad_cont = base / "bad_cont.md"
            bad_cont.write_bytes(b"aaaa\xc3\x28")
            bad_cont_err = fwh.verify_report_file(bad_cont, max_scan_bytes=5) or ""
            self.assertIn("utf-8", bad_cont_err.lower())
            self.assertIn("invalid continuation byte", bad_cont_err)

            trunc_emoji = base / "trunc_emoji.md"
            trunc_emoji.write_bytes(b"aaa\xf0\x9f\x9a")
            trunc_e_err = (
                fwh.verify_report_file(trunc_emoji, max_scan_bytes=5) or ""
            )
            self.assertIn("utf-8", trunc_e_err.lower())
            self.assertIn("unexpected end of data", trunc_e_err)

            trunc_4b_lead = base / "trunc_4b_lead.md"
            trunc_4b_lead.write_bytes(b"aaaa\xf0\x9f\x9a")
            self.assertIn(
                "unexpected end of data",
                fwh.verify_report_file(trunc_4b_lead, max_scan_bytes=5) or "",
            )

            bad_4b_cont = base / "bad_4b_cont.md"
            bad_4b_cont.write_bytes(b"aaaa\xf0\x9f\x9a\x28")
            self.assertIn(
                "invalid continuation byte",
                fwh.verify_report_file(bad_4b_cont, max_scan_bytes=5) or "",
            )

            nul_drain = base / "nul_drain.md"
            nul_drain.write_bytes(b"aaaa\xf0\x00")
            self.assertIn(
                "nul",
                (fwh.verify_report_file(nul_drain, max_scan_bytes=5) or "").lower(),
            )

            bom_only = base / "bom_only.md"
            bom_only.write_bytes(b"\xef\xbb\xbf")
            self.assertIn(
                "whitespace",
                (fwh.verify_report_file(bom_only, max_scan_bytes=2) or "").lower(),
            )

            for bad_limit in (0, -1, -100, False, True):
                with self.subTest(bad_limit=repr(bad_limit)):
                    with self.assertRaises(ValueError):
                        fwh.verify_report_file(
                            split_ok, max_scan_bytes=bad_limit
                        )

            reg = base / "race.md"
            reg.write_text("# Valid\n", encoding="utf-8")
            orig_open = os.open

            def _eloop_open(p, flags, *args):
                if Path(p) == reg:
                    raise OSError(errno.ELOOP, "symlink loop")
                return orig_open(p, flags, *args)

            with mock.patch("os.open", side_effect=_eloop_open):
                self.assertIn("symlink", (fwh.verify_report_file(reg) or "").lower())

            ok_out = io.StringIO()
            with mock.patch("sys.stdout", ok_out):
                rc_dir = fwh.main([
                    "--mode=formal-dir",
                    "--workflow=statechart-audit",
                    "--slug=lease_测试",
                    "--state-id=-dash01",
                ])
            self.assertEqual(rc_dir, 0)
            self.assertTrue(ok_out.getvalue().strip().endswith("lease_测试--dash01"))
            self.assertEqual(fwh.main(["--mode=verify-report", f"--path={reg}"]), 0)
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    fwh.main([
                        "--mode=formal-dir",
                        "--workflow=statechart-audit",
                        "--slug=../escape",
                        "--state-id=abc1",
                    ]),
                    1,
                )
                self.assertEqual(
                    fwh.main([
                        "--mode=verify-report",
                        f"--path={base / 'none.md'}",
                    ]),
                    1,
                )

    def test_formal_dir_validation_errors_symlinks_and_home_failures(self):
        from pathlib import Path
        import tempfile
        from unittest import mock
        from workflows.common import formal_workflow_helper as fwh

        with self.assertRaises(ValueError) as wf_ctx:
            fwh.resolve_formal_dir("bad/wf!", "audit", "s1")
        self.assertIn("bad/wf!", str(wf_ctx.exception))
        self.assertIn("[A-Za-z0-9][A-Za-z0-9_-]{0,63}", str(wf_ctx.exception))

        with self.assertRaises(ValueError) as sid_ctx:
            fwh.resolve_formal_dir("statechart-audit", "audit", "bad id")
        self.assertIn("bad id", str(sid_ctx.exception))
        self.assertIn("[A-Za-z0-9_-]{1,64}", str(sid_ctx.exception))

        with self.assertRaises(ValueError) as char_ctx:
            fwh.validate_slug("a" * 65)
        self.assertIn("64", str(char_ctx.exception))
        self.assertIn("65", str(char_ctx.exception))
        self.assertIn("...", str(char_ctx.exception))

        with self.assertRaises(ValueError) as byte_ctx:
            fwh.validate_slug("测" * 43)
        self.assertIn("128", str(byte_ctx.exception))
        self.assertIn("129", str(byte_ctx.exception))

        for bad_home in (
            "",
            "   ",
            "/tmp/bad\x00home",
            "/tmp/bad\nhome",
            "{home-dir}",
        ):
            with self.subTest(bad_home=repr(bad_home)):
                with self.assertRaises(ValueError):
                    fwh.resolve_formal_dir(
                        "statechart-audit",
                        "audit",
                        "abc1",
                        home_dir=bad_home,
                    )

        err_home = io.StringIO()
        with (
            mock.patch.object(
                Path, "home", side_effect=RuntimeError("no home dir")
            ),
            mock.patch("sys.stderr", err_home),
        ):
            rc = fwh.main([
                "--mode=formal-dir",
                "--workflow=statechart-audit",
                "--slug=audit",
                "--state-id=abc1",
            ])
        self.assertEqual(rc, 1)
        self.assertIn("no home dir", err_home.getvalue())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()

            ext_cache = root / "fast_cache"
            ext_cache.mkdir()
            h_ok = root / "home_cache_link"
            h_ok.mkdir()
            os.symlink(ext_cache, h_ok / ".cache")
            resolved = fwh.resolve_formal_dir(
                "statechart-audit", "audit", "abc1", home_dir=h_ok
            )
            self.assertEqual(
                resolved,
                h_ok.resolve()
                / ".cache"
                / "emu-dev-cli"
                / "formal"
                / "statechart-audit"
                / "audit-abc1",
            )

            h_cli = root / "home_sym_cli"
            (h_cli / ".cache").mkdir(parents=True)
            os.symlink(outside, h_cli / ".cache" / "emu-dev-cli")
            with self.assertRaises(ValueError) as sym_c:
                fwh.resolve_formal_dir(
                    "statechart-audit", "audit", "abc1", home_dir=h_cli
                )
            self.assertIn("symlink", str(sym_c.exception).lower())

            h_formal = root / "home_sym_formal"
            (h_formal / ".cache" / "emu-dev-cli").mkdir(parents=True)
            os.symlink(outside, h_formal / ".cache" / "emu-dev-cli" / "formal")
            with self.assertRaises(ValueError) as sym_f:
                fwh.resolve_formal_dir(
                    "statechart-audit", "audit", "abc1", home_dir=h_formal
                )
            self.assertIn("symlink", str(sym_f.exception).lower())

            h_base = root / "home_sym_base"
            (h_base / ".cache" / "emu-dev-cli" / "formal").mkdir(parents=True)
            os.symlink(
                outside,
                h_base
                / ".cache"
                / "emu-dev-cli"
                / "formal"
                / "statechart-audit",
            )
            with self.assertRaises(ValueError) as sym_b:
                fwh.resolve_formal_dir(
                    "statechart-audit", "audit", "abc1", home_dir=h_base
                )
            self.assertIn("symlink", str(sym_b.exception).lower())

            h_tgt = root / "home_sym_target"
            wf_dir = (
                h_tgt
                / ".cache"
                / "emu-dev-cli"
                / "formal"
                / "statechart-audit"
            )
            wf_dir.mkdir(parents=True)
            os.symlink(root / "dangling_dest", wf_dir / "audit-abc1")
            with self.assertRaises(ValueError) as sym_t:
                fwh.resolve_formal_dir(
                    "statechart-audit", "audit", "abc1", home_dir=h_tgt
                )
            self.assertIn("symlink", str(sym_t.exception).lower())

    def test_tdd_bug_fixer_workflow_schema_and_placeholders(self):
        from workflows.core.yaml_runner import build_cmd_args

        wf_path = os.path.join(
            ROOT_DIR, "workflows", "test_driven_bug_fixer", "workflow.yaml"
        )
        spec = self._assert_all_placeholders_valid(wf_path)
        args_by_name = {a["name"]: a for a in spec.get("args", [])}
        self.assertIn("test-cmd", args_by_name)
        self.assertFalse(args_by_name["test-cmd"]["required"])
        self.assertEqual(args_by_name["test-cmd"]["default"], "")

        with open(wf_path, "r", encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("TODO: Add test execution verification", raw)
        self.assertNotIn("test verification TODO", raw)

        init_ctx = {
            "workflow_dir": "/wf",
            "cache-dir": "/tmp/my cache",
            "state_id": "-abc123",
            "test-cmd": "bazel test --test_output=errors //demo:t",
        }
        init_argv = build_cmd_args(spec["init"]["test-target-file"]["cmd"], init_ctx)
        self.assertIn("--cache-dir=/tmp/my cache", init_argv)
        self.assertIn("--state-id=-abc123", init_argv)
        self.assertIn(f"--test-cmd={init_ctx['test-cmd']}", init_argv)

        ctx = {
            "workflow_dir": "/wf",
            "repo-root": "/repo",
            "compile-cmd": "bazel build //demo:app",
            "test-cmd": "bazel test --test_output=errors //demo:t",
            "test-target-file": "/cache/test_target_abc12345.txt",
            "red-verdict-file": "/cache/red_verdict_abc12345.json",
            "green-verdict-file": "/cache/green_verdict_abc12345.json",
        }
        step1_argv = build_cmd_args(spec["steps"][1]["verifier_cmd"], ctx)
        self.assertIn("--phase", step1_argv)
        self.assertIn("test", step1_argv)
        self.assertIn(f"--cmd={ctx['compile-cmd']}", step1_argv)
        self.assertIn(f"--test-cmd={ctx['test-cmd']}", step1_argv)
        self.assertIn(f"--test-target-file={ctx['test-target-file']}", step1_argv)
        self.assertIn(f"--verdict-out={ctx['red-verdict-file']}", step1_argv)

        step3_argv = build_cmd_args(spec["steps"][3]["verifier_cmd"], ctx)
        self.assertIn("--phase", step3_argv)
        self.assertIn("fix", step3_argv)
        self.assertIn(f"--cmd={ctx['compile-cmd']}", step3_argv)
        self.assertIn(f"--test-cmd={ctx['test-cmd']}", step3_argv)
        self.assertIn(f"--test-target-file={ctx['test-target-file']}", step3_argv)
        self.assertIn(f"--verdict-out={ctx['green-verdict-file']}", step3_argv)
        self.assertIn(f"--prior-verdict={ctx['red-verdict-file']}", step3_argv)


if __name__ == "__main__":
    unittest.main()


