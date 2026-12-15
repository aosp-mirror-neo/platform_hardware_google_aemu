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
"""Shared test library (`tests/testlib`) for hermetic unit tests."""

from __future__ import annotations

import importlib
from typing import Any

from testlib.gerrit_fakes import make_fake_change
from testlib.git_repo import TempGitRepo
from testlib.node_runner import resolve_node_bin

_LAZY_WORKFLOW_EXPORTS: frozenset[str] = frozenset({
    "DISALLOWED_GIT_COMMANDS_IN_PROMPTS",
    "EMU_DEV_CLI_DIR",
    "SRC_DIR",
    "TESTS_DIR",
    "WORKFLOWS_DIR",
    "WorkflowTestCase",
})

__all__ = [
    "DISALLOWED_GIT_COMMANDS_IN_PROMPTS",
    "EMU_DEV_CLI_DIR",
    "SRC_DIR",
    "TESTS_DIR",
    "TempGitRepo",
    "WORKFLOWS_DIR",
    "WorkflowTestCase",
    "make_fake_change",
    "resolve_node_bin",
]


def __getattr__(name: str) -> Any:
    """Lazily loads `testlib.workflows` exports via PEP 562."""
    if name in _LAZY_WORKFLOW_EXPORTS:
        mod = importlib.import_module("testlib.workflows")
        value = getattr(mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Lists eager and lazy exports for introspection tools."""
    return sorted(set(globals()) | set(__all__))
