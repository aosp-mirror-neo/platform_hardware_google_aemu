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
"""Unit tests for `FormalCommand`, `doctor`, `boundary`, and MCP wiring."""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest

TOOL_DIR = Path(__file__).resolve().parents[2]
for _extra in (TOOL_DIR / "tests", TOOL_DIR / "src"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import commands.formal as formal_pkg
from commands.formal import (
    FormalCommand,
    FormalDoctorCommand,
    FormalMarkBoundaryCommand,
    __GATE_CLOSURE_ENTRYPOINT__,
    register_parser,
)
from commands.harness import mcp_server as harness_mcp
from commands.harness.mcp_schemas import HARNESS_BASE_MCP_TOOLS_SCHEMA
from commands.mcp import (
    FORMAL_MCP_TOOLS,
    ToolResult,
    ToolSpec,
    build_tool_catalog,
    default_tools,
)
from commands.mcp.tool_runtime import _json_object, run_tool
from core.command import COMMAND_INSTANCE_ATTR, Command, CommandResult
from core.context import ExecutionContext
from core.dispatcher import CliDispatcher, OutputRenderer
from core.process import ProcessResult
from lib.formal.manifest import is_verifier_self_modification_path
from lib.formal.toolchains import (
    JavaResolution,
    LeanResolution,
    ResolutionSource,
    TlaToolsResolution,
    ToolchainReport,
    Z3Resolution,
)
from testlib.git_repo import TempGitRepo

UNICODE_TAG = "测试_🚀_é"

EXPECTED_FORMAL_TOOL_NAMES: list[str] = [
    "formal_doctor",
    "formal_check_tla",
    "formal_verify_lean",
    "formal_verify_smt",
    "formal_verify_anchors",
    "formal_check_state_scan",
    "formal_mark_boundary",
    "formal_verify_red_green",
]


def _parse_and_run(cmd: Any, argv: list[str], ctx: ExecutionContext) -> Any:
    parser = argparse.ArgumentParser(prog=cmd.name)
    cmd.configure_parser(parser)
    return cmd.execute(parser.parse_args(argv), ctx)


def _make_state_repo(rel_path: str) -> tuple[TempGitRepo, str, str]:
    repo = TempGitRepo()
    repo.init()
    c1 = repo.commit_file(rel_path, "def transition(x):\n    return x\n", "v1")
    c2 = repo.commit_file(rel_path, "def transition(x):\n    return x + 1\n",
                          "v2")
    return repo, c1, c2


class _FakeDoctorResolver:

    def __init__(self, report: ToolchainReport) -> None:
        self._report = report
        self.calls: list[tuple[bool, bool]] = []

    def doctor(self,
               *,
               allow_download: bool = False,
               probe_versions: bool = True) -> ToolchainReport:
        self.calls.append((allow_download, probe_versions))
        return self._report


def _full_report(cache_dir: str, *, z3_ok: bool = True) -> ToolchainReport:
    return ToolchainReport(
        platform_tag="linux-x86_64",
        cache_dir=cache_dir,
        java=JavaResolution(
            path="/opt/jdk/bin/java",
            version="21.0.1",
            major=21,
            max_classfile_major=65,
            source=ResolutionSource.SYSTEM_PATH,
            label="jdk21",
        ),
        tla2tools=TlaToolsResolution(
            path="/cache/tla2tools.jar",
            version="1.8.0",
            sha256="a" * 64,
            tlc_classfile_major=55,
            tlc_classfile_minor=0,
            max_classfile_major=55,
            source=ResolutionSource.CACHE_HIT,
        ),
        lean=LeanResolution(
            lean_bin="/cache/lean4/bin/lean",
            root_dir="/cache/lean4",
            lib_dir="/cache/lean4/lib/lean",
            cadical_bin="/cache/lean4/bin/cadical",
            version="4.18.0",
            platform_tag="linux-x86_64",
            sha256="b" * 64,
            source=ResolutionSource.CACHE_HIT,
        ),
        z3=Z3Resolution(
            available=z3_ok,
            z3_bin="/usr/bin/z3" if z3_ok else None,
            libz3_path=None,
            version="4.13.0" if z3_ok else None,
            source=(ResolutionSource.SYSTEM_PATH
                    if z3_ok else ResolutionSource.UNAVAILABLE),
            fallback_hint=None if z3_ok else "Install z3 or verify in Lean 4",
        ),
    )


def _missing_report(cache_dir: str) -> ToolchainReport:
    return ToolchainReport(
        platform_tag="linux-x86_64",
        cache_dir=cache_dir,
        java=None,
        tla2tools=None,
        lean=None,
        z3=Z3Resolution(
            available=False,
            z3_bin=None,
            libz3_path=None,
            version=None,
            source=ResolutionSource.UNAVAILABLE,
            fallback_hint="Use Lean 4",
        ),
        warnings=("java: missing",),
    )


class FormalDoctorCommandTest(unittest.TestCase):
    """Covers `formal doctor` readiness, strict mode, and default resolver."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ctx = ExecutionContext.for_testing(str(self.tmp))

    def test_doctor_ready_with_download_and_strict(self) -> None:
        fake = _FakeDoctorResolver(_full_report(str(self.tmp), z3_ok=True))
        cmd = FormalDoctorCommand(
            resolver_factory=lambda _c, _d, _r, _dl: fake  # type: ignore[arg-type]
        )

        res = _parse_and_run(
            cmd,
            [
                "--download",
                "--no-probe-versions",
                "--strict",
                "--workspace-root",
                str(self.tmp),
            ],
            self.ctx,
        )

        self.assertTrue(res.ok)
        self.assertTrue(res.data["ready"])
        self.assertTrue(res.data["z3_available"])
        self.assertEqual(fake.calls, [(True, False)])
        self.assertIn("Java (21)", res.markdown_table)
        self.assertIn("Z3 (4.13.0)", res.markdown_table)

    def test_doctor_missing_toolchains_soft_success(self) -> None:
        cmd = FormalDoctorCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeDoctorResolver(
                _missing_report(str(self.tmp)))  # type: ignore[arg-type]
        )

        res = _parse_and_run(cmd, [], self.ctx)

        self.assertTrue(res.ok)
        self.assertFalse(res.data["ready"])
        self.assertEqual(res.data["missing_required"],
                         ["java", "tla2tools", "lean"])
        self.assertIn("MISSING", res.markdown_table)

    def test_doctor_missing_toolchains_strict_fails(self) -> None:
        cmd = FormalDoctorCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeDoctorResolver(
                _missing_report(str(self.tmp)))  # type: ignore[arg-type]
        )

        res = _parse_and_run(cmd, ["--strict"], self.ctx)

        self.assertFalse(res.ok)

    def test_doctor_strict_reports_warnings_when_toolchains_ready(self) -> None:
        warnings = ("z3: Install z3 or verify in Lean 4",
                    "lean: version probe skipped")
        report = dataclasses.replace(_full_report(str(self.tmp), z3_ok=False),
                                     warnings=warnings)
        cmd = FormalDoctorCommand(
            resolver_factory=lambda _c, _d, _r, _dl: _FakeDoctorResolver(
                report)  # type: ignore[arg-type]
        )

        strict_res = _parse_and_run(cmd, ["--strict"], self.ctx)
        relaxed_res = _parse_and_run(cmd, [], self.ctx)

        self.assertFalse(strict_res.ok)
        self.assertTrue(strict_res.data["ready"])
        self.assertIn("2 doctor warning(s)", strict_res.summary)
        self.assertIn(warnings[0], strict_res.summary)
        self.assertNotIn("ready on", strict_res.summary)
        self.assertTrue(relaxed_res.ok)
        self.assertIn("ready on", relaxed_res.summary)

    def test_doctor_default_resolver_path_succeeds(self) -> None:
        res = _parse_and_run(
            FormalDoctorCommand(),
            [
                "--no-probe-versions",
                "--toolchain-cache-dir",
                str(self.tmp / "tc"),
            ],
            self.ctx,
        )

        self.assertTrue(res.ok)
        self.assertIn("platform_tag", res.data)


class FormalMarkBoundaryCommandTest(unittest.TestCase):
    """Covers `formal mark-boundary` receipt generation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_mark_boundary_writes_degraded_receipt(self) -> None:
        real_ctx = ExecutionContext.create_default()
        rel = f"src/hw_{UNICODE_TAG}.cc"
        repo, _c1, c2 = _make_state_repo(rel)
        self.addCleanup(repo.cleanup)
        cache_dir = self.tmp / "formal_cache"

        res = _parse_and_run(
            FormalMarkBoundaryCommand(),
            [
                "--repo",
                str(repo.path),
                "--commit",
                "HEAD",
                "--target-file",
                rel,
                "--engine",
                "boundary",
                "--reason",
                "External host GPU driver ABI boundary verified via soak tests",
                "--auto-diff",
                "--receipt-cache-dir",
                str(cache_dir),
                "--artifact-ref",
                "soak.log",
                "--fsync",
            ],
            real_ctx,
        )

        self.assertTrue(res.ok, res)
        self.assertEqual(res.data["commit_ref"], c2)
        self.assertEqual(res.data["disposition_kind"], "degraded_boundary")
        self.assertTrue(Path(res.data["receipt_path"]).is_file())


class FormalCliWiringTest(unittest.TestCase):
    """Covers `FormalCommand`, package exports, manifest paths, and CLI wiring."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_package_exports_and_manifest_self_modification_paths(self) -> None:
        self.assertIs(__GATE_CLOSURE_ENTRYPOINT__, True)
        self.assertEqual(len(FormalCommand.subcommands), 8)
        self.assertIn("__GATE_CLOSURE_ENTRYPOINT__", formal_pkg.__all__)
        for rel_path in (
                "src/commands/formal/__init__.py",
                "tests/commands/test_formal_commands_test.py",
                "tests/commands/test_formal_common_receipts_test.py",
                "tests/commands/test_formal_anchors_state_scan_test.py",
                "tests/commands/test_formal_tlc_test.py",
                "tests/commands/test_formal_smt_test.py",
                "tests/commands/test_formal_lean_test.py",
                "tests/commands/test_formal_red_green_test.py",
        ):
            self.assertTrue(is_verifier_self_modification_path(rel_path),
                            rel_path)

    def test_main_parser_registers_formal_and_dispatches_doctor(self) -> None:
        parser = argparse.ArgumentParser(prog="emu-dev-cli")
        parser.add_argument("--json", action="store_true")
        register_parser(parser.add_subparsers(dest="subcommand"))
        parsed = parser.parse_args([
            "--json",
            "formal",
            "doctor",
            "--no-probe-versions",
            "--toolchain-cache-dir",
            str(self.tmp / "tc"),
        ])

        self.assertEqual((parsed.subcommand, parsed.formal_command),
                         ("formal", "doctor"))
        self.assertIsInstance(getattr(parsed, COMMAND_INSTANCE_ATTR),
                              FormalDoctorCommand)
        stdout, stderr = io.StringIO(), io.StringIO()
        dispatcher = CliDispatcher(
            context=ExecutionContext.for_testing(str(self.tmp)),
            renderer=OutputRenderer(stdout=stdout, stderr=stderr),
        )
        self.assertEqual(dispatcher.dispatch(parsed), 0, stderr.getvalue())
        doc = json.loads(stdout.getvalue())
        self.assertEqual((doc["status"], doc["action"]),
                         ("success", "formal doctor"))
        main_src = (TOOL_DIR / "src" /
                    "__main__.py").read_text(encoding="utf-8")
        self.assertIn("formal.register_parser(subparsers)", main_src)


class FormalMcpWiringTest(unittest.TestCase):
    """Covers `FORMAL_MCP_TOOLS`, `tool_runtime`, and `harness.mcp_server`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ctx = ExecutionContext.for_testing(str(self.tmp))

    def test_formal_mcp_tools_catalog_schemas_and_parameter_docs(self) -> None:
        self.assertEqual([t.name for t in FORMAL_MCP_TOOLS],
                         EXPECTED_FORMAL_TOOL_NAMES)
        default_names = [t.name for t in default_tools()]
        catalog = build_tool_catalog()

        for name in EXPECTED_FORMAL_TOOL_NAMES:
            self.assertIn(name, default_names)
            defn = catalog[name].definition()
            self.assertEqual(defn["inputSchema"]["type"], "object")
            self.assertFalse(defn["inputSchema"]["additionalProperties"])
            for pname, pschema in defn["inputSchema"]["properties"].items():
                self.assertTrue(
                    str(pschema.get("description") or "").strip(),
                    f"Missing description for {name}.{pname}",
                )
        for solver_tool in (
                "formal_check_tla",
                "formal_verify_lean",
                "formal_verify_smt",
        ):
            props = catalog[solver_tool].definition()["inputSchema"][
                "properties"]
            self.assertNotIn("proof_mode", props, solver_tool)

    def test_tool_runtime_helpers_and_sleep_fn_injection(self) -> None:
        self.assertEqual(_json_object("log line\n{\"ok\": 1}"), {"ok": 1})
        mcp_with_err = ToolResult(text="out", is_error=True,
                                  stderr="warn").to_mcp()
        self.assertEqual(len(mcp_with_err["content"]), 2)
        self.assertIn("stderr:\nwarn", mcp_with_err["content"][1]["text"])

        class _SilentFailCmd(Command[argparse.Namespace, dict[str, Any]]):
            name = "silent"

            def __init__(self, sleep_fn: Any = None) -> None:
                self.sleep_fn = sleep_fn

            def configure_parser(self, parser: argparse.ArgumentParser) -> None:
                pass

            def execute(self, args: Any,
                        ctx: ExecutionContext) -> CommandResult[dict[str, Any]]:
                return CommandResult.failure("")

        spec = ToolSpec(
            name="silent_fail",
            title="Silent Fail",
            description="d",
            command=_SilentFailCmd,
            takes_sleep_fn=True,
        )
        out = run_tool(spec, {}, self.ctx, sleep_fn=lambda _s: None)
        self.assertTrue(out.is_error)

    def test_harness_mcp_tools_list_exposes_base_and_formal_tools(self) -> None:
        resp = harness_mcp.handle_mcp_jsonrpc_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
        })
        assert resp is not None
        self.assertEqual(
            [t["name"] for t in resp["result"]["tools"]],
            [t["name"] for t in HARNESS_BASE_MCP_TOOLS_SCHEMA] +
            EXPECTED_FORMAL_TOOL_NAMES,
        )

    def test_harness_execute_mcp_tool_returns_uniform_dict_for_formal(
        self,) -> None:
        lean_file = self.tmp / f"ok_{UNICODE_TAG}.lean"
        lean_file.write_text("theorem ok_t : 1 + 1 = 2 := by decide\n",
                             encoding="utf-8")

        out = harness_mcp.execute_mcp_tool(
            "formal_verify_lean",
            {"spec": str(lean_file), "syntax_only": True},
            ctx=self.ctx,
        )

        self.assertIsInstance(out, dict)
        self.assertEqual(out["status"], "success")
        self.assertTrue(out["passed"])

    def test_harness_mcp_jsonrpc_lean_syntax_only_succeeds(self) -> None:
        lean_file = self.tmp / f"ok_{UNICODE_TAG}.lean"
        lean_file.write_text("theorem ok_t : 1 + 1 = 2 := by decide\n",
                             encoding="utf-8")

        rpc = harness_mcp.handle_mcp_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "formal_verify_lean",
                    "arguments": {"spec": str(lean_file), "syntax_only": True},
                },
            },
            ctx=self.ctx,
        )

        assert rpc is not None
        self.assertFalse(rpc["result"]["isError"])
        self.assertTrue(rpc["result"]["structuredContent"]["passed"])

    def test_harness_mcp_jsonrpc_preserves_is_error_on_bad_args(self) -> None:
        rpc = harness_mcp.handle_mcp_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "formal_verify_lean",
                    "arguments": {"bogus_arg": True},
                },
            },
            ctx=self.ctx,
        )

        assert rpc is not None
        self.assertTrue(rpc["result"]["isError"])
        self.assertEqual(rpc["result"]["structuredContent"]["error_code"],
                         "USAGE_ERROR")

    def test_harness_mcp_jsonrpc_preserves_is_error_on_failing_red_green(
        self,) -> None:
        self.ctx.fake_process_runner.register_prefix(
            ["pytest"],
            ProcessResult(args=("pytest",), returncode=0, stdout="1 passed\n"),
        )

        rpc = harness_mcp.handle_mcp_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "formal_verify_red_green",
                    "arguments": {
                        "mode": "red",
                        "red_cmd": ["pytest", "t.py"],
                    },
                },
            },
            ctx=self.ctx,
        )

        assert rpc is not None
        self.assertTrue(rpc["result"]["isError"])
        self.assertFalse(rpc["result"]["structuredContent"]["passed"])

    def test_harness_mcp_jsonrpc_runs_lean_runner_and_reports_gate_error(
        self,) -> None:
        lean_file = self.tmp / "ok.lean"
        lean_file.write_text("theorem ok_t : 1 + 1 = 2 := by decide\n",
                             encoding="utf-8")

        rpc = harness_mcp.handle_mcp_jsonrpc_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "formal_verify_lean",
                    "arguments": {
                        "spec": str(lean_file),
                        "lean_bin": "/opt/lean/bin/lean",
                        "theorem_name": "ok_t",
                    },
                },
            },
            ctx=self.ctx,
        )

        # The fake `lean` exits 0 without writing a `.olean`, which the
        # default `LeanRunner` rejects.
        assert rpc is not None
        self.assertTrue(rpc["result"]["isError"])
        self.assertEqual(
            rpc["result"]["structuredContent"]["error_code"],
            "FORMAL_GATE_ERROR",
        )
        self.assertEqual(self.ctx.fake_process_runner.calls[0].args[0],
                         "/opt/lean/bin/lean")

    def test_harness_mcp_jsonrpc_rejects_falsy_non_object_arguments(
        self,) -> None:
        for bad_args in ([], "", 0, False):
            with self.subTest(arguments=bad_args):
                rpc = harness_mcp.handle_mcp_jsonrpc_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "formal_doctor",
                            "arguments": bad_args,
                        },
                    },
                    ctx=self.ctx,
                )
                assert rpc is not None
                self.assertTrue(rpc["result"]["isError"], rpc)

    def test_harness_execute_mcp_tool_rejects_non_mapping_arguments(
        self,) -> None:
        with self.assertRaises(TypeError):
            harness_mcp.execute_mcp_tool(
                "formal_doctor",
                ["not-a-dict"],  # type: ignore[arg-type]
                ctx=self.ctx,
            )


if __name__ == "__main__":
    unittest.main()
