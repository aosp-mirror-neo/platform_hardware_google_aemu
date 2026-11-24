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
"""Pure CLI and hook-payload parsing for workflow session binding.

Detects mutating `workflow` / `gerrit resume` invocations across shell segments
and pre-subcommand global flags, normalizes multi-schema hook outputs, and
distinguishes `WaitMsBeforeAsync` backgrounded responses from synchronous exits.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import contextlib
from dataclasses import dataclass
import os
import re
import shlex
from typing import Any

from core.shell_segments import iter_command_segments
from lib.workflow_state_summary import is_safe_state_token

_MAX_OUTPUT_EXTRACT_DEPTH = 6

GERRIT_RESUME_WORKFLOW_FAMILY: tuple[str, ...] = (
    "address-review",
    "address-review-local",
)
WORKFLOW_READONLY_SUBCOMMANDS = frozenset(
    {"list", "ui", "status", "show", "delete"})

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PY_BIN_RE = re.compile(r"^py(?:thon(?:\d+(?:\.\d+)?)?)?$")
_CL_URL_RE = re.compile(r"/\+/(\d+)\b")
_CL_SHORT_RE = re.compile(r"^(?:ag|cl)/(\d+)$")
_STATE_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"--state(?:=|\s+)(?:STATE-)?([A-Za-z0-9_.-]+)"),
    re.compile(r"\bSTATE-([A-Za-z0-9_-]+)(?:\.ya?ml)?\b"),
    re.compile(
        r"""["']state_id["']\s*:\s*["'](?:STATE-)?([A-Za-z0-9_.-]+)["']"""),
    re.compile(r"\bResumed\s+session\s+(?:STATE-)?([A-Za-z0-9_-]+)\b"),
    re.compile(r"(?:^|[\s(,])state=(?:STATE-)?([A-Za-z0-9_-]+)\b"),
)
_SYNC_EXIT_TEXT_RE = re.compile(
    r"(?i)(?:^|\n)\s*(?:Command\s+)?exited\s+with\s+code\s+\d+\b"
    r"|\bexit\s+status\s+\d+\b")
_ASYNC_BG_TEXT_RE = re.compile(
    r"(?i)(?:running\s+in\s+(?:the\s+)?background"
    r"|moved\s+to\s+(?:the\s+)?background"
    r"|continu(?:ed|ing)\s+in\s+(?:the\s+)?background"
    r"|background\s+(?:task|command|process)"
    r"|command\s+is\s+still\s+running"
    r"|WaitMsBeforeAsync"
    r"|\b(?:TaskId|CommandId|task_id|command_id)\s*[:=]\s*\S+)")
_SYNC_TERMINAL_STATUSES = frozenset(
    {"failed", "error", "completed", "exited", "done", "succeeded", "success"})
_ASYNC_RUNNING_STATUSES = frozenset({
    "running", "background", "backgrounded", "pending", "in_progress", "async",
    "started"
})
_ASYNC_BOOL_KEYS = (
    "backgrounded",
    "is_background",
    "isBackground",
    "async",
    "is_async",
    "isAsync",
    "still_running",
    "stillRunning",
    "running",
)
_ASYNC_TASK_ID_KEYS = (
    "command_id",
    "commandId",
    "task_id",
    "taskId",
    "background_task_id",
    "backgroundTaskId",
)
_EXIT_CODE_KEYS = ("exit_code", "exitCode", "returncode", "return_code")
_OUTPUT_FIELD_KEYS = (
    "output",
    "stdout",
    "stderr",
    "content",
    "text",
    "message",
)


@dataclass(frozen=True)
class WorkflowCommandInvocation:
    """Parsed mutating `workflow` or `gerrit resume` CLI invocation."""

    kind: str
    workflow_name: str
    workflow_family: tuple[str, ...]
    explicit_state_id: str = ""
    target_cl: str = ""
    is_resume: bool = False


def clean_state_token(raw: str) -> str:
    """Strips optional `STATE-` prefix and validates safe state ID tokens."""
    token = raw.strip().strip("\"'").rstrip(".,;:)")
    if token.startswith("STATE-"):
        token = token[len("STATE-"):]
    return token if is_safe_state_token(token) else ""


def _exe_basename(token: str) -> str:
    """Returns normalized lowercase executable basename without script ext."""
    name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def normalize_cl_token(raw_cl: Any) -> str:
    """Normalizes a Gerrit CL number, URL, shortlink, or Change-Id token."""
    cleaned = str(raw_cl or "").strip()
    if not cleaned or cleaned.upper() == "HEAD":
        return ""
    url_match = _CL_URL_RE.search(cleaned)
    if url_match:
        return url_match.group(1)
    short_match = _CL_SHORT_RE.match(cleaned)
    if short_match:
        return short_match.group(1)
    return cleaned


def _strip_leading_wrappers(tokens: Sequence[str]) -> list[str]:
    """Strips leading env assignments, `env`, and optional Python launcher."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        if tok == "env":
            idx += 1
            while idx < len(tokens):
                if tokens[idx] in ("-u", "--unset") and idx + 1 < len(tokens):
                    idx += 2
                elif tokens[idx].startswith("-") or _ENV_ASSIGN_RE.match(
                        tokens[idx]):
                    idx += 1
                else:
                    break
            continue
        break
    if idx < len(tokens) and _PY_BIN_RE.match(_exe_basename(tokens[idx])):
        next_idx = idx + 1
        while next_idx < len(tokens) and tokens[next_idx].startswith("-"):
            if tokens[next_idx] in ("-c", "-m"):
                return list(tokens[idx:])
            next_idx += 1
        if next_idx < len(tokens) and _exe_basename(
                tokens[next_idx]) in ("emu-dev-cli", "__main__.py"):
            return list(tokens[next_idx:])
    return list(tokens[idx:])


def _parse_flag_options(
    tokens: Sequence[str],
    value_flags: frozenset[str],
) -> tuple[dict[str, str], list[str], bool]:
    """Parses option flags, positionals, and standalone help markers."""
    opts: dict[str, str] = {}
    positionals: list[str] = []
    has_help = False
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            continue
        if tok in ("-h", "--help"):
            has_help = True
            idx += 1
            continue
        matched = False
        for flag in value_flags:
            if tok == flag and idx + 1 < len(tokens):
                opts[flag] = tokens[idx + 1]
                idx += 2
                matched = True
                break
            if tok.startswith(f"{flag}="):
                opts[flag] = tok.split("=", 1)[1]
                idx += 1
                matched = True
                break
        if matched:
            continue
        if not tok.startswith("-"):
            positionals.append(tok)
        idx += 1
    return opts, positionals, has_help


def _parse_workflow_subcmd(
    rest: Sequence[str],) -> WorkflowCommandInvocation | None:
    """Parses `emu-dev-cli workflow ...` tokens into a mutating invocation."""
    if not rest or rest[0].startswith(
            "-") or rest[0] in WORKFLOW_READONLY_SUBCOMMANDS:
        return None
    wf_sub = rest[0]
    opts, positionals, has_help = _parse_flag_options(
        rest[1:],
        frozenset({"--state", "--workflow", "--step", "--prompt",
                   "--feedback"}),
    )
    if has_help:
        return None
    state_id = clean_state_token(opts.get("--state", ""))
    wf_opt = opts.get("--workflow", "").strip()
    if wf_sub in ("resume", "approve"):
        return WorkflowCommandInvocation(
            kind=f"workflow_{wf_sub}",
            workflow_name=wf_opt,
            workflow_family=(wf_opt,) if wf_opt else (),
            explicit_state_id=state_id,
            is_resume=True,
        )
    is_resume = bool(state_id) or ("resume" in positionals)
    return WorkflowCommandInvocation(
        kind="workflow_resume" if is_resume else "workflow_run",
        workflow_name=wf_sub,
        workflow_family=(wf_sub,),
        explicit_state_id=state_id,
        is_resume=is_resume,
    )


def _strip_matching_quotes(token: str) -> str:
    """Strips one pair of matching enclosing single or double quotes."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def _tokenize_segment(segment: str) -> list[str]:
    """Splits a shell segment, handling Windows quotes and backslashes."""
    posix_mode = os.name != "nt"
    try:
        tokens = shlex.split(segment, posix=posix_mode)
    except ValueError:
        return [_strip_matching_quotes(t) for t in segment.split()]
    if not posix_mode:
        return [_strip_matching_quotes(t) for t in tokens]
    if "\\" in segment:
        stripped = _strip_leading_wrappers(tokens)
        if not stripped or _exe_basename(
                stripped[0]) not in ("emu-dev-cli", "__main__.py"):
            with contextlib.suppress(ValueError):
                return [
                    _strip_matching_quotes(t)
                    for t in shlex.split(segment, posix=False)
                ]
    return tokens


def _parse_cli_segment(segment: str) -> WorkflowCommandInvocation | None:
    """Parses one top-level shell segment into a mutating workflow call."""
    tokens = _strip_leading_wrappers(_tokenize_segment(segment))
    if not tokens or _exe_basename(
            tokens[0]) not in ("emu-dev-cli", "__main__.py"):
        return None
    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-"):
        tok = tokens[idx]
        if tok in ("-h", "--help", "--version"):
            return None
        idx += 2 if (tok == "--log-file" and idx + 1 < len(tokens)) else 1
    if idx >= len(tokens):
        return None
    subcmd, rest = tokens[idx], tokens[idx + 1:]
    if subcmd == "workflow":
        return _parse_workflow_subcmd(rest)
    if subcmd == "gerrit":
        g_idx = 0
        while g_idx < len(rest) and rest[g_idx].startswith("-"):
            tok = rest[g_idx]
            if tok in ("-h", "--help"):
                return None
            if tok == "--host":
                g_idx += 2
            elif tok.startswith("--host="):
                g_idx += 1
            else:
                return None
        if g_idx < len(rest) and rest[g_idx] == "resume":
            opts, positionals, has_help = _parse_flag_options(
                rest[g_idx + 1:], frozenset({"--state", "--repo", "--prompt"}))
            if has_help:
                return None
            return WorkflowCommandInvocation(
                kind="gerrit_resume",
                workflow_name="address-review",
                workflow_family=GERRIT_RESUME_WORKFLOW_FAMILY,
                explicit_state_id=clean_state_token(opts.get("--state", "")),
                target_cl=(normalize_cl_token(positionals[0])
                           if positionals else ""),
                is_resume=True,
            )
    return None


def detect_mutating_workflow_invocation(
    command: str,) -> WorkflowCommandInvocation | None:
    """Detects a mutating `workflow` or `gerrit resume` CLI invocation."""
    if not command or not command.strip():
        return None
    for _, segment in iter_command_segments(command):
        parsed = _parse_cli_segment(segment)
        if parsed is not None:
            return parsed
    return None


def _collect_output_fragments(value: Any, depth: int = 0) -> list[str]:
    """Recursively extracts text strings from nested hook result structures."""
    if value is None or depth > _MAX_OUTPUT_EXTRACT_DEPTH:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, Mapping):
        fragments: list[str] = []
        for key in _OUTPUT_FIELD_KEYS:
            if key in value:
                fragments.extend(
                    _collect_output_fragments(value[key], depth + 1))
        return fragments
    if isinstance(value, (list, tuple)):
        fragments = []
        for item in value:
            fragments.extend(_collect_output_fragments(item, depth + 1))
        return fragments
    return []


def extract_tool_output_text(payload: Mapping[str, Any]) -> str:
    """Extracts normalized stdout/stderr/output text across hook schemas."""
    fragments: list[str] = []
    for root_key in ("result", "tool_response", "toolResponse"):
        if root_key in payload:
            fragments.extend(_collect_output_fragments(payload[root_key]))
    if not fragments:
        for fallback_key in ("output", "stdout", "stderr", "content"):
            if fallback_key in payload:
                fragments.extend(
                    _collect_output_fragments(payload[fallback_key]))
    return "\n".join(fragments)


def extract_state_ids_from_text(text: str) -> list[str]:
    """Extracts unique safe `state_id` tokens from workflow command output."""
    if not text:
        return []
    seen: list[str] = []
    for pattern in _STATE_TOKEN_PATTERNS:
        for match in pattern.finditer(text):
            cleaned = clean_state_token(match.group(1))
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
    return seen


def _iter_response_mappings(
    payload: Mapping[str, Any],) -> list[Mapping[str, Any]]:
    """Collects top-level and nested response dicts (excluding `tool_input`)."""
    mappings: list[Mapping[str, Any]] = [payload]
    for root_key in ("result", "tool_response", "toolResponse"):
        val = payload.get(root_key)
        if isinstance(val, Mapping):
            mappings.append(val)
            nested_out = val.get("output")
            if isinstance(nested_out, Mapping):
                mappings.append(nested_out)
    return mappings


def is_async_backgrounded_tool_response(payload: Mapping[str, Any]) -> bool:
    """Returns True iff `payload` indicates an async backgrounded task."""
    if str(payload.get("error") or "").strip():
        return False
    mappings = _iter_response_mappings(payload)
    for mapping in mappings:
        if mapping.get("is_error") is True or mapping.get("isError") is True:
            return False
        if mapping is not payload and str(mapping.get("error") or "").strip():
            return False
        for exit_key in _EXIT_CODE_KEYS:
            val = mapping.get(exit_key)
            if isinstance(val, int) and not isinstance(val, bool):
                return False
        status = str(mapping.get("status") or mapping.get("state") or
                     "").strip().lower()
        if status in _SYNC_TERMINAL_STATUSES:
            return False

    for mapping in mappings:
        if any(mapping.get(k) is True for k in _ASYNC_BOOL_KEYS):
            return True
        status = str(mapping.get("status") or mapping.get("state") or
                     "").strip().lower()
        if status in _ASYNC_RUNNING_STATUSES:
            return True
        for task_key in _ASYNC_TASK_ID_KEYS:
            val = mapping.get(task_key)
            if isinstance(val, str) and val.strip():
                return True

    output_text = extract_tool_output_text(payload)
    if _SYNC_EXIT_TEXT_RE.search(output_text):
        return False
    return bool(_ASYNC_BG_TEXT_RE.search(output_text))


def normalize_command_for_hash(command: str) -> str:
    """Normalizes shell command whitespace for deterministic hash keys."""
    return " ".join(command.strip().split())


def extract_correlation_id(payload: Mapping[str, Any]) -> str:
    """Extracts `tool_use_id` or `call_id` from a Jetski/host hook payload."""
    for key in ("tool_use_id", "toolUseId", "call_id", "callId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    tool_call = payload.get("toolCall") or payload.get("tool_call")
    if isinstance(tool_call, Mapping):
        for key in ("id", "tool_use_id", "toolUseId", "call_id", "callId"):
            val = tool_call.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


__all__ = [
    "GERRIT_RESUME_WORKFLOW_FAMILY",
    "WORKFLOW_READONLY_SUBCOMMANDS",
    "WorkflowCommandInvocation",
    "clean_state_token",
    "detect_mutating_workflow_invocation",
    "extract_correlation_id",
    "extract_state_ids_from_text",
    "extract_tool_output_text",
    "is_async_backgrounded_tool_response",
    "normalize_cl_token",
    "normalize_command_for_hash",
]
