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

"""Parser registration for `emu-dev-cli otto` subcommands."""

from __future__ import annotations

import argparse
from typing import Any

from commands.otto.doctor_cmd import OttoDoctorCommand
from commands.otto.setup_cmd import OttoSetupCommand
from commands.otto.status_cmd import OttoStatusCommand
from core.command import CommandGroup

OTTO_DESCRIPTION = """\
Fleet status, diagnostics, and setup tooling for Otto team agents (`emu-dev-cli otto`).

All fleet identities, access groups, bucket names, and tracker component IDs are
loaded from an external `agent_roster.json` file (`--roster` or `EMU_OTTO_ROSTER`).
"""


class OttoCommand(CommandGroup):
    """Subcommand group for Otto fleet operations."""

    name = "otto"
    help_text = "Inspect, diagnose, and set up Otto agent fleet access and configuration"
    description = OTTO_DESCRIPTION
    formatter_class = argparse.RawDescriptionHelpFormatter
    subcommand_dest = "otto_cmd"
    subcommand_help = "Available otto subcommands"

    def __init__(self) -> None:
        super().__init__(
            (OttoStatusCommand(), OttoDoctorCommand(), OttoSetupCommand())
        )


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Registers the `otto` command group on `subparsers`."""
    return OttoCommand().register(subparsers)
