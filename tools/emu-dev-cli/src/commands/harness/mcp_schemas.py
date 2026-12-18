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
"""Base JSON-RPC tool schemas exposed by `commands.harness.mcp_server`."""

from __future__ import annotations

from typing import Any, Dict, List

from lib.commit_dialect_inputs import (
    format_dialect_names,
    format_forbidden_eq_trailers,
)
from lib.commit_dialects import CommitDialect

HARNESS_BASE_MCP_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "aemu_validate_commit_message",
        "description": (
            "Validate a proposed git commit message against the resolved repository "
            f"commit dialect ({format_dialect_names(backticks=True)}), rejecting "
            f"universal forbidden agent trailers ({format_forbidden_eq_trailers()})."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "Full commit message text to validate.",
                },
                "repo_dir": {
                    "type":
                        "string",
                    "description": (
                        "Optional path to the target Git repository for dialect "
                        "resolution (defaults to `workspace_dir` / `WORKSPACE_DIR` when unset)."
                    ),
                },
                "workspace_dir": {
                    "type":
                        "string",
                    "description":
                        ("Optional alias for `repo_dir` specifying the active "
                         "workspace path for dialect resolution."),
                },
                "project_name": {
                    "type":
                        "string",
                    "description": (
                        "Optional Gerrit project name or remote URL (e.g. "
                        "'platform/tools/base', 'platform/hardware/google/aemu')."
                    ),
                },
                "rel_path": {
                    "type":
                        "string",
                    "description":
                        "Optional superproject-relative repository path.",
                },
                "dialect": {
                    "type":
                        "string",
                    "enum": [d.value for d in CommitDialect],
                    "description":
                        "Optional explicit commit-message dialect override.",
                },
                "expected_change_id": {
                    "type":
                        "string",
                    "description":
                        "Optional existing Gerrit Change-Id required on amend.",
                },
                "require_change_id": {
                    "type":
                        "boolean",
                    "description":
                        "When true, require a valid Change-Id footer.",
                },
            },
            "required": ["message"],
        },
    },
    {
        "name": "aemu_search_reusable_libs",
        "description": (
            "Search canonical //emulator/libs/* targets and headers in goldfish "
            "(file I/O, INI parsing, HTTP server/client, async event loop, system/env) "
            "to prevent re-implementing existing libraries."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type":
                        "string",
                    "description":
                        "Keyword or capability (e.g. 'http', 'file', 'ini', 'env', 'async').",
                }
            },
        },
    },
    {
        "name": "aemu_get_harness_state",
        "description": (
            "Return active emu-dev-cli workflow sessions and the per-conversation "
            "AEMU Harness Session Ledger (launched AVDs, guardrail counters, recent events)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Optional Jetski conversation ID.",
                }
            },
        },
    },
    {
        "name": "aemu_diagnose_build_or_test_log",
        "description": (
            "Analyze a Bazel, CMake, TSAN, or ASAN failure log snippet and return "
            "Android Emulator remediation commands and //emulator/libs/* dependency hints."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "log_text": {
                    "type": "string",
                    "description": "Compiler or test failure log output.",
                }
            },
            "required": ["log_text"],
        },
    },
    {
        "name": "aemu_prepare_review_swarm",
        "description": (
            "Prepare the single-wave 8-Specialist Parallel Code-Review Swarm (shared static "
            "`run_workflow` script path, per-target `workflow_args`, diff manifest, and "
            "`changed_lines_by_file` allowlist) for a Gerrit CL or local git commit. Invoke "
            "`run_workflow` with `ScriptPath=workflow_script_path` and `Args=workflow_args`."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type":
                        "string",
                    "description":
                        "Gerrit CL ID/URL (e.g. '43137255', 'ag/43137255') or git commit ref (e.g. 'HEAD').",
                },
                "mode": {
                    "type":
                        "string",
                    "enum": ["workflow", "swarm"],
                    "description":
                        "Execution mode: 'workflow' (run_workflow) or 'swarm' (native swarm).",
                },
                "repo_dir": {
                    "type":
                        "string",
                    "description": (
                        "Optional path to the target Git repository or Android `repo` workspace root "
                        "(e.g. '/path/to/studio-main/tools/vendor/google' or '/path/to/studio-main')."
                    ),
                },
                "workspace_dir": {
                    "type":
                        "string",
                    "description": (
                        "Optional alias for `repo_dir` specifying the target Git "
                        "repository or Android `repo` workspace root."),
                },
                "force_full": {
                    "type":
                        "boolean",
                    "description":
                        "Force a full 8-specialist pass ignoring cached iteration history.",
                },
            },
        },
    },
]
