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
"""Session-scoped workflow binding, lease resolution, and Stop orchestration.

Unifies `PreToolUse`, `PostToolUse`, `PreInvocation`, and `Stop` hook workflow
tracking atop `lib.workflow_state_summary` and `SessionLedgerStore` with zero
`yaml` or `workflows.*` imports.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
import time
from typing import Any

from commands.harness.constants import (
    HookDecision,
    LedgerEventKind,
    MAX_STOP_CONTINUATIONS,
)
from commands.harness.ledger import (
    SessionLedgerStore,
    append_ledger_event,
)
from commands.harness.workflow_cli_parser import (
    GERRIT_RESUME_WORKFLOW_FAMILY,
    WORKFLOW_READONLY_SUBCOMMANDS,
    WorkflowCommandInvocation,
    detect_mutating_workflow_invocation,
    extract_correlation_id,
    extract_state_ids_from_text,
    extract_tool_output_text,
    is_async_backgrounded_tool_response,
    normalize_command_for_hash,
)
from commands.harness.workflow_snapshots import (
    COARSE_CLOCK_TOLERANCE_NS,
    PENDING_LAUNCH_LEASE_TTL_SEC,
    PRE_TOOL_SNAPSHOT_MAX_ENTRIES,
    PRE_TOOL_SNAPSHOT_TTL_SEC,
    PendingWorkflowLaunchLease,
    PreToolSnapshotEntry,
    PreToolSnapshotStore,
    snapshot_state_baseline,
)
from commands.harness.workflow_state_backfill import (
    backfill_workflow_conversation_id,
    find_matching_fallback_summary,
    resolve_pending_launch_leases,
    sibling_claimed_state_ids,
    try_claim_summary,
)
from core.process import ProcessRunner
from lib.workflow_lease_os import coerce_non_negative_int
from lib.workflow_state_summary import (
    WorkflowSummaryDict,
    list_workflow_summaries,
    resolve_default_state_base_dir,
)

_NS_PER_SEC = 1_000_000_000


def get_workflow_state_root() -> Path:
    """Returns the root directory where `emu-dev-cli workflow` stores state."""
    return resolve_default_state_base_dir(create=False)


def format_workflow_resume_command(workflow_name: str, state_id: str) -> str:
    """Returns the canonical CLI command to resume a workflow session."""
    return f"emu-dev-cli workflow {workflow_name} --state={state_id}"


def is_workflow_bound_to_session(
    wf: Mapping[str, Any],
    conversation_id: str | None,
    bound_ids: Collection[str] | None,
) -> bool:
    """Returns True iff `wf` belongs to `conversation_id` or `bound_ids`.

    Requires `wf["state_id"] in bound_ids` whenever `wf["conversation_id"]` is
    empty so an empty `conversation_id` never wildcard-matches unbound sessions.
    """
    conv_id = (conversation_id or "").strip()
    wf_conv = str(wf.get("conversation_id") or "").strip()
    state_id = str(wf.get("state_id") or "").strip()
    if wf_conv:
        return bool(conv_id and wf_conv == conv_id)
    if not state_id or not bound_ids:
        return False
    return state_id in {
        str(item).strip() for item in bound_ids if str(item).strip()
    }


def discover_active_workflows(
    conversation_id: str | None = None,
    state_root: Path | None = None,
    *,
    bound_state_ids: Collection[str] | None = None,
    process_runner: ProcessRunner | None = None,
) -> list[WorkflowSummaryDict]:
    """Discovers active workflow sessions using canonical summary records."""
    root = state_root or get_workflow_state_root()
    summaries = list_workflow_summaries(
        state_root=root,
        conversation_id=(None
                         if bound_state_ids is not None else conversation_id),
        active_only=True,
        include_sub_workflows=False,
        process_runner=process_runner,
    )
    if bound_state_ids is not None:
        return [
            wf for wf in summaries if is_workflow_bound_to_session(
                wf, conversation_id, bound_state_ids)
        ]
    return summaries


def record_pre_tool_workflow_snapshot(
    payload: Mapping[str, Any],
    command: str,
    effective_command: str,
    *,
    store: SessionLedgerStore,
    state_root: Path | None = None,
    now_ns: int | None = None,
    process_runner: ProcessRunner | None = None,
) -> PreToolSnapshotEntry | None:
    """Snapshots workflow state iff `effective_command` mutates workflows."""
    if detect_mutating_workflow_invocation(effective_command) is None:
        return None
    conversation_id = payload.get("conversationId") or payload.get(
        "conversation_id")
    ts_ns = time.time_ns() if now_ns is None else int(now_ns)
    state_ids, state_meta = snapshot_state_baseline(
        state_root, process_runner=process_runner)
    return PreToolSnapshotStore(base_dir=store.base_dir).record(
        conversation_id,
        payload,
        command,
        effective_command,
        pre_tool_state_ids=state_ids,
        pre_tool_state_meta=state_meta,
        tool_start_ns=ts_ns,
        now_ns=ts_ns,
    )


def _find_summary_by_id(
    summaries: list[WorkflowSummaryDict],
    state_id: str,
    workflow_family: tuple[str, ...],
) -> WorkflowSummaryDict | None:
    """Finds `state_id` in `summaries`, preferring `workflow_family`."""
    return next(
        (wf for wf in summaries if wf["state_id"] == state_id and
         (not workflow_family or wf["workflow_name"] in workflow_family)),
        None,
    ) or next((wf for wf in summaries if wf["state_id"] == state_id), None)


def _match_explicit_or_output_summary(
    summaries: list[WorkflowSummaryDict],
    invocation: WorkflowCommandInvocation,
    payload: Mapping[str, Any],
    conversation_id: str | None,
    *,
    store: SessionLedgerStore,
    sibling_claimed: set[str],
) -> tuple[str | None, bool]:
    """Attempts binding via `--state` flag or normalized tool output."""
    if invocation.explicit_state_id:
        matched = _find_summary_by_id(summaries, invocation.explicit_state_id,
                                      invocation.workflow_family)
        if matched is None:
            return None, False
        if try_claim_summary(matched,
                             conversation_id,
                             store=store,
                             sibling_claimed=sibling_claimed):
            return matched["state_id"], False
        return None, True

    for sid in extract_state_ids_from_text(extract_tool_output_text(payload)):
        matched = _find_summary_by_id(summaries, sid,
                                      invocation.workflow_family)
        if matched is not None and try_claim_summary(
                matched,
                conversation_id,
                store=store,
                sibling_claimed=sibling_claimed):
            return matched["state_id"], False
    return None, False


def bind_post_tool_workflow_session(
    payload: Mapping[str, Any],
    command: str,
    *,
    store: SessionLedgerStore,
    state_root: Path | None = None,
    now_ns: int | None = None,
    process_runner: ProcessRunner | None = None,
) -> str | None:
    """Binds a workflow session from CLI flags, output, delta, or lease."""
    invocation = detect_mutating_workflow_invocation(command)
    if invocation is None:
        return None
    conversation_id = payload.get("conversationId") or payload.get(
        "conversation_id")
    conv_id = str(conversation_id or "").strip()
    ts_ns = time.time_ns() if now_ns is None else int(now_ns)
    snapshot = PreToolSnapshotStore(base_dir=store.base_dir).consume(
        conversation_id, payload, command, now_ns=ts_ns)
    summaries = list_workflow_summaries(
        state_root=state_root or get_workflow_state_root(),
        active_only=False,
        include_sub_workflows=False,
        process_runner=process_runner,
    )
    sibling_claimed = sibling_claimed_state_ids(store, conversation_id)

    bound_id, explicit_foreign = _match_explicit_or_output_summary(
        summaries,
        invocation,
        payload,
        conversation_id,
        store=store,
        sibling_claimed=sibling_claimed,
    )
    if (bound_id is None and not explicit_foreign and
            not invocation.explicit_state_id and snapshot is not None):
        self_bound_ids = store.load(conversation_id).get(
            "bound_workflow_state_ids") or ()
        fallback = find_matching_fallback_summary(
            summaries,
            workflow_family=invocation.workflow_family,
            target_cl=invocation.target_cl,
            is_resume=invocation.is_resume,
            pre_tool_state_ids=snapshot.pre_tool_state_ids,
            pre_tool_state_meta=snapshot.pre_tool_state_meta,
            tool_start_ns=snapshot.tool_start_ns,
            conv_id=conv_id,
            sibling_claimed=sibling_claimed,
            self_bound_ids=self_bound_ids,
        )
        if fallback is not None and try_claim_summary(
                fallback,
                conversation_id,
                store=store,
                sibling_claimed=sibling_claimed):
            bound_id = fallback["state_id"]

    pending_lease: PendingWorkflowLaunchLease | None = None
    if (bound_id is None and not explicit_foreign and
            is_async_backgrounded_tool_response(payload)):
        pending_lease = PendingWorkflowLaunchLease(
            workflow_family=invocation.workflow_family,
            target_cl=invocation.target_cl,
            pre_tool_state_meta=(dict(snapshot.pre_tool_state_meta)
                                 if snapshot is not None else {}),
            tool_start_ns=(snapshot.tool_start_ns
                           if snapshot is not None else ts_ns),
            expires_at_ns=ts_ns + PENDING_LAUNCH_LEASE_TTL_SEC * _NS_PER_SEC,
            is_resume=invocation.is_resume,
            explicit_state_id=invocation.explicit_state_id,
        )

    def _update_ledger(ledger: dict[str, Any]) -> None:
        bound_list = ledger.setdefault("bound_workflow_state_ids", [])
        if bound_id and bound_id not in bound_list:
            bound_list.append(bound_id)
        leases = [
            lease.to_dict()
            for raw in ledger.get("pending_workflow_launches") or ()
            if (lease := PendingWorkflowLaunchLease.from_dict(raw)
               ) is not None and lease.expires_at_ns > ts_ns
        ]
        if pending_lease is not None:
            leases.append(pending_lease.to_dict())
        ledger["pending_workflow_launches"] = leases
        append_ledger_event(
            ledger,
            LedgerEventKind.WORKFLOW_UPDATED,
            f"Executed workflow command: {command[:80]}",
            {
                "command": command,
                "state_id": bound_id or invocation.explicit_state_id or None,
            },
        )

    store.mutate(conversation_id, _update_ledger)
    return bound_id


def build_pre_invocation_workflow_lines(
    conversation_id: str | None,
    *,
    store: SessionLedgerStore,
    state_root: Path | None = None,
    now_ns: int | None = None,
    process_runner: ProcessRunner | None = None,
) -> list[str]:
    """Builds `PreInvocation` context lines for workflows bound to session."""
    resolve_pending_launch_leases(
        conversation_id,
        store=store,
        state_root=state_root,
        now_ns=now_ns,
        process_runner=process_runner,
    )
    bound_ids = store.load(conversation_id).get(
        "bound_workflow_state_ids") or []
    active_workflows = discover_active_workflows(
        conversation_id=conversation_id,
        state_root=state_root,
        bound_state_ids=bound_ids,
        process_runner=process_runner,
    )
    if not active_workflows:
        return []
    lines = ["Active emu-dev-cli Workflows:"]
    for wf in active_workflows[:3]:
        cmd = format_workflow_resume_command(wf["workflow_name"],
                                             wf["state_id"])
        lines.append(
            f"  - {wf['workflow_name']} (state={wf['state_id']}, "
            f"status={wf['state']}, step={wf['step']}): resume via `{cmd}`")
    return lines


def _watermark_advanced(
    prev_watermark: Any,
    current_watermark: Mapping[str, Any],
) -> bool:
    """Returns True if the workflow session changed or step moved forward."""
    if not isinstance(prev_watermark, Mapping):
        return False
    prev_sid = str(prev_watermark.get("state_id") or "")
    curr_sid = str(current_watermark.get("state_id") or "")
    if not prev_sid or prev_sid != curr_sid:
        return True
    return int(current_watermark.get("step", 0)) > coerce_non_negative_int(
        prev_watermark.get("step"))


def evaluate_stop_hook(
    payload: Mapping[str, Any],
    *,
    store: SessionLedgerStore,
    state_root: Path | None = None,
    now_ns: int | None = None,
    process_runner: ProcessRunner | None = None,
) -> dict[str, Any]:
    """Evaluates `Stop` continuation with active-runner and watermark rules."""
    conversation_id = payload.get("conversationId") or payload.get(
        "conversation_id")
    remaining_leases = resolve_pending_launch_leases(
        conversation_id,
        store=store,
        state_root=state_root,
        now_ns=now_ns,
        process_runner=process_runner,
    )
    bound_ids = store.load(conversation_id).get(
        "bound_workflow_state_ids") or []
    bound_workflows = discover_active_workflows(
        conversation_id=conversation_id,
        state_root=state_root,
        bound_state_ids=bound_ids,
        process_runner=process_runner,
    )
    idle_resumable = [wf for wf in bound_workflows if wf["is_auto_resumable"]]
    has_active_background = bool(remaining_leases) or any(
        wf["is_runner_active"] for wf in bound_workflows)
    response: dict[str, Any] = {"decision": HookDecision.STOP.value}

    def _decide(ledger: dict[str, Any]) -> bool:
        nonlocal response
        continuations = coerce_non_negative_int(
            ledger.get("stop_continuations"))
        prev_watermark = ledger.get("last_continued_watermark")
        if has_active_background:
            response = {"decision": HookDecision.STOP.value}
            return False
        if not idle_resumable:
            changed = continuations != 0 or prev_watermark is not None
            ledger["stop_continuations"] = 0
            ledger["last_continued_watermark"] = None
            response = {"decision": HookDecision.STOP.value}
            return changed

        wf = idle_resumable[0]
        current_watermark = {"state_id": wf["state_id"], "step": wf["step"]}
        if _watermark_advanced(prev_watermark, current_watermark):
            continuations = 0
        if continuations < MAX_STOP_CONTINUATIONS:
            next_cont = continuations + 1
            ledger["stop_continuations"] = next_cont
            ledger["last_continued_watermark"] = current_watermark
            resume_cmd = format_workflow_resume_command(wf["workflow_name"],
                                                        wf["state_id"])
            reason = (
                f"Active emu-dev-cli workflow '{wf['workflow_name']}' "
                f"(state {wf['state_id']}) is still {wf['state']} "
                f"at step {wf['step']} "
                f"(auto-continuation {next_cont}/{MAX_STOP_CONTINUATIONS}). "
                f"Run `{resume_cmd}` to verify and advance the workflow.")
            append_ledger_event(
                ledger,
                LedgerEventKind.STOP_CONTINUED,
                reason,
                {"workflow": dict(wf)},
            )
            response = {
                "decision": HookDecision.CONTINUE.value,
                "reason": reason,
            }
            return True
        response = {"decision": HookDecision.STOP.value}
        return False

    store.mutate(conversation_id, _decide)
    return response


__all__ = [
    "COARSE_CLOCK_TOLERANCE_NS",
    "GERRIT_RESUME_WORKFLOW_FAMILY",
    "PENDING_LAUNCH_LEASE_TTL_SEC",
    "PRE_TOOL_SNAPSHOT_MAX_ENTRIES",
    "PRE_TOOL_SNAPSHOT_TTL_SEC",
    "WORKFLOW_READONLY_SUBCOMMANDS",
    "PendingWorkflowLaunchLease",
    "PreToolSnapshotEntry",
    "PreToolSnapshotStore",
    "WorkflowCommandInvocation",
    "backfill_workflow_conversation_id",
    "bind_post_tool_workflow_session",
    "build_pre_invocation_workflow_lines",
    "detect_mutating_workflow_invocation",
    "discover_active_workflows",
    "evaluate_stop_hook",
    "extract_correlation_id",
    "extract_state_ids_from_text",
    "extract_tool_output_text",
    "format_workflow_resume_command",
    "get_workflow_state_root",
    "is_async_backgrounded_tool_response",
    "is_workflow_bound_to_session",
    "normalize_command_for_hash",
    "record_pre_tool_workflow_snapshot",
    "resolve_pending_launch_leases",
]
