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

"""Lifecycle hook handlers and deterministic guardrails for the AEMU Harness.

Implements Jetski Web & CLI lifecycle hooks:
  - PreToolUse (`pre-tool`): Enforces Semantic Commit Messages on direct `git commit`
    invocations and `--notify=OWNER` on Gerrit mutations.
  - PostToolUse (`post-tool`): Tracks spawned/stopped emulator instances and
    workflow executions in the per-conversation Session Ledger, appends failure
    diagnostics, warns when a goldfish commit or upload changes
    concurrency-sensitive code without touching a test, and appends non-blocking
    `[AEMU Harness Code Advisory]` suggestions to applied file edits.
  - PreInvocation (`pre-invocation`): Injects active `emu-dev-cli` workflow state
    and tracked emulator context as an `<ephemeralMessage>`.
  - SessionStart (`session-start`): Initializes the conversation ledger.
  - Stop (`stop`): Automatically continues active `RUNNING` workflows (bounded by
    `MAX_STOP_CONTINUATIONS`) and warns about leaked emulator instances.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from commands.harness.code_guardrails import (
    build_file_edit_advisory,
    evaluate_file_edit_payload,
    extract_command_line,
    extract_tool_args,
    extract_tool_name,
)
from commands.harness.command_rewrite import rewrite_command_if_needed
from commands.harness.commit_guardrails import evaluate_git_commit_command
from commands.harness.concurrency_test_check import build_concurrency_test_warning
from commands.harness.constants import (
    AVD_FLAG_PATTERN,
    EMU_LAUNCH_CMD_PATTERN,
    EMU_TEARDOWN_CMD_PATTERN,
    FILE_EDIT_TOOL_NAMES,
    HookDecision,
    HookEvent,
    LedgerEventKind,
    SHELL_COMMAND_TOOL_NAMES,
)
from commands.harness.diagnostics import enrich_post_tool_result
from commands.harness.gerrit_mutation_guardrails import (
    evaluate_gerrit_mutation_command,
)
from commands.harness.ledger import SessionLedgerStore
from commands.harness.session_binding import (
    bind_post_tool_workflow_session,
    build_pre_invocation_workflow_lines,
    discover_active_workflows,
    evaluate_stop_hook,
    record_pre_tool_workflow_snapshot,
)
from commands.harness.terminal_title import TerminalTitleUpdater
from commands.harness.upload_guardrails import evaluate_upload_command
from core.actor_policy import ActorPolicy, resolve_actor_policy
from core.shell_segments import (
    ScannedShellSegment,
    scan_normalized_shell_segments,
)


_extract_command_line = extract_command_line
_extract_tool_name = extract_tool_name


def _extract_workspace_dir(payload: Dict[str, Any]) -> Optional[Path]:
    """Extracts the active workspace directory from a Jetski hook payload."""
    args = extract_tool_args(payload)
    for key in ("Cwd", "cwd"):
        arg_val = args.get(key)
        if isinstance(arg_val, str) and arg_val.strip():
            return Path(arg_val.strip()).expanduser()

    ws_paths = payload.get("workspacePaths") or payload.get("workspace_paths")
    if isinstance(ws_paths, list):
        for entry in ws_paths:
            if isinstance(entry, str) and entry.strip():
                cand = Path(entry.strip()).expanduser()
                if cand.exists():
                    return cand
        if ws_paths and isinstance(ws_paths[0], str) and ws_paths[0].strip():
            return Path(ws_paths[0].strip()).expanduser()

    for key in ("cwd", "workspacePath", "workspace_path"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return Path(val.strip()).expanduser()
    return None


def evaluate_gerrit_command(
    command: str,
    *,
    actor_policy: Optional[ActorPolicy] = None,
    segments: Optional[Sequence[ScannedShellSegment]] = None,
    allow_missing_notify_rewrite: bool = False,
) -> Optional[Tuple[bool, str]]:
    """Checks shell command for `ActorPolicy`-keyed Gerrit/REST/CLI safety."""
    return evaluate_gerrit_mutation_command(
        command,
        actor_policy=actor_policy,
        segments=segments,
        allow_missing_notify_rewrite=allow_missing_notify_rewrite,
    )


def handle_pre_tool_hook(
    payload: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
    state_root: Optional[Path] = None,
    *,
    actor_policy: Optional[ActorPolicy] = None,
) -> Dict[str, Any]:
    """Handles Jetski `PreToolUse` hook events."""
    ledger_store = store or SessionLedgerStore()
    conversation_id = payload.get("conversationId") or payload.get("conversation_id")
    tool_name = _extract_tool_name(payload)

    if tool_name in FILE_EDIT_TOOL_NAMES:
        verdict = evaluate_file_edit_payload(payload)
        if verdict is not None:
            allowed, reason = verdict
            if not allowed:
                ledger_store.record_event(
                    conversation_id,
                    LedgerEventKind.CODE_GUARDRAIL_BLOCKED,
                    reason.splitlines()[0],
                    {"tool": tool_name, "reason": reason},
                )
                return {
                    "decision": HookDecision.DENY.value,
                    "reason": reason,
                }
        return {"decision": HookDecision.ALLOW.value}

    if tool_name and tool_name not in SHELL_COMMAND_TOOL_NAMES:
        return {"decision": HookDecision.ALLOW.value}

    command = _extract_command_line(payload)
    if not command:
        return {"decision": HookDecision.ALLOW.value}

    default_cwd = _extract_workspace_dir(payload)
    try:
        base_cwd = str(
            (default_cwd or Path.cwd()).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        base_cwd = str(default_cwd or ".")
    policy = actor_policy if actor_policy is not None else resolve_actor_policy()
    scan = scan_normalized_shell_segments(command, initial_cwd=base_cwd)
    segments = scan.segments

    for evaluator in (
        lambda cmd: evaluate_gerrit_command(
            cmd, actor_policy=policy, segments=segments,
            allow_missing_notify_rewrite=True),
        lambda cmd: evaluate_git_commit_command(
            cmd, default_cwd=default_cwd, actor_policy=policy, scan=scan),
        lambda cmd: evaluate_upload_command(
            cmd, default_cwd=default_cwd, actor_policy=policy,
            segments=segments),
    ):
        verdict = evaluator(command)
        if verdict is None:
            continue
        allowed, reason = verdict
        if not allowed:
            ledger_store.record_event(
                conversation_id,
                LedgerEventKind.GUARDRAIL_BLOCKED,
                reason.splitlines()[0],
                {"command": command, "reason": reason},
            )
            return {
                "decision": HookDecision.DENY.value,
                "reason": reason,
            }
        ledger_store.record_event(
            conversation_id,
            LedgerEventKind.GUARDRAIL_ALLOWED,
            reason,
            {"command": command},
        )

    rewrite_result = rewrite_command_if_needed(
        command, actor_policy=policy, segments=segments)
    effective_command = rewrite_result[0] if rewrite_result else command
    if rewrite_result is not None:
        post_check = evaluate_gerrit_command(
            effective_command, actor_policy=policy)
        if post_check is not None and not post_check[0]:
            ledger_store.record_event(
                conversation_id,
                LedgerEventKind.GUARDRAIL_BLOCKED,
                post_check[1].splitlines()[0],
                {"command": effective_command, "reason": post_check[1]},
            )
            return {
                "decision": HookDecision.DENY.value,
                "reason": post_check[1],
            }

    record_pre_tool_workflow_snapshot(
        payload,
        command,
        effective_command,
        store=ledger_store,
        state_root=state_root,
    )

    if rewrite_result is not None:
        rewritten_cmd, rewrite_reason = rewrite_result
        ledger_store.record_event(
            conversation_id,
            LedgerEventKind.COMMAND_REWRITTEN,
            rewrite_reason,
            {"original_command": command, "rewritten_command": rewritten_cmd},
        )
        return {
            "decision": HookDecision.ALLOW.value,
            "reason": rewrite_reason,
            "overwrite": {
                "CommandLine": rewritten_cmd,
            },
        }

    return {"decision": HookDecision.ALLOW.value}


def _append_file_edit_advisory(
    payload: Dict[str, Any],
    ledger_store: SessionLedgerStore,
    conversation_id: Optional[str],
    tool_name: str,
) -> Dict[str, Any]:
    """Appends non-blocking code advisories to the result of an applied file edit."""
    if str(payload.get("error") or "").strip():
        return {}
    advisory = build_file_edit_advisory(payload)
    if advisory is None:
        return {}
    ledger_store.record_event(
        conversation_id,
        LedgerEventKind.CODE_ADVISORY_ISSUED,
        advisory.splitlines()[1].strip()[:160],
        {"tool": tool_name, "advisory": advisory},
    )
    result = str(payload.get("result") or "")
    return {
        "overwriteResult": (
            f"{result.rstrip()}\n\n{advisory}\n" if result.strip() else f"{advisory}\n"
        )
    }


def handle_post_tool_hook(
    payload: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
    state_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Handles Jetski `PostToolUse` hook events to track emulator and workflow state."""
    ledger_store = store or SessionLedgerStore()
    conversation_id = payload.get("conversationId") or payload.get("conversation_id")
    tool_name = _extract_tool_name(payload)
    if tool_name in FILE_EDIT_TOOL_NAMES:
        return _append_file_edit_advisory(payload, ledger_store, conversation_id, tool_name)
    if tool_name and tool_name not in SHELL_COMMAND_TOOL_NAMES:
        return {}

    command = _extract_command_line(payload)
    if not command:
        return {}

    if EMU_LAUNCH_CMD_PATTERN.search(command) and "--dry-run" not in command:
        avd_match = AVD_FLAG_PATTERN.search(command)
        avd_name = avd_match.group(1) if avd_match else "default-avd"
        ledger_store.register_emulator_launch(conversation_id, avd_name, command)

    elif EMU_TEARDOWN_CMD_PATTERN.search(command):
        ledger_store.register_emulator_teardown(conversation_id, command)

    bind_post_tool_workflow_session(
        payload,
        command,
        store=ledger_store,
        state_root=state_root,
    )

    overwritten_result: Optional[str] = None
    enriched = enrich_post_tool_result(command, payload)
    if enriched is not None:
        overwritten_result, diag_summary = enriched
        ledger_store.record_event(
            conversation_id,
            LedgerEventKind.DIAGNOSTIC_INJECTED,
            diag_summary,
            {"command": command},
        )

    concurrency_warning = build_concurrency_test_warning(
        command, payload, default_cwd=_extract_workspace_dir(payload)
    )
    if concurrency_warning is not None:
        base_result = (
            overwritten_result
            if overwritten_result is not None
            else str(payload.get("result") or "")
        )
        overwritten_result = (
            f"{base_result.rstrip()}\n\n{concurrency_warning}\n"
            if base_result.strip()
            else f"{concurrency_warning}\n"
        )
        ledger_store.record_event(
            conversation_id,
            LedgerEventKind.CONCURRENCY_TEST_WARNING,
            concurrency_warning.splitlines()[1].strip(),
            {"command": command},
        )

    if overwritten_result is not None:
        return {"overwriteResult": overwritten_result}
    return {}


def handle_session_start_hook(
    payload: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
) -> Dict[str, Any]:
    """Handles Jetski `SessionStart` hook events."""
    ledger_store = store or SessionLedgerStore()
    conversation_id = payload.get("conversationId") or payload.get("conversation_id")

    def _reset(ledger: Dict[str, Any]) -> None:
        ledger["stop_continuations"] = 0
        ledger["last_continued_watermark"] = None

    ledger_store.mutate(conversation_id, _reset)
    return {}


GRPC_PLAYBOOK_EPHEMERAL_CONTEXT: str = (
    "Goldfish gRPC Plugin Playbook (`emulator/plugin/grpc/AGENTS.md` & `//emulator/libs/grpc_utils`):\n"
    "  - Prefer the `//emulator/libs/grpc_utils` wrappers below over subclassing raw `grpc::ServerWriteReactor` / `grpc::ServerReadReactor`; deviate only when they cannot express the RPC.\n"
    "  - Server event/state streams (`//emulator/libs/grpc_utils:event-stream`, `#include \"android/emulation/control/grpc_event_stream_support.h\"`):\n"
    "    * `android::emulation::control::StateStreamWriter<T, Event, Source, max_q, recycle, Reactor>`: First choice when RPC streams current device state (sends initial snapshot via `populate_fn(T*)`, then fresh snapshots when `source` fires).\n"
    "    * `android::emulation::control::UniqueEventStreamWriter<T, Source>`: Deduplicates consecutive identical proto messages (`MessageDifferencer::Equals`).\n"
    "    * `android::emulation::control::GenericEventStreamWriter<T>`: Forwards discrete events without an initial snapshot.\n"
    "    * `android::emulation::control::BaseEventStreamWriter<T, Event, Source>`: Base class for custom event writers (call `this->Subscribe()` at the end of the subclass constructor).\n"
    "  - Client/Server async streams (`//emulator/libs/grpc_utils:async`, `#include \"android/emulation/control/simple_async_grpc.h\"`):\n"
    "    * `::SimpleServerLambdaReader<R>` / `::SimpleServerReader<R>`: First choice for client-streaming RPCs (`stream Req`).\n"
    "    * `::SimpleServerLambdaWriter<W>` / `::SimpleServerWriter<W>`: Callback-driven server stream without an `EventChangeSupport` source.\n"
    "    * `::ErrorServerWriter<W>`: Immediately finishes a server stream with a non-OK `grpc::Status` and self-deletes in `OnDone()`.\n"
    "  - Status translation (`//emulator/libs/grpc_utils:absl_translate`, `#include \"android/emulation/control/absl_status_translate.h\"`):\n"
    "    * Prefer `android::emulation::control::AbslStatusToGrpcStatus` and `GrpcStatusToAbslStatus` over hand-rolled `absl::Status` <-> `grpc::Status` switch blocks.\n"
    "  - Lock ordering & unit testing: Acquire `EventChangeSupport` listener mutex before `reactor_lock_`, never perform blocking I/O under `reactor_lock_`, and test streaming reactors hermetically with `FakeWriteReactor<T>` (`//emulator/plugin/grpc/services/v2/test:grpc_v2_service_test`)."
)


def _contains_grpc_plugin_reference(value: Any) -> bool:
    """Returns True if `value` (recursively) references `emulator/plugin/grpc`."""
    if isinstance(value, str):
        norm = value.replace("\\", "/")
        return "emulator/plugin/grpc" in norm
    if isinstance(value, dict):
        return any(_contains_grpc_plugin_reference(v) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_grpc_plugin_reference(item) for item in value)
    return False


def _should_inject_grpc_playbook_context(
    payload: Dict[str, Any],
    ledger: Dict[str, Any],
) -> bool:
    """Returns True when invocation payload or session ledger targets `emulator/plugin/grpc`."""
    if _contains_grpc_plugin_reference(payload):
        return True
    events = ledger.get("events")
    if isinstance(events, list) and _contains_grpc_plugin_reference(events[-10:]):
        return True
    return False


def handle_pre_invocation_hook(
    payload: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
    state_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Handles Jetski `PreInvocation` hook events by injecting active workflow/emulator/gRPC context."""
    ledger_store = store or SessionLedgerStore()
    conversation_id = payload.get("conversationId") or payload.get("conversation_id")
    workflow_lines = build_pre_invocation_workflow_lines(
        conversation_id,
        store=ledger_store,
        state_root=state_root,
    )
    ledger = ledger_store.load(conversation_id)
    active_emulators = ledger.get("active_emulators", [])
    inject_grpc_playbook = _should_inject_grpc_playbook_context(payload, ledger)

    if not workflow_lines and not active_emulators and not inject_grpc_playbook:
        return {}

    lines: List[str] = ["[AEMU Custom Agent Harness Context]"]
    lines.extend(workflow_lines)

    if active_emulators:
        avd_list = ", ".join(str(e.get("avd", "unknown")) for e in active_emulators)
        lines.append(
            f"Tracked Running Emulator Instances: {avd_list} "
            "(remember to shut down spawned emulators when testing finishes)."
        )

    if inject_grpc_playbook:
        lines.append(GRPC_PLAYBOOK_EPHEMERAL_CONTEXT)

    return {
        "injectSteps": [
            {
                "ephemeralMessage": "\n".join(lines),
            }
        ]
    }


def handle_stop_hook(
    payload: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
    state_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Handles Jetski `Stop` hook events.

    If a bound `emu-dev-cli` workflow is still in `RUNNING` or `RETRY` state for this
    conversation, automatically requests continuation up to `MAX_STOP_CONTINUATIONS` times.
    """
    ledger_store = store or SessionLedgerStore()
    return evaluate_stop_hook(
        payload,
        store=ledger_store,
        state_root=state_root,
    )


def dispatch_hook_event(
    event: str,
    payload: Dict[str, Any],
    store: Optional[SessionLedgerStore] = None,
    state_root: Optional[Path] = None,
    title_updater: Optional[TerminalTitleUpdater] = None,
    *,
    actor_policy: Optional[ActorPolicy] = None,
) -> Dict[str, Any]:
    """Dispatches a Jetski hook event name to its corresponding handler."""
    ledger_store = store or SessionLedgerStore()
    normalized = event.strip().lower()
    if normalized == HookEvent.PRE_TOOL.value:
        response = handle_pre_tool_hook(
            payload,
            store=ledger_store,
            state_root=state_root,
            actor_policy=actor_policy,
        )
    elif normalized == HookEvent.POST_TOOL.value:
        response = handle_post_tool_hook(
            payload, store=ledger_store, state_root=state_root
        )
    elif normalized == HookEvent.PRE_INVOCATION.value:
        response = handle_pre_invocation_hook(
            payload, store=ledger_store, state_root=state_root
        )
    elif normalized == HookEvent.SESSION_START.value:
        response = handle_session_start_hook(payload, store=ledger_store)
    elif normalized == HookEvent.STOP.value:
        response = handle_stop_hook(
            payload, store=ledger_store, state_root=state_root
        )
    else:
        return {}

    try:
        updater = title_updater or TerminalTitleUpdater(base_dir=ledger_store.base_dir)
        updater.handle_event(normalized, payload, response=response)
    except Exception:
        pass
    return response
