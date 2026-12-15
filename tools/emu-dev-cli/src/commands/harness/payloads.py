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
"""Payload builders for `emu-dev-cli harness` subcommands."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def build_harness_install_payload(report: Mapping[str, Any]) -> dict[str, Any]:
    """Builds the CLI payload for `emu-dev-cli harness install`."""
    if not report.get("installed"):
        return {
            "status": "error",
            "action": "harness install",
            "summary": report.get("error", "Failed to install aemu-harness plugin"),
            "details": dict(report),
            "exit_code": 1,
        }
    return {
        "status": "success",
        "action": "harness install",
        "summary": f"Installed aemu-harness plugin to {report['plugin_dir']}",
        "plugin_dir": report["plugin_dir"],
        "cli_command": report["cli_command"],
        "installed_files": report["installed_files"],
    }


def build_harness_uninstall_payload(
        report: Mapping[str, Any]) -> dict[str, Any]:
    """Builds the CLI payload for `emu-dev-cli harness uninstall`."""
    pdir = report["plugin_dir"]
    msg = (f"Removed aemu-harness plugin from {pdir}" if report.get("removed")
           else f"No plugin directory found at {pdir}")
    return {
        "status": "success",
        "action": "harness uninstall",
        "summary": msg,
        "details": dict(report),
    }
