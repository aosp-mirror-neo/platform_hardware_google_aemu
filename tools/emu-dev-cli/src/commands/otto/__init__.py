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

"""Otto fleet status and diagnostics commands for `emu-dev-cli`."""

from .doctor_cmd import OttoDoctorCommand
from .parser import OttoCommand, register_parser
from .roster import (
    DEFAULT_ROSTER_SNAPSHOT,
    ENV_OTTO_ROSTER,
    OttoRoster,
    load_roster,
    resolve_roster_path,
)
from .setup_cmd import OttoSetupCommand
from .status_cmd import OttoStatusCommand

__all__ = [
    "DEFAULT_ROSTER_SNAPSHOT",
    "ENV_OTTO_ROSTER",
    "OttoCommand",
    "OttoDoctorCommand",
    "OttoRoster",
    "OttoSetupCommand",
    "OttoStatusCommand",
    "load_roster",
    "register_parser",
    "resolve_roster_path",
]
