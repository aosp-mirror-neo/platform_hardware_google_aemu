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
    run_harness_install,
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

    def test_run_harness_install_payloads_success_and_error(self) -> None:
        import io
        import json
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            target_dir = base / "plugin_install_测试"
            ok_args = argparse.Namespace(
                scope="workspace",
                target_dir=str(target_dir),
                json=True,
            )
            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                ok_payload = run_harness_install(ok_args, render_output=True)
            self.assertEqual(ok_payload["status"], "success")
            self.assertEqual(ok_payload["action"], "harness install")
            self.assertEqual(
                ok_payload["summary"],
                f"Installed aemu-harness plugin to {target_dir}",
            )
            self.assertEqual(ok_payload["plugin_dir"], str(target_dir))
            self.assertTrue(ok_payload["cli_command"])
            self.assertTrue(ok_payload["installed_files"])
            self.assertEqual(json.loads(stdout_buf.getvalue()), ok_payload)

            text_out = io.StringIO()
            with patch("sys.stdout", text_out):
                run_harness_install(
                    argparse.Namespace(
                        scope="workspace",
                        target_dir=str(target_dir),
                        json=False,
                    ),
                    render_output=True,
                )
            self.assertIn(f"Installed aemu-harness plugin to {target_dir}", text_out.getvalue())

            bad_target = base / "regular_file_blocker"
            bad_target.write_text("not a dir\n", encoding="utf-8")
            err_args = argparse.Namespace(
                scope="workspace",
                target_dir=str(bad_target),
                json=True,
            )
            stderr_buf = io.StringIO()
            with self.assertLogs("install.plugin_bundle_installer", level="WARNING"), patch("sys.stderr", stderr_buf):
                err_payload = run_harness_install(err_args, render_output=True)
            self.assertEqual(err_payload["status"], "error")
            self.assertEqual(err_payload["action"], "harness install")
            self.assertEqual(err_payload["exit_code"], 1)
            self.assertFalse(err_payload["details"]["installed"])
            self.assertEqual(err_payload["summary"], err_payload["details"]["error"])
            self.assertEqual(json.loads(stderr_buf.getvalue()), err_payload)

            err_text = io.StringIO()
            with self.assertLogs("install.plugin_bundle_installer", level="WARNING"), patch("sys.stdout", err_text):
                run_harness_install(
                    argparse.Namespace(
                        scope="workspace",
                        target_dir=str(bad_target),
                        json=False,
                    ),
                    render_output=True,
                )
            self.assertIn(err_payload["summary"], err_text.getvalue())

    def test_harness_install_pstack_skills_flag_and_persistence(self) -> None:
        import json
        import os
        from unittest.mock import patch
        from install.pstack_skills_preference import (
            ENV_HARNESS_INSTALL_STATE_FILE,
            canonical_dest_dir_key,
        )

        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="sub")
        register_parser(sub)
        parsed_default = parser.parse_args(["harness", "install"])
        self.assertIsNone(parsed_default.pstack_skills)
        for mode in ("auto", "bundle", "omit"):
            parsed = parser.parse_args(["harness", "install", f"--pstack-skills={mode}"])
            self.assertEqual(parsed.pstack_skills, mode)

        with tempfile.TemporaryDirectory() as tmp_dir:
            base = Path(tmp_dir)
            state_file = base / "harness_install_state.json"
            with patch.dict(os.environ, {ENV_HARNESS_INSTALL_STATE_FILE: str(state_file)}):
                plugins_with_pstack = base / "with_pstack" / "plugins"
                (plugins_with_pstack / "pstack" / "skills" / "architect").mkdir(parents=True)
                (plugins_with_pstack / "pstack" / "plugin.json").write_text("{}\n", encoding="utf-8")
                target = plugins_with_pstack / "aemu-harness"

                # Explicit bundle installs colliding skills and persists preference.
                rep_b = run_harness_install(
                    argparse.Namespace(
                        scope="workspace", target_dir=str(target),
                        pstack_skills="bundle", json=True,
                    ),
                    render_output=False,
                )
                self.assertEqual(rep_b["status"], "success")
                self.assertTrue((target / "skills" / "architect").is_dir())
                stored = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    stored["destinations"][canonical_dest_dir_key(target)], "bundle"
                )

                # Omitting flag reads persisted bundle preference.
                rep_omitted = run_harness_install(
                    argparse.Namespace(
                        scope="workspace", target_dir=str(target),
                        pstack_skills=None, json=True,
                    ),
                    render_output=False,
                )
                self.assertEqual(rep_omitted["status"], "success")
                self.assertTrue((target / "skills" / "architect").is_dir())

                # Explicit auto next to pstack omits colliding skills and updates state.
                rep_auto = run_harness_install(
                    argparse.Namespace(
                        scope="workspace", target_dir=str(target),
                        pstack_skills="auto", json=True,
                    ),
                    render_output=False,
                )
                self.assertEqual(rep_auto["status"], "success")
                self.assertFalse((target / "skills" / "architect").exists())
                stored = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    stored["destinations"][canonical_dest_dir_key(target)], "auto"
                )

                # Isolated plugins dir without sibling pstack: auto installs colliding skills.
                isolated_target = base / "no_pstack" / "plugins" / "aemu-harness"
                rep_iso = run_harness_install(
                    argparse.Namespace(
                        scope="workspace", target_dir=str(isolated_target),
                        pstack_skills="auto", json=True,
                    ),
                    render_output=False,
                )
                self.assertEqual(rep_iso["status"], "success")
                self.assertTrue((isolated_target / "skills" / "architect").is_dir())

                # Failed install does not overwrite existing stored preference for target.
                bad_target = base / "file_blocker"
                bad_target.write_text("x\n", encoding="utf-8")
                with self.assertLogs("install.plugin_bundle_installer", level="WARNING"):
                    rep_fail = run_harness_install(
                        argparse.Namespace(
                            scope="workspace", target_dir=str(bad_target),
                            pstack_skills="omit", json=True,
                        ),
                        render_output=False,
                    )
                self.assertEqual(rep_fail["status"], "error")
                stored = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertNotIn(canonical_dest_dir_key(bad_target), stored["destinations"])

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

    def test_harness_review_swarm_and_status_respect_actor_policy_verdict_filename(
        self, ) -> None:
        import json
        import os
        from unittest.mock import patch

        from commands.harness.review_swarm_status import read_cl_swarm_status
        from core.actor_policy import ActorKind, ActorPolicy, StateGateMode

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_outputs = root / "raw.json"
            raw_outputs.write_text("[]", encoding="utf-8")
            parser = argparse.ArgumentParser()
            subparsers = parser.add_subparsers(dest="subcommand")
            register_parser(subparsers)

            preloaded = {
                "target_type": "git_commit",
                "target_id": "deadbeef1234",
                "subject": "fix: test",
                "files": ["a.py"],
                "changed_lines_by_file": {
                    "a.py": [1]
                },
                "diff_text": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n+x = 1\n",
                "bug_ids": [],
                "commit_msg_text":
                "fix: test\n\nBody.\n\nBug: N/A\nTest: unit\n",
            }
            for kind, mode, expect_file, forbid_file in (
                (ActorKind.HUMAN, StateGateMode.ADVISORY,
                 "local_review_verdict.json", "gerrit_review_payload.json"),
                (ActorKind.HUMAN, StateGateMode.ENFORCE,
                 "local_review_verdict.json", "gerrit_review_payload.json"),
                (ActorKind.AUTONOMOUS_AGENT, StateGateMode.ENFORCE,
                 "gerrit_review_payload.json", "local_review_verdict.json"),
            ):
                with self.subTest(kind=kind.value, mode=mode.value):
                    out_dir = root / f"out_{kind.value}_{mode.value}"
                    harness_dir = root / f"harness_{kind.value}_{mode.value}"
                    policy = ActorPolicy.for_testing(actor_kind=kind,
                                                     state_gate_mode=mode)
                    ctx = ExecutionContext.for_testing(str(root),
                                                       actor_policy=policy)
                    parsed = parser.parse_args([
                        "harness",
                        "review-swarm",
                        "--commit",
                        "HEAD",
                        "--output-dir",
                        str(out_dir),
                        "--aggregate-from",
                        str(raw_outputs),
                    ])
                    with (
                            patch.dict(
                                os.environ,
                                {"EMU_DEV_CLI_HARNESS_DIR": str(harness_dir)}),
                            patch(
                                "commands.harness.review_swarm.fetch_git_commit_target",
                                return_value=preloaded),
                    ):
                        res = HarnessReviewSwarmCommand().execute(parsed, ctx)
                    self.assertTrue(res.ok, msg=res.summary)
                    self.assertEqual(res.data["verdict_filename"], expect_file)
                    self.assertTrue((out_dir / expect_file).is_file())
                    self.assertFalse((out_dir / forbid_file).is_file())
                    if kind == ActorKind.HUMAN:
                        self.assertNotIn("gerrit_json_path", res.data)
                    else:
                        self.assertIn("gerrit_json_path", res.data)

            # read_cl_swarm_status with explicit ActorPolicy checks strictly expected file.
            cache_root = root / "status_cache"
            swarm_dir = cache_root / "43991426"
            swarm_dir.mkdir(parents=True)
            (swarm_dir / "review_swarm_metrics.json").write_text(
                json.dumps({
                    "target_id": "43991426",
                    "agents": []
                }),
                encoding="utf-8",
            )
            (swarm_dir / "local_review_verdict.json").write_text(
                json.dumps({"comments": {}}), encoding="utf-8")
            human_pol = ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN)
            auto_pol = ActorPolicy.for_testing(
                actor_kind=ActorKind.AUTONOMOUS_AGENT)
            st_human = read_cl_swarm_status("43991426",
                                            cache_root=cache_root,
                                            actor_policy=human_pol)
            st_auto = read_cl_swarm_status("43991426",
                                           cache_root=cache_root,
                                           actor_policy=auto_pol)
            self.assertIsNotNone(st_human)
            self.assertTrue(
                st_human["has_review_payload"])  # type: ignore[index]
            self.assertEqual(
                st_human["verdict_filename"],
                "local_review_verdict.json")  # type: ignore[index]
            self.assertIsNotNone(st_auto)
            self.assertFalse(
                st_auto["has_review_payload"])  # type: ignore[index]
            self.assertEqual(
                st_auto["verdict_filename"],
                "gerrit_review_payload.json")  # type: ignore[index]

            # gerrit_review_payload.json-only rejects under HUMAN and requires explicit allow_alternate=True.
            gerrit_only_dir = cache_root / "43991427"
            gerrit_only_dir.mkdir(parents=True)
            (gerrit_only_dir / "review_swarm_metrics.json").write_text(
                json.dumps({
                    "target_id": "43991427",
                    "agents": []
                }),
                encoding="utf-8",
            )
            (gerrit_only_dir / "gerrit_review_payload.json").write_text(
                json.dumps({"comments": {}}), encoding="utf-8")
            st_human_gerrit_only = read_cl_swarm_status("43991427",
                                                        cache_root=cache_root,
                                                        actor_policy=human_pol)
            self.assertIsNotNone(st_human_gerrit_only)
            self.assertFalse(st_human_gerrit_only["has_review_payload"]
                             )  # type: ignore[index]
            self.assertEqual(
                st_human_gerrit_only[
                    "verdict_filename"],  # type: ignore[index]
                "local_review_verdict.json",
            )
            with patch("core.actor_policy.resolve_actor_policy",
                       return_value=human_pol):
                st_none_default = read_cl_swarm_status("43991427",
                                                       cache_root=cache_root,
                                                       actor_policy=None)
                st_none_opt_in = read_cl_swarm_status(
                    "43991427",
                    cache_root=cache_root,
                    actor_policy=None,
                    allow_alternate=True,
                )
            self.assertIsNotNone(st_none_default)
            self.assertFalse(
                st_none_default["has_review_payload"])  # type: ignore[index]
            self.assertEqual(
                st_none_default["verdict_filename"],  # type: ignore[index]
                "local_review_verdict.json",
            )
            self.assertIsNotNone(st_none_opt_in)
            self.assertTrue(
                st_none_opt_in["has_review_payload"])  # type: ignore[index]
            self.assertEqual(
                st_none_opt_in["verdict_filename"],  # type: ignore[index]
                "gerrit_review_payload.json",
            )

            # CLI aggregation on gerrit_cl mirrors verdicts to `<cl>_<rev>` consistently.
            cl_out_dir = root / "out_gerrit_cl_mirror"
            cl_harness_dir = root / "harness_gerrit_cl_mirror"
            cl_manifest = {
                "target_type":
                "gerrit_cl",
                "target_id":
                "43991428",
                "current_revision":
                "rev99887766",
                "subject":
                "fix: cl mirror test",
                "files": ["a.py"],
                "changed_lines_by_file": {
                    "a.py": [1]
                },
                "diff_text":
                "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n+x = 1\n",
                "bug_ids": [],
                "commit_msg_text":
                "fix: cl mirror test\n\nBody.\n\nBug: N/A\nTest: unit\n",
            }
            cl_parsed = parser.parse_args([
                "harness",
                "review-swarm",
                "--cl",
                "43991428",
                "--output-dir",
                str(cl_out_dir),
                "--aggregate-from",
                str(raw_outputs),
            ])
            with (
                    patch.dict(
                        os.environ,
                        {"EMU_DEV_CLI_HARNESS_DIR": str(cl_harness_dir)},
                    ),
                    patch(
                        "commands.harness.review_swarm.fetch_gerrit_cl_target",
                        return_value=cl_manifest,
                    ),
            ):
                cl_res = HarnessReviewSwarmCommand().execute(
                    cl_parsed,
                    ExecutionContext.for_testing(str(root),
                                                 actor_policy=human_pol),
                )
            self.assertTrue(cl_res.ok, msg=cl_res.summary)
            rev_mirror_dir = cl_harness_dir / "review-swarm" / "43991428_rev99887766"
            unrev_mirror_dir = cl_harness_dir / "review-swarm" / "43991428"
            self.assertTrue(
                (rev_mirror_dir / "local_review_verdict.json").is_file())
            self.assertFalse(
                (unrev_mirror_dir / "local_review_verdict.json").exists())


if __name__ == "__main__":
    unittest.main()
