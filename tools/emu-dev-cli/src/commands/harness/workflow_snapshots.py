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
"""File-locked pre-tool workflow snapshots and pending launch leases.

Persists `(conversation_id, correlation_key)`-namespaced `PreToolSnapshotStore`
records with dual-key atomic single-consume eviction and serializes short-lived
`PendingWorkflowLaunchLease` records for backgrounded workflow runs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time
from typing import Any
import uuid

from commands.harness.workflow_cli_parser import (
    clean_state_token,
    extract_correlation_id,
    normalize_command_for_hash,
)
from core.process import ProcessRunner
from lib.path_utils import read_json_dict
from lib.workflow_lease_os import (
    atomic_write_json_0600,
    coerce_non_negative_int,
    exclusive_file_lock,
)
from lib.workflow_state_summary import (
    list_workflow_summaries,
    resolve_default_state_base_dir,
)

PRE_TOOL_SNAPSHOT_TTL_SEC = 7200
PRE_TOOL_SNAPSHOT_MAX_ENTRIES = 64
PENDING_LAUNCH_LEASE_TTL_SEC = 120
COARSE_CLOCK_TOLERANCE_NS = 20_000_000
_NS_PER_SEC = 1_000_000_000


@dataclass(frozen=True)
class PreToolSnapshotEntry:
    """Single-consume pre-tool workflow baseline captured at allow time."""

    entry_id: str
    conversation_id: str
    pre_tool_state_ids: frozenset[str]
    pre_tool_state_meta: Mapping[str, tuple[int, int]]
    tool_start_ns: int
    recorded_at_ns: int
    expires_at_ns: int


@dataclass(frozen=True)
class PendingWorkflowLaunchLease:
    """Short-lived lease for an async backgrounded workflow launch."""

    workflow_family: tuple[str, ...]
    target_cl: str
    pre_tool_state_meta: Mapping[str, tuple[int, int]]
    tool_start_ns: int
    expires_at_ns: int
    is_resume: bool = False
    explicit_state_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serializes this lease into a JSON-compatible dictionary."""
        return {
            "workflow_family": list(self.workflow_family),
            "target_cl": self.target_cl,
            "pre_tool_state_meta": {
                sid: [mtime, size]
                for sid, (mtime, size) in self.pre_tool_state_meta.items()
            },
            "tool_start_ns": self.tool_start_ns,
            "expires_at_ns": self.expires_at_ns,
            "is_resume": self.is_resume,
            "explicit_state_id": self.explicit_state_id,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> PendingWorkflowLaunchLease | None:
        """Deserializes a persisted lease dict, returning `None` if invalid."""
        if not isinstance(raw, Mapping):
            return None
        raw_family = raw.get("workflow_family")
        family = (tuple(
            str(item).strip() for item in raw_family if str(item).strip())
                  if isinstance(raw_family, list) else ())
        expires_at_ns = coerce_non_negative_int(raw.get("expires_at_ns"))
        if expires_at_ns <= 0:
            return None
        return cls(
            workflow_family=family,
            target_cl=str(raw.get("target_cl") or "").strip(),
            pre_tool_state_meta=_parse_state_meta_map(
                raw.get("pre_tool_state_meta")),
            tool_start_ns=coerce_non_negative_int(raw.get("tool_start_ns")),
            expires_at_ns=expires_at_ns,
            is_resume=bool(raw.get("is_resume")),
            explicit_state_id=clean_state_token(
                str(raw.get("explicit_state_id") or "")),
        )


def _parse_state_meta_map(raw: Any) -> dict[str, tuple[int, int]]:
    """Normalizes `{state_id: [mtime_ns, size_bytes]}` mappings."""
    result: dict[str, tuple[int, int]] = {}
    if not isinstance(raw, Mapping):
        return result
    for sid, pair in raw.items():
        if (isinstance(sid, str) and isinstance(pair, (list, tuple)) and
                len(pair) == 2):
            result[sid] = (
                coerce_non_negative_int(pair[0]),
                coerce_non_negative_int(pair[1]),
            )
    return result


def _hash_command(command: str) -> str:
    """Returns SHA-256 hex digest of a normalized shell command."""
    return hashlib.sha256(
        normalize_command_for_hash(command).encode("utf-8")).hexdigest()


def _namespace_key(conversation_id: str, corr_key: str) -> str:
    """Encodes `(conversation_id, correlation_key)` collision-freely."""
    return json.dumps([conversation_id, corr_key], separators=(",", ":"))


class PreToolSnapshotStore:
    """File-locked bounded TTL store correlating `PreToolUse`/`PostToolUse`."""

    def __init__(
        self,
        base_dir: Path,
        *,
        max_entries: int = PRE_TOOL_SNAPSHOT_MAX_ENTRIES,
        ttl_sec: int = PRE_TOOL_SNAPSHOT_TTL_SEC,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.store_path = self.base_dir / "pre_tool_snapshots.json"
        self.lock_path = self.base_dir / "pre_tool_snapshots.lock"
        self.max_entries = max(1, int(max_entries))
        self.ttl_sec = max(1, int(ttl_sec))

    def _load_unlocked(self) -> tuple[dict[str, Any], dict[str, str]]:
        raw = read_json_dict(self.store_path) or {}
        entries = raw.get("entries")
        index = raw.get("index")
        return (
            dict(entries) if isinstance(entries, Mapping) else {},
            {
                str(k): str(v)
                for k, v in index.items()
                if isinstance(k, str) and isinstance(v, str)
            } if isinstance(index, Mapping) else {},
        )

    def _remove_entry(
        self,
        entries: dict[str, Any],
        index: dict[str, str],
        entry_id: str,
    ) -> dict[str, Any] | None:
        removed = entries.pop(entry_id, None)
        for key in [k for k, v in index.items() if v == entry_id]:
            index.pop(key, None)
        return dict(removed) if isinstance(removed, Mapping) else None

    def _prune_expired(
        self,
        entries: dict[str, Any],
        index: dict[str, str],
        now_ns: int,
    ) -> bool:
        changed = False
        for entry_id in list(entries.keys()):
            item = entries.get(entry_id)
            if (not isinstance(item, Mapping) or coerce_non_negative_int(
                    item.get("expires_at_ns")) <= now_ns):
                self._remove_entry(entries, index, entry_id)
                changed = True
        for key in [k for k, v in index.items() if v not in entries]:
            index.pop(key, None)
            changed = True
        return changed

    def _build_entry(
        self,
        entry_id: str,
        raw: Mapping[str, Any],
    ) -> PreToolSnapshotEntry:
        raw_ids = raw.get("pre_tool_state_ids")
        state_ids = frozenset(
            str(s) for s in raw_ids if isinstance(s, str)) if isinstance(
                raw_ids, list) else frozenset()
        return PreToolSnapshotEntry(
            entry_id=entry_id,
            conversation_id=str(raw.get("conversation_id") or ""),
            pre_tool_state_ids=state_ids,
            pre_tool_state_meta=_parse_state_meta_map(
                raw.get("pre_tool_state_meta")),
            tool_start_ns=coerce_non_negative_int(raw.get("tool_start_ns")),
            recorded_at_ns=coerce_non_negative_int(raw.get("recorded_at_ns")),
            expires_at_ns=coerce_non_negative_int(raw.get("expires_at_ns")),
        )

    def record(
        self,
        conversation_id: str | None,
        payload: Mapping[str, Any],
        command: str,
        effective_command: str,
        *,
        pre_tool_state_ids: Sequence[str] | frozenset[str],
        pre_tool_state_meta: Mapping[str, tuple[int, int]],
        tool_start_ns: int | None = None,
        now_ns: int | None = None,
    ) -> PreToolSnapshotEntry:
        """Records a namespaced snapshot under an exclusive file lock."""
        conv_ns = (conversation_id or "").strip()
        ts_ns = time.time_ns() if now_ns is None else int(now_ns)
        start_ns = ts_ns if tool_start_ns is None else int(tool_start_ns)
        expires_at_ns = ts_ns + self.ttl_sec * _NS_PER_SEC
        call_id = extract_correlation_id(payload)
        if call_id:
            ns_keys = [_namespace_key(conv_ns, f"id:{call_id}")]
        else:
            eff_hash = _hash_command(effective_command)
            raw_hash = _hash_command(command)
            ns_keys = [_namespace_key(conv_ns, f"cmd:{eff_hash}")]
            if effective_command != command and raw_hash != eff_hash:
                ns_keys.append(_namespace_key(conv_ns, f"cmd:{raw_hash}"))

        entry_id = uuid.uuid4().hex
        raw_entry: dict[str, Any] = {
            "entry_id":
                entry_id,
            "conversation_id":
                conv_ns,
            "keys":
                ns_keys,
            "pre_tool_state_ids":
                sorted({str(s) for s in pre_tool_state_ids if str(s)}),
            "pre_tool_state_meta": {
                sid: [int(mtime), int(size)]
                for sid, (mtime, size) in pre_tool_state_meta.items()
            },
            "tool_start_ns":
                start_ns,
            "recorded_at_ns":
                ts_ns,
            "expires_at_ns":
                expires_at_ns,
        }
        with exclusive_file_lock(self.lock_path):
            entries, index = self._load_unlocked()
            self._prune_expired(entries, index, ts_ns)
            for key in ns_keys:
                old_id = index.get(key)
                if old_id is not None:
                    self._remove_entry(entries, index, old_id)
            entries[entry_id] = raw_entry
            for key in ns_keys:
                index[key] = entry_id
            if len(entries) > self.max_entries:
                ordered = sorted(
                    entries.keys(),
                    key=lambda eid: (
                        coerce_non_negative_int(entries[eid].get(
                            "recorded_at_ns")),
                        eid,
                    ),
                )
                for evict_id in ordered[:len(entries) - self.max_entries]:
                    self._remove_entry(entries, index, evict_id)
            atomic_write_json_0600(self.store_path, {
                "entries": entries,
                "index": index,
            })
        return self._build_entry(entry_id, raw_entry)

    def consume(
        self,
        conversation_id: str | None,
        payload: Mapping[str, Any],
        command: str,
        *,
        now_ns: int | None = None,
    ) -> PreToolSnapshotEntry | None:
        """Atomically consumes and evicts all alias keys for one snapshot."""
        conv_ns = (conversation_id or "").strip()
        ts_ns = time.time_ns() if now_ns is None else int(now_ns)
        call_id = extract_correlation_id(payload)
        corr_key = (f"id:{call_id}"
                    if call_id else f"cmd:{_hash_command(command)}")
        lookup_key = _namespace_key(conv_ns, corr_key)
        with exclusive_file_lock(self.lock_path):
            entries, index = self._load_unlocked()
            changed = self._prune_expired(entries, index, ts_ns)
            entry_id = index.get(lookup_key)
            if entry_id is not None:
                removed = self._remove_entry(entries, index, entry_id)
                atomic_write_json_0600(self.store_path, {
                    "entries": entries,
                    "index": index,
                })
                if removed is not None:
                    return self._build_entry(entry_id, removed)
            elif changed:
                atomic_write_json_0600(self.store_path, {
                    "entries": entries,
                    "index": index,
                })
        return None


def snapshot_state_baseline(
    state_root: Path | None,
    *,
    process_runner: ProcessRunner | None = None,
) -> tuple[list[str], dict[str, tuple[int, int]]]:
    """Captures current `(state_ids, {state_id: (mtime_ns, size_bytes)})`."""
    summaries = list_workflow_summaries(
        state_root=state_root or resolve_default_state_base_dir(create=False),
        active_only=False,
        include_sub_workflows=False,
        process_runner=process_runner,
    )
    meta: dict[str, tuple[int, int]] = {}
    for wf in summaries:
        meta.setdefault(wf["state_id"],
                        (wf["yaml_mtime_ns"], wf["yaml_size_bytes"]))
    return sorted(meta.keys()), meta


__all__ = [
    "COARSE_CLOCK_TOLERANCE_NS",
    "PENDING_LAUNCH_LEASE_TTL_SEC",
    "PRE_TOOL_SNAPSHOT_MAX_ENTRIES",
    "PRE_TOOL_SNAPSHOT_TTL_SEC",
    "PendingWorkflowLaunchLease",
    "PreToolSnapshotEntry",
    "PreToolSnapshotStore",
    "snapshot_state_baseline",
]
