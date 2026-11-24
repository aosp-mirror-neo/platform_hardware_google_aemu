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
"""Dedicated unit tests for `commands.harness.mcp_server` commit-dialect tools."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from commands.harness import mcp_server
from commands.harness.mcp_server import (
    MCP_TOOLS_SCHEMA,
    execute_mcp_tool,
    handle_mcp_jsonrpc_request,
)
from lib.commit_dialects import CommitDialect, UNIVERSAL_FORBIDDEN_EQ_TRAILERS
from testlib.commit_fixtures import (
    UNIVERSAL_FORBIDDEN_TRAILERS,
    make_remote_git_dir,
    pushd,
    sample_restricted_codename,
)


class McpServerCommitDialectTest(unittest.TestCase):
    """Covers `aemu_validate_commit_message` and `aemu_prepare_review_swarm`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base_path = Path(self._tmp.name)

    def _make_studio_message_and_repo(self) -> tuple[str, str, Path]:
        cid = "I1234567890abcdef1234567890abcdef12345678"
        studio_msg = (
            "[Pairing] Allow sixty character Android Studio bracket subject\n\n"
            "Provide concise pairing flow background.\n\n"
            "Bug: 485291270\n"
            "Test: bazel test //tools/base/...\n"
            f"Change-Id: {cid}\n"
        )
        studio_repo = make_remote_git_dir(
            self.base_path / "mcp_studio" / "tools" / "base",
            "https://android.googlesource.com/platform/tools/base",
        )
        return cid, studio_msg, studio_repo

    def test_mcp_schema_derives_dialects_and_forbidden_trailers(self) -> None:
        schema = next(
            s for s in MCP_TOOLS_SCHEMA if s["name"] == "aemu_validate_commit_message"
        )
        props = schema["inputSchema"]["properties"]
        self.assertIn("workspace_dir", props)
        self.assertEqual(props["dialect"]["enum"], [d.value for d in CommitDialect])
        desc = schema["description"]
        for dialect in CommitDialect:
            self.assertIn(f"`{dialect.value}`", desc)
        for trailer in UNIVERSAL_FORBIDDEN_EQ_TRAILERS:
            self.assertIn(f"`{trailer}=`", desc)

        prep_schema = next(
            s for s in MCP_TOOLS_SCHEMA if s["name"] == "aemu_prepare_review_swarm"
        )
        self.assertIn("workspace_dir", prep_schema["inputSchema"]["properties"])
        module_doc = mcp_server.__doc__ or ""
        for entry in MCP_TOOLS_SCHEMA:
            self.assertIn(entry["name"], module_doc)

    def test_mcp_validate_commit_message_explicit_dialect(self) -> None:
        cid, studio_msg, _ = self._make_studio_message_and_repo()
        res = execute_mcp_tool(
            "aemu_validate_commit_message",
            {
                "message": studio_msg,
                "dialect": "studio_bracket",
                "expected_change_id": cid,
            },
        )
        self.assertTrue(res["valid"], msg=res)
        self.assertEqual(res["dialect"], "studio_bracket")
        self.assertEqual(res["source"], "explicit_dialect")
        self.assertEqual(res["warnings"], [])

    def test_mcp_validate_commit_message_rejects_flag_by_project_name(self) -> None:
        _, studio_msg, _ = self._make_studio_message_and_repo()
        res = execute_mcp_tool(
            "aemu_validate_commit_message",
            {
                "message": studio_msg + "Flag: EXEMPT bugfix\n",
                "project_name": "platform/tools/base",
            },
        )
        self.assertFalse(res["valid"])
        self.assertEqual(res["dialect"], "studio_bracket")
        self.assertTrue(any("Flag:" in e for e in res["errors"]), msg=res)

    def test_mcp_validate_commit_message_rel_path_and_codename(self) -> None:
        _, studio_msg, _ = self._make_studio_message_and_repo()
        res_rel = execute_mcp_tool(
            "aemu_validate_commit_message",
            {"message": studio_msg, "rel_path": "tools/base"},
        )
        self.assertTrue(res_rel["valid"], msg=res_rel)
        self.assertEqual(res_rel["dialect"], "studio_bracket")

        codename = sample_restricted_codename()
        bad_plat = execute_mcp_tool(
            "aemu_validate_commit_message",
            {
                "message": f"[XR] Bridge {codename} link\n\nBody.\n\nBug: 1\nTest: unit\n",
                "dialect": "android_platform",
            },
        )
        self.assertFalse(bad_plat["valid"])
        self.assertEqual(bad_plat["dialect"], "android_platform")

    def test_mcp_validate_commit_message_repo_dir_and_whitespace_fallback(self) -> None:
        _, studio_msg, studio_repo = self._make_studio_message_and_repo()
        by_repo = execute_mcp_tool(
            "aemu_validate_commit_message",
            {"message": studio_msg, "repo_dir": str(studio_repo)},
        )
        self.assertTrue(by_repo["valid"], msg=by_repo)
        self.assertEqual(by_repo["dialect"], "studio_bracket")

        by_blank_dialect = execute_mcp_tool(
            "aemu_validate_commit_message",
            {"message": studio_msg, "dialect": "   ", "repo_dir": str(studio_repo)},
        )
        self.assertTrue(by_blank_dialect["valid"], msg=by_blank_dialect)
        self.assertEqual(by_blank_dialect["dialect"], "studio_bracket")

        by_ws = execute_mcp_tool(
            "aemu_validate_commit_message",
            {"message": studio_msg, "repo_dir": "   ", "workspace_dir": str(studio_repo)},
        )
        self.assertTrue(by_ws["valid"], msg=by_ws)
        self.assertEqual(by_ws["dialect"], "studio_bracket")

        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(studio_repo)}, clear=False):
            for extra in ({}, {"repo_dir": "   "}, {"repo_dir": "\t", "workspace_dir": "  "}):
                with self.subTest(extra=extra):
                    by_env = execute_mcp_tool(
                        "aemu_validate_commit_message",
                        {"message": studio_msg, **extra},
                    )
                    self.assertTrue(by_env["valid"], msg=by_env)
                    self.assertEqual(by_env["dialect"], "studio_bracket")

    def test_mcp_validate_commit_message_ignores_non_string_optional_args(self) -> None:
        _, studio_msg, studio_repo = self._make_studio_message_and_repo()
        res = execute_mcp_tool(
            "aemu_validate_commit_message",
            {
                "message": studio_msg,
                "repo_dir": str(studio_repo),
                "project_name": 123,
                "rel_path": ["bad"],
            },
        )
        self.assertTrue(res["valid"], msg=res)
        self.assertEqual(res["dialect"], "studio_bracket")

        with self.assertRaises(TypeError):
            execute_mcp_tool(
                "aemu_validate_commit_message",
                {"message": studio_msg, "dialect": 123},
            )

    def test_mcp_validate_commit_message_reports_soft_subject_warnings(self) -> None:
        subject_60 = "[XR] " + "Fix " + "a" * 51
        res = execute_mcp_tool(
            "aemu_validate_commit_message",
            {
                "message": f"{subject_60}\n\nBody context.\n\nBug: 1\nTest: unit\n",
                "dialect": "android_platform",
            },
        )
        self.assertTrue(res["valid"], msg=res)
        self.assertTrue(res["warnings"], msg=res)

    def test_mcp_validate_commit_message_requires_change_id_and_rejects_trailers(self) -> None:
        cid, studio_msg, _ = self._make_studio_message_and_repo()
        no_cid_msg = studio_msg.replace(f"Change-Id: {cid}\n", "")
        missing_cid = execute_mcp_tool(
            "aemu_validate_commit_message",
            {"message": no_cid_msg, "dialect": "studio_bracket", "require_change_id": True},
        )
        self.assertFalse(missing_cid["valid"])

        for trailer in UNIVERSAL_FORBIDDEN_TRAILERS:
            with self.subTest(trailer=trailer):
                bad_t = execute_mcp_tool(
                    "aemu_validate_commit_message",
                    {"message": f"{studio_msg}{trailer}\n", "dialect": "studio_bracket"},
                )
                self.assertFalse(bad_t["valid"], msg=f"Expected failure for {trailer}")

    def test_mcp_validate_commit_message_returns_jsonrpc_error_for_unknown_dialect(self) -> None:
        _, studio_msg, _ = self._make_studio_message_and_repo()
        for label, args in (
            ("unknown_dialect", {"message": studio_msg, "dialect": "bogus_dialect"}),
            ("bad_tilde_user", {"message": studio_msg, "repo_dir": "~nosuchuser_999"}),
            ("non_string_dialect", {"message": studio_msg, "dialect": 42}),
        ):
            with self.subTest(case=label):
                rpc_err = handle_mcp_jsonrpc_request({
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "aemu_validate_commit_message",
                        "arguments": args,
                    },
                })
                self.assertIsNotNone(rpc_err)
                assert rpc_err is not None
                self.assertTrue(rpc_err["result"]["isError"])

        with self.assertRaises(ValueError):
            execute_mcp_tool(
                "aemu_validate_commit_message",
                {"message": studio_msg, "repo_dir": "~nosuchuser_999"},
            )

    def test_mcp_explicit_dialect_does_not_fail_on_bad_env_workspace_dir(self) -> None:
        _, studio_msg, _ = self._make_studio_message_and_repo()
        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": "~nosuchuser_999"}, clear=False):
            res = execute_mcp_tool(
                "aemu_validate_commit_message",
                {"message": studio_msg, "dialect": "studio_bracket"},
            )
            res_proj = execute_mcp_tool(
                "aemu_validate_commit_message",
                {"message": studio_msg, "project_name": "platform/tools/base"},
            )
        self.assertTrue(res["valid"], msg=res)
        self.assertEqual(res["source"], "explicit_dialect")
        self.assertTrue(res_proj["valid"], msg=res_proj)
        self.assertEqual(res_proj["source"], "explicit_project")

    def test_mcp_prepare_review_swarm_isolates_remote_cl_from_workspace_env(self) -> None:
        _, _, studio_repo = self._make_studio_message_and_repo()
        with mock.patch(
            "commands.harness.mcp_server.prepare_review_swarm_bundle",
            return_value={"status": "ok"},
        ) as mock_prep:
            with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(studio_repo)}, clear=False):
                execute_mcp_tool("aemu_prepare_review_swarm", {"target": "ag/42"})
                self.assertIsNone(mock_prep.call_args.kwargs["repo_dir"])

                execute_mcp_tool("aemu_prepare_review_swarm", {"target": "HEAD"})
                self.assertEqual(mock_prep.call_args.kwargs["repo_dir"], studio_repo)

                execute_mcp_tool(
                    "aemu_prepare_review_swarm",
                    {"target": "ag/42", "repo_dir": str(studio_repo)},
                )
                self.assertEqual(mock_prep.call_args.kwargs["repo_dir"], studio_repo)

                execute_mcp_tool(
                    "aemu_prepare_review_swarm",
                    {"target": "ag/42", "workspace_dir": str(studio_repo)},
                )
                self.assertEqual(mock_prep.call_args.kwargs["repo_dir"], studio_repo)

    def test_mcp_validate_commit_message_isolates_explicit_identity_from_workspace_env(
        self,
    ) -> None:
        _, studio_msg, studio_repo = self._make_studio_message_and_repo()
        aemu_msg = "feat: Add helper\n\nExplain why.\n\nBug: 1\nTest: unit\n"

        # Unrecognized project_name/rel_path without repo_dir/workspace_dir MUST NOT
        # leak ambient WORKSPACE_DIR (neither valid studio_bracket nor bad ~user).
        for env_val in (str(studio_repo), "~nosuchuser_999"):
            with mock.patch.dict(os.environ, {"WORKSPACE_DIR": env_val}, clear=False):
                for label, extra in (
                    ("unrecognized_project", {"project_name": "vendor/custom/unlisted"}),
                    ("unrecognized_rel_path", {"rel_path": "vendor/custom/unlisted"}),
                    (
                        "unrecognized_project_with_blank_repo",
                        {"project_name": "vendor/custom/unlisted", "repo_dir": "  ", "workspace_dir": "\t"},
                    ),
                ):
                    with self.subTest(env=env_val, case=label):
                        res = execute_mcp_tool(
                            "aemu_validate_commit_message",
                            {"message": aemu_msg, **extra},
                        )
                        self.assertTrue(res["valid"], msg=res)
                        self.assertEqual(res["dialect"], "aemu_semantic")
                        self.assertEqual(res["source"], "default")

                # Unrecognized project_name + recognized rel_path resolves via rel_path.
                res_rel = execute_mcp_tool(
                    "aemu_validate_commit_message",
                    {
                        "message": studio_msg,
                        "project_name": "vendor/custom/unlisted",
                        "rel_path": "tools/base",
                    },
                )
                self.assertTrue(res_rel["valid"], msg=res_rel)
                self.assertEqual(res_rel["dialect"], "studio_bracket")
                self.assertEqual(res_rel["source"], "explicit_rel_path")

                # Recognized project_name overrides rel_path.
                res_proj = execute_mcp_tool(
                    "aemu_validate_commit_message",
                    {
                        "message": aemu_msg,
                        "project_name": "platform/hardware/google/aemu",
                        "rel_path": "tools/base",
                    },
                )
                self.assertTrue(res_proj["valid"], msg=res_proj)
                self.assertEqual(res_proj["dialect"], "aemu_semantic")
                self.assertEqual(res_proj["source"], "explicit_project")

        # Explicit repo_dir / workspace_dir still falls through for unrecognized identity.
        for key in ("repo_dir", "workspace_dir"):
            with self.subTest(explicit_key=key):
                res_exp = execute_mcp_tool(
                    "aemu_validate_commit_message",
                    {
                        "message": studio_msg,
                        "project_name": "vendor/custom/unlisted",
                        key: str(studio_repo),
                    },
                )
                self.assertTrue(res_exp["valid"], msg=res_exp)
                self.assertEqual(res_exp["dialect"], "studio_bracket")
                self.assertNotEqual(res_exp["source"], "default")

        with self.assertRaises(ValueError):
            execute_mcp_tool(
                "aemu_validate_commit_message",
                {
                    "message": aemu_msg,
                    "project_name": "vendor/custom/unlisted",
                    "repo_dir": "~nosuchuser_999",
                },
            )

        # Blank/non-string project_name and rel_path still fall back to WORKSPACE_DIR.
        with mock.patch.dict(os.environ, {"WORKSPACE_DIR": str(studio_repo)}, clear=False):
            for extra in (
                {"project_name": "   ", "rel_path": "\t"},
                {"project_name": 123, "rel_path": ["ignored"]},
            ):
                res_fb = execute_mcp_tool(
                    "aemu_validate_commit_message",
                    {"message": studio_msg, **extra},
                )
                self.assertTrue(res_fb["valid"], msg=res_fb)
                self.assertEqual(res_fb["dialect"], "studio_bracket")

    def test_mcp_validate_commit_message_strict_message_and_require_change_id_types(
        self,
    ) -> None:
        aemu_msg = "feat: Add helper\n\nExplain why.\n\nBug: 1\nTest: unit\n"
        # Valid bool / None values for require_change_id.
        for raw_req, expected_valid in ((None, True), (False, True), (True, False)):
            with self.subTest(require_change_id=raw_req):
                args: dict[str, object] = {"message": aemu_msg, "dialect": "aemu_semantic"}
                if raw_req is not None:
                    args["require_change_id"] = raw_req
                else:
                    args["require_change_id"] = None
                res = execute_mcp_tool("aemu_validate_commit_message", args)
                self.assertEqual(res["valid"], expected_valid, msg=res)

        # Non-bool require_change_id (including "false"/"0"/int) must fail closed.
        for bad_req in ("false", "true", "0", "1", 0, 1, 123, [], {}):
            with self.subTest(bad_require_change_id=bad_req):
                with self.assertRaises(TypeError):
                    execute_mcp_tool(
                        "aemu_validate_commit_message",
                        {
                            "message": aemu_msg,
                            "dialect": "aemu_semantic",
                            "require_change_id": bad_req,
                        },
                    )
                rpc = handle_mcp_jsonrpc_request({
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "aemu_validate_commit_message",
                        "arguments": {
                            "message": aemu_msg,
                            "dialect": "aemu_semantic",
                            "require_change_id": bad_req,
                        },
                    },
                })
                assert rpc is not None
                self.assertTrue(rpc["result"]["isError"], msg=rpc)

        # Missing/None message validates as empty; non-str message fails closed.
        empty_res = execute_mcp_tool("aemu_validate_commit_message", {"message": None})
        self.assertFalse(empty_res["valid"])
        for bad_msg in (123, False, True, ["feat: x"], {"text": "x"}):
            with self.subTest(bad_message=bad_msg):
                with self.assertRaises(TypeError):
                    execute_mcp_tool("aemu_validate_commit_message", {"message": bad_msg})
                rpc = handle_mcp_jsonrpc_request({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "aemu_validate_commit_message",
                        "arguments": {"message": bad_msg},
                    },
                })
                assert rpc is not None
                self.assertTrue(rpc["result"]["isError"], msg=rpc)

    def test_mcp_validate_commit_message_resolves_relative_non_git_repo_dir(self) -> None:
        _, studio_msg, _ = self._make_studio_message_and_repo()
        non_git_base = self.base_path / "non_git_studio" / "tools" / "base"
        non_git_sibling = self.base_path / "non_git_studio" / "tools" / "other"
        non_git_base.mkdir(parents=True)
        non_git_sibling.mkdir(parents=True)
        with pushd(non_git_base):
            res_dot = execute_mcp_tool(
                "aemu_validate_commit_message",
                {"message": studio_msg, "repo_dir": "."},
            )
            self.assertTrue(res_dot["valid"], msg=res_dot)
            self.assertEqual(res_dot["dialect"], "studio_bracket")
            self.assertEqual(res_dot["source"], "path_suffix")
        with pushd(non_git_sibling):
            res_rel = execute_mcp_tool(
                "aemu_validate_commit_message",
                {"message": studio_msg, "repo_dir": "../base"},
            )
            self.assertTrue(res_rel["valid"], msg=res_rel)
            self.assertEqual(res_rel["dialect"], "studio_bracket")
            self.assertEqual(res_rel["source"], "path_suffix")

    def test_mcp_strict_expected_change_id_and_force_full_types(self) -> None:
        aemu_msg = "feat: Add helper\n\nExplain why.\n\nBug: 1\nTest: unit\n"
        # Optional / blank str expected_change_id values are accepted.
        for raw_cid in (None, "", "   "):
            with self.subTest(expected_change_id=raw_cid):
                res = execute_mcp_tool(
                    "aemu_validate_commit_message",
                    {
                        "message": aemu_msg,
                        "dialect": "aemu_semantic",
                        "expected_change_id": raw_cid,
                    },
                )
                self.assertTrue(res["valid"], msg=res)

        # Non-str expected_change_id must fail closed instead of skipping check.
        for bad_cid in (12345, True, False, ["I123"], {"id": "I123"}):
            with self.subTest(bad_expected_change_id=bad_cid):
                with self.assertRaises(TypeError):
                    execute_mcp_tool(
                        "aemu_validate_commit_message",
                        {
                            "message": aemu_msg,
                            "dialect": "aemu_semantic",
                            "expected_change_id": bad_cid,
                        },
                    )
                rpc = handle_mcp_jsonrpc_request({
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "aemu_validate_commit_message",
                        "arguments": {
                            "message": aemu_msg,
                            "dialect": "aemu_semantic",
                            "expected_change_id": bad_cid,
                        },
                    },
                })
                assert rpc is not None
                self.assertTrue(rpc["result"]["isError"], msg=rpc)

        # force_full accepts None / bool and rejects non-bool (e.g. "false", 0, 1).
        with mock.patch(
            "commands.harness.mcp_server.prepare_review_swarm_bundle",
            return_value={"status": "ok"},
        ) as mock_prep:
            for raw_ff, expected_ff in ((None, False), (False, False), (True, True)):
                with self.subTest(force_full=raw_ff):
                    execute_mcp_tool(
                        "aemu_prepare_review_swarm",
                        {"target": "ag/42", "force_full": raw_ff},
                    )
                    self.assertIs(mock_prep.call_args.kwargs["force_full"], expected_ff)

            for bad_ff in ("false", "true", "0", "1", 0, 1, 123, [], {}):
                with self.subTest(bad_force_full=bad_ff):
                    with self.assertRaises(TypeError):
                        execute_mcp_tool(
                            "aemu_prepare_review_swarm",
                            {"target": "ag/42", "force_full": bad_ff},
                        )
                    rpc = handle_mcp_jsonrpc_request({
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "aemu_prepare_review_swarm",
                            "arguments": {"target": "ag/42", "force_full": bad_ff},
                        },
                    })
                    assert rpc is not None
                    self.assertTrue(rpc["result"]["isError"], msg=rpc)

    def test_mcp_validate_commit_message_preserves_trailing_space_repo_dir(self) -> None:
        _, studio_msg, _ = self._make_studio_message_and_repo()
        spaced_repo = make_remote_git_dir(
            self.base_path / "mcp_studio_spaced ",
            "https://android.googlesource.com/platform/tools/base",
        )
        res = execute_mcp_tool(
            "aemu_validate_commit_message",
            {"message": studio_msg, "repo_dir": str(spaced_repo)},
        )
        self.assertTrue(res["valid"], msg=res)
        self.assertEqual(res["dialect"], "studio_bracket")
        self.assertEqual(res["source"], "remote_config")


if __name__ == "__main__":
    unittest.main()
