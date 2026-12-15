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
"""`emu-dev-cli formal`: formal verification toolchains, solvers, and gates."""

from __future__ import annotations

import argparse
from typing import Any, Final

from commands.formal.anchors_cmd import FormalVerifyAnchorsCommand
from commands.formal.boundary_cmd import FormalMarkBoundaryCommand
from commands.formal.doctor_cmd import FormalDoctorCommand
from commands.formal.lean_cmd import FormalVerifyLeanCommand
from commands.formal.red_green_cmd import FormalVerifyRedGreenCommand
from commands.formal.smt_cmd import FormalVerifySmtCommand
from commands.formal.state_scan_cmd import FormalCheckStateScanCommand
from commands.formal.tlc_cmd import FormalCheckTlcCommand
from core.command import CommandGroup, bind_command

__GATE_CLOSURE_ENTRYPOINT__: Final[bool] = True

__all__ = (
    "FormalCheckStateScanCommand",
    "FormalCheckTlcCommand",
    "FormalCommand",
    "FormalDoctorCommand",
    "FormalMarkBoundaryCommand",
    "FormalVerifyAnchorsCommand",
    "FormalVerifyLeanCommand",
    "FormalVerifyRedGreenCommand",
    "FormalVerifySmtCommand",
    "__GATE_CLOSURE_ENTRYPOINT__",
    "register_parser",
)


class FormalCommand(CommandGroup):
    """Command group exposing formal verification, census, and receipt tools."""

    name = "formal"
    help_text = "Formal verification toolchains, solvers, anchors, and receipts"
    description = (
        "Run TLA+ TLC2, Lean 4, Z3/SMT-LIB2, symbol anchor verification, "
        "/state-scan census checks, boundary receipt marking, and anti-flake "
        "RED/GREEN TDD checks.")
    subcommand_dest = "formal_command"
    subcommands = (
        FormalDoctorCommand(),
        FormalCheckTlcCommand(),
        FormalVerifyLeanCommand(),
        FormalVerifySmtCommand(),
        FormalVerifyAnchorsCommand(),
        FormalCheckStateScanCommand(),
        FormalMarkBoundaryCommand(),
        FormalVerifyRedGreenCommand(),
    )


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Registers the `formal` command group on the root CLI parser."""
    return bind_command(subparsers, FormalCommand())
