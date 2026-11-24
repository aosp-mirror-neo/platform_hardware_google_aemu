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

"""Hermetic zero-patch DI unit tests for `commands.harness` Command classes."""

import argparse
from pathlib import Path
import sys
import tempfile
import unittest

_SRC_DIR = str(Path(__file__).resolve().parents[2] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from commands.harness import (
    HarnessClearCommand,
    HarnessCommand,
    HarnessHookCommand,
    HarnessInstallCommand,
    HarnessMcpServerCommand,
    HarnessPresetsCommand,
    HarnessPstackBundleCommand,
    HarnessReviewSwarmCommand,
    HarnessStatusCommand,
    HarnessUninstallCommand,
    register_parser,
    run_harness_uninstall,
)
from commands.harness.pstack_bundle_cmd import run_harness_pstack_bundle
from core.command import CommandValidationError
from core.context import ExecutionContext
from core.dispatcher import CliDispatcher, OutputRenderer


class HarnessCommandsTest(unittest.TestCase):
    """Tests Command-pattern harness subcommands with ExecutionContext and CliDispatcher."""

    def test_harness_install_and_uninstall_in_unicode_temp_dir(self) -> None:
        ctx = ExecutionContext.for_testing()
        install_cmd = HarnessInstallCommand()
        uninstall_cmd = HarnessUninstallCommand()

        with tempfile.TemporaryDirectory() as tmp_dir:
            target_dir = Path(tmp_dir) / "plugin_测试_🚀_é"
            install_args = argparse.Namespace(
                scope="workspace",
                target_dir=str(target_dir),
                json=True,
            )
            validated = install_cmd.validate(install_args, ctx)
            install_res = install_cmd.execute(validated, ctx)
            self.assertTrue(install_res.ok)
            self.assertEqual(install_res.exit_code, 0)
            self.assertTrue((target_dir / "plugin.json").is_file())

            uninstall_args = argparse.Namespace(
                target_dir=str(target_dir),
                json=True,
            )
            uninstall_res = uninstall_cmd.execute(uninstall_args, ctx)
            self.assertTrue(uninstall_res.ok)
            self.assertEqual(uninstall_res.exit_code, 0)
            self.assertFalse(target_dir.exists())

    def test_run_harness_uninstall_payloads_removed_and_absent(self) -> None:
        import io
        import json
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp_dir:
            target_dir = Path(tmp_dir) / "plugin_uninstall_测试"
            absent_args = argparse.Namespace(
                target_dir=str(target_dir),
                json=True,
            )
            absent_payload = run_harness_uninstall(
                absent_args, render_output=False
            )
            self.assertEqual(
                absent_payload,
                {
                    "status": "success",
                    "action": "harness uninstall",
                    "summary": f"No plugin directory found at {target_dir}",
                    "details": {
                        "removed": False,
                        "plugin_dir": str(target_dir),
                    },
                },
            )

            target_dir.mkdir(parents=True)
            (target_dir / "plugin.json").write_text("{}\n", encoding="utf-8")
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                removed_payload = run_harness_uninstall(
                    absent_args, render_output=True
                )
            expected_removed = {
                "status": "success",
                "action": "harness uninstall",
                "summary": f"Removed aemu-harness plugin from {target_dir}",
                "details": {
                    "removed": True,
                    "plugin_dir": str(target_dir),
                },
            }
            self.assertEqual(removed_payload, expected_removed)
            self.assertEqual(
                json.loads(stdout_buf.getvalue()), expected_removed
            )
            self.assertFalse(target_dir.exists())

    def test_harness_presets_and_validation_guards(self) -> None:
        ctx = ExecutionContext.for_testing()
        presets_cmd = HarnessPresetsCommand()
        presets_res = presets_cmd.execute(
            argparse.Namespace(name="parallel-code-review", json=True),
            ctx,
        )
        self.assertTrue(presets_res.ok)
        self.assertEqual(presets_res.exit_code, 0)

        with self.assertRaises(CommandValidationError):
            HarnessInstallCommand().validate(
                argparse.Namespace(scope="invalid-scope"),
                ctx,
            )
        with self.assertRaises(CommandValidationError):
            HarnessHookCommand().validate(
                argparse.Namespace(event="invalid-event"),
                ctx,
            )
        with self.assertRaises(CommandValidationError):
            HarnessReviewSwarmCommand().validate(
                argparse.Namespace(mode="invalid-mode"),
                ctx,
            )
        with self.assertRaises(CommandValidationError):
            HarnessCommand().validate(
                argparse.Namespace(harness_action=None),
                ctx,
            )

    def test_harness_parser_binds_command_instances_for_dispatcher(self) -> None:
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="subcommand")
        register_parser(subparsers)

        cases = (
            ("install", ["harness", "install", "--workspace"],
             HarnessInstallCommand),
            ("uninstall", ["harness", "uninstall"], HarnessUninstallCommand),
            ("status", ["harness", "status"], HarnessStatusCommand),
            ("hook", ["harness", "hook", "--event", "pre-tool"],
             HarnessHookCommand),
            ("clear", ["harness", "clear"], HarnessClearCommand),
            ("mcp-server", ["harness", "mcp-server"], HarnessMcpServerCommand),
            ("presets", ["harness", "presets"], HarnessPresetsCommand),
            ("review-swarm", ["harness", "review-swarm", "--commit", "HEAD"],
             HarnessReviewSwarmCommand),
            ("pstack-bundle", ["harness", "pstack-bundle", "--check"],
             HarnessPstackBundleCommand),
        )
        harness_parser = subparsers.choices["harness"]
        action_choices: set[str] = set()
        for act in harness_parser._actions:  # pylint: disable=protected-access
            if isinstance(act, argparse._SubParsersAction):  # pylint: disable=protected-access
                action_choices.update(act.choices.keys())
        registry_keys = set(HarnessCommand()._subcommands.keys())  # pylint: disable=protected-access
        test_keys = {name for name, _, _ in cases}
        self.assertEqual(len(test_keys), 9)
        self.assertEqual(registry_keys, action_choices)
        self.assertEqual(registry_keys, test_keys)

        dispatcher = CliDispatcher()
        for _, sub_argv, expected_cls in cases:
            parsed = parser.parse_args(sub_argv)
            resolved = dispatcher.resolve_command(parsed)
            self.assertIsInstance(resolved, expected_cls)

    def test_pstack_bundle_command_validation_and_dispatch(self) -> None:
        import io
        import json
        from unittest.mock import patch

        ctx = ExecutionContext.for_testing()
        cmd = HarnessPstackBundleCommand()
        for bad_args, expected_msg in (
            (argparse.Namespace(sync=False, check=False, upstream_root=None),
             "Pass exactly one of --sync/--check."),
            (argparse.Namespace(sync=True, check=True, upstream_root="/u"),
             "Pass exactly one of --sync/--check."),
            (argparse.Namespace(sync=True, check=False, upstream_root=None),
             "--sync requires --upstream-root."),
            (argparse.Namespace(sync=True, check=False, upstream_root="   "),
             "--upstream-root must not be empty."),
            (argparse.Namespace(
                sync=False, check=True, upstream_root=None, plugin_dir=""),
             "--plugin-dir must not be empty."),
            (argparse.Namespace(sync=False, check=True, upstream_root="/u"),
             "--check rejects --upstream-root."),
            (argparse.Namespace(sync=False, check=True, upstream_root=""),
             "--check rejects --upstream-root."),
        ):
            with self.assertRaises(CommandValidationError) as err_ctx:
                cmd.validate(bad_args, ctx)
            self.assertEqual(str(err_ctx.exception), expected_msg)

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="subcommand")
        register_parser(subparsers)
        real_plugin = Path(__file__).resolve().parents[2] / "harness" / "plugin"

        # --check success through real parser + CliDispatcher (--json).
        out_ok, err_ok = io.StringIO(), io.StringIO()
        dispatcher = CliDispatcher(
            context=ctx,
            renderer=OutputRenderer(stdout=out_ok, stderr=err_ok),
        )
        parsed_ok = parser.parse_args([
            "harness", "pstack-bundle", "--check", "--plugin-dir",
            str(real_plugin), "--json"
        ])
        rc_ok = dispatcher.dispatch(parsed_ok, ctx=ctx)
        self.assertEqual(rc_ok, 0)
        body_ok = json.loads(out_ok.getvalue())
        self.assertEqual(body_ok["status"], "success")
        self.assertEqual(body_ok["mode"], "check")
        self.assertTrue(body_ok["ok"])
        self.assertEqual(body_ok["findings"], [])

        # --check failure (empty temp dir) + exception (missing dir) + --sync.
        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = Path(tmp) / "empty_plugin"
            bad_dir.mkdir()
            out_fail, err_fail = io.StringIO(), io.StringIO()
            d_fail = CliDispatcher(
                context=ctx,
                renderer=OutputRenderer(stdout=out_fail, stderr=err_fail),
            )
            parsed_fail = parser.parse_args([
                "harness", "pstack-bundle", "--check", "--plugin-dir",
                str(bad_dir), "--json"
            ])
            self.assertEqual(d_fail.dispatch(parsed_fail, ctx=ctx), 1)
            fail_doc = json.loads(err_fail.getvalue())
            self.assertEqual(fail_doc["status"], "error")
            self.assertEqual(fail_doc["mode"], "check")
            self.assertTrue(fail_doc["findings"])

            # Direct render_output=True coverage for error and sync paths.
            err_buf = io.StringIO()
            with patch("sys.stderr", err_buf):
                exc_payload = run_harness_pstack_bundle(
                    argparse.Namespace(
                        sync=True,
                        check=False,
                        upstream_root=str(Path(tmp) / "missing_up"),
                        plugin_dir=str(bad_dir),
                        json=True,
                    ),
                    render_output=True,
                )
            self.assertEqual(exc_payload["status"], "error")
            self.assertEqual(exc_payload["mode"], "sync")
            self.assertEqual(exc_payload["error_type"], "ValueError")
            self.assertEqual(exc_payload["exit_code"], 1)
            self.assertEqual(
                json.loads(err_buf.getvalue())["status"], "error")

            # Fake sync via CliDispatcher returns exit_code=0 and sync summary.
            up_root = Path(tmp) / "up"
            g3 = up_root / "g3p"
            (g3 / "skills" / "alpha").mkdir(parents=True)
            (g3 / "LICENSE").write_text("MIT License\n", encoding="utf-8")
            (g3 / "skills" / "alpha" / "SKILL.md").write_text(
                "---\nname: alpha\ndescription: Alpha skill\n---\nBody\n",
                encoding="utf-8",
            )
            (up_root / "agents").mkdir(parents=True)
            (up_root / "runtime.md").write_text("# Runtime\n", encoding="utf-8")
            (up_root / "agents" / "pstack_pro.md").write_text(
                "---\nname: pstack-pro\ntools: [read_file]\n---\nPro\n",
                encoding="utf-8",
            )
            (up_root / "agents" / "pstack_fast.md").write_text(
                "---\nname: pstack-fast\ntools: [read_file]\n---\nFast\n",
                encoding="utf-8",
            )
            (up_root / "classification.json").write_text(
                json.dumps({
                    "upstream": {
                        "repo": "https://example.invalid/pstack",
                        "commit": "abc123",
                        "version": "1.0.0",
                        "google3_path": "g3p",
                    },
                    "categories": {
                        "keep": ["alpha"],
                        "adapt": {},
                        "local": {},
                        "principle": [],
                        "drop": [],
                    },
                }),
                encoding="utf-8",
            )
            (bad_dir / "plugin.json").write_text(
                json.dumps({
                    "name": "aemu-harness",
                    "version": "1.0.0",
                    "description": "Test",
                    "logo": "assets/logo.svg",
                }),
                encoding="utf-8",
            )
            out_sync, err_sync = io.StringIO(), io.StringIO()
            d_sync = CliDispatcher(
                context=ctx,
                renderer=OutputRenderer(stdout=out_sync, stderr=err_sync),
            )
            parsed_sync = parser.parse_args([
                "harness", "pstack-bundle", "--sync", "--upstream-root",
                str(up_root), "--plugin-dir", str(bad_dir), "--json"
            ])
            self.assertEqual(d_sync.dispatch(parsed_sync, ctx=ctx), 0)
            sync_doc = json.loads(out_sync.getvalue())
            self.assertEqual(sync_doc["status"], "success")
            self.assertEqual(sync_doc["mode"], "sync")
            self.assertEqual(sync_doc["skills_count"], 1)

    def test_harness_hook_and_mcp_server_set_already_rendered(self) -> None:
        import io
        import json
        from unittest.mock import patch

        ctx = ExecutionContext.for_testing()
        fake_stdin = io.StringIO('{"conversationId": "conv_测试_🚀_é"}')
        fake_stdout = io.StringIO()
        fake_stderr = io.StringIO()
        dispatcher = CliDispatcher(
            context=ctx,
            renderer=OutputRenderer(stdout=fake_stdout, stderr=fake_stderr),
        )

        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="subcommand")
        register_parser(subparsers)
        parsed_hook = parser.parse_args(["harness", "hook", "--event", "pre-tool"])

        with patch("sys.stdin", fake_stdin), patch("sys.stdout", fake_stdout):
            hook_res = HarnessHookCommand().execute(parsed_hook, ctx)
            self.assertTrue(hook_res.already_rendered)
            fake_stdin.seek(0)
            composite_res = HarnessCommand().execute(parsed_hook, ctx)
            self.assertTrue(composite_res.already_rendered)
            fake_stdout.seek(0)
            fake_stdout.truncate(0)
            fake_stdin.seek(0)
            exit_code = dispatcher.dispatch(parsed_hook, ctx=ctx)

        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(fake_stdout.getvalue()), {"decision": "allow"})

        with patch("sys.stdin", io.StringIO("")), patch("sys.stdout", io.StringIO()):
            mcp_res = HarnessMcpServerCommand().execute(argparse.Namespace(), ctx)
            self.assertTrue(mcp_res.already_rendered)


if __name__ == "__main__":
    unittest.main()
