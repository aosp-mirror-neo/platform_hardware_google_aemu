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

"""Session Ledger store for the Android Emulator Jetski Harness.

Tracks per-conversation active workflows, spawned emulator instances,
stop-hook continuation budgets, and guardrail audit events.
"""

from collections.abc import Callable
import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from commands.harness.constants import LedgerEventKind, MAX_LEDGER_EVENTS
from lib.workflow_lease_os import (
    atomic_write_json_0600,
    exclusive_file_lock,
)


def append_ledger_event(
    ledger: Dict[str, Any],
    kind: LedgerEventKind,
    summary: str,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    """Appends a timestamped event and updates stats in-place on `ledger`."""
    event_entry: Dict[str, Any] = {
        "timestamp": _utc_now_iso(),
        "kind": kind.value,
        "summary": summary,
    }
    if details:
        event_entry["details"] = details

    ledger.setdefault("events", []).append(event_entry)
    stats = ledger.setdefault(
        "stats",
        {
            "commits_verified": 0,
            "guardrails_blocked": 0,
            "emulators_launched": 0,
        },
    )
    stat_key_by_kind = {
        LedgerEventKind.GUARDRAIL_BLOCKED: "guardrails_blocked",
        LedgerEventKind.CODE_GUARDRAIL_BLOCKED: "guardrails_blocked",
        LedgerEventKind.GUARDRAIL_ALLOWED: "commits_verified",
        LedgerEventKind.EMULATOR_LAUNCHED: "emulators_launched",
        LedgerEventKind.COMMAND_REWRITTEN: "commands_rewritten",
        LedgerEventKind.DIAGNOSTIC_INJECTED: "diagnostics_injected",
        LedgerEventKind.CONCURRENCY_TEST_WARNING: "concurrency_test_warnings",
        LedgerEventKind.CODE_ADVISORY_ISSUED: "code_advisories",
    }
    stat_key = stat_key_by_kind.get(kind)
    if stat_key is not None:
        stats[stat_key] = int(stats.get(stat_key, 0)) + 1


def get_harness_base_dir() -> Path:
    """Returns the base directory for harness session ledgers."""
    env_dir = os.environ.get("EMU_DEV_CLI_HARNESS_DIR")
    if env_dir:
        base = Path(env_dir)
    else:
        base = Path.home() / ".cache" / "emu-dev-cli" / "harness"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def sanitize_conversation_id(conversation_id: Optional[str]) -> str:
    """Sanitizes a conversation ID into a safe filename token."""
    raw = (conversation_id or "").strip()
    if not raw:
        return "default"
    safe = "".join(c for c in raw if c.isalnum() or c in ("-", "_"))
    return safe or "default"


def _utc_now_iso() -> str:
    """Returns current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SessionLedgerStore:
    """Reads and writes per-conversation harness state ledgers on disk."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = base_dir or get_harness_base_dir()
        self.sessions_dir = self.base_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)

    def ledger_path(self, conversation_id: Optional[str]) -> Path:
        safe_id = sanitize_conversation_id(conversation_id)
        return self.sessions_dir / f"{safe_id}.json"

    def lock_path(self, conversation_id: Optional[str]) -> Path:
        safe_id = sanitize_conversation_id(conversation_id)
        return self.sessions_dir / f"{safe_id}.lock"

    def _default_ledger(self, safe_id: str) -> Dict[str, Any]:
        now = _utc_now_iso()
        return {
            "conversation_id": safe_id,
            "created_at": now,
            "updated_at": now,
            "active_emulators": [],
            "linked_workflows": [],
            "bound_workflow_state_ids": [],
            "pending_workflow_launches": [],
            "stop_continuations": 0,
            "last_continued_watermark": None,
            "stats": {
                "commits_verified": 0,
                "guardrails_blocked": 0,
                "emulators_launched": 0,
            },
            "events": [],
        }

    def _load_unlocked(self, safe_id: str) -> Dict[str, Any]:
        path = self.ledger_path(safe_id)
        if path.is_file():
            with contextlib.suppress(OSError, ValueError):
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        return self._default_ledger(safe_id)

    def _save_unlocked(self, safe_id: str, data: Dict[str, Any]) -> Path:
        data["conversation_id"] = safe_id
        data["updated_at"] = _utc_now_iso()
        events = data.get("events", [])
        if len(events) > MAX_LEDGER_EVENTS:
            data["events"] = events[-MAX_LEDGER_EVENTS:]
        path = self.ledger_path(safe_id)
        return atomic_write_json_0600(path, data)

    def load(self, conversation_id: Optional[str]) -> Dict[str, Any]:
        """Loads the ledger for `conversation_id`, or defaults if absent."""
        safe_id = sanitize_conversation_id(conversation_id)
        with exclusive_file_lock(self.lock_path(safe_id)):
            return self._load_unlocked(safe_id)

    def save(
        self,
        conversation_id: Optional[str],
        data: Dict[str, Any],
    ) -> Path:
        """Persists the ledger atomically under an exclusive file lock."""
        safe_id = sanitize_conversation_id(conversation_id)
        with exclusive_file_lock(self.lock_path(safe_id)):
            return self._save_unlocked(safe_id, data)

    def mutate(
        self,
        conversation_id: Optional[str],
        mutator: Callable[[Dict[str, Any]], Any],
    ) -> Dict[str, Any]:
        """Runs an atomic locked read-modify-write transaction on a ledger.

        If `mutator(ledger)` explicitly returns `False`, the file is not
        rewritten on disk.
        """
        safe_id = sanitize_conversation_id(conversation_id)
        with exclusive_file_lock(self.lock_path(safe_id)):
            ledger = self._load_unlocked(safe_id)
            if mutator(ledger) is not False:
                self._save_unlocked(safe_id, ledger)
            return ledger

    def record_event(
        self,
        conversation_id: Optional[str],
        kind: LedgerEventKind,
        summary: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Appends a timestamped event to the conversation's ledger."""

        def _apply(ledger: Dict[str, Any]) -> None:
            append_ledger_event(ledger, kind, summary, details)

        return self.mutate(conversation_id, _apply)

    def register_emulator_launch(
        self,
        conversation_id: Optional[str],
        avd_name: str,
        command: str,
    ) -> Dict[str, Any]:
        """Records an emulator instance launched during this conversation."""

        def _apply(ledger: Dict[str, Any]) -> None:
            active = ledger.setdefault("active_emulators", [])
            if not any(item.get("avd") == avd_name for item in active):
                active.append({
                    "avd": avd_name,
                    "command": command,
                    "started_at": _utc_now_iso(),
                })
            append_ledger_event(
                ledger,
                LedgerEventKind.EMULATOR_LAUNCHED,
                f"Launched emulator target '{avd_name}'",
                {"avd": avd_name, "command": command},
            )

        return self.mutate(conversation_id, _apply)

    def register_emulator_teardown(
        self,
        conversation_id: Optional[str],
        command: str,
    ) -> Dict[str, Any]:
        """Clears active emulator records when teardown is executed."""

        def _apply(ledger: Dict[str, Any]) -> None:
            count = len(ledger.get("active_emulators", []))
            ledger["active_emulators"] = []
            append_ledger_event(
                ledger,
                LedgerEventKind.EMULATOR_STOPPED,
                f"Tore down {count} tracked emulator instance(s)",
                {"command": command},
            )

        return self.mutate(conversation_id, _apply)

    def list_all_ledgers(self) -> List[Dict[str, Any]]:
        """Lists all persisted conversation ledgers sorted by updated_at descending."""
        items: List[Dict[str, Any]] = []
        if not self.sessions_dir.is_dir():
            return items
        for file_path in self.sessions_dir.glob("*.json"):
            if file_path.name.startswith(".") or not file_path.is_file():
                continue
            with contextlib.suppress(OSError, ValueError):
                data = json.loads(file_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    items.append(data)
        items.sort(key=lambda d: str(d.get("updated_at", "")), reverse=True)
        return items

    def clear(self, conversation_id: Optional[str] = None) -> int:
        """Deletes either a specific conversation ledger or all ledgers.

        Preserves `.lock` sentinel files so concurrent hook subprocesses
        continue serializing against the same lock inode.
        """
        if conversation_id:
            path = self.ledger_path(conversation_id)
            if path.is_file():
                with contextlib.suppress(OSError):
                    path.unlink()
                    return 1
            return 0

        removed = 0
        if not self.sessions_dir.is_dir():
            return 0
        for file_path in self.sessions_dir.glob("*.json"):
            if file_path.name.startswith("."):
                continue
            with contextlib.suppress(OSError):
                file_path.unlink()
                removed += 1
        return removed
