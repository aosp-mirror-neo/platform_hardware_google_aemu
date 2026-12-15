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
"""Workflow directory discovery and catalog scanning helpers."""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
import re
import sys
from typing import Final

from lib.workspace import EMU_DEV_CLI_REPO_RELPATH
from workflows.core.yaml_runner import get_state_base_dir, load_yaml

logger = logging.getLogger(__name__)

_DEFAULT_WORKFLOW_DESC = "Automated development workflow"
_EXCLUDED_WORKFLOW_ENTRIES = frozenset({"core", "tests", "__pycache__", "ui"})
_SOURCE_BRANCHES = ("emu-main-dev", "emu-main-next", "git_main")
_WORKFLOW_SUBPATH = (*EMU_DEV_CLI_REPO_RELPATH, "workflows")
_MARKDOWN_SYNTAX_RE: Final[re.Pattern[str]] = re.compile(r"[*`_]")
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


def _clean_description(desc: str) -> str:
    """Strips markdown syntax and normalizes whitespace for clean CLI help text."""
    desc = _MARKDOWN_SYNTAX_RE.sub("", desc)
    return _WHITESPACE_RE.sub(" ", desc).strip()


def _append_existing_dir(candidates: list[str], path: str) -> None:
    if os.path.isdir(path) and path not in candidates:
        candidates.append(path)


def discover_workflow_directories(
    *,
    source_dir_fn: Callable[[str], str | None],
    cli_root: str | None = None,
) -> list[str]:
    """Finds candidate workflow directories across cwd, sources, `cli_root`, and sys.path."""
    candidates: list[str] = []

    cur = os.path.abspath(os.getcwd())
    while cur and cur != "/":
        _append_existing_dir(candidates, os.path.join(cur, *_WORKFLOW_SUBPATH))
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    for branch in _SOURCE_BRANCHES:
        src = source_dir_fn(branch)
        if src:
            _append_existing_dir(candidates, os.path.join(src, *_WORKFLOW_SUBPATH))

    resolved_cli_root = cli_root or os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..")
    )
    rel_wf = os.path.join(resolved_cli_root, "workflows")
    _append_existing_dir(candidates, rel_wf)

    for path_entry in sys.path:
        _append_existing_dir(candidates, os.path.join(path_entry, "workflows"))

    try:
        _append_existing_dir(candidates, str(get_state_base_dir()))
    except OSError as exc:
        logger.debug("Failed to resolve workflow state base directory: %s", exc)

    return candidates


def _resolve_workflow_entrypoint(entry_path: str) -> tuple[str, str] | None:
    for filename, target_type in (
        ("workflow.yaml", "yaml"),
        ("workflow.yml", "yaml"),
        ("main.py", "script"),
    ):
        candidate = os.path.join(entry_path, filename)
        if os.path.isfile(candidate):
            return candidate, target_type
    return None


def _extract_yaml_metadata_fields(
    spec: dict[object, object], target_path: str, default_name: str
) -> tuple[str, str]:
    wf_name = default_name
    desc = _DEFAULT_WORKFLOW_DESC
    raw_desc = spec.get("description")
    if raw_desc is not None and not isinstance(raw_desc, str):
        logger.warning(
            "Workflow YAML '%s' field 'description' must be a string (got %s); "
            "using default description for '%s'.",
            target_path,
            type(raw_desc).__name__,
            default_name,
        )
    elif isinstance(raw_desc, str):
        cleaned_desc = _clean_description(raw_desc)
        if cleaned_desc:
            desc = cleaned_desc

    raw_name = spec.get("name")
    if raw_name is not None and not isinstance(raw_name, str):
        logger.warning(
            "Workflow YAML '%s' field 'name' must be a string (got %s); "
            "falling back to workflow name '%s'.",
            target_path,
            type(raw_name).__name__,
            default_name,
        )
    elif isinstance(raw_name, str) and raw_name.strip():
        wf_name = raw_name.strip()
    return wf_name, desc


def _read_yaml_metadata(target_path: str, default_name: str) -> tuple[str, str]:
    try:
        spec = load_yaml(target_path)
    except Exception as exc:
        logger.warning("Failed to parse workflow YAML '%s': %s", target_path, exc)
        return default_name, _DEFAULT_WORKFLOW_DESC
    if not isinstance(spec, dict):
        logger.warning(
            "Workflow YAML '%s' root must be a mapping (got %s); "
            "falling back to workflow name '%s'.",
            target_path,
            type(spec).__name__,
            default_name,
        )
        return default_name, _DEFAULT_WORKFLOW_DESC
    return _extract_yaml_metadata_fields(spec, target_path, default_name)


def _read_script_readme_description(entry_path: str) -> str:
    readme_path = os.path.join(entry_path, "README.md")
    if not os.path.isfile(readme_path):
        return _DEFAULT_WORKFLOW_DESC
    try:
        with open(readme_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug("Failed to read workflow README '%s': %s", readme_path, exc)
        return _DEFAULT_WORKFLOW_DESC
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            cleaned = _clean_description(line)
            if cleaned:
                return cleaned
    return _DEFAULT_WORKFLOW_DESC


def _inspect_workflow_entry(
    base_dir: str, entry: str
) -> tuple[str, dict[str, str]] | None:
    if entry in _EXCLUDED_WORKFLOW_ENTRIES:
        return None
    entry_path = os.path.join(base_dir, entry)
    if not os.path.isdir(entry_path):
        return None
    resolved = _resolve_workflow_entrypoint(entry_path)
    if resolved is None:
        return None
    target_path, target_type = resolved
    wf_name = entry.replace("_", "-")
    if target_type == "yaml":
        wf_name, desc = _read_yaml_metadata(target_path, wf_name)
    else:
        desc = _read_script_readme_description(entry_path)
    return wf_name, {
        "name": wf_name,
        "description": desc,
        "target_path": target_path,
        "target_type": target_type,
        "main_script": target_path,
        "directory": entry_path,
    }


def _list_directory_entries(base_dir: str) -> list[str]:
    if not os.path.isdir(base_dir):
        return []
    try:
        return os.listdir(base_dir)
    except OSError as exc:
        logger.debug(
            "Skipping unreadable workflow directory '%s': %s", base_dir, exc
        )
        return []


def _scan_single_workflow_dir(
    base_dir: str, workflows: dict[str, dict[str, str]]
) -> None:
    for entry in _list_directory_entries(base_dir):
        record = _inspect_workflow_entry(base_dir, entry)
        if record is not None and record[0] not in workflows:
            workflows[record[0]] = record[1]


def scan_workflow_directories(
    candidate_dirs: list[str],
) -> dict[str, dict[str, str]]:
    """Scans workflow directories on disk and builds the workflow catalog."""
    workflows: dict[str, dict[str, str]] = {}
    for base_dir in candidate_dirs:
        _scan_single_workflow_dir(base_dir, workflows)
    return workflows


__all__ = [
    "discover_workflow_directories",
    "scan_workflow_directories",
]
