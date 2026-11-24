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
"""Atomic zero-PyYAML `conversation_id` backfill and fallback session matching.

Handles compare-and-bind ownership checks, strict
`write_yaml -> stat_yaml -> write_summary_json` backfill ordering under a
canonical cross-process `.state.lock`, sibling-ledger scans, and CL matching.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
import contextlib
import os
from pathlib import Path
import re
import time
from typing import Any

from commands.harness.ledger import (
    SessionLedgerStore,
    sanitize_conversation_id,
)
from commands.harness.workflow_cli_parser import normalize_cl_token
from commands.harness.workflow_snapshots import (
    COARSE_CLOCK_TOLERANCE_NS,
    PendingWorkflowLaunchLease,
)
from commands.harness.workflow_yaml_patch import (
    inject_conversation_id_yaml as _inject_conversation_id_yaml,
    strip_yaml_inline_comment as _strip_yaml_inline_comment,
)
from core.process import ProcessRunner
from lib.path_utils import read_json_dict
from lib.workflow_lease_os import (
    atomic_write_file_0600,
    atomic_write_json_0600,
    coerce_non_negative_int,
    companion_path,
    exclusive_file_lock,
)
from lib.workflow_state_summary import (
    MAX_STATE_YAML_BYTES,
    STATE_LOCK_SUFFIX,
    SUMMARY_SUFFIX,
    WorkflowSummaryDict,
    WorkflowSummaryRecord,
    build_summary_record,
    list_workflow_summaries,
    load_yaml_state_dict,
    parse_yaml_state_text,
    resolve_default_state_base_dir,
)

_CL_META_LINE_RE = re.compile(
    r"""^\s+(?:cl|cl_number|change_id):\s*["']?([^"'\s#]+)["']?""")


def backfill_workflow_conversation_id(
    state_file: str | Path,
    conversation_id: str,
) -> bool:
    """Atomically backfills `conversation_id` into YAML and `.summary.json`."""
    conv_id = conversation_id.strip()
    if not conv_id:
        return False
    path = Path(state_file)
    with exclusive_file_lock(companion_path(path, STATE_LOCK_SUFFIX)):
        try:
            before_stat = os.stat(path)
            if before_stat.st_size > MAX_STATE_YAML_BYTES:
                return False
            original_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
        raw_state = parse_yaml_state_text(original_text)
        if raw_state is None:
            return False
        raw_meta = raw_state.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        existing_conv = str(meta.get("conversation_id") or "").strip()
        if existing_conv and existing_conv != conv_id:
            return False

        summary_path = companion_path(path, SUMMARY_SUFFIX)
        existing_summary = WorkflowSummaryRecord.from_dict(
            read_json_dict(summary_path))
        preserved_created = (
            coerce_non_negative_int(raw_state.get("created_at_ns")) or
            (existing_summary.created_at_ns if existing_summary and
             existing_summary.created_at_ns > 0 else 0) or
            before_stat.st_mtime_ns)

        if existing_conv == conv_id:
            if (existing_summary is not None and
                    existing_summary.matches_stat(before_stat) and
                    existing_summary.conversation_id == conv_id):
                return True
            summary = build_summary_record(
                raw_state,
                yaml_mtime_ns=before_stat.st_mtime_ns,
                yaml_size_bytes=before_stat.st_size,
                fallback_created_at_ns=preserved_created,
            )
            atomic_write_json_0600(summary_path, summary.to_dict())
            return True

        updated_text = _inject_conversation_id_yaml(original_text, conv_id)
        if updated_text is None:
            return False
        with atomic_write_file_0600(path) as writer:
            writer.file.write(updated_text)
        committed_stat = writer.committed_stat or os.stat(path)

        updated_state = dict(raw_state)
        meta["conversation_id"] = conv_id
        updated_state["metadata"] = meta
        summary = build_summary_record(
            updated_state,
            yaml_mtime_ns=committed_stat.st_mtime_ns,
            yaml_size_bytes=committed_stat.st_size,
            fallback_created_at_ns=preserved_created,
        )
        atomic_write_json_0600(summary_path, summary.to_dict())
        return True


def sibling_claimed_state_ids(
    store: SessionLedgerStore,
    conversation_id: str | None,
) -> set[str]:
    """Returns workflow state IDs bound by sibling conversation ledgers."""
    self_safe = sanitize_conversation_id(conversation_id)
    claimed: set[str] = set()
    for ledger in store.list_all_ledgers():
        if ledger.get("conversation_id") == self_safe:
            continue
        for sid in ledger.get("bound_workflow_state_ids") or ():
            if isinstance(sid, str) and sid.strip():
                claimed.add(sid.strip())
    return claimed


def session_matches_target_cl(
    state_file: str | Path,
    state_id: str,
    target_cl: str,
) -> bool:
    """Returns True if `state_file` (or its queue JSON) targets `target_cl`."""
    normalized_target = normalize_cl_token(target_cl)
    if not normalized_target:
        return True
    path = Path(state_file)
    raw = load_yaml_state_dict(path) or {}
    meta = raw.get("metadata") if isinstance(raw.get("metadata"),
                                             Mapping) else {}
    args = meta.get("args") if isinstance(meta.get("args"), Mapping) else meta
    for container in (args, meta):
        for key in ("cl", "cl_number", "change_id"):
            if normalize_cl_token(container.get(key)) == normalized_target:
                return True
    q_path_str = (args.get("queue-file") or args.get("queue_file") or
                  str(path.parent / f"queue-{state_id}.json"))
    q_data = read_json_dict(Path(str(q_path_str)))
    if q_data:
        for entry in q_data.get("cls") or ():
            if isinstance(entry, Mapping) and (
                    normalize_cl_token(entry.get("cl_number"))
                    == normalized_target or normalize_cl_token(
                        entry.get("change_id")) == normalized_target):
                return True
    with contextlib.suppress(OSError, UnicodeError):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = _CL_META_LINE_RE.match(line)
            if (match and
                    normalize_cl_token(match.group(1)) == normalized_target):
                return True
    return False


def find_matching_fallback_summary(
        summaries: list[WorkflowSummaryDict],
        *,
        workflow_family: tuple[str, ...],
        target_cl: str,
        is_resume: bool,
        pre_tool_state_ids: frozenset[str],
        pre_tool_state_meta: Mapping[str, tuple[int, int]],
        tool_start_ns: int,
        conv_id: str,
        sibling_claimed: set[str],
        self_bound_ids: Collection[str] = (),
) -> WorkflowSummaryDict | None:
    """Matches a freshly created or resumed workflow when stdout lacks IDs."""
    bound_self = {str(s).strip() for s in self_bound_ids if str(s).strip()}
    for wf in summaries:
        sid = wf["state_id"]
        if workflow_family and wf["workflow_name"] not in workflow_family:
            continue
        if sid in sibling_claimed or wf["conversation_id"] not in ("", conv_id):
            continue
        if not is_resume:
            if (sid in pre_tool_state_ids or sid in bound_self or
                    wf["created_at_ns"]
                    < tool_start_ns - COARSE_CLOCK_TOLERANCE_NS):
                continue
        else:
            baseline = pre_tool_state_meta.get(sid)
            if baseline is not None:
                if (wf["yaml_mtime_ns"], wf["yaml_size_bytes"]) == baseline:
                    continue
            elif (sid in pre_tool_state_ids or wf["created_at_ns"]
                  < tool_start_ns - COARSE_CLOCK_TOLERANCE_NS):
                continue
        if session_matches_target_cl(wf["state_file"], sid, target_cl):
            return wf
    return None


def try_claim_summary(
    summary: WorkflowSummaryDict,
    conversation_id: str | None,
    *,
    store: SessionLedgerStore,
    sibling_claimed: set[str],
) -> bool:
    """Compare-and-binds `summary` to `conversation_id`, backfilling if set."""
    del store
    conv_id = (conversation_id or "").strip()
    existing_conv = summary["conversation_id"]
    if existing_conv and existing_conv != conv_id:
        return False
    if not existing_conv and summary["state_id"] in sibling_claimed:
        return False
    return (backfill_workflow_conversation_id(summary["state_file"], conv_id)
            if conv_id else True)


def _lease_identity(
    lease: PendingWorkflowLaunchLease,
) -> tuple[int, int, tuple[str, ...], str, bool, str]:
    """Returns a stable identity tuple distinguishing concurrent leases."""
    return (
        lease.tool_start_ns,
        lease.expires_at_ns,
        lease.workflow_family,
        lease.target_cl,
        lease.is_resume,
        lease.explicit_state_id,
    )


def resolve_pending_launch_leases(
    conversation_id: str | None,
    *,
    store: SessionLedgerStore,
    state_root: Path | None = None,
    now_ns: int | None = None,
    process_runner: ProcessRunner | None = None,
) -> list[PendingWorkflowLaunchLease]:
    """Resolves unexpired pending-launch leases against materialized state."""
    ts_ns = time.time_ns() if now_ns is None else int(now_ns)
    ledger = store.load(conversation_id)
    raw_leases = ledger.get("pending_workflow_launches") or []
    if not raw_leases:
        return []
    parsed: list[PendingWorkflowLaunchLease] = []
    had_stale = False
    for raw in raw_leases:
        lease = PendingWorkflowLaunchLease.from_dict(raw)
        if lease is None or lease.expires_at_ns <= ts_ns:
            had_stale = True
        else:
            parsed.append(lease)

    newly_bound: list[str] = []
    remaining: list[PendingWorkflowLaunchLease] = []
    resolved_keys: set[tuple[int, int, tuple[str, ...], str, bool, str]] = set()
    if parsed:
        summaries = list_workflow_summaries(
            state_root=state_root or
            resolve_default_state_base_dir(create=False),
            active_only=False,
            include_sub_workflows=False,
            process_runner=process_runner,
        )
        sibling_claimed = sibling_claimed_state_ids(store, conversation_id)
        self_bound = {
            str(s).strip()
            for s in (ledger.get("bound_workflow_state_ids") or ())
            if str(s).strip()
        }
        claimed_this_pass: set[str] = set()
        conv_id = (conversation_id or "").strip()
        for lease in parsed:
            if lease.explicit_state_id:
                exp_id = lease.explicit_state_id
                matched = next(
                    (wf for wf in summaries if wf["state_id"] == exp_id), None)
                if matched is None:
                    remaining.append(lease)
                    continue
                if exp_id in claimed_this_pass:
                    resolved_keys.add(_lease_identity(lease))
                    had_stale = True
                    continue
                if try_claim_summary(matched,
                                     conversation_id,
                                     store=store,
                                     sibling_claimed=sibling_claimed):
                    newly_bound.append(exp_id)
                    claimed_this_pass.add(exp_id)
                    resolved_keys.add(_lease_identity(lease))
                else:
                    resolved_keys.add(_lease_identity(lease))
                    had_stale = True
                continue
            available = [
                wf for wf in summaries
                if wf["state_id"] not in claimed_this_pass
            ]
            matched = find_matching_fallback_summary(
                available,
                workflow_family=lease.workflow_family,
                target_cl=lease.target_cl,
                is_resume=lease.is_resume,
                pre_tool_state_ids=frozenset(lease.pre_tool_state_meta.keys()),
                pre_tool_state_meta=lease.pre_tool_state_meta,
                tool_start_ns=lease.tool_start_ns,
                conv_id=conv_id,
                sibling_claimed=sibling_claimed,
                self_bound_ids=self_bound | claimed_this_pass,
            )
            if matched is not None and try_claim_summary(
                    matched,
                    conversation_id,
                    store=store,
                    sibling_claimed=sibling_claimed):
                sid = matched["state_id"]
                newly_bound.append(sid)
                claimed_this_pass.add(sid)
                resolved_keys.add(_lease_identity(lease))
            else:
                remaining.append(lease)

    if had_stale or newly_bound:

        def _commit(curr: dict[str, Any]) -> None:
            bound_list = curr.setdefault("bound_workflow_state_ids", [])
            for sid in newly_bound:
                if sid not in bound_list:
                    bound_list.append(sid)
            curr["pending_workflow_launches"] = [
                item.to_dict()
                for raw in curr.get("pending_workflow_launches") or ()
                if (item := PendingWorkflowLaunchLease.from_dict(raw)
                   ) is not None and item.expires_at_ns > ts_ns and
                _lease_identity(item) not in resolved_keys
            ]

        store.mutate(conversation_id, _commit)
    return remaining


__all__ = [
    "_inject_conversation_id_yaml",
    "_strip_yaml_inline_comment",
    "backfill_workflow_conversation_id",
    "find_matching_fallback_summary",
    "resolve_pending_launch_leases",
    "session_matches_target_cl",
    "sibling_claimed_state_ids",
    "try_claim_summary",
]
