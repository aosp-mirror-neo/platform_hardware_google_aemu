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

"""Thread-safe repository and atomic persistence for workflow session state (`STATE-<id>.yaml`)."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from datetime import datetime, timezone
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Union
import yaml

from core.process import ProcessRunner
from lib.path_utils import read_json_dict
from lib.workflow_execution_lease import SessionExecutionLease
from lib.workflow_lease_os import (
    PRIVATE_DIR_MODE as _PRIVATE_DIR_MODE,
    atomic_write_file_0600,
    atomic_write_json_0600,
    coerce_non_negative_int,
    companion_path,
    exclusive_file_lock,
)
from lib.workflow_state_summary import (
    COMPANION_SUFFIXES,
    STATE_LOCK_SUFFIX,
    SUMMARY_SUFFIX,
    WorkflowSummaryRecord,
    build_summary_record,
    is_safe_state_token,
    resolve_default_state_base_dir,
)

_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: Dict[str, threading.RLock] = {}


class StateYamlDumper(yaml.SafeDumper):
    """YAML dumper preserving literal block style (`|`) for multiline strings."""


def _multiline_str_presenter(dumper: yaml.Dumper, data: str) -> Any:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


StateYamlDumper.add_representer(str, _multiline_str_presenter)


def get_session_lock(lock_key: Union[str, Path]) -> threading.RLock:
    """Returns a process-wide reentrant lock for `lock_key` (path or `workflow/session_id`)."""
    norm_key = str(lock_key)
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(norm_key)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[norm_key] = lock
        return lock


class WorkflowState(dict):
    """Typed dictionary wrapper representing a workflow session's persisted YAML state."""

    def __init__(self, data: Optional[Mapping[str, Any]] = None, **kwargs: Any) -> None:
        super().__init__()
        if data:
            self.update(dict(data))
        if kwargs:
            self.update(kwargs)
        self.setdefault("state", "INIT")
        self.setdefault("step", 0)
        self.setdefault("retries", 0)
        self.setdefault("stuck_reason", "")
        if not isinstance(self.get("metadata"), dict):
            self["metadata"] = {}

    @property
    def state(self) -> str:
        return str(self.get("state") or "UNKNOWN")

    @state.setter
    def state(self, value: str) -> None:
        self["state"] = str(value)

    @property
    def step(self) -> int:
        return int(self.get("step", 0) or 0)

    @step.setter
    def step(self, value: int) -> None:
        self["step"] = int(value)

    @property
    def retries(self) -> int:
        return int(self.get("retries", 0) or 0)

    @retries.setter
    def retries(self, value: int) -> None:
        self["retries"] = int(value)

    @property
    def iteration(self) -> int:
        return int(self.get("iteration", 0) or 0)

    @iteration.setter
    def iteration(self, value: int) -> None:
        self["iteration"] = int(value)

    @property
    def stuck_reason(self) -> str:
        return str(self.get("stuck_reason") or "")

    @stuck_reason.setter
    def stuck_reason(self, value: str) -> None:
        self["stuck_reason"] = str(value)

    @property
    def metadata(self) -> Dict[str, Any]:
        meta = self.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
            self["metadata"] = meta
        return meta

    @metadata.setter
    def metadata(self, value: Dict[str, Any]) -> None:
        self["metadata"] = dict(value)

    def to_dict(self) -> Dict[str, Any]:
        """Returns a plain `dict` copy suitable for YAML or JSON serialization."""
        out = dict(self)
        if isinstance(out.get("metadata"), dict):
            out["metadata"] = dict(out["metadata"])
        return out


class SessionMetadata(dict):
    """Typed dictionary wrapper representing a discovered workflow session summary."""

    @property
    def state_id(self) -> str:
        return str(self.get("state_id") or "")

    @property
    def workflow_name(self) -> str:
        return str(self.get("workflow_name") or "")

    @property
    def custom_title(self) -> str:
        return str(self.get("custom_title") or "")

    @property
    def state(self) -> str:
        return str(self.get("state") or "UNKNOWN")

    @property
    def step(self) -> int:
        return int(self.get("step", 0) or 0)

    @property
    def mtime(self) -> float:
        return float(self.get("mtime", 0.0) or 0.0)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self)


def _read_existing_yaml_sync_fields(path: Path) -> tuple[int, str]:
    """Reads `(created_at_ns, conversation_id)` from existing on-disk YAML if present."""
    if not path.is_file():
        return 0, ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except (OSError, UnicodeError, yaml.YAMLError):
        return 0, ""
    if not isinstance(raw, dict):
        return 0, ""
    meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    return coerce_non_negative_int(raw.get("created_at_ns")), str(
        meta.get("conversation_id") or ""
    ).strip()


def _read_summary_record(path: Path) -> WorkflowSummaryRecord | None:
    return WorkflowSummaryRecord.from_dict(
        read_json_dict(companion_path(path, SUMMARY_SUFFIX))
    )


def _apply_preserved_fields(
    data: dict[str, Any],
    *,
    preserved_created: int,
    preserved_conv: str,
    immutable_created: bool,
) -> None:
    """Hydrates `created_at_ns` and `metadata.conversation_id` into `data`."""
    had_meta = isinstance(data.get("metadata"), Mapping)
    meta = dict(data["metadata"]) if had_meta else {}
    incoming_conv = str(meta.get("conversation_id") or "").strip()
    if incoming_conv:
        meta["conversation_id"] = incoming_conv
    elif preserved_conv:
        meta["conversation_id"] = preserved_conv
    if had_meta or meta:
        data["metadata"] = meta

    incoming_created = coerce_non_negative_int(data.get("created_at_ns"))
    if immutable_created:
        data["created_at_ns"] = (
            preserved_created or incoming_created or time.time_ns()
        )
    elif preserved_created > 0 and incoming_created == 0:
        data["created_at_ns"] = preserved_created


def _merge_preserved_session_fields(
    path: Path,
    plain_dict: dict[str, Any],
) -> None:
    """Preserves immutable `created_at_ns` and sticky `conversation_id` on save."""
    existing_summary = _read_summary_record(path)
    summary_is_fresh = False
    if existing_summary is not None:
        with contextlib.suppress(OSError):
            summary_is_fresh = existing_summary.matches_stat(os.stat(path))

    summary_created = (
        coerce_non_negative_int(existing_summary.created_at_ns)
        if existing_summary is not None
        else 0
    )
    summary_conv = (
        existing_summary.conversation_id
        if existing_summary is not None
        else ""
    )
    if summary_is_fresh:
        existing_created = summary_created
        existing_conv = summary_conv
    else:
        yaml_created, yaml_conv = _read_existing_yaml_sync_fields(path)
        existing_created = yaml_created or summary_created
        existing_conv = yaml_conv or summary_conv

    _apply_preserved_fields(
        plain_dict,
        preserved_created=existing_created,
        preserved_conv=existing_conv,
        immutable_created=True,
    )


def _load_state_file_unlocked(path: Path) -> WorkflowState:
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        data = {}
    # Backfill conversation_id and immutable created_at_ns from .summary.json
    # so Turn-2 --state=<id> bash subprocesses (where conversation env vars
    # are unset) retain session ownership and creation timestamp intact.
    summary = _read_summary_record(path)
    if summary is not None:
        _apply_preserved_fields(
            data,
            preserved_created=coerce_non_negative_int(summary.created_at_ns),
            preserved_conv=summary.conversation_id,
            immutable_created=False,
        )
    return WorkflowState(data)


def _save_state_file_unlocked(
    path: Path,
    state_data: Union[WorkflowState, Mapping[str, Any]],
) -> Path:
    plain_dict = (
        state_data.to_dict()
        if isinstance(state_data, WorkflowState)
        else dict(state_data)
    )
    _merge_preserved_session_fields(path, plain_dict)
    with atomic_write_file_0600(path) as writer:
        yaml.dump(
            plain_dict,
            writer.file,
            Dumper=StateYamlDumper,
            sort_keys=False,
            default_flow_style=False,
        )
    if writer.committed_stat is None:
        raise RuntimeError(f"Atomic write of {path} did not record file stat")
    committed_stat = writer.committed_stat
    summary_record = build_summary_record(
        plain_dict,
        yaml_mtime_ns=committed_stat.st_mtime_ns,
        yaml_size_bytes=committed_stat.st_size,
        fallback_created_at_ns=plain_dict["created_at_ns"],
    )
    atomic_write_json_0600(
        companion_path(path, SUMMARY_SUFFIX), summary_record.to_dict()
    )
    return path


def load_state_file_atomic(state_file: Union[str, Path]) -> WorkflowState:
    """Loads a `STATE-<id>.yaml` file under its per-file thread and OS lock.

    When a sibling `.summary.json` sidecar is present, backfills missing or
    non-positive `created_at_ns` and missing `metadata.conversation_id` so
    Turn-2 subprocesses retain session ownership and creation timestamps.
    """
    path = Path(state_file)
    lock = get_session_lock(path.resolve())
    with lock:
        if not path.is_file():
            raise FileNotFoundError(str(path))
        with exclusive_file_lock(companion_path(path, STATE_LOCK_SUFFIX)):
            return _load_state_file_unlocked(path)


def save_state_file_atomic(
    state_file: Union[str, Path],
    state_data: Union[WorkflowState, Mapping[str, Any]],
) -> Path:
    """Atomically persists YAML and `.summary.json` under thread and OS locks.

    Preserves write-once `created_at_ns` (existing on-disk timestamp wins over
    incoming values) and sticky non-empty `metadata.conversation_id` (existing
    owner is retained when incoming metadata omits `conversation_id`, while
    external live-YAML edits take precedence whenever `.summary.json` is stale).
    """
    path = Path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True, mode=_PRIVATE_DIR_MODE)
    lock = get_session_lock(path.resolve())
    with lock:
        with exclusive_file_lock(companion_path(path, STATE_LOCK_SUFFIX)):
            return _save_state_file_unlocked(path, state_data)


class WorkflowStateStore:
    """Repository providing atomic, locked CRUD operations over `STATE-<id>.yaml` files."""

    def __init__(self, state_base_dir: Optional[Union[str, Path]] = None) -> None:
        self._explicit_base_dir = Path(state_base_dir) if state_base_dir is not None else None

    @property
    def base_dir(self) -> Path:
        """Returns the effective base directory for workflow state files."""
        return resolve_default_state_base_dir(self._explicit_base_dir)

    def get_state_file_path(self, workflow_name: str, session_id: str) -> Path:
        """Constructs `<base_dir>/<workflow_name>/STATE-<session_id>.yaml` after token validation."""
        if not is_safe_state_token(workflow_name):
            raise ValueError(
                f"Invalid workflow name '{workflow_name}': expected alphanumeric, '.', '_', or '-'."
            )
        if not is_safe_state_token(session_id):
            raise ValueError(
                f"Invalid session state ID '{session_id}': expected alphanumeric, '.', '_', or '-'."
            )
        return self.base_dir / workflow_name / f"STATE-{session_id}.yaml"

    def resolve_state_file(
        self,
        session_id: str,
        workflow_name: Optional[str] = None,
    ) -> Optional[Path]:
        """Locates `STATE-<session_id>.yaml` across `workflow_name` or all workflow directories."""
        if not is_safe_state_token(session_id):
            return None
        base = self.base_dir
        if workflow_name:
            if not is_safe_state_token(workflow_name):
                return None
            for ext in (".yaml", ".yml"):
                candidate = base / workflow_name / f"STATE-{session_id}{ext}"
                if candidate.is_file():
                    return candidate
            return None
        if not base.is_dir():
            return None
        matches = sorted(
            list(base.glob(f"*/STATE-{session_id}.yaml"))
            + list(base.glob(f"*/STATE-{session_id}.yml"))
        )
        return matches[0] if matches else None

    def lock_for_session(
        self,
        session_id: str,
        workflow_name: Optional[str] = None,
    ) -> threading.RLock:
        """Returns the reentrant lock protecting `(workflow_name, session_id)`."""
        state_file = self.resolve_state_file(session_id, workflow_name=workflow_name)
        if state_file is not None:
            return get_session_lock(state_file.resolve())
        if workflow_name and is_safe_state_token(workflow_name) and is_safe_state_token(session_id):
            target = self.get_state_file_path(workflow_name, session_id)
            return get_session_lock(target.resolve())
        return get_session_lock(f"{self.base_dir.resolve()}:{workflow_name or '*'}:{session_id}")

    def load_session_state(
        self,
        session_id: str,
        workflow_name: Optional[str] = None,
    ) -> Optional[WorkflowState]:
        """Loads and returns `WorkflowState` for `session_id`, or `None` if not found."""
        state_file = self.resolve_state_file(session_id, workflow_name=workflow_name)
        if state_file is None or not state_file.is_file():
            return None
        try:
            return load_state_file_atomic(state_file)
        except Exception:
            return None

    def save_session_state(
        self,
        session_id: str,
        state: Union[WorkflowState, Mapping[str, Any]],
        workflow_name: Optional[str] = None,
    ) -> Path:
        """Atomically persists `state` to `STATE-<session_id>.yaml` under the per-session lock."""
        if workflow_name:
            target = self.get_state_file_path(workflow_name, session_id)
        else:
            resolved = self.resolve_state_file(session_id)
            if resolved is None:
                raise FileNotFoundError(
                    f"Cannot save session '{session_id}' without workflow_name when state file does not exist."
                )
            target = resolved
        return save_state_file_atomic(target, state)

    def update_session_state(
        self,
        session_id: str,
        mutator: Callable[[WorkflowState], Any],
        workflow_name: Optional[str] = None,
    ) -> Optional[WorkflowState]:
        """Executes an atomic read-modify-write cycle under the session's reentrant lock.

        If `mutator(state)` explicitly returns `False`, the state file is not rewritten.
        """
        state_file = self.resolve_state_file(session_id, workflow_name=workflow_name)
        if state_file is None or not state_file.is_file():
            return None
        lock = get_session_lock(state_file.resolve())
        with lock:
            with exclusive_file_lock(
                companion_path(state_file, STATE_LOCK_SUFFIX)
            ):
                try:
                    state = _load_state_file_unlocked(state_file)
                except Exception:
                    return None
                should_save = mutator(state)
                if should_save is not False:
                    _save_state_file_unlocked(state_file, state)
                return state

    @contextlib.contextmanager
    def acquire_active_runner_lease(
        self,
        session_id: str,
        workflow_name: str | None = None,
        *,
        state_file: Path | None = None,
        process_runner: ProcessRunner | None = None,
    ) -> Iterator[SessionExecutionLease]:
        """Attempts a non-blocking `SessionExecutionLease` acquisition.

        Does not raise on lock contention: callers MUST inspect `lease.acquired`
        inside the `with` block before executing workflow steps.

        Args:
            session_id: Session identifier recorded in `.lease.json`.
            workflow_name: Optional workflow directory name (optional if
                `state_file` is provided or an existing session can be resolved
                by `session_id`; required when creating a brand-new lease path).
            state_file: Optional explicit path to `STATE-<id>.yaml`.
            process_runner: Optional `ProcessRunner` for macOS `ps` probes.

        Returns:
            Context manager yielding the `SessionExecutionLease` handle.

        Raises:
            ValueError: If neither `state_file` nor a valid `workflow_name`
                resolves a target path, or if tokens contain unsafe characters.
        """
        if state_file is None and not is_safe_state_token(session_id):
            raise ValueError(
                f"Invalid session_id {session_id!r}: expected "
                f"[A-Za-z0-9._-]+ without path separators."
            )
        target = state_file or self.resolve_state_file(
            session_id, workflow_name=workflow_name
        )
        if target is None:
            if not workflow_name:
                raise ValueError(
                    f"Cannot acquire runner lease for session "
                    f"'{session_id}' under '{self.base_dir}': "
                    f"workflow_name is required when state_file is absent "
                    f"and no existing session matches."
                )
            target = self.get_state_file_path(workflow_name, session_id)
        with SessionExecutionLease(
            target, session_id=session_id, process_runner=process_runner
        ) as lease:
            yield lease

    def delete_session(
        self,
        session_id: str,
        workflow_name: Optional[str] = None,
    ) -> bool:
        """Deletes `STATE-<session_id>.yaml` and companion sidecars/locks under the session lock."""
        state_file = self.resolve_state_file(session_id, workflow_name=workflow_name)
        if state_file is None:
            return False
        lock = get_session_lock(state_file.resolve())
        state_lock_path = companion_path(state_file, STATE_LOCK_SUFFIX)
        with lock:
            with exclusive_file_lock(state_lock_path):
                deleted = False
                wf_dir = state_file.parent
                for ext in (".yaml", ".yml"):
                    sf = wf_dir / f"STATE-{session_id}{ext}"
                    if sf.is_file():
                        try:
                            sf.unlink(missing_ok=True)
                            deleted = True
                        except OSError:
                            pass
                    spec_f = wf_dir / f"WORKFLOW-{session_id}{ext}"
                    if spec_f.is_file():
                        try:
                            spec_f.unlink(missing_ok=True)
                        except OSError:
                            pass
                for sidecar_ext in COMPANION_SUFFIXES:
                    if sidecar_ext == STATE_LOCK_SUFFIX:
                        continue
                    with contextlib.suppress(OSError):
                        companion_path(state_file, sidecar_ext).unlink(
                            missing_ok=True
                        )
            with contextlib.suppress(OSError):
                state_lock_path.unlink(missing_ok=True)
            return deleted

    def list_sessions(
        self,
        filter_fn: Optional[Callable[[SessionMetadata], bool]] = None,
        *,
        include_sub_workflows: bool = False,
        status_resolver: Optional[
            Callable[[Path, Dict[str, Any], str, str], tuple[str, str]]
        ] = None,
    ) -> List[SessionMetadata]:
        """Scans all `STATE-*.yaml` files under `base_dir` and returns sorted `SessionMetadata`."""
        base_dir = self.base_dir
        if not base_dir.is_dir():
            return []

        raw_records: List[Dict[str, Any]] = []
        child_session_keys: set[tuple[str, str]] = set()

        for wf_dir in sorted(base_dir.iterdir()):
            if not wf_dir.is_dir():
                continue
            wf_name = wf_dir.name
            for state_file in sorted(wf_dir.glob("STATE-*.yaml")):
                try:
                    stat = state_file.stat()
                    data = load_state_file_atomic(state_file)
                except Exception:
                    continue

                stem = state_file.stem
                state_id = stem[len("STATE-") :] if stem.startswith("STATE-") else stem
                metadata = data.metadata

                call_stack = metadata.get("_call_stack")
                if isinstance(call_stack, list) and len(call_stack) > 1:
                    child_session_keys.add((wf_name, state_id))

                active_sub = metadata.get("_sub_workflow")
                if isinstance(active_sub, dict) and active_sub.get("state_id"):
                    c_name = str(active_sub.get("name", ""))
                    c_id = str(active_sub.get("state_id", ""))
                    child_session_keys.add((c_name, c_id))
                    child_session_keys.add(("*", c_id))

                sub_history = metadata.get("_sub_workflow_history")
                if isinstance(sub_history, list):
                    for item in sub_history:
                        if isinstance(item, dict) and item.get("state_id"):
                            c_name = str(item.get("name", ""))
                            c_id = str(item.get("state_id", ""))
                            child_session_keys.add((c_name, c_id))
                            child_session_keys.add(("*", c_id))

                raw_records.append(
                    {
                        "wf_name": wf_name,
                        "state_id": state_id,
                        "state_file": state_file,
                        "mtime": stat.st_mtime,
                        "data": data,
                        "metadata": metadata,
                    }
                )

        sessions: List[SessionMetadata] = []
        for rec in raw_records:
            wf_name = rec["wf_name"]
            state_id = rec["state_id"]
            state_file = rec["state_file"]
            stat_mtime = rec["mtime"]
            data: WorkflowState = rec["data"]
            metadata = rec["metadata"]

            is_sub_workflow = (
                (wf_name, state_id) in child_session_keys
                or ("*", state_id) in child_session_keys
            )
            if is_sub_workflow and not include_sub_workflows:
                continue

            key_args: Dict[str, Any] = {}
            for k in (
                "bug-number",
                "bug",
                "cl",
                "repo",
                "branch",
                "target",
                "hello-file",
                "joke-file",
            ):
                if k in metadata and isinstance(metadata[k], (str, int, float, bool)):
                    key_args[k] = metadata[k]

            sub_wf = metadata.get("_sub_workflow")
            has_sub = isinstance(sub_wf, dict) and bool(sub_wf.get("name"))
            conv_id = str(metadata.get("conversation_id") or "")
            state_str = str(data.get("state", "UNKNOWN"))

            if status_resolver is not None:
                agent_status, agent_status_reason = status_resolver(
                    state_file, data, state_id, state_str
                )
            else:
                agent_status = str(metadata.get("_agent_status") or "")
                agent_status_reason = str(metadata.get("_agent_status_reason") or "")

            entry = SessionMetadata(
                {
                    "state_id": state_id,
                    "workflow_name": wf_name,
                    "custom_title": metadata.get("_custom_title") or "",
                    "state": state_str,
                    "step": int(data.get("step", 0) or 0),
                    "retries": int(data.get("retries", 0) or 0),
                    "iteration": int(data.get("iteration", 0) or 0),
                    "stuck_reason": str(data.get("stuck_reason", "") or ""),
                    "has_sub_workflow": has_sub,
                    "sub_workflow_name": sub_wf.get("name") if has_sub else None,
                    "is_sub_workflow": is_sub_workflow,
                    "key_args": key_args,
                    "conversation_id": conv_id,
                    "agent_status": agent_status,
                    "agent_status_reason": agent_status_reason,
                    "state_file": str(state_file),
                    "mtime": stat_mtime,
                    "updated_at": datetime.fromtimestamp(
                        stat_mtime, tz=timezone.utc
                    ).isoformat(),
                }
            )
            if filter_fn is None or filter_fn(entry):
                sessions.append(entry)

        sessions.sort(key=lambda s: s["mtime"], reverse=True)
        return sessions


__all__ = [
    "SessionExecutionLease",
    "SessionMetadata",
    "WorkflowState",
    "WorkflowStateStore",
    "get_session_lock",
    "is_safe_state_token",
    "load_state_file_atomic",
    "resolve_default_state_base_dir",
    "save_state_file_atomic",
]
