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
"""`ToolSpec` definitions for `emu-dev-cli formal` MCP tools."""

from __future__ import annotations

from commands.formal.anchors_cmd import FormalVerifyAnchorsCommand
from commands.formal.boundary_cmd import FormalMarkBoundaryCommand
from commands.formal.doctor_cmd import FormalDoctorCommand
from commands.formal.lean_cmd import FormalVerifyLeanCommand
from commands.formal.red_green_cmd import FormalVerifyRedGreenCommand
from commands.formal.smt_cmd import FormalVerifySmtCommand
from commands.formal.state_scan_cmd import FormalCheckStateScanCommand
from commands.formal.tlc_cmd import FormalCheckTlcCommand
from commands.mcp.tool_runtime import ToolSpec

__all__ = ("FORMAL_MCP_TOOLS",)

FORMAL_MCP_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="formal_doctor",
        title="Check formal toolchains",
        description=(
            "Check local availability of pinned Java, tla2tools.jar, "
            "Lean 4, and optional Z3 formal verification toolchains. "
            "Set download=true to fetch missing pinned archives from GCS."),
        command=FormalDoctorCommand,
        read_only=False,
        open_world=True,
    ),
    ToolSpec(
        name="formal_check_tla",
        title="Run TLA+ TLC2 check",
        description=(
            "Run TLA+ TLC2 standalone or differential (Buggy vs Fixed) "
            "model checking. When write_receipt=true in differential mode, "
            "persists an authoring B1 proof receipt bound to provenance."),
        command=FormalCheckTlcCommand,
        read_only=False,
        open_world=True,
    ),
    ToolSpec(
        name="formal_verify_lean",
        title="Verify Lean 4 spec",
        description=(
            "Run lean_syntax_oracle preflight and optional Lean 4 proof "
            "verification in differential, equivalence, or standalone mode. "
            "Optionally writes an authoring B1 receipt in diff/equiv mode."),
        command=FormalVerifyLeanCommand,
        read_only=False,
        open_world=True,
    ),
    ToolSpec(
        name="formal_verify_smt",
        title="Verify SMT-LIB2 spec",
        description=(
            "Run Z3 / SMT-LIB2 differential, equivalence, or raw query "
            "verification through SmtRunner and optionally write an "
            "authoring B1 proof receipt in differential/equivalence mode."),
        command=FormalVerifySmtCommand,
        read_only=False,
        open_world=False,
    ),
    ToolSpec(
        name="formal_verify_anchors",
        title="Verify symbol anchors",
        description=(
            "Verify a coverage map, file disposition, or inline symbol "
            "anchors against committed Git blobs or the live working tree "
            "using StateAnchorChecker."),
        command=FormalVerifyAnchorsCommand,
        read_only=True,
        open_world=False,
    ),
    ToolSpec(
        name="formal_check_state_scan",
        title="Validate /state-scan report",
        description=(
            "Parse and validate a /state-scan JSON or Markdown census "
            "report for arithmetic parity, anchor integrity, and optional "
            "live Git blob or worktree symbol checks."),
        command=FormalCheckStateScanCommand,
        read_only=True,
        open_world=False,
    ),
    ToolSpec(
        name="formal_mark_boundary",
        title="Mark verification boundary",
        description=(
            "Compute canonical AuthoringFileProvenance for a target file "
            "and write a cached inconclusive_boundary receipt documenting "
            "the exact solver or domain limitation."),
        command=FormalMarkBoundaryCommand,
        read_only=False,
        open_world=False,
    ),
    ToolSpec(
        name="formal_verify_red_green",
        title="Verify RED/GREEN tests",
        description=(
            "Run deterministic anti-flake RED, GREEN, or paired RED->GREEN "
            "test verification, injecting --nocache_test_results for Bazel "
            "and rejecting flake-masking flags such as --flaky_test_attempts."),
        command=FormalVerifyRedGreenCommand,
        read_only=False,
        open_world=False,
    ),
)
