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
"""Session discovery and target resolution helpers for `gerrit resume`."""

from __future__ import annotations

from collections.abc import Sequence
import json
import logging
from pathlib import Path
from typing import Any

from core.actor_policy import ActorPolicy, resolve_address_review_workflow_name
from lib.gerrit_api import parse_cl_identifier
from workflows.core import get_state_base_dir
from workflows.core.yaml_runner import resolve_state_file

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]


def find_sessions_for_cl(
    cl_identifier: str,
    workflow_name: str | Sequence[str] = (
        "address-review",
        "address-review-local",
    ),
    *,
    base_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Finds cached workflow sessions matching a CL number or Change-Id."""
    if yaml is None:
        return []
    normalized = parse_cl_identifier(cl_identifier)
    wf_names = ((workflow_name, )
                if isinstance(workflow_name, str) else tuple(workflow_name))
    state_root = base_dir if base_dir is not None else Path(
        get_state_base_dir())
    candidates: list[tuple[float, str, Path]] = []
    for wf_name in wf_names:
        wf_dir = state_root / wf_name
        if wf_dir.is_dir():
            for path in (list(wf_dir.glob("STATE-*.yaml")) +
                         list(wf_dir.glob("*/STATE-*.yaml"))):
                candidates.append((path.stat().st_mtime, wf_name, path))
    if not candidates:
        return []

    matches: list[dict[str, Any]] = []
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, wf_name, state_file in candidates:
        try:
            data = yaml.safe_load(state_file.read_text(encoding="utf-8")) or {}
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Ignored error in find_sessions_for_cl: %s", exc)
            continue
        state_id = data.get("state_id") or state_file.stem.replace(
            "STATE-", "")
        meta = data.get("metadata") or {}
        args = meta.get("args") or meta
        matched = str(args.get("cl", "")) == normalized
        if not matched:
            q_path = Path(
                args.get("queue-file") or args.get("queue_file")
                or str(state_file.parent / f"queue-{state_id}.json"))
            if q_path.is_file():
                try:
                    q_data = json.loads(q_path.read_text(encoding="utf-8"))
                    matched = any(
                        str(entry.get("cl_number", "")) == normalized
                        or str(entry.get("change_id", "")) == normalized
                        for entry in (q_data.get("cls") or []))
                except Exception as exc:
                    logging.getLogger(__name__).debug(
                        "Ignored error in find_sessions_for_cl: %s", exc)
        if matched:
            matches.append({
                "state_id":
                state_id,
                "workflow_name":
                data.get("workflow_name", wf_name),
                "status":
                data.get("state", data.get("status", "UNKNOWN")),
                "current_step_index":
                data.get("step", data.get("current_step_index", 0)),
                "conversation_id":
                meta.get("conversation_id", ""),
                "state_file":
                str(state_file),
            })
    return matches


def _extract_state_workflow_name(
    state_file: Path,
    fallback_dir_name: str | None = None,
) -> str:
    """Extracts workflow name from `workflow_name`, `metadata._call_stack`, or dir."""
    if yaml is not None:
        try:
            data = yaml.safe_load(state_file.read_text(encoding="utf-8")) or {}
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Ignored error in _extract_state_workflow_name: %s", exc)
            data = {}
        if isinstance(data, dict):
            explicit = data.get("workflow_name")
            if isinstance(explicit, str) and explicit.strip():
                return explicit.strip()
            meta = data.get("metadata")
            if isinstance(meta, dict):
                call_stack = meta.get("_call_stack")
                if isinstance(call_stack, list) and call_stack:
                    last = str(call_stack[-1] or "").strip()
                    if last:
                        return last
    return fallback_dir_name or state_file.parent.name


def _find_matching_state_workflows(state_id: str, base_dir: Path) -> list[str]:
    """Resolves matching workflow names for `state_id` using `resolve_state_file`."""
    raw_id = state_id.strip()
    if not raw_id:
        return []
    direct = Path(raw_id).expanduser()
    if direct.is_file():
        _, cand = resolve_state_file(direct.parent, raw_id)
        return [_extract_state_workflow_name(cand)] if cand.is_file() else []
    if not base_dir.is_dir():
        return []
    rel_direct = base_dir / raw_id
    if rel_direct.is_file():
        _, cand = resolve_state_file(base_dir, str(rel_direct))
        return [_extract_state_workflow_name(cand)] if cand.is_file() else []

    matched: list[str] = []
    wf_dirs = sorted(
        (d for d in base_dir.iterdir() if d.is_dir()),
        key=lambda d: d.name,
    )
    for wf_dir in wf_dirs:
        sub_dirs = sorted(
            (s for s in wf_dir.iterdir() if s.is_dir()),
            key=lambda s: s.name,
        )
        for candidate_dir in (wf_dir, *sub_dirs):
            _, cand = resolve_state_file(candidate_dir, raw_id)
            if not cand.is_file():
                continue
            wf_name = _extract_state_workflow_name(cand, wf_dir.name)
            if wf_name not in matched:
                matched.append(wf_name)
            break
    return matched


def lookup_state_workflow_name(state_id: str, base_dir: Path) -> str | None:
    """Resolves the stored workflow name for `state_id` under `base_dir`."""
    matches = _find_matching_state_workflows(state_id, base_dir)
    if not matches:
        return None
    if "address-review" in matches:
        return "address-review"
    return matches[0]


def resolve_resume_session_target(
    *,
    state_id: str | None,
    cl_arg: str | None,
    repo_arg: str | Path,
    prompt_arg: str | None,
    policy: ActorPolicy,
    state_base_dir: Path | None = None,
) -> tuple[bool, str, str, str | None, str]:
    """Resolves `(ok, err_msg, state_id, workflow_name, prompt)` for `gerrit resume`."""
    base_dir = (state_base_dir
                if state_base_dir is not None else Path(get_state_base_dir()))
    preferred_workflow = resolve_address_review_workflow_name(policy)
    workflow_name: str | None = None
    ident = ""
    resolved_state = state_id
    if not resolved_state:
        try:
            ident = parse_cl_identifier(cl_arg, cwd=repo_arg)
        except ValueError as exc:
            return False, str(exc), "", None, ""
        search_workflows: tuple[str, ...] = (("address-review",
                                              "address-review-local")
                                             if policy.can_review_gerrit else
                                             ("address-review-local", ))
        sessions = find_sessions_for_cl(
            ident,
            workflow_name=search_workflows,
            base_dir=base_dir,
        )
        if not sessions:
            remote_only = (find_sessions_for_cl(
                ident,
                workflow_name="address-review",
                base_dir=base_dir,
            ) if not policy.can_review_gerrit else [])
            if remote_only:
                msg = (
                    f"Found only remote-mutating address-review session(s) "
                    f"for CL {ident}, which cannot be resumed when interactive "
                    f"Gerrit review is disabled for actor "
                    f"'{policy.actor_kind.value}'. Start a local session "
                    f"with: emu-dev-cli workflow {preferred_workflow} "
                    f"init --cl {ident}")
            else:
                msg = (
                    f"No existing {preferred_workflow} workflow session found "
                    f"for CL {ident}. Start one with: emu-dev-cli workflow "
                    f"{preferred_workflow} init --cl {ident}")
            return False, msg, "", None, ""
        resolved_state = sessions[0]["state_id"]
        workflow_name = sessions[0].get("workflow_name", preferred_workflow)

    matched_wfs = ([workflow_name]
                   if workflow_name else _find_matching_state_workflows(
                       str(resolved_state), base_dir))
    resolved_wf = matched_wfs[0] if matched_wfs else None
    if not policy.can_review_gerrit and "address-review" in matched_wfs:
        msg = (f"Cannot resume remote-mutating address-review session "
               f"'{resolved_state}' when interactive Gerrit review is disabled "
               f"for actor '{policy.actor_kind.value}'. Start a local session "
               f"with: emu-dev-cli workflow {preferred_workflow} init")
        return False, msg, "", None, ""

    wf_label = resolved_wf or "workflow"
    prompt = prompt_arg or (
        f"New Gerrit review feedback has arrived on CL "
        f"{ident or resolved_state}. Please resume the {wf_label} workflow "
        f"(state={resolved_state}) at Step 0.")
    return True, "", str(resolved_state), resolved_wf, prompt
