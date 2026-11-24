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

"""Stdio Model Context Protocol (MCP) server for the Android Emulator Harness.

Exposes structured emulator development tools (`aemu_validate_commit_message`,
`aemu_search_reusable_libs`, `aemu_get_harness_state`,
`aemu_diagnose_build_or_test_log`, `aemu_prepare_review_swarm`) over
JSON-RPC 2.0 stdio transport.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

from commands.harness.diagnostics import diagnose_command_failure
from commands.harness.ledger import SessionLedgerStore, get_harness_base_dir
from commands.harness.review_history import load_recent_swarm_metrics
from commands.harness.review_swarm import (
    REVIEW_SWARM_SUBDIR,
    parse_cl_identifier,
    prepare_review_swarm_bundle,
)
from commands.harness.session_binding import discover_active_workflows
from lib.commit_dialect_inputs import (
    expand_repo_path,
    first_repo_path,
    format_dialect_names,
    format_forbidden_eq_trailers,
    optional_nonblank_str,
    pick_workspace_repo_path,
    require_optional_str,
    resolve_dialect_input,
)
from lib.commit_dialects import CommitDialect, audit_commit_message
from lib.goldfish_libs_catalog import REUSABLE_LIBS_CATALOG
from lib.output import ensure_utf8_stdio

MCP_TOOLS_SCHEMA: List[Dict[str, Any]] = [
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
                    "type": "string",
                    "description": (
                        "Optional path to the target Git repository for dialect "
                        "resolution (defaults to `workspace_dir` / `WORKSPACE_DIR` when unset)."
                    ),
                },
                "workspace_dir": {
                    "type": "string",
                    "description": (
                        "Optional alias for `repo_dir` specifying the active "
                        "workspace path for dialect resolution."
                    ),
                },
                "project_name": {
                    "type": "string",
                    "description": (
                        "Optional Gerrit project name or remote URL (e.g. "
                        "'platform/tools/base', 'platform/hardware/google/aemu')."
                    ),
                },
                "rel_path": {
                    "type": "string",
                    "description": "Optional superproject-relative repository path.",
                },
                "dialect": {
                    "type": "string",
                    "enum": [d.value for d in CommitDialect],
                    "description": "Optional explicit commit-message dialect override.",
                },
                "expected_change_id": {
                    "type": "string",
                    "description": "Optional existing Gerrit Change-Id required on amend.",
                },
                "require_change_id": {
                    "type": "boolean",
                    "description": "When true, require a valid Change-Id footer.",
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
            "to prevent re-implementing existing libraries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword or capability (e.g. 'http', 'file', 'ini', 'env', 'async').",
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
            "Prepare the single-wave 8-Specialist Parallel Code-Review Swarm (`run_workflow` "
            "script, diff manifest, and `changed_lines_by_file` allowlist) for a Gerrit CL "
            "or local git commit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Gerrit CL ID/URL (e.g. '43137255', 'ag/43137255') or git commit ref (e.g. 'HEAD').",
                },
                "mode": {
                    "type": "string",
                    "enum": ["workflow", "swarm"],
                    "description": "Execution mode: 'workflow' (run_workflow) or 'swarm' (native swarm).",
                },
                "repo_dir": {
                    "type": "string",
                    "description": (
                        "Optional path to the target Git repository or Android `repo` workspace root "
                        "(e.g. '/path/to/studio-main/tools/vendor/google' or '/path/to/studio-main')."
                    ),
                },
                "workspace_dir": {
                    "type": "string",
                    "description": (
                        "Optional alias for `repo_dir` specifying the target Git "
                        "repository or Android `repo` workspace root."
                    ),
                },
                "force_full": {
                    "type": "boolean",
                    "description": "Force a full 8-specialist pass ignoring cached iteration history.",
                },
            },
        },
    },
]


def search_reusable_libs(query: str = "") -> List[Dict[str, str]]:
    """Filters the `//emulator/libs/*` catalog by keyword query."""
    cleaned = (query or "").strip().lower()
    if not cleaned:
        return list(REUSABLE_LIBS_CATALOG)

    tokens = [t for t in cleaned.split() if t]
    matches: List[Dict[str, str]] = []
    for entry in REUSABLE_LIBS_CATALOG:
        haystack = " ".join(entry.values()).lower()
        if any(tok in haystack for tok in tokens):
            matches.append(entry)
    return matches or list(REUSABLE_LIBS_CATALOG)


def _is_remote_cl_target(target: str) -> bool:
    """Returns True when `target` parses as a Gerrit CL identifier or URL."""
    try:
        parse_cl_identifier(target)
        return True
    except ValueError:
        return False


def _execute_prepare_review_swarm(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Resolves Gerrit/Git arguments and prepares the 8-specialist review swarm bundle."""
    target = str(arguments.get("target") or "HEAD").strip()
    mode = str(arguments.get("mode") or "workflow").strip().lower()
    # Keep remote Gerrit CL targets isolated from ambient `WORKSPACE_DIR` unless
    # the caller explicitly supplied `repo_dir` or `workspace_dir`.
    env_dir = None if _is_remote_cl_target(target) else os.environ.get("WORKSPACE_DIR")
    raw_repo = first_repo_path(
        arguments.get("repo_dir"), arguments.get("workspace_dir"), env_dir
    )
    repo_path = expand_repo_path(raw_repo) if raw_repo is not None else None
    raw_force_full = arguments.get("force_full")
    if raw_force_full is not None and not isinstance(raw_force_full, bool):
        raise TypeError(
            "Expected bool for 'force_full'; got "
            f"{type(raw_force_full).__name__}."
        )
    return prepare_review_swarm_bundle(
        target=target,
        mode=mode,
        repo_dir=repo_path,
        force_full=bool(raw_force_full),
    )


def _execute_validate_commit_message(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Validates `message` via `lib.commit_dialects`.

    Blank/whitespace `dialect` strings fall back to repository/project
    auto-resolution. Unrecognized `project_name` / `rel_path` stay isolated
    from ambient `WORKSPACE_DIR` unless `repo_dir` / `workspace_dir` is given.
    Raises `TypeError` for invalid `message`, `expected_change_id`,
    `require_change_id`, or `dialect` types, and `ValueError` for unknown
    dialects or invalid repository paths.
    """
    message = require_optional_str(arguments.get("message"), "message") or ""
    expected_cid = optional_nonblank_str(
        require_optional_str(
            arguments.get("expected_change_id"), "expected_change_id"
        )
    )
    raw_req = arguments.get("require_change_id")
    if raw_req is not None and not isinstance(raw_req, bool):
        raise TypeError(
            "Expected bool for 'require_change_id'; got "
            f"{type(raw_req).__name__}."
        )
    project_name = arguments.get("project_name")
    rel_path = arguments.get("rel_path")
    spec, source = resolve_dialect_input(
        arguments.get("dialect"),
        repo_root=pick_workspace_repo_path(
            arguments.get("repo_dir"),
            arguments.get("workspace_dir"),
            project_name=project_name,
            rel_path=rel_path,
        ),
        project_name=project_name,
        rel_path=rel_path,
    )
    result = audit_commit_message(
        message,
        dialect=spec,
        expected_change_id=expected_cid,
        require_change_id=bool(raw_req),
        check_imperative=False,
    )
    return {
        "valid": result.valid,
        "errors": list(result.error_messages),
        "warnings": list(result.warning_messages),
        "dialect": spec.dialect.value,
        "display_name": spec.display_name,
        "source": source,
    }


def execute_mcp_tool(
    tool_name: str,
    arguments: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
) -> Dict[str, Any]:
    """Executes one named AEMU Harness MCP tool and returns its structured result."""
    if tool_name == "aemu_validate_commit_message":
        return _execute_validate_commit_message(arguments)

    if tool_name == "aemu_search_reusable_libs":
        query = str(arguments.get("query") or "")
        matches = search_reusable_libs(query)
        return {"query": query, "count": len(matches), "libraries": matches}

    if tool_name == "aemu_get_harness_state":
        conv_id = arguments.get("conversation_id")
        ledger_store = store or SessionLedgerStore()
        return {
            "ledger": ledger_store.load(conv_id),
            "active_workflows": discover_active_workflows(conversation_id=conv_id),
            "recent_review_swarm_metrics": load_recent_swarm_metrics(
                get_harness_base_dir() / REVIEW_SWARM_SUBDIR
            ),
        }

    if tool_name == "aemu_diagnose_build_or_test_log":
        diag = diagnose_command_failure("bazel test", str(arguments.get("log_text") or ""))
        return {
            "detected": diag is not None,
            "diagnostic": diag or "No known sanitizer or missing-header signature matched.",
        }

    if tool_name == "aemu_prepare_review_swarm":
        return _execute_prepare_review_swarm(arguments)

    raise ValueError(
        f"Unknown MCP tool '{tool_name}'. Supported tools: "
        + ", ".join(s["name"] for s in MCP_TOOLS_SCHEMA)
        + "."
    )


def handle_mcp_jsonrpc_request(
    request: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
) -> Optional[Dict[str, Any]]:
    """Processes a single JSON-RPC 2.0 MCP message and returns a response dict (or None for notifications)."""
    method = str(request.get("method") or "")
    req_id = request.get("id")

    if method.startswith("notifications/") or req_id is None:
        return None

    params = request.get("params") or {}

    if method == "initialize":
        client_version = params.get("protocolVersion") or "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "aemu-harness-mcp",
                    "version": "0.1.0",
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": MCP_TOOLS_SCHEMA},
        }

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        try:
            tool_out = execute_mcp_tool(tool_name, arguments, store=store)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(tool_out, indent=2, ensure_ascii=False),
                        }
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": -32601,
            "message": f"Method not found: {method}",
        },
    }


def run_stdio_mcp_server() -> None:
    """Runs the newline-delimited JSON-RPC 2.0 MCP server loop over stdin/stdout."""
    ensure_utf8_stdio()
    store = SessionLedgerStore()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line or line.lower().startswith("content-length:"):
            continue
        try:
            request = json.loads(line)
        except Exception:
            continue
        if not isinstance(request, dict):
            continue
        response = handle_mcp_jsonrpc_request(request, store=store)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
