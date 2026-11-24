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
"""Layer-2 workflow state summaries and `(mtime_ns, size)` staleness parity.

Provides a zero-`yaml`-dependency public API for reading `STATE-<id>.yaml`
sessions via their companion `STATE-<id>.summary.json` sidecar (with automatic
staleness verification against `(st_mtime_ns, st_size)` and live-YAML fallback)
paired with read-only execution-lease probes.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
from typing import Any, TypedDict

from core.process import ProcessRunner
from lib.path_utils import read_json_dict
from lib.workflow_lease_os import (
    LEASE_SUFFIX,
    PRIVATE_DIR_MODE,
    RUN_LOCK_SUFFIX,
    coerce_non_negative_int,
    companion_path,
)
from lib.workflow_runner_lease import probe_runner_lease
from lib.workflow_yaml_fallback import parse_legacy_yaml_fallback

try:
    import yaml as _yaml
except ImportError:
    _yaml = None  # type: ignore[assignment]

# Hard upper bound applied to all STATE-*.yaml reads so corrupt or adversarial
# multi-megabyte files fail closed instead of exhausting memory.
MAX_STATE_YAML_BYTES = 1_048_576
SUMMARY_SUFFIX = ".summary.json"
STATE_LOCK_SUFFIX = ".state.lock"
COMPANION_SUFFIXES: tuple[str, ...] = (
    SUMMARY_SUFFIX,
    RUN_LOCK_SUFFIX,
    LEASE_SUFFIX,
    STATE_LOCK_SUFFIX,
)
DISPLAY_ACTIVE_STATES = frozenset(
    {"INIT", "RUNNING", "RETRY", "WAITING_HUMAN", "STUCK"})
AUTO_RESUMABLE_STATES = frozenset({"RUNNING", "RETRY"})


class WorkflowSummaryDict(TypedDict):
    """Canonical summary dictionary returned by summary extraction APIs."""

    state: str
    step: int
    retries: int
    stuck_reason: str
    conversation_id: str
    created_at_ns: int
    yaml_mtime_ns: int
    yaml_size_bytes: int
    has_call_stack: bool
    is_sub_workflow: bool
    workflow_name: str
    state_id: str
    is_runner_active: bool
    runner_lease_status: str
    is_display_active: bool
    is_auto_resumable: bool
    updated_at: str
    state_file: str


@dataclass(frozen=True)
class WorkflowSummaryRecord:
    """Canonical compact summary persisted in `STATE-<id>.summary.json`.

    Attributes:
        state: Uppercased canonical workflow state (e.g., `RUNNING`, `STUCK`).
        step: Zero-based active workflow step index.
        retries: Current retry counter for the active step.
        stuck_reason: Diagnostic reason when `state == "STUCK"`, else `""`.
        conversation_id: Owning Jetski/Antigravity conversation ID, or `""`.
        created_at_ns: Immutable UNIX creation timestamp in nanoseconds.
        yaml_mtime_ns: Source `STATE-<id>.yaml` `st_mtime_ns` at commit time.
        yaml_size_bytes: Source `STATE-<id>.yaml` `st_size` at commit time.
        has_call_stack: Whether `metadata._call_stack` is a non-empty list.
        is_sub_workflow: Whether the session represents a child sub-workflow.
    """

    state: str
    step: int
    retries: int
    stuck_reason: str
    conversation_id: str
    created_at_ns: int
    yaml_mtime_ns: int
    yaml_size_bytes: int
    has_call_stack: bool
    is_sub_workflow: bool = False

    @property
    def is_display_active(self) -> bool:
        """Returns True if this workflow should be shown as active in UIs."""
        return self.state in DISPLAY_ACTIVE_STATES

    def matches_stat(self, file_stat: os.stat_result) -> bool:
        """Returns True iff `(yaml_mtime_ns, yaml_size_bytes)` matches stat."""
        return (self.yaml_mtime_ns, self.yaml_size_bytes) == (
            file_stat.st_mtime_ns,
            file_stat.st_size,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serializes this summary record to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Any) -> WorkflowSummaryRecord | None:
        """Parses a serialized summary mapping into a `WorkflowSummaryRecord`.

        Args:
            raw: Deserialized JSON mapping loaded from `.summary.json`.

        Returns:
            A validated `WorkflowSummaryRecord`, or `None` if `raw` is not a
            mapping, lacks a string `state`, or has invalid integer fields.
        """
        if (not isinstance(raw, Mapping) or
                not isinstance(raw.get("state"), str) or "step" not in raw):
            return None
        with suppress(ValueError):
            return cls(
                state=raw["state"].strip().upper() or "UNKNOWN",
                step=coerce_non_negative_int(raw["step"], strict=True),
                retries=coerce_non_negative_int(raw.get("retries"),
                                                strict=True,
                                                allow_none=True),
                stuck_reason=str(raw.get("stuck_reason") or ""),
                conversation_id=str(raw.get("conversation_id") or "").strip(),
                created_at_ns=coerce_non_negative_int(raw.get("created_at_ns"),
                                                      strict=True,
                                                      allow_none=True),
                yaml_mtime_ns=coerce_non_negative_int(raw.get("yaml_mtime_ns"),
                                                      strict=True,
                                                      allow_none=True),
                yaml_size_bytes=coerce_non_negative_int(
                    raw.get("yaml_size_bytes"), strict=True, allow_none=True),
                has_call_stack=bool(raw.get("has_call_stack")),
                is_sub_workflow=bool(raw.get("is_sub_workflow")),
            )
        return None


def is_safe_state_token(token: str) -> bool:
    """Validates that a workflow name or session ID uses safe path chars.

    Args:
        token: Candidate workflow directory name or session ID token.

    Returns:
        `True` if `token` matches `[A-Za-z0-9_.-]+` and is not `.` or `..`.
    """
    text = "" if token is None else str(token)
    return bool(text not in ("", ".", "..") and
                re.fullmatch(r"[A-Za-z0-9_.-]+", text))


def resolve_default_state_base_dir(
    explicit_dir: str | Path | None = None,
    *,
    create: bool = True,
) -> Path:
    """Resolves the root directory storing `STATE-<id>.yaml` sessions.

    Precedence:
      1. `explicit_dir` (when non-empty).
      2. `EMU_DEV_CLI_WORKFLOW_STATE_DIR` environment variable.
      3. `${XDG_CACHE_HOME:-~/.cache}/emu-dev-cli/workflows/state`.

    Args:
        explicit_dir: Optional explicit state root path override.
        create: When `True`, creates the directory with `PRIVATE_DIR_MODE`.

    Returns:
        Resolved `Path` to the workflow state root directory.
    """
    override = str(explicit_dir or "").strip() or os.environ.get(
        "EMU_DEV_CLI_WORKFLOW_STATE_DIR", "").strip()
    if override:
        base_dir = Path(override).expanduser().resolve()
    else:
        xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
        cache_root = (Path(xdg_cache).expanduser().resolve()
                      if xdg_cache else Path.home() / ".cache")
        base_dir = cache_root / "emu-dev-cli" / "workflows" / "state"
    if create:
        base_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    return base_dir


def build_summary_record(
    data: Mapping[str, Any],
    *,
    yaml_mtime_ns: int = 0,
    yaml_size_bytes: int = 0,
    fallback_created_at_ns: int = 0,
) -> WorkflowSummaryRecord:
    """Normalizes a workflow state mapping into a `WorkflowSummaryRecord`.

    Accepts both canonical `state`/`step` keys and legacy `status`/
    `current_step` aliases. Top-level sessions with an in-place single-frame
    `_call_stack` remain top-level (`is_sub_workflow=False`), while child
    sessions with `_parent_state_id` or multi-frame `_call_stack` set
    `is_sub_workflow=True`.

    Args:
        data: Raw workflow state dictionary parsed from YAML or memory.
        yaml_mtime_ns: Committed `STATE-<id>.yaml` `st_mtime_ns`.
        yaml_size_bytes: Committed `STATE-<id>.yaml` `st_size`.
        fallback_created_at_ns: Creation timestamp used when `created_at_ns`
            is absent or non-positive in `data`.

    Returns:
        Populated `WorkflowSummaryRecord`.
    """
    raw_state = data.get("state")
    if raw_state is None or not str(raw_state).strip():
        raw_state = data.get("status")
    state = str(raw_state or "").strip().upper() or "UNKNOWN"

    raw_step = (data.get("current_step")
                if data.get("step") is None else data.get("step"))
    raw_metadata = data.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    call_stack = metadata.get("_call_stack")
    raw_conv_id = metadata.get("conversation_id")
    raw_stuck_reason = data.get("stuck_reason")

    created_at_ns = (coerce_non_negative_int(data.get("created_at_ns")) or
                     fallback_created_at_ns)
    has_call_stack = isinstance(call_stack, list) and bool(call_stack)
    is_sub_workflow = bool(
        metadata.get("_parent_state_id")) or (isinstance(call_stack, list) and
                                              len(call_stack) > 1)
    return WorkflowSummaryRecord(
        state=state,
        step=coerce_non_negative_int(raw_step),
        retries=coerce_non_negative_int(data.get("retries")),
        stuck_reason="" if raw_stuck_reason is None else str(raw_stuck_reason),
        conversation_id="" if raw_conv_id is None else str(raw_conv_id).strip(),
        created_at_ns=created_at_ns,
        yaml_mtime_ns=yaml_mtime_ns,
        yaml_size_bytes=yaml_size_bytes,
        has_call_stack=has_call_stack,
        is_sub_workflow=is_sub_workflow,
    )


def parse_yaml_state_text(raw_text: str) -> dict[str, Any] | None:
    """Parses raw `STATE-<id>.yaml` text via PyYAML or stdlib fallback."""
    if _yaml is None:
        return parse_legacy_yaml_fallback(raw_text)
    yaml_error = getattr(_yaml, "YAMLError", ValueError)
    with suppress(yaml_error):
        parsed = _yaml.safe_load(raw_text)
        return parsed if isinstance(parsed, dict) else None
    return None


def load_yaml_state_dict(state_file: str | Path) -> dict[str, Any] | None:
    """Loads `STATE-<id>.yaml` via PyYAML or the stdlib fallback parser.

    Enforces `MAX_STATE_YAML_BYTES` and fails closed to `None` on I/O errors,
    invalid UTF-8 bytes, oversized files, malformed YAML, or non-mapping roots.

    Args:
        state_file: Path to `STATE-<id>.yaml` (or `.yml`).

    Returns:
        Parsed workflow state dictionary, or `None` if unreadable or invalid.
    """
    path = Path(state_file)
    try:
        if path.stat().st_size > MAX_STATE_YAML_BYTES:
            return None
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    return parse_yaml_state_text(text)


def extract_workflow_summary(
    state_file: str | Path,
    *,
    include_sub_workflows: bool = False,
    active_only: bool = False,
    process_runner: ProcessRunner | None = None,
) -> WorkflowSummaryDict | None:
    """Extracts a canonical summary dict from `.summary.json` or live YAML.

    Verifies `(yaml_mtime_ns, yaml_size_bytes)` parity between `.summary.json`
    and `os.stat(state_file)`, transparently falling back to live YAML parsing
    whenever `.summary.json` is missing, corrupt, or stale after external
    edits.

    Args:
        state_file: Path to `STATE-<id>.yaml` (or `.yml`).
        include_sub_workflows: When `False`, returns `None` for child
            sub-workflow sessions (`is_sub_workflow=True`).
        active_only: When `True`, returns `None` for sessions whose `state` is
            outside `DISPLAY_ACTIVE_STATES`.
        process_runner: Optional `ProcessRunner` forwarded to lease probing.

    Returns:
        Typed `WorkflowSummaryDict` combining `WorkflowSummaryRecord` fields
        and live lease status, or `None` if missing, invalid, or filtered out.
    """
    path = Path(state_file)
    try:
        file_stat = os.stat(path)
    except OSError:
        return None

    summary_path = companion_path(path, SUMMARY_SUFFIX)
    record = WorkflowSummaryRecord.from_dict(read_json_dict(summary_path))

    if record is None or not record.matches_stat(file_stat):
        raw_state = load_yaml_state_dict(path)
        if raw_state is None:
            return None
        fallback_created = (record.created_at_ns if record and
                            record.created_at_ns > 0 else file_stat.st_mtime_ns)
        record = build_summary_record(
            raw_state,
            yaml_mtime_ns=file_stat.st_mtime_ns,
            yaml_size_bytes=file_stat.st_size,
            fallback_created_at_ns=fallback_created,
        )

    if record.is_sub_workflow and not include_sub_workflows:
        return None
    if active_only and not record.is_display_active:
        return None

    lease_probe = probe_runner_lease(path, process_runner=process_runner)
    updated_at = datetime.fromtimestamp(file_stat.st_mtime_ns / 1e9,
                                        timezone.utc).isoformat()
    is_auto_resumable = (record.state in AUTO_RESUMABLE_STATES and
                         not lease_probe.is_runner_active)
    return {
        "state": record.state,
        "step": record.step,
        "retries": record.retries,
        "stuck_reason": record.stuck_reason,
        "conversation_id": record.conversation_id,
        "created_at_ns": record.created_at_ns,
        "yaml_mtime_ns": record.yaml_mtime_ns,
        "yaml_size_bytes": record.yaml_size_bytes,
        "has_call_stack": record.has_call_stack,
        "is_sub_workflow": record.is_sub_workflow,
        "workflow_name": path.parent.name,
        "state_id": path.stem.removeprefix("STATE-"),
        "is_runner_active": lease_probe.is_runner_active,
        "runner_lease_status": lease_probe.status.value,
        "is_display_active": record.is_display_active,
        "is_auto_resumable": is_auto_resumable,
        "updated_at": updated_at,
        "state_file": str(path),
    }


def list_workflow_summaries(
    state_root: str | Path | None = None,
    *,
    conversation_id: str | None = None,
    active_only: bool = False,
    include_sub_workflows: bool = False,
    limit: int | None = None,
    process_runner: ProcessRunner | None = None,
) -> list[WorkflowSummaryDict]:
    """Lists workflow summaries under `state_root` sorted newest-first.

    Args:
        state_root: Optional root directory override; defaults to
            `resolve_default_state_base_dir(create=False)`.
        conversation_id: When non-empty, keeps sessions whose `conversation_id`
            matches or is empty (unbound).
        active_only: When `True`, includes only `DISPLAY_ACTIVE_STATES`.
        include_sub_workflows: When `True`, includes child sub-workflows.
        limit: Optional maximum number of summaries to return; values `<= 0`
            immediately return `[]`.
        process_runner: Optional `ProcessRunner` forwarded to lease probing.

    Returns:
        List of `WorkflowSummaryDict` ordered newest `st_mtime_ns` first.
    """
    if limit is not None and limit <= 0:
        return []
    root = resolve_default_state_base_dir(state_root, create=False)
    if not root.is_dir():
        return []

    candidates: list[tuple[int, Path]] = []
    for state_file in (
            *root.rglob("STATE-*.yaml"),
            *root.rglob("STATE-*.yml"),
    ):
        with suppress(OSError):
            candidates.append((os.stat(state_file).st_mtime_ns, state_file))

    summaries: list[WorkflowSummaryDict] = []
    for _, state_file in sorted(candidates, reverse=True):
        summary = extract_workflow_summary(
            state_file,
            include_sub_workflows=include_sub_workflows,
            active_only=active_only,
            process_runner=process_runner,
        )
        if summary is None:
            continue
        if conversation_id and summary["conversation_id"] not in (
                "",
                conversation_id,
        ):
            continue
        summaries.append(summary)
        if limit is not None and len(summaries) >= limit:
            break
    return summaries


__all__ = [
    "AUTO_RESUMABLE_STATES",
    "COMPANION_SUFFIXES",
    "DISPLAY_ACTIVE_STATES",
    "MAX_STATE_YAML_BYTES",
    "STATE_LOCK_SUFFIX",
    "SUMMARY_SUFFIX",
    "WorkflowSummaryDict",
    "WorkflowSummaryRecord",
    "build_summary_record",
    "extract_workflow_summary",
    "is_safe_state_token",
    "list_workflow_summaries",
    "load_yaml_state_dict",
    "parse_yaml_state_text",
    "resolve_default_state_base_dir",
]
