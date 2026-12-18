#!/usr/bin/env python3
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

"""Focused unit tests for the 8-Specialist Parallel Code-Review Swarm & upload gate."""

import argparse
import ast
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Optional
import unittest
from unittest import mock

from commands.harness import (
    review_swarm,
    run_harness_hook,
    run_harness_install,
    run_harness_review_swarm,
)
from commands.harness.constants import GERRIT_UPLOAD_CMD_PATTERN, HookDecision, HookEvent
from commands.harness.guardrails import (
    dispatch_hook_event,
    evaluate_git_commit_command,
)
from commands.harness.mcp_server import handle_mcp_jsonrpc_request, run_stdio_mcp_server
from commands.harness.plugin_installer import install_harness_plugin
from commands.harness.review_gate_v2 import (
    resolve_manifest_commit_dialect,
    run_deterministic_stage0,
)
from commands.harness.review_swarm import (
    REVIEW_SWARM_SPECIALISTS,
    build_specialist_prompts,
    extract_bug_ids_from_commit_msg,
    filter_and_aggregate_findings,
    parse_cl_identifier,
    parse_unified_diff_changed_lines,
    prepare_review_swarm_bundle,
)
from commands.harness.review_targets import _decode_gerrit_patch
from commands.harness.upload_guardrails import evaluate_upload_command
from core.actor_policy import (
    ActorKind,
    ActorPolicy,
    StateGateMode,
    resolve_expected_review_verdict_filename,
)
from lib.gerrit_api import parse_cl_identifier as gerrit_parse_cl_identifier
from lib.output import ensure_utf8_stdio
from testlib.commit_fixtures import (
    UNIVERSAL_FORBIDDEN_TRAILERS,
    make_remote_git_dir,
    pushd,
    sample_restricted_codename,
)

REGEX_PIPE_STRESS_COUNT: int = 10000
GIT_TEST_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@google.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@google.com",
}


class ReviewSwarmTest(unittest.TestCase):
    """Tests diff parsing, 8-specialist workflow bundles, filtering, and upload gates."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.base_path = Path(self.temp_dir.name)
        env_patcher = mock.patch.dict(
            os.environ,
            {"EMU_DEV_CLI_HARNESS_DIR": str(self.base_path / "harness")},
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop("AEMU_SKIP_REVIEW_SWARM", None)
        os.environ.pop("AEMU_ALLOW_REVIEW_FINDINGS", None)

    def _init_seed_remote(self, remote_bare: Path, clean_proj: Path) -> None:
        subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "studio-main"], cwd=str(clean_proj), check=True, capture_output=True)
        (clean_proj / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(clean_proj), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "chore: Initial commit"],
            cwd=str(clean_proj),
            env=GIT_TEST_ENV,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "remote", "add", "goog", str(remote_bare)], cwd=str(clean_proj), check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "goog", "studio-main"], cwd=str(clean_proj), check=True, capture_output=True)

    def _create_multi_project_repo_fixture(self) -> tuple[Path, Path]:
        ws_root = self.base_path / "studio-main"
        remote_bare = self.base_path / "remote.git"
        clean_proj = ws_root / "prebuilts" / "clean_proj"
        dirty_proj = ws_root / "tools" / "vendor_测试_🚀_é"
        for d in (ws_root / ".repo", remote_bare, clean_proj, dirty_proj):
            d.mkdir(parents=True, exist_ok=True)

        self._init_seed_remote(remote_bare, clean_proj)
        subprocess.run(["git", "clone", "-o", "goog", str(remote_bare), str(dirty_proj)], check=True, capture_output=True)
        subprocess.run(
            ["git", "checkout", "-b", "b574245946", "--track", "goog/studio-main"],
            cwd=str(dirty_proj),
            check=True,
            capture_output=True,
        )
        (dirty_proj / "DeviceHub_测试_🚀_é.kt").write_text("class DeviceHub\n", encoding="utf-8")
        subprocess.run(["git", "add", "DeviceHub_测试_🚀_é.kt"], cwd=str(dirty_proj), check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "fix(cli): Make --device optional in device hub\n\nBody 测试_🚀_é.\n\nBug: 574245946\nTest: unit\nChange-Id: I1234567890abcdef1234567890abcdef12345678",
            ],
            cwd=str(dirty_proj),
            env=GIT_TEST_ENV,
            check=True,
            capture_output=True,
        )
        (ws_root / ".repo" / "project.list").write_text(
            "prebuilts/clean_proj\ntools/vendor_测试_🚀_é\n",
            encoding="utf-8",
        )
        return ws_root, dirty_proj

    def test_diff_parser_and_bug_footer_extraction(self) -> None:
        sample_diff = (
            "--- a/emulator/net/client.cc\n"
            "+++ b/emulator/net/client.cc\n"
            "@@ -10,2 +10,4 @@\n"
            " int existing_line = 0;\n"
            "+std::ifstream bad_stream(\"测试_🚀_é.ini\");\n"
            "+++existing_line;\n"
            " return existing_line;\n"
        )
        changed = parse_unified_diff_changed_lines(sample_diff)
        self.assertEqual(changed["emulator/net/client.cc"], {11, 12})
        self.assertEqual(extract_bug_ids_from_commit_msg("Title\n\nBody\n\nBug: b/485291270\n"), ["485291270"])

    def test_prepare_bundle_generates_8_specialist_workflow(self) -> None:
        self.assertEqual(len(REVIEW_SWARM_SPECIALISTS), 8)
        bundle = prepare_review_swarm_bundle(
            mode="workflow",
            output_dir=self.base_path / "swarm-out",
            preloaded_target={
                "target_type": "gerrit_cl",
                "target_id": "43137255",
                "project": "platform/hardware/google/aemu",
                "branch": "studio-main",
                "subject": "feat(net): Add client request helper",
                "current_revision": "rev1",
                "commit_message": "feat(net): Add client request helper\n\nBug: 485291270\n",
                "bug_ids": ["485291270"],
                "files": ["emulator/net/client.cc"],
                "diff_text": "",
                "changed_lines_by_file": {"emulator/net/client.cc": [11, 12]},
            },
        )
        self.assertEqual(bundle["specialist_count"], 8)
        script_text = Path(bundle["workflow_script_path"]).read_text(encoding="utf-8")
        self.assertIn("MAX_SWARM_CONCURRENCY", script_text)
        self.assertIn("filter_and_aggregate_findings", script_text)
        self.assertEqual(
            bundle["workflow_args"],
            {
                "manifest_path": bundle["manifest_path"],
                "output_dir": bundle["output_dir"],
                "cache_root": str(self.base_path / "harness" / "review-swarm"),
            },
        )

    def test_workflow_script_is_shared_and_invariant_across_targets(self) -> None:
        cache_root = self.base_path / "shared_cache"
        base_target = {
            "target_type": "gerrit_cl",
            "project": "platform/hardware/google/aemu",
            "branch": "studio-main",
            "subject": "feat(net): Add client request helper",
            "commit_message": "feat(net): Add client request helper\n\nBug: 485291270\n",
            "bug_ids": ["485291270"],
            "files": ["emulator/net/client.cc"],
            "diff_text": "",
            "changed_lines_by_file": {"emulator/net/client.cc": [11]},
        }
        first = prepare_review_swarm_bundle(
            mode="workflow",
            cache_root=cache_root,
            preloaded_target={**base_target, "target_id": "43137255", "current_revision": "aaa1111"},
        )
        second = prepare_review_swarm_bundle(
            mode="workflow",
            cache_root=cache_root,
            output_dir=cache_root / "rev_测试_🚀_é",
            preloaded_target={**base_target, "target_id": "43137256", "current_revision": "bbb2222"},
        )
        expected_script = Path(first["workflow_script_path"])
        self.assertEqual(expected_script.parent, cache_root)
        self.assertRegex(expected_script.name, r"^run_review_swarm_workflow_[0-9a-f]{12}\.py$")
        self.assertEqual(second["workflow_script_path"], str(expected_script))
        self.assertNotEqual(first["workflow_args"], second["workflow_args"])
        script_src = expected_script.read_text(encoding="utf-8")
        self.assertNotIn("aaa1111", script_src)
        self.assertNotIn("rev_测试_🚀_é", script_src)
        self.assertEqual(second["workflow_args"]["output_dir"], str(cache_root / "rev_测试_🚀_é"))

        import asyncio
        indented = "\n".join(f"    {line}" for line in script_src.splitlines())
        for bad_args in ({}, {"manifest_path": "   ", "output_dir": 123}):
            ns: dict[str, object] = {"args": bad_args}
            exec(compile(f"async def _run_wf():\n{indented}\n", "wf_bad_args.py", "exec"), ns)
            with self.assertRaisesRegex(ValueError, "manifest_path, output_dir, cache_root"):
                asyncio.run(ns["_run_wf"]())  # type: ignore[arg-type]

        # Mismatched manifest_path vs output_dir must fail closed so a clean
        # manifest cannot stamp a different commit's output directory.
        mismatched_manifest_ns: dict[str, object] = {
            "args": {
                "manifest_path": first["manifest_path"],
                "output_dir": second["output_dir"],
                "cache_root": str(cache_root),
            }
        }
        exec(
            compile(f"async def _run_wf():\n{indented}\n", "wf_bad_manifest.py", "exec"),
            mismatched_manifest_ns,
        )
        with self.assertRaisesRegex(ValueError, "does not match output_dir"):
            asyncio.run(mismatched_manifest_ns["_run_wf"]())  # type: ignore[arg-type]

        # Mismatched cache_root vs the script's baked effective_root must fail closed.
        mismatched_cache_ns: dict[str, object] = {
            "args": {
                "manifest_path": second["manifest_path"],
                "output_dir": second["output_dir"],
                "cache_root": str(self.base_path / "other_cache"),
            }
        }
        exec(
            compile(f"async def _run_wf():\n{indented}\n", "wf_bad_cache.py", "exec"),
            mismatched_cache_ns,
        )
        with self.assertRaisesRegex(ValueError, "does not match this script's cache root"):
            asyncio.run(mismatched_cache_ns["_run_wf"]())  # type: ignore[arg-type]

        # Distinct actor policies sharing the same cache_root get distinct
        # static scripts so verdict_filename routing never clobbers across tiers.
        human_bundle = prepare_review_swarm_bundle(
            mode="workflow",
            cache_root=cache_root,
            preloaded_target={**base_target, "target_id": "43137257", "current_revision": "ccc3333"},
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.HUMAN),
        )
        auto_bundle = prepare_review_swarm_bundle(
            mode="workflow",
            cache_root=cache_root,
            preloaded_target={**base_target, "target_id": "43137258", "current_revision": "ddd4444"},
            actor_policy=ActorPolicy.for_testing(actor_kind=ActorKind.AUTONOMOUS_AGENT),
        )
        self.assertNotEqual(human_bundle["workflow_script_path"], auto_bundle["workflow_script_path"])
        self.assertIn(
            "verdict_filename='local_review_verdict.json'",
            Path(human_bundle["workflow_script_path"]).read_text(encoding="utf-8"),
        )
        self.assertIn(
            "verdict_filename='gerrit_review_payload.json'",
            Path(auto_bundle["workflow_script_path"]).read_text(encoding="utf-8"),
        )

        from types import MappingProxyType
        from commands.harness.upload_review_payload import verify_cached_review_payload
        allowed, msg = verify_cached_review_payload(
            {**second, "workflow_args": MappingProxyType(second["workflow_args"])},
            cache_root,
            allow_findings=False,
        )
        self.assertFalse(allowed)
        self.assertIn("rev_测试_🚀_é", msg)

    def test_filter_and_aggregate_drops_out_of_diff_and_duplicates(self) -> None:
        aggregated = filter_and_aggregate_findings(
            [
                {
                    "specialist": "duplication-and-reuse-auditor",
                    "checked_count": 3,
                    "duplicate_count": 1,
                    "finding_count": 1,
                    "findings": [
                        {"file": "emulator/net/client.cc", "line": 11, "category": "reuse", "severity": "blocking", "message": "Use android::base::file.", "suggested_fix": ""},
                        {"file": "emulator/net/client.cc", "line": 99, "category": "reuse", "severity": "warning", "message": "Untouched line.", "suggested_fix": ""},
                    ],
                },
                {
                    "specialist": "unicode-and-platform-auditor",
                    "checked_count": 1,
                    "duplicate_count": 0,
                    "finding_count": 1,
                    "findings": [
                        {"file": "emulator/net/client.cc", "line": 11, "category": "reuse", "severity": "blocking", "message": "Duplicate.", "suggested_fix": ""},
                    ],
                },
                {
                    "specialist": "error-messages-and-statusor-auditor",
                    "checked_count": 4,
                    "duplicate_count": 0,
                    "finding_count": 1,
                    "findings": [
                        {"file": "emulator/net/client.cc", "line": 12, "category": "statusor", "severity": "blocking", "message": "Avoid _or suffix.", "suggested_fix": ""},
                    ],
                },
            ],
            {"emulator/net/client.cc": [11, 12]},
        )
        self.assertEqual(aggregated["total_findings"], 2)
        self.assertEqual(aggregated["dropped_out_of_bounds"], 1)
        self.assertEqual(aggregated["dropped_duplicates"], 1)
        self.assertEqual(aggregated["gerrit_review_payload"]["notify"], "OWNER")

    def test_mcp_prepare_review_swarm_tool(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        list_res = handle_mcp_jsonrpc_request({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        tool_names = [t["name"] for t in list_res["result"]["tools"]]  # type: ignore[index]
        self.assertIn("aemu_prepare_review_swarm", tool_names)
        call_res = handle_mcp_jsonrpc_request({
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "aemu_prepare_review_swarm",
                "arguments": {"target": "HEAD", "mode": "workflow", "repo_dir": str(repo_dir)},
            },
        })
        self.assertIsNotNone(call_res)
        self.assertFalse(call_res["result"]["isError"])  # type: ignore[index]

    def test_pre_upload_review_swarm_gate(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "review-swarm-cache"
        self.assertIsNone(evaluate_upload_command("git status", review_swarm_cache_root=cache_root))
        win_cmd = f'cd /d "{repo_dir}" & repo.cmd upload --cbr -y .'
        verdict = evaluate_upload_command(win_cmd, review_swarm_cache_root=cache_root)
        self.assertFalse(verdict[0])  # type: ignore[index]
        head_out_dir = next(p for p in cache_root.iterdir() if p.is_dir())
        expected_verdict = resolve_expected_review_verdict_filename()
        (head_out_dir / expected_verdict).write_text(
            json.dumps({
                "message": "1 finding",
                "notify": "OWNER",
                "comments": {
                    "a.py": [{
                        "line": 1,
                        "message": "m",
                        "unresolved": True
                    }]
                }
            }),
            encoding="utf-8",
        )
        self.assertFalse(evaluate_upload_command(win_cmd, review_swarm_cache_root=cache_root)[0])  # type: ignore[index]
        (head_out_dir / expected_verdict).write_text(
            json.dumps({
                "message": "0 findings",
                "notify": "OWNER",
                "comments": {}
            }),
            encoding="utf-8",
        )
        self.assertTrue(evaluate_upload_command(win_cmd, review_swarm_cache_root=cache_root)[0])  # type: ignore[index]

    def test_ansi_c_git_commit_message(self) -> None:
        ansi_cmd = (
            "git commit -m $'fix(cli): Make --device optional 测试_🚀_é\\n\\n"
            "Allow invoking \\'android device hub\\' without \\'--device\\'.\\n\\n"
            "Bug: 574245946\\n"
            "Test: //tools/vendor/google/android-cli/ui:android-cli-ui-test'"
        )
        ansi_verdict = evaluate_git_commit_command(ansi_cmd)
        self.assertIsNotNone(ansi_verdict)
        self.assertTrue(ansi_verdict[0], msg=ansi_verdict[1])  # type: ignore[index]

    def test_upload_help_flag_bypasses_gate(self) -> None:
        non_git_plugin_dir = self.base_path / "plugin_cwd"
        non_git_plugin_dir.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(
            evaluate_upload_command("repo upload --help | head -n 40", default_cwd=non_git_plugin_dir)
        )

    def test_corrupt_review_payload_fails_closed(self) -> None:
        _, dirty_proj = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "corrupt_cache"
        first_verdict = evaluate_upload_command(
            f'cd "{dirty_proj}" && repo upload --cbr -y .',
            review_swarm_cache_root=cache_root,
        )
        self.assertFalse(first_verdict[0])  # type: ignore[index]
        head_out_dir = next(p for p in cache_root.iterdir() if p.is_dir())
        (head_out_dir / resolve_expected_review_verdict_filename()).write_text(
            "{truncated", encoding="utf-8")
        corrupt_verdict = evaluate_upload_command(
            f'cd "{dirty_proj}" && repo upload --cbr -y .',
            review_swarm_cache_root=cache_root,
        )
        self.assertFalse(corrupt_verdict[0])  # type: ignore[index]
        self.assertIn("Failed to read or parse review-swarm payload", corrupt_verdict[1])  # type: ignore[index]

    def test_unicode_quoted_diff_and_prompt_serialization(self) -> None:
        quoted_diff = (
            '--- /dev/null\n'
            '+++ "b/DeviceHub_\\346\\265\\213\\350\\257\\225_\\360\\237\\232\\200_\\303\\251.kt"\n'
            '@@ -0,0 +1,1 @@\n'
            '+class DeviceHub\n'
        )
        parsed_quoted = parse_unified_diff_changed_lines(quoted_diff)
        self.assertEqual(parsed_quoted, {"DeviceHub_测试_🚀_é.kt": {1}})
        prompts = build_specialist_prompts({"changed_lines_by_file": {"DeviceHub_测试_🚀_é.kt": [1]}})
        self.assertIn("DeviceHub_测试_🚀_é.kt", prompts[0]["prompt"])
        self.assertEqual(_decode_gerrit_patch(")]}'\n" + json.dumps(quoted_diff)), quoted_diff)

    def test_repo_workspace_upload_gate_and_mcp_resolution(self) -> None:
        ws_root, _ = self._create_multi_project_repo_fixture()
        non_git_plugin_dir = self.base_path / "plugin_hook_cwd"
        non_git_plugin_dir.mkdir(parents=True, exist_ok=True)
        old_cwd = Path.cwd()
        os.chdir(non_git_plugin_dir)
        try:
            hook_out = dispatch_hook_event(
                HookEvent.PRE_TOOL.value,
                {
                    "conversationId": "conv-repo-ws",
                    "workspacePaths": [str(ws_root)],
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "repo upload --br=b574245946 --yes"}},
                },
            )
            self.assertEqual(hook_out["decision"], HookDecision.DENY.value)
            mcp_res = handle_mcp_jsonrpc_request({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "aemu_prepare_review_swarm", "arguments": {"target": "HEAD", "mode": "workflow", "repo_dir": str(ws_root)}},
            })
            mcp_data = json.loads(mcp_res["result"]["content"][0]["text"])  # type: ignore[index]
            self.assertEqual(mcp_data["bug_ids"], ["574245946"])
            self.assertEqual(mcp_data["files"], ["DeviceHub_测试_🚀_é.kt"])
        finally:
            os.chdir(old_cwd)


    def test_windows_cp1252_cli_and_python_launcher_upload_gate(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "py_launcher_cache"
        for cmd in (
            f'py -3 C:\\tools\\repo upload --cbr -y "{repo_dir}"',
            f'python C:\\src\\__main__.py gerrit upload --repo "{repo_dir}"',
        ):
            verdict = evaluate_upload_command(cmd, review_swarm_cache_root=cache_root)
            self.assertFalse(verdict[0])  # type: ignore[index]
        buf = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        with mock.patch.object(sys, "stdout", buf):
            res = run_harness_review_swarm(
                argparse.Namespace(
                    cl=None,
                    commit="HEAD",
                    mode="workflow",
                    repo=str(repo_dir),
                    output_dir=str(self.base_path / "cli_测试_🚀_é"),
                    aggregate_from=None,
                    json=False,
                )
            )
        self.assertEqual(res.get("status"), "success")
        buf.flush()
        rendered_stdout = buf.buffer.getvalue().decode("utf-8", errors="replace")
        self.assertIn("cli_测试_🚀_é", rendered_stdout)
        from commands.harness.upload_review_payload import format_run_workflow_call
        expected_call = format_run_workflow_call(
            res["workflow_script_path"],
            res["workflow_args"],
        )
        self.assertEqual(res.get("run_workflow_call"), expected_call)
        self.assertIn("run_workflow_call:", rendered_stdout)
        self.assertIn("Args=", rendered_stdout)
        self.assertIn("cache_root", rendered_stdout)
        self.assertIn(expected_call, rendered_stdout)
        expected_out = self.base_path / "cli_测试_🚀_é"
        self.assertEqual(
            res["workflow_args"]["output_dir"],
            str(expected_out),
        )
        script_path = Path(res["workflow_script_path"])
        self.assertEqual(script_path.parent, self.base_path / "harness" / "review-swarm")
        self.assertRegex(script_path.name, r"^run_review_swarm_workflow_[0-9a-f]{12}\.py$")
        wf_src = script_path.read_text(encoding="utf-8")
        wf_code = compile(wf_src, "<wf>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        self.assertTrue([c.encode("utf-8") for c in wf_code.co_consts if isinstance(c, str)])

    def test_workspace_unicode_plugin_install_and_linear_regex(self) -> None:
        self.assertIsNone(GERRIT_UPLOAD_CMD_PATTERN.search("a|b|" * REGEX_PIPE_STRESS_COUNT))
        ws_unicode = self.base_path / "ws_测试_🚀_é"
        ws_unicode.mkdir(parents=True, exist_ok=True)
        install_buf = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        with mock.patch("pathlib.Path.cwd", return_value=ws_unicode), mock.patch.object(
            sys, "stdout", install_buf
        ):
            install_res = run_harness_install(
                argparse.Namespace(scope="workspace", target_dir=None, json=False)
            )
        self.assertEqual(install_res.get("status"), "success")
        win_cli = r'"C:\Users\测试_🚀_é\python.exe" "C:\tools\emu-dev-cli\src\__main__.py"'
        install_harness_plugin(scope="workspace", workspace_dir=ws_unicode, cli_command=win_cli)
        plugin_root = ws_unicode / ".agent" / "plugins" / "aemu-harness"
        self.assertIn(r"C:\Users\测试_🚀_é\python.exe", json.loads((plugin_root / "hooks.json").read_text(encoding="utf-8"))["aemu-harness"]["SessionStart"][0]["command"])
        self.assertEqual(json.loads((plugin_root / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["aemu-harness-mcp"]["command"], r"C:\Users\测试_🚀_é\python.exe")

    def test_cp1252_stdin_hook_and_mcp_server_unicode_paths(self) -> None:
        _, dirty_proj = self._create_multi_project_repo_fixture()
        self.assertEqual(gerrit_parse_cl_identifier("HEAD", cwd=dirty_proj), parse_cl_identifier("I1234567890abcdef1234567890abcdef12345678"))
        hook_bytes = json.dumps(
            {
                "conversationId": "conv-cp1252-ws",
                "workspacePaths": [str(dirty_proj)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "repo upload --cbr -y"}},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        hook_in = io.TextIOWrapper(io.BytesIO(hook_bytes), encoding="cp1252", errors="strict")
        hook_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        with mock.patch.object(sys, "stdin", hook_in), mock.patch.object(sys, "stdout", hook_out):
            run_harness_hook(argparse.Namespace(event=HookEvent.PRE_TOOL.value))
            ensure_utf8_stdio()
        hook_resp = json.loads(hook_out.buffer.getvalue().decode("utf-8"))
        self.assertEqual(hook_resp["decision"], HookDecision.DENY.value)
        self.assertIn("vendor_测试_🚀_é", hook_resp.get("reason", ""))

        mcp_bytes = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "aemu_prepare_review_swarm", "arguments": {"commit": "HEAD", "repo_dir": str(dirty_proj)}},
                },
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        mcp_in = io.TextIOWrapper(io.BytesIO(mcp_bytes), encoding="cp1252", errors="strict")
        mcp_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
        with mock.patch.object(sys, "stdin", mcp_in), mock.patch.object(sys, "stdout", mcp_out):
            run_stdio_mcp_server()
        mcp_resp = json.loads(mcp_out.buffer.getvalue().decode("utf-8"))
        self.assertFalse(mcp_resp["result"]["isError"])

    def test_cli_aggregate_from_persists_payload_and_satisfies_mise_presubmit_gate(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        blocked = evaluate_upload_command("mise presubmit", default_cwd=repo_dir)
        self.assertIsNotNone(blocked)
        self.assertFalse(blocked[0])  # type: ignore[index]

        raw_file = self.base_path / "raw_specialist_outputs_测试_🚀_é.json"
        raw_file.write_text(
            json.dumps([
                {
                    "specialist": "duplication-and-reuse-auditor",
                    "duration_sec": 1.2,
                    "checked_count": 3,
                    "duplicate_count": 0,
                    "finding_count": 0,
                    "findings": [],
                }
            ]),
            encoding="utf-8",
        )
        custom_out = self.base_path / "custom_swarm_out_测试_🚀_é"
        buf = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
        with mock.patch.object(sys, "stdout", buf):
            res = run_harness_review_swarm(
                argparse.Namespace(
                    target="HEAD",
                    cl=None,
                    commit="HEAD",
                    mode="swarm",
                    repo=str(repo_dir),
                    output_dir=str(custom_out),
                    aggregate_from=str(raw_file),
                    full=False,
                    json=True,
                )
            )
        self.assertEqual(res.get("status"), "success")
        self.assertTrue((custom_out / "review_swarm_report.md").is_file())
        self.assertTrue((custom_out /
                         resolve_expected_review_verdict_filename()).is_file())
        self.assertTrue((custom_out / "review_swarm_metrics.json").is_file())
        allowed = evaluate_upload_command("mise presubmit", default_cwd=repo_dir)
        self.assertIsNotNone(allowed)
        self.assertTrue(allowed[0], msg=allowed[1])  # type: ignore[index]

    def _seed_clean_head_review_cache(
        self,
        repo_dir: Path,
        cache_root: Path,
        *,
        actor_policy: Optional[ActorPolicy] = None,
    ) -> None:
        first_verdict = evaluate_upload_command(
            f'cd "{repo_dir}" && repo upload --cbr -y .',
            review_swarm_cache_root=cache_root,
            actor_policy=actor_policy,
        )
        self.assertIsNotNone(first_verdict)
        self.assertFalse(first_verdict[0])  # type: ignore[index]
        head_out_dir = next(p for p in cache_root.iterdir() if p.is_dir())
        (head_out_dir /
         resolve_expected_review_verdict_filename(actor_policy)).write_text(
             json.dumps({
                 "message": "0 findings",
                 "notify": "OWNER",
                 "comments": {}
             }),
             encoding="utf-8",
         )

    def test_chained_head_mutation_before_upload_blocks_pre_tool_gate(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "chained_mutation_cache"
        self._seed_clean_head_review_cache(repo_dir, cache_root)

        msg_file = self.base_path / "msg_测试_🚀_é.txt"
        msg_file.write_text(
            "feat(gerrit): Add reviewer edit 测试_🚀_é\n\n"
            "Explain what and why in commit body.\n\n"
            "Bug: N/A\n"
            "Test: bazel test @aemu//tools/emu-dev-cli:review_swarm_test\n"
            "Change-Id: I1234567890abcdef1234567890abcdef12345678\n",
            encoding="utf-8",
        )
        for cmd in (
            f'cd "{repo_dir}" && git add -u && git commit -F "{msg_file}" && repo upload --cbr -y .',
            f'cd "{repo_dir}" && git rebase goog/studio-main && repo upload --cbr -y .',
            f'cd "{repo_dir}" && git cherry-pick abc1234 && git push goog HEAD:refs/for/studio-main',
            f'cd "{repo_dir}" && emu-dev-cli workflow amend-commit && emu-dev-cli gerrit upload',
            f'cd "{repo_dir}" && mise gum && mise presubmit',
            f'cd "{repo_dir}" && repo sync . && repo upload --cbr -y .',
            f'cd "{repo_dir}" && git checkout other-branch && repo upload --cbr -y .',
            f'git -C "{repo_dir}" commit -m "docs: Mention --skip-review-swarm" && repo upload --cbr -y "{repo_dir}"',
        ):
            verdict = evaluate_upload_command(cmd, review_swarm_cache_root=cache_root)
            self.assertIsNotNone(verdict, msg=cmd)
            self.assertFalse(verdict[0], msg=cmd)  # type: ignore[index]
            self.assertIn("Cannot chain a HEAD-mutating command", verdict[1], msg=cmd)  # type: ignore[index]

    def test_pre_tool_hook_denies_chained_commit_upload_and_allows_safe_prefixes(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "safe_prefix_cache"
        self._seed_clean_head_review_cache(repo_dir, cache_root)
        msg_file = self.base_path / "hook_msg_测试_🚀_é.txt"
        msg_file.write_text(
            "feat(gerrit): Add reviewer edit 测试_🚀_é\n\nBody.\n\nBug: N/A\nTest: unit\n",
            encoding="utf-8",
        )
        hook_out = dispatch_hook_event(
            HookEvent.PRE_TOOL.value,
            {
                "conversationId": "conv-chained-upload",
                "workspacePaths": [str(repo_dir)],
                "toolCall": {
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            f'cd "{repo_dir}" && git commit -F "{msg_file}" && '
                            "repo upload --cbr -y ."
                        )
                    },
                },
            },
        )
        self.assertEqual(hook_out["decision"], HookDecision.DENY.value)
        self.assertIn("Cannot chain a HEAD-mutating command", hook_out["reason"])

        for safe_cmd in (
            f'cd "{repo_dir}" && git status && repo upload --cbr -y .',
            f'cd "{repo_dir}" && git checkout -- README.md && repo upload --cbr -y .',
            f'cd "{repo_dir}" && grep -C 3 DeviceHub README.md ; repo upload --cbr -y .',
        ):
            safe_verdict = evaluate_upload_command(safe_cmd, review_swarm_cache_root=cache_root)
            self.assertIsNotNone(safe_verdict, msg=safe_cmd)
            self.assertTrue(safe_verdict[0], msg=f"{safe_cmd}: {safe_verdict[1]}")  # type: ignore[index]

    def test_gate_v2_warning_only_payload_allows_upload_while_blocking_denies(self) -> None:
        from commands.harness.review_swarm import (
            apply_verifier_to_specialist_outputs,
            build_enclosing_file_context,
            normalize_stage1_outputs,
            run_deterministic_stage0,
        )

        _, repo_dir = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "gate_v2_severity_cache"
        first_verdict = evaluate_upload_command(
            f'cd "{repo_dir}" && repo upload --cbr -y .',
            review_swarm_cache_root=cache_root,
        )
        self.assertIsNotNone(first_verdict)
        self.assertFalse(first_verdict[0])  # type: ignore[index]
        head_out_dir = next(p for p in cache_root.iterdir() if p.is_dir())

        agg_warn = filter_and_aggregate_findings(
            [
                {
                    "specialist": "constants-auditor",
                    "checked_count": 2,
                    "duplicate_count": 0,
                    "finding_count": 1,
                    "findings": [
                        {
                            "file": "DeviceHub_测试_🚀_é.kt",
                            "line": 1,
                            "category": "constants",
                            "severity": "warning",
                            "message": "Extract magic timeout constant 测试_🚀_é.",
                            "suggested_fix": "private const val TIMEOUT_MS = 5000L",
                        }
                    ],
                }
            ],
            {"DeviceHub_测试_🚀_é.kt": [1]},
        )
        self.assertEqual(agg_warn["blocking_count"], 0)
        self.assertEqual(agg_warn["total_findings"], 1)
        self.assertFalse(
            agg_warn["gerrit_review_payload"]["comments"]["DeviceHub_测试_🚀_é.kt"][0]["unresolved"]
        )
        (head_out_dir / resolve_expected_review_verdict_filename()).write_text(
            json.dumps(agg_warn["gerrit_review_payload"]),
            encoding="utf-8",
        )
        warn_verdict = evaluate_upload_command(
            f'cd "{repo_dir}" && repo upload --cbr -y .',
            review_swarm_cache_root=cache_root,
        )
        self.assertIsNotNone(warn_verdict)
        self.assertTrue(warn_verdict[0], msg=warn_verdict[1])  # type: ignore[index]

        src_dir = self.base_path / "stage0_repo_测试_🚀_é"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "BUILD.bazel").write_text(
            'cc_library(\n    name = "widget",\n    srcs = ["widget.cc"],\n    hdrs = ["missing_header.h"],\n)\n',
            encoding="utf-8",
        )
        (src_dir / "widget.h").write_text("class Widget { int x_ = 0; };\n", encoding="utf-8")
        (src_dir / "widget.cc").write_text(
            '#include "widget.h"\n#include <fstream>\nvoid Load() {\n  std::ifstream f("测试_🚀_é.bin");\n}\n',
            encoding="utf-8",
        )
        stage0_manifest = {
            "repo_dir": str(src_dir),
            "commit_message": "fix: Test\n\nBody.\n\nCONV=12345\nBug: 123\nTest: unit\n",
            "diff_text": (
                "--- a/BUILD.bazel\n+++ b/BUILD.bazel\n@@ -1,4 +1,5 @@\n"
                ' cc_library(\n     name = "widget",\n     srcs = ["widget.cc"],\n'
                '+    hdrs = ["missing_header.h"],\n )\n'
                "--- a/widget.cc\n+++ b/widget.cc\n@@ -1,3 +1,5 @@\n"
                ' #include "widget.h"\n+#include <fstream>\n void Load() {\n'
                '+  std::ifstream f("测试_🚀_é.bin");\n }\n'
            ),
        }
        stage0_res = run_deterministic_stage0(stage0_manifest, repo_dir=str(src_dir))
        stage0_findings = stage0_res[0]["findings"]
        categories = {f["category"] for f in stage0_findings}
        self.assertIn("commit", categories)
        self.assertIn("build", categories)
        self.assertIn("unicode", categories)

        enclosing = build_enclosing_file_context(stage0_manifest, repo_dir=str(src_dir))
        self.assertIn("Paired Header `widget.h`", enclosing)
        self.assertIn("std::ifstream", enclosing)

        normalized = normalize_stage1_outputs(
            [
                {
                    "specialist": "constants-auditor",
                    "findings": [
                        {
                            "file": "widget.cc",
                            "line": 3,
                            "category": "constants",
                            "severity": "blocking",
                            "message": "Capped to warning and snapped to line 4.",
                            "suggested_fix": "Use constant.",
                        }
                    ],
                },
                {
                    "specialist": "concurrency-and-safety-auditor",
                    "findings": [
                        {
                            "file": "widget.cc",
                            "line": 4,
                            "category": "concurrency",
                            "severity": "blocking",
                            "message": "Candidate race.",
                            "suggested_fix": "Lock mutex.",
                        }
                    ],
                },
            ],
            {"widget.cc": {2, 4}},
        )
        self.assertEqual(normalized[0]["findings"][0]["severity"], "warning")
        self.assertEqual(normalized[0]["findings"][0]["line"], 2)
        verified = apply_verifier_to_specialist_outputs(
            normalized,
            {"decisions": [{"candidate_index": 0, "action": "downgrade_warning", "reason": "Advisory"}]},
        )
        self.assertEqual(verified[1]["findings"][0]["severity"], "warning")

    def test_option_b_risk_tiered_triggering(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()

        lite_bundle = prepare_review_swarm_bundle(
            commit="HEAD",
            repo_dir=repo_dir,
            cache_root=self.base_path / "tier_lite_cache",
        )
        self.assertEqual(lite_bundle["risk_tier"], "lite")
        self.assertEqual(lite_bundle["code_lines_changed"], 1)
        self.assertEqual(lite_bundle["specialist_count"], 8)
        self.assertTrue(all(s["model"] == "flash" for s in lite_bundle["specialists"]))

        full_bundle = prepare_review_swarm_bundle(
            output_dir=self.base_path / "tier_full_out",
            preloaded_target={
                "target_type": "gerrit_cl",
                "target_id": "43999999",
                "project": "platform/hardware/generic/goldfish",
                "branch": "emu-main-next",
                "subject": "feat(display): Add frame pump",
                "current_revision": "rev1",
                "commit_message": "feat(display): Add frame pump\n\nBody.\n\nBug: 123\nTest: unit\n",
                "bug_ids": ["123"],
                "files": ["emulator/display/frame_pump.cc"],
                "diff_text": "",
                "changed_lines_by_file": {"emulator/display/frame_pump.cc": list(range(1, 45))},
            },
        )
        self.assertEqual(full_bundle["risk_tier"], "full")
        self.assertEqual(full_bundle["code_lines_changed"], 44)
        self.assertEqual(full_bundle["specialist_count"], 8)
        self.assertTrue(any(s["model"] == "inherit" for s in full_bundle["specialists"]))

        (repo_dir / "README.md").write_text("# Updated Docs 测试_🚀_é\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "docs(readme): Document DeviceHub usage\n\nExplain setup.\n\nBug: 574245946\nTest: docs\nChange-Id: I9999999999abcdef1234567890abcdef12345678",
            ],
            cwd=str(repo_dir),
            env=GIT_TEST_ENV,
            check=True,
            capture_output=True,
        )
        docs_cache = self.base_path / "tier_docs_cache"
        docs_verdict = evaluate_upload_command(
            f'cd "{repo_dir}" && repo upload --cbr -y .',
            review_swarm_cache_root=docs_cache,
        )
        self.assertIsNotNone(docs_verdict)
        self.assertTrue(docs_verdict[0], msg=docs_verdict[1])  # type: ignore[index]

        (repo_dir / "README.md").write_text("# Broken commit tag\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "docs(readme): Bad tag\n\nBody.\n\nCONV=bad\nBug: 574245946\nTest: docs\nChange-Id: I8888888888abcdef1234567890abcdef12345678",
            ],
            cwd=str(repo_dir),
            env=GIT_TEST_ENV,
            check=True,
            capture_output=True,
        )
        blocked_cache = self.base_path / "tier_blocked_cache"
        blocked_verdict = evaluate_upload_command(
            f'cd "{repo_dir}" && repo upload --cbr -y .',
            review_swarm_cache_root=blocked_cache,
        )
        self.assertIsNotNone(blocked_verdict)
        self.assertFalse(blocked_verdict[0])  # type: ignore[index]
        self.assertIn("has 1 unresolved review-swarm finding(s)", blocked_verdict[1])  # type: ignore[index]

    def test_gate_v2_commit_file_provider_reads_pinned_commit_snapshot(self) -> None:
        from commands.harness.review_gate_v2 import (
            build_enclosing_file_context,
            run_deterministic_stage0,
        )
        from lib.commit_file_provider import GitBlobCommitFileProvider
        from testlib.git_repo import TempGitRepo

        with TempGitRepo(self.base_path / "gate_v2_sha_repo") as repo:
            repo.write_file(
                "BUILD.bazel",
                'cc_library(name = "w", srcs = ["w.cc", "added_in_c2.cc"])\n',
            )
            repo.write_file("w.h", "struct W { int c1_测试_🚀_é = 1; };\n")
            repo.write_file("w.cc", '#include "w.h"\n')
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("feat: c1\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)
            sha_c1 = repo.head_sha()

            repo.write_file("added_in_c2.cc", "int ok = 1;\n")
            repo.write_file("w.h", "struct W { int c2_only = 2; };\n")
            repo.git.add(["."], cwd=repo.path, check=True)
            repo.git.commit("feat: c2\n\nBug: 1\nTest: unit\n", cwd=repo.path, check=True)

            provider = GitBlobCommitFileProvider(repo.path)
            manifest_c1 = {
                "repo_dir": str(repo.path),
                "current_revision": sha_c1,
                "commit_message": "feat: c1\n\nBug: 1\nTest: unit\n",
                "diff_text": (
                    "--- a/BUILD.bazel\n+++ b/BUILD.bazel\n@@ -1 +1 @@\n"
                    '+cc_library(name = "w", srcs = ["w.cc", "added_in_c2.cc"])\n'
                    "--- a/w.cc\n+++ b/w.cc\n@@ -1 +1 @@\n+#include \"w.h\"\n"
                ),
            }
            stage0_c1 = run_deterministic_stage0(manifest_c1, commit_file_provider=provider)
            self.assertTrue(
                any("added_in_c2.cc" in f["message"] for f in stage0_c1[0]["findings"])
            )
            ctx_c1 = build_enclosing_file_context(manifest_c1, commit_file_provider=provider)
            self.assertIn("c1_测试_🚀_é", ctx_c1)
            self.assertNotIn("c2_only", ctx_c1)

    def test_gate_v2_overflow_candidates_retained_as_blocking(self) -> None:
        from commands.harness.review_gate_v2 import (
            MAX_VERIFIER_CANDIDATES,
            apply_verifier_to_specialist_outputs,
            index_specialist_output_candidates,
        )

        findings = [
            {
                "file": "w.cc",
                "line": i + 1,
                "category": "concurrency",
                "severity": "blocking",
                "message": f"f{i}",
                "suggested_fix": "fix",
            }
            for i in range(MAX_VERIFIER_CANDIDATES + 2)
        ]
        outputs = [{"specialist": "concurrency-and-safety-auditor", "findings": findings}]
        indexed = index_specialist_output_candidates(outputs)
        self.assertEqual(len(indexed), MAX_VERIFIER_CANDIDATES)
        verified = apply_verifier_to_specialist_outputs(
            outputs,
            {
                "decisions": [
                    {"candidate_index": 0, "action": "drop", "reason": "fp"},
                    {
                        "candidate_index": MAX_VERIFIER_CANDIDATES,
                        "action": "drop",
                        "reason": "overflow",
                    },
                ]
            },
            indexed_candidates=indexed,
        )
        remaining_lines = [f["line"] for f in verified[0]["findings"]]
        self.assertNotIn(1, remaining_lines)
        self.assertIn(MAX_VERIFIER_CANDIDATES + 1, remaining_lines)
        self.assertIn(MAX_VERIFIER_CANDIDATES + 2, remaining_lines)

    def test_sibling_policy_hoisted_func_and_push_options_blocked(self) -> None:
        from core.actor_policy import ActorKind, ActorPolicy, StateGateMode

        _, repo_dir = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "sibling_policy_cache"
        human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN,
            can_mutate_remote=False,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        self._seed_clean_head_review_cache(
            repo_dir, cache_root, actor_policy=human)
        hoisted = (
            f'f() {{ git -C "{repo_dir}" push goog HEAD:refs/for/studio-main; }}; '
            f'git -C "{repo_dir}" commit --amend --no-edit && f'
        )
        v_hoist = evaluate_upload_command(
            hoisted, review_swarm_cache_root=cache_root, actor_policy=human
        )
        self.assertIsNotNone(v_hoist)
        self.assertFalse(v_hoist[0])  # type: ignore[index]
        self.assertIn("Cannot chain a HEAD-mutating command", v_hoist[1])  # type: ignore[index]

        bad_opt = f'git -C "{repo_dir}" push goog HEAD:refs/for/studio-main%ready'
        v_opt = evaluate_upload_command(
            bad_opt, review_swarm_cache_root=cache_root, actor_policy=human
        )
        self.assertIsNotNone(v_opt)
        self.assertFalse(v_opt[0])  # type: ignore[index]

    def test_upload_gate_blocks_git_dir_multiproject_shortcircuit_and_printf_v(
        self,
    ) -> None:
        from core.actor_policy import ActorKind, ActorPolicy, StateGateMode

        ws_root, audited_proj = self._create_multi_project_repo_fixture()
        unaudited_proj = ws_root / "prebuilts" / "clean_proj"
        (unaudited_proj / "Unaudited.kt").write_text("class Unaudited\n", encoding="utf-8")
        subprocess.run(["git", "add", "Unaudited.kt"], cwd=str(unaudited_proj), check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "feat(proj): Add unaudited code\n\nBody.\n\nBug: 1\nTest: unit\nChange-Id: I7777777777abcdef1234567890abcdef12345678",
            ],
            cwd=str(unaudited_proj),
            env=GIT_TEST_ENV,
            check=True,
            capture_output=True,
        )
        cache_root = self.base_path / "bypass_regressions_cache"
        human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN,
            can_mutate_remote=False,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        self._seed_clean_head_review_cache(
            audited_proj, cache_root, actor_policy=human)
        auto_enf = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            can_mutate_remote=True,
            state_gate_mode=StateGateMode.ENFORCE,
        )

        for cmd in (
            f'git --git-dir="{unaudited_proj / ".git"}" push goog HEAD:refs/for/studio-main',
            f'GIT_DIR="{unaudited_proj / ".git"}" git push goog HEAD:refs/for/studio-main',
        ):
            v = evaluate_upload_command(
                cmd, review_swarm_cache_root=cache_root,
                default_cwd=audited_proj, actor_policy=human,
            )
            self.assertIsNotNone(v, msg=cmd)
            self.assertFalse(v[0], msg=cmd)  # type: ignore[index]

        for cmd in (
            f'repo upload --cbr -y "{audited_proj}" "{unaudited_proj}"',
            "repo upload --cbr -y platform/hardware/generic/goldfish",
        ):
            v = evaluate_upload_command(
                cmd, review_swarm_cache_root=cache_root,
                default_cwd=audited_proj, actor_policy=human,
            )
            self.assertIsNotNone(v, msg=cmd)
            self.assertFalse(v[0], msg=cmd)  # type: ignore[index]

        v_sc = evaluate_upload_command(
            f'true || cd /d "{audited_proj}"; git push goog HEAD:refs/for/studio-main',
            review_swarm_cache_root=cache_root,
            default_cwd=unaudited_proj,
            actor_policy=human,
        )
        self.assertIsNotNone(v_sc)
        self.assertFalse(v_sc[0])  # type: ignore[index]

        v_dyn = evaluate_upload_command(
            f'emu-dev-cli gerrit upload --repo "{audited_proj}" -o "$OPT"',
            review_swarm_cache_root=cache_root,
            default_cwd=audited_proj,
            actor_policy=auto_enf,
        )
        self.assertIsNotNone(v_dyn)
        self.assertFalse(v_dyn[0])  # type: ignore[index]

        v_pf = evaluate_upload_command(
            f'printf -v GIT_SSH_COMMAND %s evil && git -C "{audited_proj}" push goog HEAD:refs/for/studio-main',
            review_swarm_cache_root=cache_root,
            default_cwd=audited_proj,
            actor_policy=human,
        )
        self.assertIsNotNone(v_pf)
        self.assertFalse(v_pf[0])  # type: ignore[index]
        ok_pf = evaluate_upload_command(
            f'printf -- "-v" && git -C "{audited_proj}" push goog HEAD:refs/for/studio-main',
            review_swarm_cache_root=cache_root,
            default_cwd=audited_proj,
            actor_policy=human,
        )
        self.assertTrue(ok_pf and ok_pf[0], msg=str(ok_pf))

    @staticmethod
    def _stage0_commit_findings(commit_message: str, *, dialect: str) -> list[dict]:
        outputs = run_deterministic_stage0({
            "target_type": "git_commit",
            "dialect": dialect,
            "commit_message": commit_message,
            "changed_files": [],
            "file_patches": {},
        })
        return [
            finding
            for entry in outputs
            for finding in entry.get("findings", [])
        ]

    def test_stage0_blocks_flag_trailer_in_studio_bracket(self) -> None:
        studio_flag_msg = (
            "[Pairing] Allow longer bracket summary in Studio repository\n\n"
            "Describe pairing update.\n\n"
            "Bug: 485291270\n"
            "Test: bazel test //tools/base/...\n"
            "Flag: EXEMPT bugfix\n"
        )
        findings = self._stage0_commit_findings(studio_flag_msg, dialect="studio_bracket")
        flag_hits = [f for f in findings if f.get("code") == "FORBIDDEN_COLON_TRAILER"]
        self.assertTrue(flag_hits, msg=findings)
        self.assertEqual(flag_hits[0]["severity"], "blocking")
        self.assertIn("Flag:", flag_hits[0]["message"])

    def test_stage0_blocks_restricted_codename_in_platform_dialect(self) -> None:
        codename = sample_restricted_codename()
        findings = self._stage0_commit_findings(
            f"[XR] Route {codename} bridge\n\nBody.\n\nBug: 1\nTest: unit\n",
            dialect="android_platform",
        )
        self.assertTrue(
            any(f.get("severity") == "blocking" for f in findings),
            msg=findings,
        )

    def test_stage0_blocks_universal_forbidden_trailers_across_dialects(self) -> None:
        for trailer in UNIVERSAL_FORBIDDEN_TRAILERS:
            for dialect in ("aemu_semantic", "studio_bracket", "android_platform"):
                with self.subTest(dialect=dialect, trailer=trailer):
                    base = (
                        "feat: Short title\n\nBody.\n\nBug: 1\nTest: unit\n"
                        if dialect == "aemu_semantic"
                        else "[Tag] Short title\n\nBody.\n\nBug: 1\nTest: unit\n"
                    )
                    hits = self._stage0_commit_findings(
                        f"{base}{trailer}\n", dialect=dialect
                    )
                    self.assertTrue(
                        any(f.get("severity") == "blocking" for f in hits),
                        msg=f"{dialect} failed to block {trailer}: {hits}",
                    )

    def test_resolve_manifest_commit_dialect_uses_live_cwd_for_git_commit(self) -> None:
        studio_repo = make_remote_git_dir(
            self.base_path / "studio-main" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        studio_flag_msg = (
            "[Pairing] Allow longer bracket summary in Studio repository\n\n"
            "Describe pairing update.\n\n"
            "Bug: 485291270\n"
            "Test: bazel test //tools/base/...\n"
            "Flag: EXEMPT bugfix\n"
        )
        with pushd(studio_repo):
            resolved_spec = resolve_manifest_commit_dialect(
                {"target_type": "git_commit", "project": "base"}, repo_dir="."
            )
            self.assertEqual(resolved_spec.dialect.value, "studio_bracket")
            stage0 = run_deterministic_stage0(
                {
                    "target_type": "git_commit",
                    "commit_message": studio_flag_msg,
                    "changed_files": [],
                    "file_patches": {},
                },
                repo_dir=".",
            )
            blocking = [
                f
                for entry in stage0
                for f in entry.get("findings", [])
                if f.get("severity") == "blocking"
            ]
            self.assertTrue(any("Flag:" in f.get("message", "") for f in blocking), msg=stage0)

    def test_resolve_manifest_commit_dialect_isolates_remote_gerrit_cl_from_cwd(self) -> None:
        studio_repo = make_remote_git_dir(
            self.base_path / "studio-main" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        with pushd(studio_repo):
            for default_dir in (".", "./", ".\\", ".//", "./.", ".\\."):
                with self.subTest(repo_dir=default_dir):
                    remote_spec = resolve_manifest_commit_dialect(
                        {
                            "target_type": "gerrit_cl",
                            "project": "vendor/partner/unlisted",
                        },
                        repo_dir=default_dir,
                    )
                    self.assertEqual(remote_spec.dialect.value, "aemu_semantic")
            explicit_spec = resolve_manifest_commit_dialect({
                "target_type": "gerrit_cl",
                "project": "vendor/partner/unlisted",
                "repo_dir": str(studio_repo),
            })
            self.assertEqual(explicit_spec.dialect.value, "studio_bracket")

            from commands.harness import review_gate_v2

            for rooted in ("/.", "/./"):
                with self.subTest(rooted_repo_dir=rooted):
                    with mock.patch(
                        "commands.harness.review_gate_v2.resolve_dialect_input",
                        wraps=review_gate_v2.resolve_dialect_input,
                    ) as spy:
                        resolve_manifest_commit_dialect(
                            {
                                "target_type": "gerrit_cl",
                                "project": "vendor/partner/unlisted",
                            },
                            repo_dir=rooted,
                        )
                        self.assertEqual(spy.call_args.kwargs["repo_root"], rooted)

    def test_resolve_manifest_commit_dialect_blank_override_and_invalid_type(self) -> None:
        ws_spec = resolve_manifest_commit_dialect({
            "commit_dialect": "   ",
            "dialect": "studio_bracket",
        })
        self.assertEqual(ws_spec.dialect.value, "studio_bracket")
        with self.assertRaises(TypeError):
            resolve_manifest_commit_dialect({"commit_dialect": 123})
        with self.assertRaises(ValueError):
            resolve_manifest_commit_dialect({
                "target_type": "gerrit_cl",
                "repo_dir": "~nosuchuser_999",
            })

    def test_resolve_manifest_commit_dialect_ignores_folder_basename_and_branch(self) -> None:
        aemu_repo = make_remote_git_dir(
            self.base_path / "system",
            "sso://googleplex-android/platform/hardware/google/aemu",
            branch="studio-main",
        )
        aemu_spec = resolve_manifest_commit_dialect(
            {"target_type": "git_commit", "project": "system", "branch": "studio-main"},
            repo_dir=str(aemu_repo),
        )
        self.assertEqual(aemu_spec.dialect.value, "aemu_semantic")

    def test_auditor_prompt_embeds_resolved_dialect_guidance_and_template_export(self) -> None:
        studio_repo = make_remote_git_dir(
            self.base_path / "studio-main" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        prompts_studio = build_specialist_prompts({
            "target_type": "gerrit_cl",
            "target_id": "ag/1",
            "project": "platform/tools/base",
            "branch": "studio-main",
            "repo_dir": str(studio_repo),
            "commit_message": "[UI] Fix layout\n\nBody.\n\nBug: 1\nTest: unit\n",
            "changed_files": ["Foo.kt"],
            "file_patches": {},
        })
        auditor_prompt = next(
            p["prompt"] for p in prompts_studio if p["name"] == "commit-and-bug-auditor"
        )
        self.assertIn("studio_bracket", auditor_prompt)
        self.assertIn("Flag:", auditor_prompt)
        self.assertIn("WORKFLOW_SCRIPT_TEMPLATE", review_swarm.__all__)
        self.assertIn("REVIEW_SWARM_SUBDIR", review_swarm.__all__)
        self.assertFalse(hasattr(review_swarm, "load_iteration_history"))
        self.assertFalse(hasattr(review_swarm, "load_recent_swarm_metrics"))

        from commands.harness import review_gate_v2, review_swarm_template
        from commands.harness.review_swarm import format_commit_auditor_guidance
        from lib.commit_dialects import (
            CommitDialect,
            DIALECT_SPECS,
            DialectSpec,
            UNIVERSAL_FORBIDDEN_EQ_TRAILERS,
        )

        self.assertFalse(hasattr(review_gate_v2, "format_commit_auditor_guidance"))
        self.assertIs(
            format_commit_auditor_guidance,
            review_swarm_template.format_commit_auditor_guidance,
        )
        self.assertIn("format_commit_auditor_guidance", review_swarm.__all__)
        self.assertIn("format_commit_auditor_guidance", review_swarm_template.__all__)
        self.assertIn("COMMIT_AUDITOR_FOCUS", review_swarm_template.__all__)

        commit_spec = next(
            s for s in review_swarm.REVIEW_SWARM_SPECIALISTS
            if s["name"] == "commit-and-bug-auditor"
        )
        self.assertEqual(
            commit_spec["focus"], review_swarm_template.COMMIT_AUDITOR_FOCUS
        )
        for member in CommitDialect:
            self.assertIn(f"`{member.value}`", commit_spec["focus"])
        for colon_key in DIALECT_SPECS[CommitDialect.STUDIO_BRACKET].forbidden_colon_trailers:
            self.assertIn(f"`{colon_key.title()}:`", commit_spec["focus"])
        for trailer in UNIVERSAL_FORBIDDEN_EQ_TRAILERS:
            self.assertIn(f"`{trailer}=`", commit_spec["focus"])
            self.assertEqual(auditor_prompt.count(f"`{trailer}=`"), 1, msg=trailer)

        base_spec = DIALECT_SPECS[CommitDialect.GENERIC]
        for trailers in (
            frozenset({"CUSTOM_TAG"}),
            UNIVERSAL_FORBIDDEN_EQ_TRAILERS | {"CUSTOM_TAG"},
        ):
            custom_spec = DialectSpec(
                dialect=base_spec.dialect,
                display_name="Custom",
                subject_format="freeform",
                preferred_subject_len=50,
                max_subject_len=72,
                max_line_len=72,
                forbidden_trailers=trailers,
            )
            guidance = format_commit_auditor_guidance(custom_spec)
            self.assertIn("`CUSTOM_TAG=`", guidance)
            self.assertNotIn("`TAG=`", guidance)
        default_guidance = format_commit_auditor_guidance(
            DIALECT_SPECS[CommitDialect.STUDIO_BRACKET]
        )
        for trailer in UNIVERSAL_FORBIDDEN_EQ_TRAILERS:
            self.assertNotIn(f"`{trailer}=`", default_guidance)

        from lib.commit_dialects import ALLOWED_SEMANTIC_TYPES

        expected_types = "|".join(ALLOWED_SEMANTIC_TYPES)
        for raw_types in ((), ("  ", "")):
            with self.subTest(allowed_types=raw_types):
                sem_spec = DialectSpec(
                    dialect=CommitDialect.AEMU_SEMANTIC,
                    display_name="Custom Semantic",
                    subject_format="semantic",
                    preferred_subject_len=50,
                    max_subject_len=50,
                    max_line_len=72,
                    allowed_types=raw_types,
                )
                sem_guidance = format_commit_auditor_guidance(sem_spec)
                self.assertIn(f"(allowed types: {expected_types})", sem_guidance)

    def test_prepare_review_swarm_bundle_persists_repo_dir_consistently(self) -> None:
        studio_repo = make_remote_git_dir(
            self.base_path / "bundle_studio" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        out_dir = self.base_path / "swarm_bundle_out"
        cache_root = self.base_path / "swarm_cache_root"
        preloaded = {
            "target_type": "git_commit",
            "target_id": "deadbeef1234",
            "project": "base",
            "branch": "studio-main",
            "subject": "[Pairing] Allow sixty character studio bracket subject title",
            "commit_message": (
                "[Pairing] Allow sixty character studio bracket subject title\n\n"
                "Provide pairing fix details.\n\n"
                "Bug: 485291270\nTest: bazel test //tools/base/...\n"
            ),
            "files": ["Foo.kt"],
            "changed_files": ["Foo.kt"],
            "changed_lines_by_file": {"Foo.kt": [1, 2, 3]},
            "file_patches": {"Foo.kt": "@@ -1,0 +1,3 @@\n+val a = 1\n+val b = 2\n+val c = 3\n"},
            "diff_text": "diff --git a/Foo.kt b/Foo.kt\n+val a = 1\n",
            "bug_ids": ["485291270"],
        }
        bundle = prepare_review_swarm_bundle(
            preloaded_target=preloaded,
            repo_dir=studio_repo,
            output_dir=out_dir,
            cache_root=cache_root,
            force_full=True,
        )
        self.assertNotEqual(bundle["risk_tier"], "stage0_blocked")
        manifest_doc = json.loads(Path(bundle["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest_doc.get("repo_dir"), str(studio_repo.resolve()))
        briefs = json.loads(Path(bundle["swarm_briefs_path"]).read_text(encoding="utf-8"))
        auditor = next(b for b in briefs if b["name"] == "commit-and-bug-auditor")
        self.assertIn("studio_bracket", auditor["brief"])
        self.assertIn("Flag:", auditor["brief"])
        self.assertIsInstance(review_swarm.WORKFLOW_SCRIPT_TEMPLATE, str)

    def test_stage0_multiple_commit_findings_survive_aggregation(self) -> None:
        bad_msg = "wip too long " + "x" * 62 + "."
        stage0_outputs = run_deterministic_stage0({
            "target_type": "git_commit",
            "dialect": "aemu_semantic",
            "commit_message": bad_msg,
            "changed_files": [],
            "file_patches": {},
        })
        raw_codes = {f["code"] for f in stage0_outputs[0]["findings"]}
        self.assertGreaterEqual(len(raw_codes), 5, msg=stage0_outputs)
        agg = filter_and_aggregate_findings(stage0_outputs, {})
        self.assertEqual(agg["dropped_duplicates"], 0)
        self.assertEqual(agg["total_findings"], len(stage0_outputs[0]["findings"]))
        kept_codes = {f["code"] for f in agg["findings"]}
        self.assertEqual(kept_codes, raw_codes)
        commit_comments = agg["gerrit_review_payload"]["comments"]["/COMMIT_MSG"]
        self.assertEqual(len(commit_comments), len(raw_codes))
        for finding in stage0_outputs[0]["findings"]:
            self.assertIn(finding["message"], agg["markdown_report"])

        codename = sample_restricted_codename()
        colocated_msg = (
            "[XR] Route link cleanly\n\n"
            "Describe update cleanly.\n\n"
            f"TAG={codename}\n"
            "Bug: 123\n"
            "Test: unit\n"
        )
        colocated_outputs = run_deterministic_stage0({
            "target_type": "git_commit",
            "dialect": "android_platform",
            "commit_message": colocated_msg,
            "changed_files": [],
            "file_patches": {},
        })
        colocated_agg = filter_and_aggregate_findings(colocated_outputs, {})
        colocated_codes = {f["code"] for f in colocated_agg["findings"]}
        self.assertEqual(colocated_codes, {"FORBIDDEN_TRAILER", "BANNED_CODENAME"})
        self.assertEqual(len({f["line"] for f in colocated_agg["findings"]}), 1)
        self.assertEqual(colocated_agg["blocking_count"], 2)
        self.assertEqual(colocated_agg["dropped_duplicates"], 0)
        self.assertTrue(
            all(
                c["unresolved"]
                for c in colocated_agg["gerrit_review_payload"]["comments"]["/COMMIT_MSG"]
            )
        )

        for label, oa_msg, expected_code in (
            (
                "misplaced",
                "feat(cli): Add helper\n\nBody.\n\n"
                "ORIGINAL_AUTHOR=joe_username\nBug: 123\nTest: unit\n",
                "MISPLACED_ORIGINAL_AUTHOR",
            ),
            (
                "empty",
                "feat(cli): Add helper\n\nBody.\n\n"
                "ORIGINAL_AUTHOR=\n\nBug: 123\nTest: unit\n",
                "INVALID_ORIGINAL_AUTHOR",
            ),
        ):
            with self.subTest(original_author_case=label):
                oa_out = run_deterministic_stage0({
                    "target_type": "git_commit",
                    "dialect": "aemu_semantic",
                    "commit_message": oa_msg,
                    "changed_files": [],
                    "file_patches": {},
                })
                oa_agg = filter_and_aggregate_findings(oa_out, {})
                self.assertEqual([f["code"] for f in oa_agg["findings"]], [expected_code])
                self.assertEqual(oa_agg["blocking_count"], 1)

        valid_oa_out = run_deterministic_stage0({
            "target_type": "git_commit",
            "dialect": "aemu_semantic",
            "commit_message": (
                "feat(cli): Add helper\n\nBody.\n\n"
                "ORIGINAL_AUTHOR=joe_username\n\nBug: 123\nTest: unit\n"
            ),
            "changed_files": [],
            "file_patches": {},
        })
        self.assertEqual(filter_and_aggregate_findings(valid_oa_out, {})["findings"], [])

        dup_agg = filter_and_aggregate_findings(
            [
                {
                    "specialist": "stage0-deterministic",
                    "findings": [
                        {
                            "file": "COMMIT_MSG",
                            "line": 5,
                            "category": "commit",
                            "code": "FORBIDDEN_TRAILER",
                            "severity": "warning",
                            "message": "Lower severity duplicate.",
                            "suggested_fix": "Remove trailer.",
                        },
                        {
                            "file": "COMMIT_MSG",
                            "line": 5,
                            "category": "commit",
                            "code": "FORBIDDEN_TRAILER",
                            "severity": "blocking",
                            "message": "Blocking duplicate wins.",
                            "suggested_fix": "Remove trailer.",
                        },
                    ],
                }
            ],
            {},
        )
        self.assertEqual(dup_agg["total_findings"], 1)
        self.assertEqual(dup_agg["dropped_duplicates"], 1)
        self.assertEqual(dup_agg["findings"][0]["severity"], "blocking")
        self.assertEqual(dup_agg["findings"][0]["code"], "FORBIDDEN_TRAILER")

    def test_format_commit_auditor_guidance_matches_dialect_specs(self) -> None:
        from commands.harness.review_swarm import format_commit_auditor_guidance
        from lib.commit_dialects import CommitDialect, DIALECT_SPECS

        platform_text = format_commit_auditor_guidance(
            DIALECT_SPECS[CommitDialect.ANDROID_PLATFORM]
        )
        self.assertIn("`[Subsystem] <Summary>`", platform_text)
        self.assertNotIn("`[Feature] <Summary>`", platform_text)
        self.assertIn("go/xr-banned-word", platform_text)

        studio_text = format_commit_auditor_guidance(
            DIALECT_SPECS[CommitDialect.STUDIO_BRACKET]
        )
        self.assertIn("`[Feature] <Summary>`", studio_text)
        self.assertIn("`Flag:`", studio_text)

        generic_text = format_commit_auditor_guidance(
            DIALECT_SPECS[CommitDialect.GENERIC]
        )
        self.assertIn("freeform summary line", generic_text)
        self.assertIn("optional body / `Bug:` / `Test:`", generic_text)
        self.assertIn("leading capitalization optional", generic_text)

        prompts = build_specialist_prompts({
            "target_type": "git_commit",
            "target_id": "abc123",
            "project": "platform/frameworks/base",
            "branch": "main",
            "commit_dialect": "android_platform",
            "commit_message": "[XR] Sync state\n\nBody.\n\nBug: 1\nTest: unit\n",
            "changed_files": ["Foo.cpp"],
            "changed_lines_by_file": {"Foo.cpp": [1]},
            "diff_text": "",
        })
        auditor = next(
            p["prompt"] for p in prompts if p["name"] == "commit-and-bug-auditor"
        )
        self.assertIn("`[Subsystem] <Summary>`", auditor)
        self.assertNotIn("`[Feature] <Summary>`", auditor)

        import dataclasses
        from commands.harness.review_swarm_template import format_commit_auditor_guidance
        from lib.commit_dialects import CommitDialect, DIALECT_SPECS, UNIVERSAL_FORBIDDEN_EQ_TRAILERS

        blank_trailer_spec = dataclasses.replace(
            DIALECT_SPECS[CommitDialect.AEMU_SEMANTIC],
            forbidden_trailers=UNIVERSAL_FORBIDDEN_EQ_TRAILERS | {"   "},
            forbidden_colon_trailers=frozenset({"   "}),
        )
        blank_guidance = format_commit_auditor_guidance(blank_trailer_spec)
        self.assertNotIn("forbid  trailer", blank_guidance)
        self.assertNotIn("Also reject", blank_guidance)

    def test_review_swarm_repo_dir_coercion_and_remote_cl_cwd_isolation(self) -> None:
        studio_repo = make_remote_git_dir(
            self.base_path / "spaced_parent " / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        prompts = build_specialist_prompts(
            {
                "target_type": "gerrit_cl",
                "target_id": "42",
                "project": "vendor/unknown",
                "branch": "main",
                "repo_dir": 123,
                "commit_message": "[UI] Fix layout\n\nBody.\n\nBug: 1\nTest: unit\n",
                "changed_files": ["Foo.kt"],
                "changed_lines_by_file": {"Foo.kt": [1]},
                "diff_text": "",
            },
            repo_dir=studio_repo,
        )
        auditor_prompt = next(
            p["prompt"] for p in prompts if p["name"] == "commit-and-bug-auditor"
        )
        self.assertIn("`studio_bracket`", auditor_prompt)

        out_dir = self.base_path / "remote_cl_bundle_out"
        cache_root = self.base_path / "remote_cl_cache_root"
        preloaded = {
            "target_type": "gerrit_cl",
            "target_id": "42",
            "current_revision": "rev1",
            "project": "vendor/unknown",
            "branch": "main",
            "subject": "feat: Add helper",
            "commit_message": "feat: Add helper\n\nExplain why.\n\nBug: 1\nTest: unit\n",
            "files": ["Foo.cpp"],
            "changed_files": ["Foo.cpp"],
            "changed_lines_by_file": {"Foo.cpp": [1]},
            "diff_text": "diff --git a/Foo.cpp b/Foo.cpp\n+int x = 1;\n",
            "bug_ids": ["1"],
        }
        bundle = prepare_review_swarm_bundle(
            preloaded_target=preloaded,
            repo_dir=Path("."),
            output_dir=out_dir,
            cache_root=cache_root,
            force_full=True,
        )
        manifest_doc = json.loads(Path(bundle["manifest_path"]).read_text(encoding="utf-8"))
        self.assertNotIn("repo_dir", manifest_doc)

        trailing_repo = make_remote_git_dir(
            self.base_path / "studio_spaced ",
            "https://android.googlesource.com/platform/tools/base",
        )
        out_ws = self.base_path / "remote_ws_out"
        ws_bundle = prepare_review_swarm_bundle(
            preloaded_target=dict(preloaded, target_id="43"),
            repo_dir=trailing_repo,
            output_dir=out_ws,
            cache_root=cache_root,
            force_full=True,
        )
        ws_manifest = json.loads(
            Path(ws_bundle["manifest_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(
            ws_manifest.get("repo_dir"), os.fspath(trailing_repo.resolve())
        )
        ws_briefs = json.loads(
            Path(ws_bundle["swarm_briefs_path"]).read_text(encoding="utf-8")
        )
        ws_auditor = next(
            b for b in ws_briefs if b["name"] == "commit-and-bug-auditor"
        )
        self.assertIn("`studio_bracket`", ws_auditor["brief"])

        self.assertIsInstance(ws_manifest["repo_dir"], str)
        self.assertTrue(ws_manifest["repo_dir"].endswith(" "))
        self.assertEqual(
            resolve_manifest_commit_dialect(ws_manifest).dialect.value,
            "studio_bracket",
        )
        reloaded_prompts = build_specialist_prompts(ws_manifest)
        reloaded_auditor = next(
            p["prompt"] for p in reloaded_prompts if p["name"] == "commit-and-bug-auditor"
        )
        self.assertIn("`studio_bracket`", reloaded_auditor)
        reloaded_stage0 = run_deterministic_stage0({
            **ws_manifest,
            "commit_message": (
                "[UI] Fix layout\n\nBody.\n\nBug: 1\nTest: unit\nFlag: EXEMPT\n"
            ),
        })
        self.assertTrue(
            any(
                "Flag:" in f.get("message", "")
                for entry in reloaded_stage0
                for f in entry.get("findings", [])
            ),
            msg=reloaded_stage0,
        )

        ws_prompts = build_specialist_prompts({
            **preloaded,
            "repo_dir": trailing_repo,
        })
        ws_prompt = next(
            p["prompt"] for p in ws_prompts if p["name"] == "commit-and-bug-auditor"
        )
        self.assertIn("`studio_bracket`", ws_prompt)

        for label, blank_val in (("pathlike", Path("   ")), ("str", "   ")):
            with self.subTest(blank_repo_dir=label):
                blank_out = self.base_path / f"blank_{label}_out"
                blank_bundle = prepare_review_swarm_bundle(
                    preloaded_target=dict(
                        preloaded, target_id=f"44_{label}", repo_dir=blank_val
                    ),
                    output_dir=blank_out,
                    cache_root=cache_root,
                    force_full=True,
                )
                blank_manifest = json.loads(
                    Path(blank_bundle["manifest_path"]).read_text(encoding="utf-8")
                )
                self.assertNotIn("repo_dir", blank_manifest)

    def test_prepare_review_swarm_bundle_anchors_relative_repo_dir_for_later_cwd(
        self,
    ) -> None:
        studio_base = make_remote_git_dir(
            self.base_path / "rel_studio" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        sibling_dir = self.base_path / "rel_studio" / "tools" / "other"
        unrelated_cwd = self.base_path / "unrelated_cwd"
        sibling_dir.mkdir(parents=True)
        unrelated_cwd.mkdir(parents=True)
        cache_root = self.base_path / "rel_swarm_cache"
        base_remote = {
            "target_type": "gerrit_cl",
            "target_id": "55",
            "current_revision": "rev1",
            "project": "vendor/unknown",
            "branch": "main",
            "subject": "[UI] Fix layout",
            "commit_message": (
                "[UI] Fix layout\n\nExplain why.\n\nBug: 1\nTest: unit\n"
            ),
            "files": ["Foo.kt"],
            "changed_files": ["Foo.kt"],
            "changed_lines_by_file": {"Foo.kt": [1]},
            "diff_text": "diff --git a/Foo.kt b/Foo.kt\n+val x = 1\n",
            "bug_ids": ["1"],
        }

        cases = (
            ("arg_str", base_remote, "../base"),
            ("arg_path", base_remote, Path("../base")),
            ("manifest_str", {**base_remote, "repo_dir": "../base"}, None),
            ("manifest_path", {**base_remote, "repo_dir": Path("../base")}, None),
        )
        for label, preloaded, repo_arg in cases:
            with self.subTest(case=label):
                out_dir = self.base_path / f"rel_out_{label}"
                with pushd(sibling_dir):
                    bundle = prepare_review_swarm_bundle(
                        preloaded_target=dict(preloaded, target_id=f"55_{label}"),
                        repo_dir=repo_arg,
                        output_dir=out_dir,
                        cache_root=cache_root,
                        force_full=True,
                    )
                manifest_doc = json.loads(
                    Path(bundle["manifest_path"]).read_text(encoding="utf-8")
                )
                persisted = manifest_doc.get("repo_dir")
                self.assertIsInstance(persisted, str)
                self.assertTrue(Path(persisted).is_absolute(), msg=persisted)
                self.assertEqual(persisted, os.fspath(studio_base.resolve()))

                with pushd(unrelated_cwd):
                    self.assertEqual(
                        resolve_manifest_commit_dialect(manifest_doc).dialect.value,
                        "studio_bracket",
                    )
                    reloaded_prompts = build_specialist_prompts(manifest_doc)
                    auditor = next(
                        p["prompt"]
                        for p in reloaded_prompts
                        if p["name"] == "commit-and-bug-auditor"
                    )
                    self.assertIn("`studio_bracket`", auditor)

        for label, cur_form in (("dot_str", "."), ("dotslash_str", "./"), ("dot_path", Path("."))):
            with self.subTest(isolated=label):
                out_iso = self.base_path / f"rel_iso_{label}"
                with pushd(studio_base):
                    bundle = prepare_review_swarm_bundle(
                        preloaded_target=dict(base_remote, target_id=f"56_{label}"),
                        repo_dir=cur_form,
                        output_dir=out_iso,
                        cache_root=cache_root,
                        force_full=True,
                    )
                iso_doc = json.loads(
                    Path(bundle["manifest_path"]).read_text(encoding="utf-8")
                )
                self.assertNotIn("repo_dir", iso_doc)

        adt_dir = self.base_path / "rel_studio" / "tools" / "adt"
        adt_dir.mkdir(parents=True)
        run_dir = self.base_path / "symlink_run_dir"
        run_dir.mkdir(parents=True)
        (run_dir / "link").symlink_to(adt_dir)
        for label, preloaded, repo_arg in (
            ("symlink_arg", base_remote, "link/../base"),
            ("symlink_manifest", {**base_remote, "repo_dir": "link/../base"}, None),
        ):
            with self.subTest(case=label):
                out_sym = self.base_path / f"sym_out_{label}"
                with pushd(run_dir):
                    sym_bundle = prepare_review_swarm_bundle(
                        preloaded_target=dict(preloaded, target_id=f"57_{label}"),
                        repo_dir=repo_arg,
                        output_dir=out_sym,
                        cache_root=cache_root,
                        force_full=True,
                    )
                sym_doc = json.loads(
                    Path(sym_bundle["manifest_path"]).read_text(encoding="utf-8")
                )
                self.assertEqual(sym_doc.get("repo_dir"), os.fspath(studio_base.resolve()))
                with pushd(unrelated_cwd):
                    self.assertEqual(
                        resolve_manifest_commit_dialect(sym_doc).dialect.value,
                        "studio_bracket",
                    )

        local_preloaded = {
            **base_remote,
            "target_type": "git_commit",
            "target_id": "deadbeef58",
            "project": "base",
        }
        out_local = self.base_path / "local_cwd_anchor_out"
        with pushd(studio_base):
            local_bundle = prepare_review_swarm_bundle(
                preloaded_target=local_preloaded,
                repo_dir=None,
                output_dir=out_local,
                cache_root=cache_root,
                force_full=True,
            )
        local_doc = json.loads(
            Path(local_bundle["manifest_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(local_doc.get("repo_dir"), os.fspath(studio_base.resolve()))
        with pushd(unrelated_cwd):
            self.assertEqual(
                resolve_manifest_commit_dialect(local_doc).dialect.value,
                "studio_bracket",
            )

        for bad_repo in ("~nosuchuser_999_xyz", "/tmp/bad\x00repo"):
            with self.subTest(bad_repo=bad_repo):
                with self.assertRaises(ValueError):
                    prepare_review_swarm_bundle(
                        commit="HEAD",
                        repo_dir=bad_repo,
                        cache_root=cache_root,
                    )

    def test_stage0_drops_unused_dialect_and_sorts_case_insensitively(self) -> None:
        stage0_outputs = run_deterministic_stage0({
            "target_type": "git_commit",
            "dialect": "aemu_semantic",
            "commit_message": "bad subject",
            "changed_files": [],
            "file_patches": {},
        })
        self.assertTrue(stage0_outputs[0]["findings"])
        for finding in stage0_outputs[0]["findings"]:
            self.assertNotIn("dialect", finding)

        agg = filter_and_aggregate_findings(
            [
                {
                    "specialist": "stage0-deterministic",
                    "findings": [
                        {
                            "file": "COMMIT_MSG",
                            "line": 1,
                            "category": "Commit",
                            "code": "Z_CODE",
                            "severity": "warning",
                            "message": "Late alphabetically.",
                            "suggested_fix": "Fix Z.",
                        },
                        {
                            "file": "COMMIT_MSG",
                            "line": 1,
                            "category": "commit",
                            "code": "b_code",
                            "severity": "warning",
                            "message": "Early alphabetically.",
                            "suggested_fix": "Fix b.",
                        },
                        {
                            "file": "COMMIT_MSG",
                            "line": 1,
                            "category": "COMMIT",
                            "code": "B_CODE",
                            "severity": "blocking",
                            "message": "Mixed-case duplicate wins.",
                            "suggested_fix": "Fix B.",
                        },
                    ],
                }
            ],
            {},
        )
        self.assertEqual(agg["dropped_duplicates"], 1)
        self.assertEqual([f["code"] for f in agg["findings"]], ["B_CODE", "Z_CODE"])
        self.assertEqual(agg["findings"][0]["severity"], "blocking")

    def _init_committed_studio_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=str(path), check=True, capture_output=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://android.googlesource.com/platform/tools/base"],
            cwd=str(path),
            check=True,
            capture_output=True,
        )
        (path / "Foo.kt").write_text("class Foo\n", encoding="utf-8")
        subprocess.run(["git", "add", "Foo.kt"], cwd=str(path), check=True, capture_output=True)
        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "[Pairing] Add local studio file with sixty-char subject ok\n\n"
                "Body explaining the local commit.\n\n"
                "Bug: 485291270\nTest: bazel test //tools/base/...\n",
            ],
            cwd=str(path),
            env=GIT_TEST_ENV,
            check=True,
            capture_output=True,
        )
        return path

    def test_prepare_review_swarm_bundle_coerces_str_repo_dir_without_preloaded_target(
        self,
    ) -> None:
        local_repo = self._init_committed_studio_repo(
            self.base_path / "live_studio" / "tools" / "base"
        )
        spaced_repo = self._init_committed_studio_repo(
            self.base_path / "live_studio_spaced "
        )
        unicode_repo = self._init_committed_studio_repo(
            self.base_path / "répo 日本 "
        )
        cache_root = self.base_path / "live_swarm_cache"

        for label, raw_repo, expected_dir in (
            ("str", str(local_repo), local_repo.resolve()),
            ("trailing_space_str", str(spaced_repo), spaced_repo.resolve()),
            ("trailing_space_path", spaced_repo, spaced_repo.resolve()),
            ("unicode_trailing_space_str", str(unicode_repo), unicode_repo.resolve()),
        ):
            with self.subTest(case=label):
                out_dir = self.base_path / f"live_out_{label}"
                bundle = prepare_review_swarm_bundle(
                    commit="HEAD",
                    repo_dir=raw_repo,
                    output_dir=out_dir,
                    cache_root=cache_root,
                    force_full=True,
                )
                self.assertEqual(bundle["target_type"], "git_commit")
                manifest_doc = json.loads(
                    Path(bundle["manifest_path"]).read_text(encoding="utf-8")
                )
                self.assertEqual(Path(manifest_doc["repo_dir"]).resolve(), expected_dir)
                self.assertEqual(
                    resolve_manifest_commit_dialect(manifest_doc).dialect.value,
                    "studio_bracket",
                )
                briefs = json.loads(
                    Path(bundle["swarm_briefs_path"]).read_text(encoding="utf-8")
                )
                auditor = next(
                    b for b in briefs if b["name"] == "commit-and-bug-auditor"
                )
                self.assertIn("`studio_bracket`", auditor["brief"])
                self.assertIn('dialect="studio_bracket"', auditor["brief"])

        fetched = review_swarm.fetch_git_commit_target("HEAD", repo_dir=spaced_repo)
        self.assertEqual(fetched["repo_dir"], str(spaced_repo.resolve()))
        reloaded = json.loads(json.dumps(fetched))
        self.assertEqual(
            resolve_manifest_commit_dialect(reloaded).dialect.value,
            "studio_bracket",
        )

        with pushd(local_repo):
            bad_repo: Any = 123
            for label, raw_repo in (("blank_str", "   "), ("non_path", bad_repo)):
                with self.subTest(case=label):
                    out_dir = self.base_path / f"live_out_{label}"
                    bundle = prepare_review_swarm_bundle(
                        commit="HEAD",
                        repo_dir=raw_repo,
                        output_dir=out_dir,
                        cache_root=cache_root,
                        force_full=True,
                    )
                    self.assertEqual(bundle["target_type"], "git_commit")
                    manifest_doc = json.loads(
                        Path(bundle["manifest_path"]).read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        Path(manifest_doc["repo_dir"]).resolve(),
                        local_repo.resolve(),
                    )

    def test_stage0_handles_compact_trailers_and_offsets_gerrit_commit_msg_lines(
        self,
    ) -> None:
        compact_msg = "feat: Add widget\n\nBody.\n\nBug:123\nTest:unit\n"
        stage0_clean = run_deterministic_stage0({
            "target_type": "git_commit",
            "dialect": "aemu_semantic",
            "commit_message": compact_msg,
            "changed_files": [],
            "file_patches": {},
        })
        self.assertEqual(stage0_clean[0]["findings"], [])

        compact_repo = self.base_path / "compact_trailer_repo"
        compact_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init"], cwd=str(compact_repo), check=True, capture_output=True)
        (compact_repo / "file.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "file.py"], cwd=str(compact_repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", compact_msg],
            cwd=str(compact_repo),
            env=GIT_TEST_ENV,
            check=True,
            capture_output=True,
        )
        bundle = prepare_review_swarm_bundle(
            commit="HEAD",
            repo_dir=compact_repo,
            output_dir=self.base_path / "compact_out",
            cache_root=self.base_path / "compact_cache",
            force_full=True,
        )
        self.assertEqual(bundle["target_type"], "git_commit")

        tagged_msg = (
            "feat: Add widget\n\n"
            "Line 3.\nLine 4.\nLine 5.\n\n"
            "TAG=agy\nBug: 123\nTest: unit\n"
        )
        stage0_tag = run_deterministic_stage0({
            "target_type": "git_commit",
            "dialect": "aemu_semantic",
            "commit_message": tagged_msg,
            "changed_files": [],
            "file_patches": {},
        })
        self.assertEqual(len(stage0_tag[0]["findings"]), 1)
        self.assertEqual(stage0_tag[0]["findings"][0]["line"], 7)

        agg = filter_and_aggregate_findings(stage0_tag, {})
        self.assertEqual(agg["findings"][0]["line"], 7)
        self.assertEqual(
            agg["gerrit_review_payload"]["comments"]["/COMMIT_MSG"][0]["line"],
            13,
        )
        agg_merge = filter_and_aggregate_findings(
            stage0_tag, {}, commit_msg_header_lines=7
        )
        self.assertEqual(
            agg_merge["gerrit_review_payload"]["comments"]["/COMMIT_MSG"][0]["line"],
            14,
        )
        agg_bare = filter_and_aggregate_findings(
            stage0_tag, {}, commit_msg_header_lines=0
        )
        self.assertEqual(
            agg_bare["gerrit_review_payload"]["comments"]["/COMMIT_MSG"][0]["line"],
            7,
        )

    def test_control_flow_auditor_uses_inherit_and_injects_qemu_parity_checks(
        self,
    ) -> None:
        qemu_diff = (
            "diff --git a/emulator/plugin/virtio-input-android/kbd.c "
            "b/emulator/plugin/virtio-input-android/kbd.c\n"
            "--- a/emulator/plugin/virtio-input-android/kbd.c\n"
            "+++ b/emulator/plugin/virtio-input-android/kbd.c\n"
            "@@ -1,0 +1,4 @@\n"
            "+.parent = TYPE_VIRTIO_INPUT,\n"
            "+virtio_input_add_config(vinput, &led_cfg);\n"
            "+virtio_input_send(vinput, &ev);\n"
            "+virtio_instance_init_common(obj, &dev->vdev, sizeof(dev->vdev), TYPE_KBD);\n"
        )
        prompts = build_specialist_prompts({
            "target_type": "gerrit_cl",
            "target_id": "44266730",
            "project": "platform/hardware/generic/goldfish",
            "branch": "studio-main",
            "commit_message": "feat(input): Add virtio-input-android keyboard\n\nBug: 579938502\n",
            "bug_ids": ["579938502"],
            "risk_tier": "full",
            "review_scope": "full",
            "diff_text": qemu_diff,
            "changed_lines_by_file": {
                "emulator/plugin/virtio-input-android/kbd.c": [1, 2, 3, 4]
            },
        })
        by_name = {p["name"]: p for p in prompts}
        self.assertEqual(by_name["control-flow-auditor"]["model"], "inherit")
        cf_prompt = by_name["control-flow-auditor"]["prompt"]
        self.assertIn("qemu-virtio-capability-parity", cf_prompt)
        self.assertIn("qemu-host-inject-lifecycle", cf_prompt)
        self.assertIn("qemu-vmstate-snapshot-compat", cf_prompt)
        dup_prompt = by_name["duplication-and-reuse-auditor"]["prompt"]
        self.assertIn("qemu-virtio-qom-base-reuse", dup_prompt)
        self.assertIn("TYPE_VIRTIO_INPUT_HID", dup_prompt)

    def test_review_verdict_filename_routing_by_actor_policy(self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        for label, policy, expected_file, stale_file in (
            (
                "human_advisory",
                ActorPolicy.for_testing(
                    actor_kind=ActorKind.HUMAN,
                    state_gate_mode=StateGateMode.ADVISORY,
                ),
                "local_review_verdict.json",
                "gerrit_review_payload.json",
            ),
            (
                "human_enforce",
                ActorPolicy.for_testing(
                    actor_kind=ActorKind.HUMAN,
                    state_gate_mode=StateGateMode.ENFORCE,
                ),
                "local_review_verdict.json",
                "gerrit_review_payload.json",
            ),
            (
                "auto_enforce",
                ActorPolicy.for_testing(
                    actor_kind=ActorKind.AUTONOMOUS_AGENT,
                    state_gate_mode=StateGateMode.ENFORCE,
                ),
                "gerrit_review_payload.json",
                "local_review_verdict.json",
            ),
        ):
            with self.subTest(label=label):
                cache_root = self.base_path / f"verdict_cache_{label}"
                out_dir = self.base_path / f"verdict_out_{label}"
                raw_file = self.base_path / f"raw_{label}.json"
                raw_file.write_text("[]", encoding="utf-8")
                res = run_harness_review_swarm(
                    argparse.Namespace(
                        target=None,
                        cl=None,
                        commit="HEAD",
                        mode="workflow",
                        repo=str(repo_dir),
                        output_dir=str(out_dir),
                        aggregate_from=str(raw_file),
                        full=True,
                        json=True,
                    ),
                    render_output=False,
                    actor_policy=policy,
                )
                self.assertEqual(res.get("verdict_filename"), expected_file)
                self.assertTrue((out_dir / expected_file).is_file())
                self.assertFalse((out_dir / stale_file).is_file())

                # Upload gate accepts only the ActorPolicy-matched verdict file.
                first = evaluate_upload_command(
                    f'cd "{repo_dir}" && repo upload --cbr -y .',
                    review_swarm_cache_root=cache_root,
                    actor_policy=policy,
                )
                self.assertFalse(first[0])  # type: ignore[index]
                head_dir = next(p for p in cache_root.iterdir() if p.is_dir())
                (head_dir / stale_file).write_text(
                    json.dumps({
                        "notify": "OWNER",
                        "comments": {}
                    }),
                    encoding="utf-8",
                )
                self.assertFalse(
                    evaluate_upload_command(
                        f'cd "{repo_dir}" && repo upload --cbr -y .',
                        review_swarm_cache_root=cache_root,
                        actor_policy=policy,
                    )[0]  # type: ignore[index]
                )
                (head_dir / expected_file).write_text(
                    json.dumps({
                        "notify": "OWNER",
                        "comments": {}
                    }),
                    encoding="utf-8",
                )
                self.assertTrue(
                    evaluate_upload_command(
                        f'cd "{repo_dir}" && repo upload --cbr -y .',
                        review_swarm_cache_root=cache_root,
                        actor_policy=policy,
                    )[0]  # type: ignore[index]
                )

        # Stage-0 fast path (zero code lines) under HUMAN emits zero gerrit_review_payload.json.
        stage0_out = self.base_path / "stage0_human_out"
        docs_manifest = {
            "target_type":
            "git_commit",
            "target_id":
            "abc1234",
            "subject":
            "docs: Update README",
            "files": ["README.md"],
            "changed_lines_by_file": {
                "README.md": [1]
            },
            "diff_text":
            "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n+doc\n",
            "bug_ids": [],
            "commit_msg_text":
            "docs: Update README\n\nBody.\n\nBug: N/A\nTest: unit\n",
        }
        prepare_review_swarm_bundle(
            preloaded_target=docs_manifest,
            output_dir=stage0_out,
            cache_root=self.base_path / "stage0_human_cache",
            actor_policy=ActorPolicy.for_testing(
                actor_kind=ActorKind.HUMAN,
                state_gate_mode=StateGateMode.ENFORCE,
            ),
        )
        self.assertTrue((stage0_out / "local_review_verdict.json").is_file())
        self.assertFalse((stage0_out / "gerrit_review_payload.json").is_file())

    def test_generated_workflow_script_honors_explicit_actor_policy_verdict_filename(
        self, ) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        for kind, expected_verdict in (
            (ActorKind.AUTONOMOUS_AGENT, "gerrit_review_payload.json"),
            (ActorKind.HUMAN, "local_review_verdict.json"),
        ):
            with self.subTest(kind=kind.value):
                out_dir = self.base_path / f"wf_script_{kind.value}"
                bundle = prepare_review_swarm_bundle(
                    commit="HEAD",
                    repo_dir=repo_dir,
                    output_dir=out_dir,
                    cache_root=self.base_path / f"wf_cache_{kind.value}",
                    actor_policy=ActorPolicy.for_testing(actor_kind=kind),
                )
                script_text = Path(
                    bundle["workflow_script_path"]).read_text(encoding="utf-8")
                self.assertEqual(bundle["verdict_filename"], expected_verdict)
                self.assertIn(f"verdict_filename={expected_verdict!r}",
                              script_text)

        default_out = self.base_path / "wf_script_default"
        default_bundle = prepare_review_swarm_bundle(
            commit="HEAD",
            repo_dir=repo_dir,
            output_dir=default_out,
            cache_root=self.base_path / "wf_cache_default",
        )
        default_script = Path(
            default_bundle["workflow_script_path"]).read_text(encoding="utf-8")
        self.assertIn(
            f"verdict_filename={resolve_expected_review_verdict_filename()!r}",
            default_script,
        )
        self.assertNotIn("resolve_expected_review_verdict_filename",
                         default_script)

    def test_prepare_review_swarm_bundle_blocks_gate_bypasses_under_enforce(
            self) -> None:
        from core.errors import ExecutionError

        _, repo_dir = self._create_multi_project_repo_fixture()
        cache_root = self.base_path / "bypass_enforce_cache"
        out_dir = self.base_path / "bypass_enforce_out"
        enforce_policy = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            can_mutate_remote=True,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        with mock.patch.dict(
                os.environ, {"AEMU_STAGE0_ONLY_MAX_CODE_LINES": "9999"}):
            with self.assertRaises(ExecutionError) as err_ctx:
                prepare_review_swarm_bundle(
                    commit="HEAD",
                    repo_dir=repo_dir,
                    output_dir=out_dir,
                    cache_root=cache_root,
                    actor_policy=enforce_policy,
                )
            self.assertEqual(err_ctx.exception.error_code,
                             "FORMAL_GATE_BYPASS_BLOCKED")
            err_res = run_harness_review_swarm(
                argparse.Namespace(
                    target="HEAD",
                    cl=None,
                    commit="HEAD",
                    mode="workflow",
                    repo=str(repo_dir),
                    output_dir=str(out_dir),
                    aggregate_from=None,
                    full=False,
                    json=True,
                ),
                render_output=False,
                actor_policy=enforce_policy,
            )
            self.assertEqual(err_res["status"], "error")
            self.assertIn("AEMU_STAGE0_ONLY_MAX_CODE_LINES=9999",
                          err_res["summary"])
        self.assertFalse((out_dir / "gerrit_review_payload.json").exists())
        self.assertFalse((out_dir / "local_review_verdict.json").exists())
        blocked = evaluate_upload_command(
            f'cd "{repo_dir}" && repo upload --cbr -y .',
            review_swarm_cache_root=cache_root,
            actor_policy=enforce_policy,
        )
        self.assertIsNotNone(blocked)
        self.assertFalse(blocked[0])  # type: ignore[index]

    def test_seed_clean_head_review_cache_respects_explicit_actor_policy(
            self) -> None:
        _, repo_dir = self._create_multi_project_repo_fixture()
        auto_host = ActorPolicy.for_testing(
            actor_kind=ActorKind.AUTONOMOUS_AGENT,
            can_mutate_remote=True,
            state_gate_mode=StateGateMode.ENFORCE,
        )
        human = ActorPolicy.for_testing(
            actor_kind=ActorKind.HUMAN,
            can_mutate_remote=False,
            state_gate_mode=StateGateMode.ADVISORY,
        )
        cache_root = self.base_path / "seeded_human_cache"
        with mock.patch("core.actor_policy.resolve_actor_policy",
                        return_value=auto_host):
            self._seed_clean_head_review_cache(
                repo_dir, cache_root, actor_policy=human)
        head_out_dir = next(p for p in cache_root.iterdir() if p.is_dir())
        self.assertTrue((head_out_dir / "local_review_verdict.json").is_file())
        self.assertFalse(
            (head_out_dir / "gerrit_review_payload.json").exists())
        verdict = evaluate_upload_command(
            f'cd "{repo_dir}" && repo upload --cbr -y .',
            review_swarm_cache_root=cache_root,
            actor_policy=human,
        )
        self.assertIsNotNone(verdict)
        self.assertTrue(verdict[0], msg=str(verdict))  # type: ignore[index]


if __name__ == "__main__":
    unittest.main()
